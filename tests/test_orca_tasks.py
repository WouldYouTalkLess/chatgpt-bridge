import asyncio
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest

from codex_chatgpt_bridge.config import BridgeConfig, BridgeGrant, load_config, save_config
from codex_chatgpt_bridge.gateway import LocalGateway
from codex_chatgpt_bridge.mcp import create_app
from codex_chatgpt_bridge.task_store import TaskError


@pytest.fixture
def site(tmp_path, monkeypatch):
    monkeypatch.setattr("codex_chatgpt_bridge.orca_task.POLL_SECONDS", 0.03)
    project = tmp_path / "project"
    state = tmp_path / "orca-fixture"
    project.mkdir()
    state.mkdir()
    (state / "outside.py").write_text("external file")

    def git(*args):
        subprocess.run(["git", "-C", str(project), *args], check=True, capture_output=True)

    git("init")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    (project / "committed.py").write_text("value = 1\n")
    (project / "mixed.py").write_text("value = 1\n")
    git("add", ".")
    git("commit", "-m", "Create baseline")
    cfg = BridgeConfig(
        auth_token="fixture-bearer",
        enable_codex_tasks=True,
        grants=[BridgeGrant(path=project, write=True, execute=True)],
        orca_mcp_command=[
            sys.executable,
            "-B",
            str(Path(__file__).with_name("fake_orca_mcp.py")),
            str(state),
        ],
    )
    config_path = tmp_path / "config/config.toml"
    save_config(cfg, config_path)
    assert load_config(config_path).orca_mcp_command == cfg.orca_mcp_command

    def gateway():
        return LocalGateway(cfg, config_path=config_path)

    return project, state, gateway


@asynccontextmanager
async def running(gateway):
    app = create_app(gateway)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app),
            base_url="http://test",
            headers={"Authorization": "Bearer fixture-bearer"},
        ) as client,
    ):

        async def rpc(method, params=None):
            response = await client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
            )
            data = response.json()
            assert "error" not in data, data
            return data["result"]

        async def call(name, **args):
            return (await rpc("tools/call", {"name": name, "arguments": args}))["structuredContent"]

        yield rpc, call


async def until(fn, matches):
    async with asyncio.timeout(8):
        while True:
            result = await fn()
            if matches(result):
                return result
            await asyncio.sleep(0.03)


async def test_orca_mcp_dispatch_output_result_and_frozen_diff(site):
    project, fixture, build = site
    (fixture / "terminal_fallback").touch()
    async with running(build()) as (rpc, call):
        tools = {tool["name"]: tool for tool in (await rpc("tools/list"))["tools"]}
        assert tools["orca_task_submit"]["annotations"]["readOnlyHint"] is False
        assert tools["codex_task_diff"]["annotations"]["readOnlyHint"] is True
        native = await call("codex_session_start", cwd=str(project))
        args = {"cwd": str(project), "prompt": "Edit the fixtures", "idempotency_key": "first"}
        task = await call("orca_task_submit", **args)
        tid = task["task_id"]
        assert task["backend"] == "orca"
        assert task["permission_enforced_by"] == "orca"
        assert task["sandbox_mode"] is None
        output = await until(
            lambda: call("orca_task_output", task_id=tid, limit=8), lambda item: item["available"]
        )
        assert output["source"] == "terminal"
        rest = await call("orca_task_output", task_id=tid, cursor=output["next_cursor"])
        assert output["text"] + rest["text"] == "pytest: 3 passed\n[REDACTED]"
        assert (await call("orca_task_submit", **args))["task_id"] == tid
        latest = await call("codex_session_status")
        assert latest["session"]["bridge_session_id"] == native["bridge_session_id"]
        assert "orca_status" in {
            event["kind"] for event in (await call("codex_task_events", task_id=tid))["events"]
        }
        (fixture / "done").touch()
        result = await until(
            lambda: call("codex_task_result", task_id=tid), lambda item: item["ready"]
        )
        assert result["text"] == "Final summary with [REDACTED]"
        assert result["status"] == "succeeded"
        assert result["orca"]["dispatch_id"] == "disp_fixture"
        review = await call("codex_task_diff", task_id=tid)
        assert {item["path"] for item in review["changes"]} == {
            "committed.py",
            "mixed.py",
            "new.py",
            "external.py",
        }
        assert review["base_commit"] != review["head_commit"]
        file_args = {"task_id": tid, "snapshot_id": review["snapshot_id"], "path": "mixed.py"}
        patch = await call("codex_task_diff", **file_args)
        assert "-value = 1\n+value = 4\n" in patch["text"]
        added = await call("codex_task_diff", **{**file_args, "path": "new.py"})
        assert "+value = 5" in added["text"]
        (fixture / "worker/mixed.py").write_text("subsequent edit")
        assert (await call("codex_task_read_file", **file_args))["text"] == "value = 4\n"
        status = await call("orca_task_output", task_id=tid)
        assert "pytest: 3 passed" in status["text"]
    assert (fixture / "calls").read_text().splitlines().count("dispatch") == 1
    assert "release" in (fixture / "calls").read_text().splitlines()
    assert (project / "committed.py").read_text() == "value = 1\n"
    g = build()
    with pytest.raises(TaskError, match="readable scope"):
        await g.codex_task_read_file(**{**file_args, "path": "../project/mixed.py"})


async def test_restart_resumes_the_same_worker_and_keeps_failure_output(site):
    project, fixture, build = site
    async with running(build()) as (_, call):
        task = await call(
            "orca_task_submit", cwd=str(project), prompt="Resume me", idempotency_key="resume"
        )
        tid = task["task_id"]
        await until(
            lambda: call("codex_task_status", task_id=tid),
            lambda item: item["status"] == "running",
        )
    (fixture / "failed").touch()
    (fixture / "done").touch()
    async with running(build()) as (_, call):
        result = await until(
            lambda: call("codex_task_result", task_id=tid), lambda item: item["ready"]
        )
        assert result["attempt_id"] is not None
        assert result["status"] == "failed"
        assert result["text"] == "Final summary with [REDACTED]"
        assert result["output_available"] and result["snapshot_available"]
        events = await call("codex_task_events", task_id=tid)
        assert "orca_monitor_resumed" in {event["kind"] for event in events["events"]}
    assert (fixture / "calls").read_text().splitlines().count("dispatch") == 1


async def test_lost_dispatch_reply_never_replays(site):
    project, fixture, build = site
    (fixture / "lost").touch()
    params = {"cwd": str(project), "prompt": "One dispatch", "idempotency_key": "lost"}
    async with running(build()) as (_, call):
        task = await call("orca_task_submit", **params)
        await until(
            lambda: call("codex_task_status", task_id=task["task_id"]),
            lambda item: item["status"] == "interrupted",
        )
    async with running(build()) as (_, call):
        assert (await call("orca_task_submit", **params))["status"] == "interrupted"
        assert (await call("codex_task_reconcile", task_id=task["task_id"]))["recovery_note"]
    assert (fixture / "calls").read_text().splitlines().count("dispatch") == 1


async def test_cancel_uses_the_recorded_worker(site):
    project, fixture, build = site
    async with running(build()) as (_, call):
        task = await call(
            "orca_task_submit", cwd=str(project), prompt="Cancel me", idempotency_key="cancel"
        )
        tid = task["task_id"]
        await until(
            lambda: call("codex_task_status", task_id=tid),
            lambda item: item["status"] == "running",
        )
        assert (await call("codex_task_cancel", task_id=tid))["status"] == "cancelling"
        await until(
            lambda: call("codex_task_status", task_id=tid),
            lambda item: item["status"] == "cancelled",
        )
    assert (fixture / "calls").read_text().splitlines().count("release") == 1
