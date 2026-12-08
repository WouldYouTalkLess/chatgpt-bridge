import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from codex_chatgpt_bridge import review_mcp
from codex_chatgpt_bridge.config import BridgeConfig, BridgeGrant
from codex_chatgpt_bridge.task_mounts import MountTargets
from codex_chatgpt_bridge.task_policy import authorize, scope_for
from codex_chatgpt_bridge.task_review import ReviewedTurn


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    git(root, "init", "-q")
    (root / "tracked.txt").write_text("first\n")
    git(root, "add", "tracked.txt")
    git(root, "-c", "user.name=test", "-c", "user.email=test@localhost", "commit", "-qm", "first")
    rev = git(root, "rev-parse", "HEAD")
    (root / "tracked.txt").write_text("second\n")
    git(root, "-c", "user.name=test", "-c", "user.email=test@localhost", "commit", "-qam", "second")
    cfg = BridgeConfig(
        enable_codex_tasks=True,
        grants=[
            BridgeGrant(
                path=root,
                read=True,
                write=True,
                execute=True,
                review_write_paths=[".git/worktrees"],
            )
        ],
    )
    scope = scope_for(
        None, cwd=str(root), permission_level="repo_edit", approval_mode="auto_review"
    )
    sink = SimpleNamespace(
        reviewed_filesystem=lambda p: authorize(cfg, scope, review_path=p),
        filesystem=lambda: authorize(cfg, scope),
        redact=lambda s: s,
    )
    mounts = MountTargets()
    try:
        mounts.prepare(sink.filesystem())
        yield root, rev, cfg, ReviewedTurn(scope, sink, shutil.which("codex") or "/usr/bin/false")
    finally:
        mounts.close()


def request(root, *args):
    return dict(
        argv=["git", "worktree", "add", *args],
        write_path=str(root / ".git/worktrees"),
        justification="Create this project test worktree",
    )


@pytest.mark.skipif(not shutil.which("codex"), reason="requires native Codex sandbox")
@pytest.mark.parametrize("detached", [True, False])
async def test_nested_worktree(project, detached):
    root, rev, cfg, turn = project
    dest = root / "artifacts/worktrees/development"
    args = (
        ["--detach", "--no-checkout", str(dest), "HEAD"]
        if detached
        else ["-b", "codex/development", "artifacts/worktrees/development", rev]
    )
    ok, output = await turn.execute(review_mcp.REVIEW, request(root, *args))
    assert ok, output
    assert git(dest, "rev-parse", "HEAD") == (git(root, "rev-parse", "HEAD") if detached else rev)
    if detached:
        assert not (dest / "tracked.txt").exists()
    else:
        assert git(dest, "symbolic-ref", "--short", "HEAD") == "codex/development"
        assert (dest / "tracked.txt").read_text() == "first\n"
        assert not git(dest, "status", "--porcelain")


def preflight(turn, args):
    turn.notice(
        "item/started",
        {
            "item": {
                "id": "one",
                "type": "mcpToolCall",
                "server": review_mcp.SERVER,
                "tool": review_mcp.REVIEW,
                "arguments": args,
            }
        },
    )


@pytest.mark.parametrize(
    ("args", "reason"),
    [
        (["--detach", "../outside", "HEAD"], "inside the authorized project"),
        (["--detach", ".git/other", "HEAD"], "Git metadata"),
        (["--detach", "a/.agents/dev", "HEAD"], "Protected worktree path"),
        (["--detach", "new", "HEAD~1"], "full commit SHA"),
        (["-B", "feature", "new", "HEAD"], "Unsupported"),
        (["-b", "feature..oops", "new", "HEAD"], "Invalid literal"),
        (["--detach", "-b", "feature", "new", "HEAD"], "conflicting"),
        (["new", "HEAD"], "Select --detach"),
        (["--detach", "tracked.txt", "HEAD"], "already exists"),
    ],
)
def test_preflight_reasons(project, args, reason):
    root, _, _, turn = project
    events = []
    turn.sink.output = lambda k, data: events.append((k, data))
    from codex_chatgpt_bridge.task_worktree import CommandFailure

    with pytest.raises(CommandFailure, match=reason):
        preflight(turn, request(root, *args))
    kind, data = events.pop()
    assert kind == "project_command" and data["failure_stage"] == "preflight"
    assert reason in data["error"] and data["review_id"] is None and not turn.calls
    assert not (root / ".git/worktrees").exists()


@pytest.mark.parametrize("where", ["dest", "dest_parent", "refs", "logs", "registration"])
async def test_symlink_components(project, where):
    from codex_chatgpt_bridge.task_store import TaskError

    root, rev, _, turn = project
    target = {
        "dest": "a/b",
        "dest_parent": "a",
        "refs": ".git/refs/heads/topic",
        "logs": ".git/logs/refs/heads/topic",
        "registration": ".git/worktrees",
    }[where]
    path = root / target
    path.parent.mkdir(parents=True, exist_ok=True)
    path.symlink_to(root.parent / "absent")
    with pytest.raises(TaskError, match="Symbolic link|Invalid reviewed-write path"):
        await turn.execute(review_mcp.REVIEW, request(root, "-b", "topic/new", "a/b", rev))
    assert not (root.parent / "absent").exists()


@pytest.mark.parametrize(
    "blocked",
    ["artifacts", "artifacts/worktrees/new/private", ".git/refs", ".git/logs/refs/heads/topic"],
)
async def test_restricted_descendants_and_branch_namespace(project, blocked):
    from codex_chatgpt_bridge.task_store import TaskError

    root, rev, cfg, turn = project
    cfg.grants.append(BridgeGrant(path=root / blocked, read=True, write=False, execute=True))
    with pytest.raises(TaskError, match="restricted grant"):
        await turn.execute(
            review_mcp.REVIEW, request(root, "-b", "topic/new", "artifacts/worktrees/new", rev)
        )
    assert not (root / ".git/worktrees").exists()


@pytest.mark.skipif(not shutil.which("codex"), reason="requires native Codex sandbox")
async def test_git_failure_receipt(project):
    import asyncio
    import json
    from unittest.mock import AsyncMock, Mock

    root, _, _, turn = project
    args = request(root, "--detach", "artifacts/missing", "a" * 40)
    events = []
    turn.sink.output = lambda kind, data: events.append((kind, data))
    preflight(turn, args)
    msg = {
        "reviewId": "decision",
        "targetItemId": "one",
        "decisionSource": "agent",
        "action": {
            "type": "mcpToolCall",
            "server": review_mcp.SERVER,
            "toolName": review_mcp.REVIEW,
        },
    }
    for action, status in [("started", "inProgress"), ("completed", "approved")]:
        turn.notice("item/autoApprovalReview/" + action, {**msg, "review": {"status": status}})
    reader = asyncio.StreamReader()
    reader.feed_data(json.dumps({"name": review_mcp.REVIEW, "arguments": args}).encode() + b"\n")
    writer = Mock(drain=AsyncMock())
    await turn.handle(reader, writer)
    kind, data = events[-1]
    assert kind == "project_command" and data["failure_stage"] == "execution"
    assert not data["succeeded"] and data["review_id"] == "decision"
    assert data["exit_code"] == 128 and "fatal:" in data["error"] and data["error"] == turn.error
    assert data["phase"] == "verify commit"
    assert not (root / "artifacts").exists()


async def test_named_branch_checkout_permissions(project):
    root, rev, _, turn = project
    # Use real Git so both phases observe the actual linked-worktree metadata layout.
    # Capture the profiles separately from the native sandbox integration tests.
    profiles = {}

    async def capture(policy, argv, phase, *, cwd=None):
        profiles[phase] = dict(policy)
        return subprocess.check_output(argv, cwd=cwd or root, text=True)

    turn._git_phase = capture
    ok, _ = await turn.execute(
        review_mcp.REVIEW, request(root, "-b", "topic/dev", "nested/dev", rev)
    )
    assert ok
    meta = root / ".git"
    registration = profiles["worktree add"]
    assert not any(p.startswith(str(root)) and v == "write" for p, v in registration.items())
    assert registration[str(meta / "objects")] == "read"
    assert len([p for p, v in registration.items() if v == "write"]) == 1
    assert git(root / "nested/dev", "rev-parse", "HEAD") == rev


@pytest.mark.parametrize(
    "native_profile",
    [
        False,
        pytest.param(
            True,
            marks=pytest.mark.skipif(
                not shutil.which("codex"), reason="requires native Codex sandbox"
            ),
        ),
    ],
)
async def test_registration_rolls_back_if_destination_appears(project, monkeypatch, native_profile):
    from codex_chatgpt_bridge import git_registration
    from codex_chatgpt_bridge.task_worktree import CommandFailure

    root, rev, _, turn = project
    dest = root / "collision"
    original = git_registration.rename_new

    def concurrent_directory(stage_fd, source, dest_fd, name):
        if name == dest.name and Path(f"/proc/self/fd/{dest_fd}").resolve() == root:
            dest.mkdir()
            (dest / "local").write_text("preserve")
        original(stage_fd, source, dest_fd, name)

    async def local_git(policy, argv, phase, *, cwd=None):
        return subprocess.check_output(argv, cwd=cwd or root, text=True)

    monkeypatch.setattr(git_registration, "rename_new", concurrent_directory)
    if not native_profile:
        turn._git_phase = local_git
    with pytest.raises(CommandFailure, match="filesystem error"):
        await turn.execute(review_mcp.REVIEW, request(root, "-b", "other", dest.name, rev))
    assert (dest / "local").read_text() == "preserve"
    assert not (root / ".git/worktrees" / dest.name).exists()
    assert not (root / ".git/refs/heads/other").exists()
    assert not (root / ".git/logs/refs/heads/other").exists()


@pytest.mark.parametrize("exact", [False, True])
async def test_reviewed_worktree_uses_approved_checkout_manifest(project, exact):
    import asyncio
    import json
    from unittest.mock import AsyncMock, Mock

    from codex_chatgpt_bridge.reviewed_git import GitChange

    root, rev, cfg, turn = project
    cfg.grants[0].review_git_changes = True
    dest = root / "nested/topic"
    args = {
        "worktree": str(root),
        "branch": git(root, "branch", "--show-current"),
        "expected_head": git(root, "rev-parse", "HEAD"),
        "argv": ["git", "worktree", "add", "--detach", str(dest), rev],
        "affected_paths": ["nested/topic/tracked.txt"] if exact else [],
        "justification": "Verify checked-out files match the manifest",
    }
    turn.sink.reviewed_git = lambda a, *, locked=False: GitChange.authorize(
        cfg, turn.scope, turn.sink.filesystem(), a, locked=locked
    )
    events = []
    turn.sink.output = lambda kind, data: events.append((kind, data))

    async def native(policy, argv, phase, *, cwd=None):
        return subprocess.check_output(argv, cwd=cwd or root, text=True)

    turn._git_phase = native
    turn.notice(
        "item/started",
        {
            "item": {
                "id": "one",
                "type": "mcpToolCall",
                "server": review_mcp.SERVER,
                "tool": review_mcp.GIT,
                "arguments": args,
            }
        },
    )
    action = {
        "reviewId": "decision",
        "targetItemId": "one",
        "decisionSource": "agent",
        "action": {"type": "mcpToolCall", "server": review_mcp.SERVER, "toolName": review_mcp.GIT},
    }
    for step, status in (("started", "inProgress"), ("completed", "approved")):
        turn.notice("item/autoApprovalReview/" + step, action | {"review": {"status": status}})
    reader = asyncio.StreamReader()
    reader.feed_data(json.dumps({"name": review_mcp.GIT, "arguments": args}).encode() + b"\n")
    await turn.handle(reader, Mock(drain=AsyncMock()))
    receipt = events[-1][1]
    assert receipt["succeeded"] is exact
    if exact:
        assert (dest / "tracked.txt").read_text() == "first\n"
    else:
        assert "affected_paths" in receipt["error"]
        assert not dest.exists()
        assert not (root / ".git/worktrees/topic").exists()


@pytest.mark.parametrize(("existing", "new"), [("topic", "topic/dev"), ("topic/dev", "topic")])
async def test_registration_checks_packed_ref_namespace(project, existing, new):
    from codex_chatgpt_bridge.task_worktree import CommandFailure

    root, rev, _, turn = project
    git(root, "-c", "core.logAllRefUpdates=false", "branch", existing, rev)
    git(root, "pack-refs", "--all", "--prune")

    async def native(policy, argv, phase, *, cwd=None):
        result = subprocess.run(argv, cwd=cwd or root, text=True, capture_output=True)
        if result.returncode:
            raise CommandFailure("execution", result.stderr)
        return result.stdout

    turn._git_phase = native
    with pytest.raises(CommandFailure):
        await turn.execute(review_mcp.REVIEW, request(root, "-b", new, "dev", rev))
    assert git(root, "rev-parse", "refs/heads/" + existing) == rev
    assert "refs/heads/" + new not in git(root, "for-each-ref", "--format=%(refname)").splitlines()
    assert not (root / "dev").exists()
    assert not (root / ".git/worktrees/dev").exists()


@pytest.mark.parametrize("hook", ["post-checkout", "reference-transaction"])
async def test_registration_respects_configured_hooks(project, hook):
    root, rev, _, turn = project
    hooks = root / "project-hooks"
    hooks.mkdir()
    git(root, "config", "core.hooksPath", str(hooks))
    (hooks / hook).touch(mode=0o755)

    async def native(policy, argv, phase, *, cwd=None):
        return subprocess.check_output(argv, cwd=cwd or root, text=True)

    turn._git_phase = native
    from codex_chatgpt_bridge.task_worktree import CommandFailure

    with pytest.raises(CommandFailure, match="local Git hook"):
        await turn.execute(review_mcp.REVIEW, request(root, "-b", "topic", "dev", rev))
    assert not (root / "dev").exists()
    assert not (root / ".git/refs/heads/topic").exists()


async def test_native_checkout_conversion_and_timeout_receipt(project):
    import asyncio

    root, rev, _, turn = project
    git(root, "config", "core.autocrlf", "true")
    native = root.parent / "native"
    git(root, "worktree", "add", "--detach", str(native), rev)
    started = asyncio.Event()
    release = asyncio.Event()

    async def controlled(policy, argv, phase, *, cwd=None):
        if phase == "publish reviewed ref":
            started.set()
            await release.wait()
        return subprocess.check_output(argv, cwd=cwd or root, text=True)

    turn._git_phase = controlled
    dest = root / "new-tree"
    timeout = asyncio.timeout(None)

    async def checkout():
        async with timeout:
            return await turn.execute(
                review_mcp.REVIEW, request(root, "-b", "new-topic", dest.name, rev)
            )

    task = asyncio.create_task(checkout())
    await asyncio.wait_for(started.wait(), 5)
    assert not dest.exists()
    timeout.reschedule(asyncio.get_running_loop().time())
    await asyncio.sleep(0)
    release.set()
    ok, _ = await task
    assert ok and timeout.expired()
    assert git(dest, "rev-parse", "HEAD") == rev
    assert (
        (dest / "tracked.txt").read_bytes() == (native / "tracked.txt").read_bytes() == b"first\r\n"
    )
