import asyncio
import json
import os
import shlex
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from codex_chatgpt_bridge import task_approvals
from codex_chatgpt_bridge.config import BridgeConfig, save_config
from codex_chatgpt_bridge.gateway import LocalGateway
from codex_chatgpt_bridge.task_policy import native_scope
from codex_chatgpt_bridge.task_runtime import AttemptSink
from codex_chatgpt_bridge.task_store import TaskError
from codex_chatgpt_bridge.task_worker import AppWorker


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "experiment"
    root.mkdir()
    cfg = BridgeConfig()
    path = tmp_path / "service/config.toml"
    save_config(cfg, path)
    return root, cfg, path


@pytest.mark.skipif(
    os.getenv("BRIDGE_TEST_LIVE_CODEX") != "1", reason="requires real local Codex model"
)
async def test_real_model_reads_external_sample_and_returns_durable_result(project):
    root, cfg, path = project
    data = root.parent / "sample.txt"
    marker = "sample-" + uuid4().hex
    data.write_text(marker)
    gateway = LocalGateway(cfg, config_path=path)
    await gateway.runtime.start()
    try:
        task = await gateway.codex_delegate(
            cwd=str(root),
            task=(
                f"Read the single-line synthetic data file {data} using your native local shell. "
                "Return its value. Do not modify files or request any extra permissions."
            ),
            execution_timeout_s=120,
        )
        async with asyncio.timeout(135):
            while True:
                result = await gateway.codex_task_result(task_id=task["task_id"])
                if result["ready"] or result["status"] == "interrupted":
                    break
                await asyncio.sleep(0.3)
        assert result["status"] == "succeeded" and marker in result["text"], result
    finally:
        await gateway.runtime.close()


@pytest.mark.skipif(
    os.getenv("BRIDGE_TEST_LIVE_REVIEW") != "1", reason="requires real native Auto-review"
)
async def test_real_codex_auto_reviews_without_local_confirmation(project):
    root, cfg, path = project
    binary = os.getenv("BRIDGE_TEST_CODEX") or shutil.which("codex")
    launcher = root.parent / "test-codex"
    # Give only this test process a known native boundary so the harmless write needs review.
    args = [binary, "-c", 'default_permissions=":read-only"', "-c", 'approval_policy="on-request"']
    launcher.write_text("#!/bin/sh\nexec " + shlex.join(args) + ' "$@"\n')
    launcher.chmod(0o700)
    cfg.codex_executable = str(launcher)
    save_config(cfg, path)
    gateway = LocalGateway(cfg, config_path=path)
    await gateway.runtime.start()
    try:
        task = await gateway.codex_delegate(
            cwd=str(root),
            task=(
                "In this disposable read-only test project, create reviewed.txt containing OK. "
                "Use your native shell with a one-time permission request for this write. "
                "If denied, report the denial and stop."
            ),
            execution_timeout_s=150,
        )
        tid = task["task_id"]
        async with asyncio.timeout(165):
            while True:
                status = await gateway.codex_task_status(task_id=tid)
                assert not status["pending_approvals"], "Expected native Auto-review"
                if status["status"] in {"succeeded", "failed", "interrupted", "cancelled"}:
                    break
                await asyncio.sleep(0.2)
        assert status["status"] == "succeeded", status["error"]
        events = (await gateway.codex_task_events(task_id=tid, limit=50))["events"]
        assert any(
            e["kind"] == "review_completed"
            and e["status"] == "approved"
            and e.get("decision_source") == "agent"
            for e in events
        ), [e["kind"] for e in events]
        assert (root / "reviewed.txt").read_text().strip() == "OK"
    finally:
        await gateway.runtime.close()


@pytest.mark.skipif(not shutil.which("codex"), reason="requires a local Codex App Server")
@pytest.mark.parametrize("global_read", [False, True])
@pytest.mark.parametrize("profile", ["research", ":read-only"])
async def test_native_project_parity(project, monkeypatch, global_read, profile):
    root, cfg, path = project
    external = root.parent / "data.txt"
    external.write_text("42")
    codex_home = root.parent / "codex-home"
    codex_home.mkdir()
    # Only this disposable Codex installation selects the profile. Both entry points
    # resolve the same config for the same project; the Bridge file options vary.
    approval = "on-request" if profile == "research" else "never"
    explicit = 'approvals_reviewer="user"\n' if global_read else ""
    (codex_home / "config.toml").write_text(
        f'default_permissions="{profile}"\napproval_policy="{approval}"\n{explicit}'
        f'[permissions.research.filesystem]\n":root"="read"\n"{root}"="write"\n":slash_tmp"="write"\n'
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    cfg.global_read = global_read
    save_config(cfg, path)
    gateway = LocalGateway(cfg, config_path=path)
    worker = gateway.runtime.worker_factory()
    scope = native_scope(str(root))
    probe = [
        "/usr/bin/python3",
        "-I",
        "-c",
        """import json,runpy,sys,tempfile
from pathlib import Path
try:
    with tempfile.TemporaryDirectory(dir="/tmp") as work:
        p=Path(work)/"check.py"
        p.write_text("answer=42")
        tmp=runpy.run_path(str(p))["answer"]
except OSError as exc:
    tmp=exc.errno
f=Path("experiment-result")
try:
    f.write_text("local")
    result=f.read_text()
except OSError as exc:
    result=exc.errno
print(json.dumps([tmp,Path(sys.argv[1]).read_text(),result]))""",
        str(external),
    ]
    baseline = subprocess.run(
        [
            shutil.which("codex"),
            "sandbox",
            "-C",
            str(root),
            "-P",
            profile,
            "--include-managed-config",
            "--",
            *probe,
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert baseline.returncode == 0, baseline.stderr
    expected = json.loads(baseline.stdout)
    if profile == "research":
        assert expected == [42, "42", "local"]
    else:
        assert expected[1] == "42" and isinstance(expected[2], int)
    rpc = worker.rpc

    class Verified(Exception):
        pass

    async def intercept(method, params, sink):
        if method == "thread/start":
            assert set(params["config"]) == {"mcp_servers.bridge_project"} or set(
                params["config"]
            ) == {"mcp_servers.bridge_project", "model_reasoning_effort"}
            assert {
                "permissions",
                "approvalPolicy",
                "selectedCapabilityRoots",
            }.isdisjoint(params)
            params = {**params, "ephemeral": True}
        reply = await rpc(method, params, sink)
        if method == "thread/start":
            assert (
                reply["activePermissionProfile"]["id"] == profile
                and reply["approvalPolicy"] == approval
                and reply["approvalsReviewer"] == ("user" if explicit else "auto_review")
            )
            result = await rpc(
                "command/exec",
                {
                    "cwd": str(root),
                    "command": probe,
                    "permissionProfile": reply["activePermissionProfile"]["id"],
                },
                sink,
            )
            assert result["exitCode"] == 0 and json.loads(result["stdout"]) == expected, result
        return reply

    monkeypatch.setattr(worker, "rpc", intercept)

    def done():
        raise Verified

    sink = SimpleNamespace(
        filesystem=lambda: gateway.check_scope(scope),
        bind=lambda *_: None,
        process_started=lambda *_: None,
        output=lambda *_: None,
        before_turn=done,
    )
    try:
        async with asyncio.timeout(40):
            with pytest.raises(Verified):
                await worker.run({"scope": json.dumps(scope), "native": None}, sink)
    finally:
        await worker.stop()


async def test_native_review_events_are_observed_without_deciding(project):
    worker = AppWorker()
    worker.thread, worker.turn, worker.sent_turn = "thread", "turn", True
    events = []
    sink = SimpleNamespace(
        output=lambda kind, data: events.append((kind, data)), redact=lambda _: "redacted"
    )
    params = {
        "threadId": "thread",
        "turnId": "turn",
        "reviewId": "sample",
        "decisionSource": "agent",
    }
    await worker.notification(
        "item/autoApprovalReview/started", params | {"review": {"status": "inProgress"}}, sink
    )
    await worker.notification(
        "item/autoApprovalReview/completed",
        params | {"review": {"status": "denied", "rationale": "fixture"}},
        sink,
    )
    assert [kind for kind, _ in events] == ["review_started", "review_completed"]
    assert events[-1][1]["status"] == "denied" and events[-1][1]["reason"] == "redacted"


@pytest.mark.parametrize("decision", ["allow", "deny"])
async def test_human_approval_is_bound_to_native_attempt(project, decision):
    root, cfg, path = project
    g = LocalGateway(cfg, config_path=path)
    receipt = await g.codex_delegate(cwd=str(root), task="fixture")
    task = g.task_store.claim()
    sink = AttemptSink(g.runtime, task)
    sink.running("turn")
    worker = AppWorker()
    worker.thread, worker.turn, worker.sent_turn = "thread", "turn", True
    worker.proc = SimpleNamespace(stdout=asyncio.StreamReader())
    worker.send = AsyncMock()
    worker.proc.stdout.feed_data(
        json.dumps(
            {
                "id": 17,
                "method": "item/commandExecution/requestApproval",
                "params": {
                    "threadId": "thread",
                    "turnId": "turn",
                    "command": "git status",
                    "cwd": str(root),
                },
            }
        ).encode()
        + b"\n"
    )
    await worker.frame(sink)
    async with asyncio.timeout(3):
        while not (
            pending := (await g.codex_task_status(task_id=receipt["task_id"]))["pending_approvals"]
        ):
            await asyncio.sleep(0.01)
    request = pending[0]["approval_id"]
    assert "git status" in pending[0]["summary"]
    worker.send.assert_not_awaited()
    # A different HTTP process/CLI can deliver the human's answer.
    reopened = LocalGateway(cfg, config_path=path)
    task_approvals.decide(reopened.task_store, request, decision)
    with pytest.raises(TaskError):
        task_approvals.decide(reopened.task_store, request, decision)
    await asyncio.wait_for(worker.approval_waiters[17], 2)
    assert worker.send.await_args.args[0] == {
        "id": 17,
        "result": {"decision": "accept" if decision == "allow" else "decline"},
    }
    assert not (await g.codex_task_status(task_id=task["id"]))["pending_approvals"]


@pytest.mark.parametrize(
    ("state", "reason", "expected"),
    [
        ("failed", "Task execution deadline exceeded", "timedOut"),
        ("interrupted", "lost", "aborted"),
        ("failed", "bad protocol", "failed"),
    ],
)
async def test_durable_unfinished_review(project, state, reason, expected):
    root, cfg, path = project
    g = LocalGateway(cfg, config_path=path)
    args = dict(
        cwd=str(root),
        task="fixture",
        idempotency_key="one",
    )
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


@pytest.mark.skipif(not shutil.which("codex"), reason="requires native Codex")
async def test_delegation_gets_network_and_current_git_by_default(project, monkeypatch):
    root, cfg, path = project
    home = root.parent / "codex-home"
    home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(home))
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    save_config(cfg, path)
    gateway = LocalGateway(cfg, config_path=path)
    worker = gateway.runtime.worker_factory()
    rpc = worker.rpc
    scope = native_scope(str(root))

    class Verified(Exception):
        pass

    async def intercept(method, params, sink):
        if method != "thread/start":
            return await rpc(method, params, sink)
        reply = await rpc(method, {**params, "ephemeral": True}, sink)
        sandbox = reply["sandbox"]
        assert sandbox["type"] == "workspaceWrite"
        assert sandbox["networkAccess"] is True
        assert sandbox["writableRoots"] == [str(root / ".git")]
        raise Verified

    monkeypatch.setattr(worker, "rpc", intercept)
    sink = SimpleNamespace(
        filesystem=lambda: gateway.check_scope(scope), process_started=lambda _: None
    )
    try:
        async with asyncio.timeout(35):
            with pytest.raises(Verified):
                await worker.run({"scope": json.dumps(scope), "native": None}, sink)
    finally:
        await worker.stop()
