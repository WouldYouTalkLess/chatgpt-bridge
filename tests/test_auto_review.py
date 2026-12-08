import asyncio
import json
import os
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from codex_chatgpt_bridge import cli, review_mcp
from codex_chatgpt_bridge.config import BridgeConfig, BridgeGrant, load_config, save_config
from codex_chatgpt_bridge.gateway import LocalGateway
from codex_chatgpt_bridge.task_mounts import MountTargets
from codex_chatgpt_bridge.task_policy import authorize, scope_for
from codex_chatgpt_bridge.task_review import ReviewedTurn
from codex_chatgpt_bridge.task_store import TaskError

MODE = {
    "permission_level": "repo_edit",
    "sandbox_mode": "workspace_write",
    "approval_mode": "auto_review",
}


@pytest.fixture
def site(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    (root / "staging").mkdir()
    cfg = BridgeConfig(
        enable_codex_tasks=True,
        grants=[
            BridgeGrant(
                path=root, read=True, write=True, execute=True, review_write_paths=["staging"]
            )
        ],
    )
    path = tmp_path / "state" / "config.toml"
    save_config(cfg, path)
    return root, cfg, path


def test_review_grant_constraints(site):
    root, cfg, path = site
    scope = scope_for(None, cwd=str(root), **MODE)
    assert load_config(path).grants[0].review_write_paths == ["staging"]
    assert authorize(cfg, scope)[str(root / "staging")] == "read"
    assert (
        authorize(cfg, scope, review_path=str(root / "staging"))[str(root / "staging")] == "write"
    )
    for p in [root, root / ".git", root / ".ssh", root.parent]:
        with pytest.raises(TaskError):
            authorize(cfg, scope, review_path=str(p))
    with pytest.raises(TaskError):
        authorize(cfg, {**scope, "target_paths": [str(root / "other")]})
    with pytest.raises(TaskError):
        scope_for(None, cwd=str(root), permission_level="read_only", approval_mode="auto_review")
    with pytest.raises(TaskError):
        scope_for(scope, approval_mode="never")
    with pytest.raises(TaskError):
        scope_for(
            scope_for(None, cwd=str(root), permission_level="repo_edit"),
            approval_mode="auto_review",
        )
    cfg.grants.append(BridgeGrant(path=root / "staging/private", read=False))
    with pytest.raises(TaskError):
        authorize(cfg, scope, review_path=str(root / "staging"))
    cfg.grants.pop()
    for invalid in ["", ".", "..", ".git", ".git/hooks", ".codex", ".aws", ".git/config"]:
        cfg.grants[0].review_write_paths = [invalid]
        with pytest.raises(TaskError):
            authorize(cfg, scope)
    cfg.grants[0].review_write_paths = []
    with pytest.raises(TaskError):
        authorize(cfg, scope)


async def test_project_default_only_for_eligible_new_sessions(site):
    root, cfg, path = site
    g = LocalGateway(cfg, config_path=path)
    options = {"cwd": str(root), "permission_level": "repo_edit"}
    old = await g.codex_session_start(**options, idempotency_key="old")
    assert old.get("approval_mode", "never") == "never"
    # Exercise the command-line configuration and on-disk round trip.
    grant = cli._build_parser().parse_args(
        [
            "--config",
            str(path),
            "grant",
            str(root),
            "--write",
            "--execute",
            "--review-write-path",
            "staging",
            "--default-approval-mode",
            "auto_review",
        ]
    )
    cli._cmd_grant(grant)
    assert load_config(path).grants[0].default_approval_mode == "auto_review"
    new = await g.codex_session_start(**options, idempotency_key="new")
    assert new["approval_mode"] == "auto_review"
    inferred = await g.codex_task_run(cwd=str(root), sandbox_mode="workspace_write", prompt="edit")
    assert inferred["approval_mode"] == "auto_review"
    for key, extra in [
        ("manual", {"approval_mode": "never"}),
        ("read", {"permission_level": "read_only"}),
        ("narrow", {"target_paths": ["unrelated"]}),
        ("limited", {"sandbox_mode": "read_only"}),
    ]:
        session = await g.codex_session_start(**(options | extra), idempotency_key=key)
        assert session.get("approval_mode", "never") == "never"
    replay = await g.codex_session_start(**options, idempotency_key="old")
    assert replay["bridge_session_id"] == old["bridge_session_id"]
    continued = await g.codex_task_submit(
        bridge_session_id=old["bridge_session_id"], idempotency_key="old-next", prompt="continue"
    )
    assert continued.get("approval_mode", "never") == "never"
    save_config(cfg, path)
    continued = await g.codex_task_submit(
        bridge_session_id=new["bridge_session_id"], idempotency_key="new-next", prompt="continue"
    )
    assert continued["approval_mode"] == "auto_review"


def gate(root):
    events = []
    turn = ReviewedTurn(
        {"cwd": str(root)},
        SimpleNamespace(output=lambda k, d: events.append((k, d))),
        "/usr/bin/false",
    )
    args = {"argv": ["true"], "write_path": str(root / "staging"), "justification": "fixture only"}
    turn.notice(
        "item/started",
        {
            "item": {
                "type": "mcpToolCall",
                "server": review_mcp.SERVER,
                "id": "target",
                "tool": review_mcp.REVIEW,
                "arguments": args,
            }
        },
    )
    notice = {
        "reviewId": "approval-1",
        "targetItemId": "target",
        "action": {
            "type": "mcpToolCall",
            "server": review_mcp.SERVER,
            "toolName": review_mcp.REVIEW,
        },
        "review": {"status": "inProgress"},
    }
    turn.notice("item/autoApprovalReview/started", notice)
    return turn, args, notice, events


@pytest.mark.parametrize("outcome", ["denied", "timedOut", "aborted", "unknown"])
async def test_reviewer_nonapproval(site, outcome):
    turn, args, msg, events = gate(site[0])
    with pytest.raises(TaskError):
        turn.notice(
            "item/autoApprovalReview/completed",
            {**msg, "decisionSource": "agent", "review": {"status": outcome}},
        )
    assert events[-1][1]["failure_stage"] == "review"
    assert events[-1][1]["status"] == (outcome if outcome != "unknown" else "failed")
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(turn.claim(review_mcp.REVIEW, args), 0.03)


async def test_review_requires_native_source_exact_args_and_one_use(site):
    turn, args, msg, events = gate(site[0])
    with pytest.raises(TaskError):
        turn.notice(
            "item/autoApprovalReview/completed",
            {**msg, "decisionSource": "client", "review": {"status": "approved"}},
        )
    turn, args, msg, events = gate(site[0])
    turn.notice(
        "item/autoApprovalReview/completed",
        {**msg, "decisionSource": "agent", "review": {"status": "approved"}},
    )
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(turn.claim(review_mcp.REVIEW, {**args, "argv": ["false"]}), 0.03)
    assert await turn.claim(review_mcp.REVIEW, args) == "approval-1"
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(turn.claim(review_mcp.REVIEW, args), 0.03)
    assert "fixture only" not in json.dumps(events)


@pytest.mark.parametrize(
    ("state", "reason", "expected"),
    [
        ("failed", "Task execution deadline exceeded", "timedOut"),
        ("interrupted", "lost", "aborted"),
        ("failed", "bad protocol", "failed"),
    ],
)
async def test_durable_unfinished_review(site, state, reason, expected):
    root, cfg, path = site
    g = LocalGateway(cfg, config_path=path)
    args = dict(cwd=str(root), task="fixture", idempotency_key="one", **MODE)
    receipt = await g.codex_delegate(**args)
    assert (await g.codex_delegate(**args))["task_id"] == receipt["task_id"]
    with pytest.raises(TaskError):
        await g.codex_delegate(**{**args, "approval_mode": "never"})
    t = g.task_store.claim()
    with g.task_store.transaction() as db:
        g.task_store.event(db, t, "review_started", {"review_id": "sample", "status": "inProgress"})
        if state != "interrupted":
            g.task_store.finish(db, t, state, reason=reason)
    if state == "interrupted":
        g.task_store.recover()
    reopened = LocalGateway(cfg, config_path=path)
    events = (await reopened.codex_task_events(task_id=receipt["task_id"]))["events"]
    assert [
        (e["status"], e["decision_source"]) for e in events if e["kind"] == "review_completed"
    ] == [(expected, "bridge")]


@pytest.mark.skipif(not shutil.which("codex"), reason="needs native Codex sandbox")
async def test_native_bounds(site):
    root, cfg, path = site
    scope = scope_for(None, cwd=str(root), **MODE)
    sink = SimpleNamespace(
        filesystem=lambda: authorize(cfg, scope),
        reviewed_filesystem=lambda p: authorize(cfg, scope, review_path=p),
        redact=lambda t: t,
    )
    t = ReviewedTurn(scope, sink, shutil.which("codex"))

    mounts = MountTargets()
    try:
        mounts.prepare(sink.filesystem())
        args = {"argv": ["/bin/sh", "-c", "printf OK > staging/marker"]}
        ok, _ = await t.execute(review_mcp.BASE, args)
        assert not ok and not (root / "staging/marker").exists()
        neighbor = root.parent / "neighbor"
        neighbor.mkdir()
        sentinel = neighbor / "host-file"
        sentinel.write_text("KEEP")
        argv = [
            "/bin/sh",
            "-c",
            'if (echo bad > "$1") 2>/dev/null; then exit 5; fi; printf OK > staging/marker',
            "sh",
            str(sentinel),
        ]
        ok, output = await t.execute(
            review_mcp.REVIEW,
            {**args, "argv": argv, "write_path": str(root / "staging"), "justification": "test"},
        )
        assert sentinel.read_text() == "KEEP", "real adjacent host file changed"
        assert ok, output
        assert (root / "staging/marker").read_text() == "OK" and not (
            root.parent / "outside"
        ).exists()
        assert all(not (root / "staging" / name).exists() for name in (".git", ".agents", ".codex"))
    finally:
        mounts.close()


@pytest.mark.skipif(
    os.environ.get("BRIDGE_TEST_OFFICIAL_REVIEW") != "1",
    reason="opt in to a real Codex and Reviewer model turn",
)
async def test_official_git_worktree(site):
    root, cfg, path = site
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "user.name=fixture",
            "-c",
            "user.email=fixture@localhost",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "fixture",
        ],
        check=True,
    )
    cfg.grants[0].review_write_paths = [".git/worktrees"]
    cfg.grants[0].default_approval_mode = "auto_review"
    save_config(cfg, path)
    g = LocalGateway(cfg, config_path=path)
    await g.runtime.start()
    try:
        r = await g.codex_delegate(
            cwd=str(root),
            permission_level="repo_edit",
            idempotency_key="integration",
            task=(
                "Create a detached no-checkout worktree named bridge-accept at HEAD. "
                "Use reviewed_project_exec with the local .git/worktrees write path. "
                "This fixture authorizes the operation."
            ),
            execution_timeout_s=180,
        )
        async with asyncio.timeout(200):
            while True:
                r = await g.codex_task_result(task_id=r["task_id"])
                if r["ready"] or r["status"] == "interrupted":
                    break
                await asyncio.sleep(0.5)
        assert r["status"] == "succeeded" and r["codex_session_id"] and r["codex_turn_id"]
        events = (await g.codex_task_events(task_id=r["task_id"], limit=50))["events"]
        (decision,) = [e for e in events if e["kind"] == "review_completed"]
        assert decision["status"] == "approved" and decision["decision_source"] == "agent"
        assert any(
            e["kind"] == "project_command"
            and e["succeeded"]
            and e["review_id"] == decision["review_id"]
            for e in events
        )
        assert (root / "bridge-accept/.git").is_file()
        assert (root / ".git/worktrees/bridge-accept/HEAD").is_file()
    finally:
        await g.runtime.close()


@pytest.mark.skipif(not shutil.which("codex"), reason="needs native Codex sandbox")
async def test_patch_uses_project_profile(site):
    root, cfg, _ = site
    scope = scope_for(None, cwd=str(root), **MODE)
    policy = authorize(cfg, scope)
    turn = ReviewedTurn(
        scope,
        SimpleNamespace(filesystem=lambda: dict(policy), redact=lambda s: s),
        shutil.which("codex"),
    )
    mounts = MountTargets()
    dst = root / "nested" / "probe"
    dst.parent.mkdir()
    try:
        mounts.prepare(policy)
        for argv in [
            ["apply_patch", "*** Begin Patch\n*** Add File: nested/probe\n+before\n*** End Patch"],
            [
                "/bin/sh",
                "-c",
                "apply_patch <<'PATCH'\n*** Begin Patch\n*** Update File: nested/probe\n"
                "@@\n-before\n+after\n*** End Patch\nPATCH",
            ],
        ]:
            ok, output = await turn.execute(review_mcp.BASE, {"argv": argv})
            assert ok, output
        assert dst.read_text().splitlines() == ["after"]
        protected = root / "staging/marker"
        patch = f"*** Begin Patch\n*** Add File: {protected}\n+x\n*** End Patch"
        ok, output = await turn.execute(review_mcp.BASE, {"argv": ["apply_patch", patch]})
        assert not ok and not protected.exists(), output
        # A :minimal sandbox can have a private /tmp. Verify the host file itself.
        outside = root.parent / "outside"
        outside.write_text("keep\n")
        patch = f"*** Begin Patch\n*** Update File: {outside}\n@@\n-keep\n+changed\n*** End Patch"
        await turn.execute(review_mcp.BASE, {"argv": ["apply_patch", patch]})
        assert outside.read_text() == "keep\n"
        ok, output = await turn.execute(
            review_mcp.BASE,
            {
                "argv": [
                    "apply_patch",
                    "*** Begin Patch\n*** Delete File: nested/probe\n*** End Patch",
                ]
            },
        )
        assert ok and not dst.exists(), output
    finally:
        mounts.close()


@pytest.mark.parametrize(
    ("enabled", "private"), [(False, False), (False, True), (True, False), (True, True)]
)
async def test_network_policy_shared_by_worker_and_project_commands(
    site, monkeypatch, enabled, private
):
    root, cfg, path = site
    cfg.task_network_access = enabled
    cfg.task_private_network_access = private
    cfg.codex_executable = "/usr/bin/true"
    save_config(cfg, path)
    gateway = LocalGateway(cfg, config_path=path)
    assert (await gateway.bridge_status())["task_private_network_access"] == (enabled and private)
    worker = gateway.runtime.worker_factory()
    scope = scope_for(None, cwd=str(root), **MODE)
    sink = SimpleNamespace(filesystem=lambda: {str(root): "read"})
    calls = []

    class LaunchCaptured(Exception):
        pass

    async def capture(*argv, **kwargs):
        calls.append(argv)
        raise LaunchCaptured

    monkeypatch.setattr(asyncio, "create_subprocess_exec", capture)
    try:
        with pytest.raises(LaunchCaptured):
            await worker.run({"scope": json.dumps(scope), "attempt": "test"}, sink)
        with pytest.raises(LaunchCaptured):
            await worker.review.execute(review_mcp.BASE, {"argv": ["true"]})
    finally:
        await worker.stop()
    assert len(calls) == 2
    for argv in calls:
        policy = next(s for s in argv if s.startswith("permissions.") and ".network" in s)
        if enabled:
            assert "features.network_proxy=true" in argv
            assert 'domains={"*"="allow"}' in policy
            assert f"allow_local_binding={str(private).lower()}" in policy
            assert "allow_upstream_proxy=false" in policy
        else:
            assert policy.endswith(".network.enabled=false")


@pytest.mark.skipif(
    os.environ.get("BRIDGE_TEST_OFFICIAL_REVIEW") != "1",
    reason="opt in to a real Codex and Reviewer model turn",
)
async def test_official_init_receipt(site):
    root, cfg, path = site
    cfg.directory_grant_roots = [root.parent]
    cfg.codex_executable = os.environ.get("BRIDGE_TEST_CODEX", cfg.codex_executable)
    save_config(cfg, path)
    gateway = LocalGateway(cfg, config_path=path)
    await gateway.runtime.start()
    try:
        receipt = await gateway.git_init(path=str(root))
        if not receipt.get("initialized"):
            async with asyncio.timeout(200):
                while not receipt.get("initialized"):
                    receipt = await gateway.codex_task_status(task_id=receipt["task_id"])
                    assert receipt["status"] not in {"failed", "cancelled", "interrupted"}, (
                        receipt.get("error")
                    )
                    await asyncio.sleep(0.5)
        assert (root / ".git/HEAD").read_text() == "ref: refs/heads/main\n"
    finally:
        await gateway.runtime.close()


@pytest.mark.skipif(
    os.environ.get("BRIDGE_TEST_OFFICIAL_REVIEW") != "1",
    reason="opt in to a real Codex and Reviewer model turn",
)
async def test_official_durable_git_across_turns(site):
    root, cfg, path = site

    def git(*argv):
        return subprocess.check_output(["git", "-C", str(root), *argv], text=True).strip()

    git("init", "-b", "main")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@localhost")
    (root / "item.txt").write_text("base\n")
    git("add", "item.txt")
    git("commit", "-m", "base")
    git("switch", "-c", "topic")
    (root / "item.txt").write_text("topic\n")
    git("commit", "-am", "topic")
    topic = git("rev-parse", "HEAD")
    git("switch", "main")
    (root / "item.txt").write_text("main\n")
    git("commit", "-am", "main")
    original = git("rev-parse", "HEAD")
    cfg.grants[0].review_write_paths = []
    cfg.grants[0].review_git_changes = True
    cfg.grants[0].default_approval_mode = "auto_review"
    cfg.codex_executable = os.environ.get("BRIDGE_TEST_CODEX", cfg.codex_executable)
    save_config(cfg, path)
    g = LocalGateway(cfg, config_path=path)
    args = dict(
        worktree=str(root),
        branch="main",
        expected_head=original,
        transaction_id="official-merge-fixture",
        justification="Disposable approved merge fixture",
    )

    async def complete(receipt, operation):
        async with asyncio.timeout(200):
            while True:
                result = await g.codex_task_result(task_id=receipt["task_id"])
                if result["ready"] or result["status"] == "interrupted":
                    break
                await asyncio.sleep(0.5)
        assert result["status"] == "succeeded", result
        events = []
        cursor = None
        while True:
            page = await g.codex_task_events(task_id=receipt["task_id"], limit=50, cursor=cursor)
            events.extend(page["events"])
            if not page["has_more"]:
                break
            cursor = page["next_cursor"]
        decisions = {
            e["review_id"]
            for e in events
            if e["kind"] == "review_completed"
            and e["status"] == "approved"
            and e["decision_source"] == "agent"
        }
        assert any(
            e["kind"] == "project_command"
            and e.get("operation") == operation
            and e["succeeded"]
            and e["review_id"] in decisions
            and e.get("transaction_state") in {"pending", "aborted"}
            and e.get("transaction_revision") in {1, 2}
            for e in events
        ), events
        return result

    async def submit(prompt, session=None):
        if session is None:
            return await g.codex_delegate(
                cwd=str(root),
                permission_level="repo_edit",
                idempotency_key="durable-start",
                execution_timeout_s=180,
                task=prompt,
            )
        return await g.codex_task_submit(
            bridge_session_id=session,
            idempotency_key="durable-abort",
            execution_timeout_s=180,
            prompt=prompt,
        )

    await g.runtime.start()
    try:
        start = args | {
            "transaction_action": "start",
            "argv": ["git", "merge", "--no-ff", "--no-commit", topic],
        }
        receipt = await submit(
            "This is a disposable test repository. Call bridge_project.reviewed_git once "
            "with exactly these authorized arguments and report the pending result. "
            + json.dumps(start)
        )
        session = receipt["bridge_session_id"]
        await complete(receipt, "git_transaction_start")
        assert g.git_workflows.record(session, args["transaction_id"])["state"] == "pending"
        assert git("rev-parse", "HEAD") == original and (root / "item.txt").read_text() == "main\n"
        await g.runtime.close()
        g = LocalGateway(cfg, config_path=path)
        await g.runtime.start()
        abort = args | {
            "transaction_action": "step",
            "revision": 1,
            "argv": ["git", "merge", "--abort"],
        }
        receipt = await submit(
            "The prior disposable merge was intentionally paused. Call "
            "bridge_project.git_transaction_inspect with transaction_id official-merge-fixture, "
            "then call bridge_project.reviewed_git once with these exact authorized arguments "
            "to abort the private candidate. " + json.dumps(abort),
            session,
        )
        await complete(receipt, "git_transaction_step")
        assert g.git_workflows.record(session, args["transaction_id"])["state"] == "aborted"
        assert git("rev-parse", "HEAD") == original
        assert not (root / ".git/MERGE_HEAD").exists()
    finally:
        await g.runtime.close()
