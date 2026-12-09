import asyncio
import json
import shlex
import socket
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
import uvicorn

from codex_chatgpt_bridge import job_mcp, project_job_worker
from codex_chatgpt_bridge.config import BridgeConfig, BridgeGrant, save_config
from codex_chatgpt_bridge.gateway import LocalGateway
from codex_chatgpt_bridge.history_rpc import HistoryError
from codex_chatgpt_bridge.mcp import create_app
from codex_chatgpt_bridge.monitor import monitor_overview
from codex_chatgpt_bridge.task_service import resolve_interrupted
from codex_chatgpt_bridge.task_store import TaskError
from codex_chatgpt_bridge.task_worker import AppWorker, process_identity


@pytest.fixture
def site(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    trace = tmp_path / "trace"
    trace.mkdir()
    program = tmp_path / "codex"
    program.write_text(
        "#!/bin/sh\nexec "
        + shlex.quote(sys.executable)
        + " -B "
        + shlex.quote(str(Path(__file__).with_name("fake_codex.py")))
        + ' "$@"\n'
    )
    program.chmod(0o700)
    monkeypatch.setenv("BRIDGE_TEST_TRACE", str(trace))
    cfg = BridgeConfig(
        auth_token="fixture-bearer",
        connector_secret="fixture-connector",
        enable_codex_tasks=True,
        history_projects=[project],
        grants=[BridgeGrant(path=project, execute=True, write=True)],
    )
    path = tmp_path / "state/config.toml"
    save_config(cfg, path)

    def build():
        gateway = LocalGateway(cfg, config_path=path)
        gateway.runtime.worker_factory = lambda: AppWorker(str(program))
        return gateway

    return project, trace, cfg, path, build


def calls(trace, kind):
    path = trace / "calls"
    return (
        [o for line in path.read_text().splitlines() if (o := json.loads(line))["kind"] == kind]
        if path.exists()
        else []
    )


async def eventually(fn):
    async with asyncio.timeout(8):
        while True:
            if value := await fn():
                return value
            await asyncio.sleep(0.015)


async def state(g, tid, *wanted):
    async def ready():
        v = await g.codex_task_status(task_id=tid)
        return v if v["status"] in wanted else None

    return await eventually(ready)


async def stored_failure(g, tid):
    with g.task_store.transaction(False) as db:
        t = g.task_store.task(db, tid)
        return t["state"] == "failed" and "disabled" in t["reason"]


@asynccontextmanager
async def running(g):
    await g.runtime.start()
    try:
        yield g
    finally:
        await g.runtime.close()


async def test_overview_polls_current_public_message_and_tool_activity(site):
    project, trace, cfg, _, build = site
    g = build()
    async with running(g):
        submitted = await g.codex_delegate(
            cwd=str(project), task="stall activity-progress", idempotency_key="task-activity"
        )

        async def progress():
            for task in monitor_overview(g, cfg)["tasks"]:
                message = task.get("activity", {}).get("message", {})
                if task["task_id"] == submitted["task_id"] and "Checking results" in message.get(
                    "text", ""
                ):
                    return task

        current = await eventually(progress)
        message = current["activity"]["message"]
        tool = current["activity"]["tool"]
        assert message["text"] == "Read [REDACTED] Checking results"
        assert tool == {"at": tool["at"], "type": "commandExecution", "phase": "started"}
        assert current["last_activity_at"] == message["at"] >= tool["at"]
        (trace / "release").touch()
        await state(g, submitted["task_id"], "succeeded")
        finished = await progress()
        assert finished["activity"]["message"] == message
        assert finished["activity"]["tool"]["phase"] == "completed"
        assert finished["activity"]["tool"]["at"] >= tool["at"]
        assert "HIDDEN_FIXTURE" not in str(finished)


async def test_workspace_write_project_job_from_native_turn(site, monkeypatch):
    project, trace, cfg, path, build = site
    results = project / "results"
    results.mkdir()
    (results / "review").mkdir()
    (project / "source").mkdir()
    cfg.codex_executable = str(project.parent / "codex")
    save_config(cfg, path)
    g = build()
    launched = []
    monkeypatch.setattr(g.project_jobs, "launch", lambda job, budget: launched.append(job))
    async with running(g):
        submitted = await g.codex_delegate(
            cwd=str(project),
            task="project-job-fixture",
            idempotency_key="job-fixture",
        )
        finished = await state(g, submitted["task_id"], "succeeded", "failed", "interrupted")
        assert finished["status"] == "succeeded"
        (job,) = finished["project_job_ids"]
        assert launched == [job]
        (call,) = calls(trace, "project_job")
        assert call["receipt"]["job_id"] == job
        assert call["approval"] == "on-request"
        assert call["reviewer"] == "auto_review"
        expected = {"project_job_start", *job_mcp.JOB_QUERIES}
        assert set(call["tools"]) == set(call["enabled_tools"]) == expected
        assert call["views"][job_mcp.JOB_STATUS]["status"] == "queued"
        assert not call["views"][job_mcp.JOB_RESULT]["ready"]
        assert call["views"][job_mcp.JOB_LOGS]["next_cursor"] == 0
        assert (await g.project_job_status(job_id=job))["status"] == "queued"
        assert not (await g.project_job_result(job_id=job))["ready"]


async def test_project_edit_uses_native_foreground_across_restart_and_replay(site):
    project, trace, cfg, path, build = site
    cfg.directory_grant_roots = [project.parent]
    save_config(cfg, path)
    g = build()
    assert not (await g.codex_session_list())["sessions"]
    intent = dict(cwd=str(project), task="first", idempotency_key="native-start")
    async with running(g):
        started = await g.codex_delegate(**intent)
        await state(g, started["task_id"], "succeeded")
        assert (await g.codex_delegate(**intent))["task_id"] == started["task_id"]
    g = build()
    async with running(g):
        continued = await g.codex_session_continue(
            bridge_session_id=started["bridge_session_id"], prompt="continue"
        )
        await state(g, continued["task_id"], "succeeded")
    turns = calls(trace, "turn")
    assert len(turns) == 2 and turns[0]["native"] == turns[1]["native"]
    for turn in turns:
        assert turn["native_environment"]
        assert turn["approval"] == "on-request"
    for request in calls(trace, "thread/start") + calls(trace, "thread/resume"):
        assert request["reviewer"] == "auto_review"
        assert set(request["project_tools"]) == {job_mcp.JOB, *job_mcp.JOB_QUERIES}


async def test_local_file_write_continuation_registers_background_job_tool(site, monkeypatch):
    project, trace, cfg, path, build = site
    cfg.codex_executable = str(project.parent / "codex")
    save_config(cfg, path)
    g = build()
    launched = []
    monkeypatch.setattr(g.project_jobs, "launch", lambda job, budget: launched.append(job))
    async with running(g):
        original = await g.codex_delegate(
            cwd=str(project),
            task="prepare only",
            idempotency_key="prepare",
        )
        previous = await state(g, original["task_id"], "succeeded")
        assert previous["project_job_ids"] == []
        continued = await g.codex_task_submit(
            bridge_session_id=original["bridge_session_id"],
            prompt="project-job-fixture",
            idempotency_key="background",
        )
        finished = await state(g, continued["task_id"], "succeeded", "failed", "interrupted")
        assert finished["status"] == "succeeded"
        assert finished["codex_session_id"] == previous["codex_session_id"]
        assert launched == finished["project_job_ids"] and len(launched) == 1
        (resume,) = calls(trace, "thread/resume")
        assert resume["project_job_available"]
        (call,) = calls(trace, "project_job")
        assert call["approval"] == "on-request" and call["reviewer"] == "auto_review"


async def test_old_permission_request_cannot_silently_gain_native_scope(site):
    project, trace, _, _, build = site
    with pytest.raises(TaskError, match="retired permission"):
        await build().codex_delegate(
            cwd=str(project), task="read only", permission_level="read_only"
        )
    assert not calls(trace, "process")


async def test_readonly_continuation_can_query_previous_session_job(site, monkeypatch):
    project, trace, cfg, path, build = site
    cfg.codex_executable = str(project.parent / "codex")
    save_config(cfg, path)
    g = build()
    monkeypatch.setattr(g.project_jobs, "launch", lambda job, budget: None)

    async def fixture_spawn(**kwargs):
        return await asyncio.create_subprocess_exec(
            "/bin/echo", "finished", stdout=asyncio.subprocess.PIPE, start_new_session=True
        )

    monkeypatch.setattr(project_job_worker, "spawn_project_command", fixture_spawn)
    async with running(g):
        original = await g.codex_delegate(cwd=str(project), task="project-job-fixture")
        previous = await state(g, original["task_id"], "succeeded", "failed", "interrupted")
        assert previous["status"] == "succeeded"
        (job,) = previous["project_job_ids"]
        await project_job_worker.supervise(g, job)
        continued = await g.codex_task_submit(
            bridge_session_id=original["bridge_session_id"],
            prompt=f"project-job-query-fixture {job}",
            idempotency_key="query-previous-job",
        )
        finished = await state(g, continued["task_id"], "succeeded", "failed", "interrupted")
        assert finished["status"] == "succeeded" and finished["project_job_ids"] == []
        assert finished["codex_session_id"] == previous["codex_session_id"]
        (call,) = calls(trace, "project_job_query")
        assert set(call["tools"]) == {job_mcp.JOB, *job_mcp.JOB_QUERIES}
        assert call["views"][job_mcp.JOB_RESULT]["ready"]
        assert call["views"][job_mcp.JOB_RESULT]["exit_code"] == 0
        assert call["views"][job_mcp.JOB_LOGS]["text"] == "finished\n"


async def test_lost_http_response_replay_and_continue(site):
    project, trace, _, _, build = site
    g = build()
    app = create_app(g)
    delivered = asyncio.Event()

    async def gate(scope, receive, send):
        async def delayed(msg):
            if msg["type"] == "http.response.start" and (b"x-lose-receipt", b"yes") in scope.get(
                "headers", []
            ):
                delivered.set()
                await asyncio.sleep(0.5)
            await send(msg)

        await app(scope, receive, delayed)

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen()
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(gate, log_level="error", access_log=False))
    serve = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        async with asyncio.timeout(4):
            while not server.started:
                await asyncio.sleep(0.01)
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}",
            trust_env=False,
            headers={"Authorization": "Bearer fixture-bearer"},
        ) as client:

            async def post(name, args, **extra):
                r = await client.post(
                    "/mcp",
                    json={
                        "id": str(uuid4()),
                        "method": "tools/call",
                        "params": {"name": name, "arguments": args},
                    },
                    **extra,
                )
                r.raise_for_status()
                return r.json()["result"]["structuredContent"]

            args = {
                "task": "stall large",
                "cwd": str(project),
                "idempotency_key": "http-lost",
            }
            lost = asyncio.create_task(
                post("codex_delegate", args, timeout=0.18, headers={"x-lose-receipt": "yes"})
            )
            await asyncio.wait_for(delivered.wait(), 2)
            with pytest.raises(httpx.ReadTimeout):
                await lost
            group = await asyncio.gather(*(post("codex_delegate", args) for _ in range(8)))
            assert len({r["task_id"] for r in group}) == 1
            tid = group[0]["task_id"]
            sid = group[0]["bridge_session_id"]
            assert (await post("codex_session_list", {}))["sessions"][0]["bridge_session_id"] == sid
            await state(g, tid, "running")
            assert not (await post("codex_task_result", {"task_id": tid}))["ready"]
            first = await post("codex_task_events", {"task_id": tid, "limit": 2})
            assert [e["kind"] for e in first["events"]] == ["accepted", "queued"]
            assert len(calls(trace, "process")) == len(calls(trace, "turn")) == 1
            (trace / "release").touch()
            await state(g, tid, "succeeded")
            args2 = {"task_id": tid, "limit": 3700}
            text = ""
            while True:
                page = await post("codex_task_result", args2)
                text += page["text"]
                if not page["next_cursor"]:
                    break
                args2["cursor"] = page["next_cursor"]
            assert text == "abc123" * 5200
            rest = await post(
                "codex_task_events", {"task_id": tid, "cursor": first["next_cursor"], "limit": 50}
            )
            assert any(e["kind"] == "tool" for e in rest["events"]) and "HIDDEN_FIXTURE" not in str(
                rest
            )
            nothing = await post(
                "codex_task_events", {"task_id": tid, "cursor": rest["next_cursor"]}
            )
            assert nothing["events"] == []
            assert (await post("codex_delegate", args))["task_id"] == tid
            next_task = await post(
                "codex_session_continue",
                {"bridge_session_id": sid, "prompt": "follow up", "idempotency_key": "next"},
            )
            done = await state(g, next_task["task_id"], "succeeded")
            assert done["codex_session_id"] == page["codex_session_id"]
            assert len(calls(trace, "thread/start")) == len(calls(trace, "thread/resume")) == 1
    finally:
        server.should_exit = True
        await asyncio.wait_for(serve, 5)
        sock.close()


async def test_delayed_binding_and_concurrency(site):
    project, trace, _, _, build = site
    g = build()
    (trace / "delay-binding").touch()
    async with running(g):
        s = await g.codex_session_start(cwd=str(project), idempotency_key="open")
        assert s["codex_session_id"] is None and not calls(trace, "process")
        args = {
            "bridge_session_id": s["bridge_session_id"],
            "prompt": "stall",
            "idempotency_key": "same",
        }
        results = await asyncio.gather(*(g.codex_task_submit(**args) for _ in range(16)))
        ids = {r["task_id"] for r in results}
        assert len(ids) == 1
        tid = ids.pop()
        pending = await state(g, tid, "starting")
        assert pending["codex_session_id"] is None
        assert (await g.codex_session_list())["sessions"][0]["last_task_id"] == tid
        with pytest.raises(TaskError, match="conflicts"):
            await g.codex_task_submit(**{**args, "permission_level": "read_only"})
        with pytest.raises(TaskError, match="conflicts"):
            await g.codex_task_submit(**{**args, "prompt": "changed"})
        other = await g.codex_task_submit(**{**args, "idempotency_key": "next"})
        writer = await g.codex_session_start(
            cwd=str(project),
            prompt="writer",
            idempotency_key="other-session",
        )
        (trace / "allow-binding").touch()
        await state(g, tid, "running")
        assert (await g.codex_task_status(task_id=other["task_id"]))["status"] == "queued"
        assert (await g.codex_task_status(task_id=writer["task_id"]))["status"] == "queued"
        (trace / "release").touch()
        await state(g, other["task_id"], "succeeded")
        await state(g, writer["task_id"], "succeeded")
        assert len(calls(trace, "process")) == 3


async def test_direct_grant_revocation_does_not_cancel_native_delegation(site):
    project, _, cfg, path, build = site
    g = build()
    receipt = await g.codex_delegate(cwd=str(project), task="inspect")
    cfg.grants.clear()
    save_config(cfg, path)
    async with running(g):
        await state(g, receipt["task_id"], "succeeded")
    assert (await g.codex_task_result(task_id=receipt["task_id"]))["text"] == "done"


async def test_scopes_and_intentional_repeat(site):
    project, _, _, _, build = site
    g = build()
    target = project / "part"
    target.mkdir()
    base = {
        "cwd": str(project),
        "task": "same",
    }
    first = await g.codex_delegate(**base)
    assert first["task_id"] == (await g.codex_delegate(**base, wait_timeout_s=0.02))["task_id"]
    assert first["task_id"] != (await g.codex_delegate(**base, idempotency_key="again"))["task_id"]
    for change in (
        {"target_paths": [str(project)]},
        {"permission_level": "repo_edit"},
        {"sandbox_mode": "workspace_write"},
    ):
        with pytest.raises(TaskError):
            await g.codex_session_continue(
                bridge_session_id=first["bridge_session_id"], prompt="follow", **change
            )
    with pytest.raises(TaskError):
        await g.codex_delegate(**{**base, "target_paths": [str(project.parent)]})
    with pytest.raises(TaskError):
        await g.codex_task_result(task_id=first["task_id"], cursor="events.fake.20")


async def test_stored_legacy_task_does_not_launch_at_new_permissions(site):
    project, trace, _, _, build = site
    g = build()
    receipt = await g.codex_delegate(cwd=str(project), task="old work")
    old = json.dumps(
        {
            "cwd": str(project),
            "permission_level": "read_only",
            "sandbox_mode": "read_only",
            "target_paths": [],
        }
    )
    with g.task_store.transaction() as db:
        db.execute("UPDATE tasks SET scope=?", (old,))
        db.execute("UPDATE sessions SET scope=?", (old,))
    async with running(g):
        end = await state(g, receipt["task_id"], "failed")
        assert "retired" in end["error"] and not calls(trace, "process")
    with pytest.raises(TaskError, match="retired"):
        await g.codex_session_continue(
            bridge_session_id=receipt["bridge_session_id"], prompt="continue"
        )


async def test_explicit_cancel_timeout_and_restart(site):
    project, trace, _, _, build = site
    g = build()
    async with running(g):
        a = await g.codex_session_start(cwd=str(project), prompt="stall", idempotency_key="a")
        tid = a["task_id"]
        sid = a["bridge_session_id"]
        await state(g, tid, "running")
        b = await g.codex_session_continue(
            bridge_session_id=sid, prompt="unused", idempotency_key="b"
        )
        assert (await g.codex_task_cancel(task_id=b["task_id"]))["status"] == "cancelled"
        with g.task_store.transaction(False) as db:
            pid = db.execute("SELECT pid FROM attempts WHERE task=?", (tid,)).fetchone()[0]
        assert (await g.codex_task_cancel(task_id=tid))["status"] == "cancelling"
        await state(g, tid, "cancelled")
        assert process_identity(pid) is None
        c = await g.codex_session_continue(
            bridge_session_id=sid, prompt="stall", idempotency_key="c", execution_timeout_s=0.3
        )
        assert "deadline" in (await state(g, c["task_id"], "failed"))["error"]
        d = await g.codex_session_continue(
            bridge_session_id=sid, prompt="stall", idempotency_key="d"
        )
        await state(g, d["task_id"], "running")
    new = build()
    async with running(new):
        assert (await new.codex_task_status(task_id=d["task_id"]))["status"] == "interrupted"
        e = await new.codex_session_continue(
            bridge_session_id=sid, prompt="later", idempotency_key="e"
        )
        assert (
            await new.codex_session_continue(
                bridge_session_id=sid, prompt="stall", idempotency_key="d"
            )
        )["task_id"] == d["task_id"]
        await asyncio.sleep(0.3)
        assert len(calls(trace, "process")) == 3
        resolve_interrupted(new.task_store, d["task_id"], True)
        done = await state(new, e["task_id"], "succeeded")
        assert (
            done["codex_session_id"]
            == (await new.codex_task_status(task_id=tid))["codex_session_id"]
        )


async def test_crash_after_claim_or_turn_and_saved_result(site):
    project, trace, _, _, build = site
    g = build()
    a = await g.codex_session_start(cwd=str(project), prompt="first")
    assert g.task_store.claim()["id"] == a["task_id"]  # power loss before PID and thread ID
    other = project.parent / "unrelated"
    other.mkdir()
    b = await g.codex_session_start(cwd=str(other), prompt="crash", idempotency_key="crash")
    c = await g.codex_session_start(cwd=str(project), prompt="ok")
    new = build()
    async with running(new):
        await state(new, a["task_id"], "interrupted")
        assert (await new.codex_task_status(task_id=c["task_id"]))["status"] == "queued"
        resolve_interrupted(new.task_store, a["task_id"], True)
        await state(new, b["task_id"], "interrupted")
        await state(new, c["task_id"], "succeeded")
    restarted = build()
    async with running(restarted):
        assert (await restarted.codex_task_result(task_id=c["task_id"]))["text"] == "done"
        assert len(calls(trace, "turn")) == 2


async def test_explicit_import_legacy_migration_and_auth(site):
    project, trace, cfg, path, build = site
    native = str(uuid4())
    legacy = str(uuid4())
    (path.parent / "codex_sessions.json").write_text(
        json.dumps(
            [
                {
                    "bridge_session_id": legacy,
                    "codex_session_id": str(uuid4()),
                    "cwd": str(project),
                    "created_at": "2020",
                    "updated_at": "2020",
                    "last_prompt": "previous",
                    "last_final_message": "ok",
                    "last_returncode": 0,
                }
            ]
        )
    )
    g = build()

    @asynccontextmanager
    async def rpc():
        class Backend:
            async def request(self, method, params):
                assert method == "thread/read" and not params["includeTurns"]
                sid = params["threadId"]
                return {
                    "thread": {
                        "id": sid,
                        "cwd": str(project) if sid == native else str(project.parent),
                        "source": "vscode",
                    }
                }

        yield Backend()

    g.history.rpc_factory = rpc
    args = {"cwd": str(project), "idempotency_key": "import", "codex_session_id": native}
    created = await g.codex_session_import(**args)
    assert (
        created["bridge_session_id"] == (await g.codex_session_import(**args))["bridge_session_id"]
    )
    assert not calls(trace, "process")
    with pytest.raises(HistoryError):
        await g.codex_session_import(**{**args, "codex_session_id": str(uuid4())})
    old = (await g.codex_session_status(bridge_session_id=legacy))["session"]
    assert (
        old["imported_legacy"]
        and (await g.codex_task_result(task_id=old["last_task_id"]))["text"] == "ok"
    )
    async with running(g):
        a = await g.codex_task_submit(
            bridge_session_id=created["bridge_session_id"], prompt="continue", idempotency_key="x"
        )
        assert (await state(g, a["task_id"], "succeeded"))["codex_session_id"] == native
        assert not calls(trace, "thread/start")
    cfg.history_projects.clear()
    save_config(cfg, path)
    with pytest.raises(TaskError, match="history access"):
        await g.codex_task_result(task_id=a["task_id"])
    with pytest.raises(TaskError, match="history access"):
        await g.codex_task_submit(
            bridge_session_id=created["bridge_session_id"], prompt="continue", idempotency_key="x"
        )


@pytest.mark.parametrize("decision", ["allow", "deny", "cancel", "restart"])
async def test_operator_review_via_cli_or_expiration(site, monkeypatch, decision):
    from codex_chatgpt_bridge import cli, task_approvals
    from codex_chatgpt_bridge.mcp import call_tool

    project, trace, _, path, build = site
    (trace / "managed-user-only").touch()
    g = build()
    async with running(g):
        receipt = await g.codex_delegate(cwd=str(project), task="human-review-fixture")
        tid = receipt["task_id"]
        async with asyncio.timeout(8):
            while not (pending := (await g.codex_task_status(task_id=tid))["pending_approvals"]):
                await asyncio.sleep(0.03)
        rid = pending[0]["approval_id"]
        status = await call_tool(g, {"name": "codex_task_status", "arguments": {"task_id": tid}})
        card = {"task_id": tid, "card_key": status["_meta"]["experimentCardKey"]}
        if decision in {"allow", "deny"}:
            monkeypatch.setattr("sys.argv", ["bridge", "--config", str(path), "review", rid])
            monkeypatch.setattr("builtins.input", lambda _: "y" if decision == "allow" else "n")
            cli.main()
            await state(g, tid, "succeeded")
            assert calls(trace, "human_response")[0]["decision"] == (
                "accept" if decision == "allow" else "decline"
            )
        elif decision == "cancel":
            await g.codex_task_cancel(task_id=tid)
            await state(g, tid, "cancelled")
        else:
            await g.runtime.close()
            g.task_store.recover()
            await state(g, tid, "interrupted")
        with pytest.raises(TaskError):
            task_approvals.decide(g.task_store, rid, "allow")
        with pytest.raises(TaskError):
            await call_tool(
                g,
                {
                    "name": "experiment_card_decide",
                    "arguments": {**card, "approval_id": rid, "decision": "allow"},
                },
            )
        assert not (await g.codex_task_status(task_id=tid))["pending_approvals"]


async def test_readers_overlap_and_writers_wait_across_workers(site):
    project, trace, _, _, build = site
    g, standby = build(), build()
    async with running(g), running(standby):
        # Separate submissions and dispatchers share the database. Read-only work may overlap.
        other_project = project.parent / "second"
        other_project.mkdir()
        first, second = await asyncio.gather(
            g.codex_session_start(cwd=str(project), prompt="stall", idempotency_key="r1"),
            standby.codex_session_start(
                cwd=str(other_project), prompt="stall", idempotency_key="r2"
            ),
        )
        await asyncio.gather(
            state(g, first["task_id"], "running"), state(g, second["task_id"], "running")
        )
        writer = await standby.codex_session_start(cwd=str(project), prompt="writer")
        assert (await g.codex_task_status(task_id=writer["task_id"]))["status"] == "queued"
        assert len(calls(trace, "process")) == 2
        (trace / "release").touch()
        await state(g, writer["task_id"], "succeeded")
        assert len(calls(trace, "process")) == 3


async def test_revocation_between_profile_and_model_turn(site):
    project, trace, cfg, path, build = site
    g = build()
    child = project / "nested"
    child.mkdir()
    (trace / "delay-binding").touch()
    async with running(g):
        receipt = await g.codex_session_start(cwd=str(project), prompt="no execution")

        async def launched():
            return calls(trace, "process")

        await eventually(launched)
        cfg.enable_codex_tasks = False
        save_config(cfg, path)
        (trace / "allow-binding").touch()
        await eventually(lambda: stored_failure(g, receipt["task_id"]))
        assert calls(trace, "turn") == []


async def test_scoped_native_reconciliation(site):
    project, trace, _, _, build = site
    g = build()
    async with running(g):
        task = await g.codex_session_start(cwd=str(project), prompt="crash")
        tid = task["task_id"]
        uncertain = await state(g, tid, "interrupted")
        native = uncertain["codex_session_id"]
        turn = uncertain["codex_turn_id"]
        assert native and turn
        mode = "different"

        @asynccontextmanager
        async def rpc():
            class Native:
                async def request(self, method, p):
                    assert p["threadId"] == native
                    if method == "thread/read":
                        return {
                            "thread": {"id": native, "source": "appServer", "cwd": str(project)}
                        }
                    if method == "thread/turns/list":
                        return {
                            "data": [
                                {
                                    "id": turn if mode == "match" else "unrelated",
                                    "status": "completed",
                                }
                            ],
                            "nextCursor": None,
                        }
                    assert method == "thread/items/list" and p["turnId"] == turn
                    return {
                        "data": [
                            {
                                "turnId": turn,
                                "item": {
                                    "type": "agentMessage",
                                    "phase": "final_answer",
                                    "text": "recovered",
                                },
                            }
                        ],
                        "nextCursor": None,
                    }

            yield Native()

        g.history.rpc_factory = rpc
        assert (await g.codex_task_reconcile(task_id=tid))["status"] == "interrupted"
        mode = "match"
        assert (await g.codex_task_reconcile(task_id=tid))["status"] == "succeeded"
        assert (await g.codex_task_result(task_id=tid))["text"] == "recovered"
        assert len(calls(trace, "process")) == 1


async def test_lost_receipt_with_latest_and_unauthorized_caller(site):
    project, trace, _, _, build = site
    g = build()
    first = await g.codex_session_start(cwd=str(project), idempotency_key="empty-1")
    args = {"prompt": "first", "bridge_session_id": "latest", "idempotency_key": "same-latest"}
    task = await g.codex_session_continue(**args)
    await g.codex_session_start(cwd=str(project), idempotency_key="empty-2")
    replay = await g.codex_session_continue(**args)
    assert (
        task["task_id"] == replay["task_id"]
        and replay["bridge_session_id"] == first["bridge_session_id"]
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(g)), base_url="http://test"
    ) as client:
        for tool in (
            "codex_task_status",
            "codex_task_events",
            "codex_task_result",
            "codex_task_cancel",
            "codex_task_reconcile",
        ):
            body = {
                "id": 1,
                "method": "tools/call",
                "params": {"name": tool, "arguments": {"task_id": task["task_id"]}},
            }
            assert (await client.post("/mcp", json=body)).status_code == 401
            assert (await client.post("/mcp/bad-secret", json=body)).status_code == 401
    assert not calls(trace, "process")


async def test_secret_projection_state_permissions_and_audit(site, caplog, monkeypatch):
    import logging

    from codex_chatgpt_bridge.task_store import LOG

    project, _, _, path, build = site
    g = build()
    monkeypatch.setattr(LOG, "propagate", True)
    with caplog.at_level(logging.INFO, logger=LOG.name):
        async with running(g):
            receipt = await g.codex_session_start(
                cwd=str(project),
                prompt="secrets unique-test-prompt",
                idempotency_key="unique-secret-key",
            )
            tid = receipt["task_id"]
            await state(g, tid, "succeeded")
            result = await g.codex_task_result(task_id=tid)
            events = await g.codex_task_events(task_id=tid)
            assert result["text"].count("[REDACTED]") == 2
            assert "HIDDEN_FIXTURE" not in str(events) and "sk-proj-xxxxx" not in str(events)
    assert (path.parent / "codex_sessions.sqlite3").stat().st_mode & 0o777 == 0o600
    for private in (
        "unique-test-prompt",
        "unique-secret-key",
        "fixture-connector",
        "HIDDEN_FIXTURE",
        "sk-proj-xxxxx",
    ):
        assert private not in caplog.text
    assert tid in caplog.text and "process_started" in caplog.text


async def test_running_permission_revoked_stops_worker(site):
    project, trace, cfg, path, build = site
    g = build()
    async with running(g):
        task = await g.codex_session_start(cwd=str(project), prompt="stall")
        await state(g, task["task_id"], "running")
        cfg.enable_codex_tasks = False
        save_config(cfg, path)
        await eventually(lambda: stored_failure(g, task["task_id"]))
        assert process_identity(calls(trace, "process")[0]["pid"]) is None


async def test_terminal_turn_reports_authentication_category():
    worker = AppWorker("codex")
    worker.thread, worker.turn, worker.sent_turn = "thread", "turn", True
    await worker.notification(
        "turn/completed",
        {
            "threadId": "thread",
            "turn": {
                "id": "turn",
                "status": "failed",
                "error": {
                    "codexErrorInfo": "unauthorized",
                    "message": "The refresh token was revoked.",
                },
            },
        },
        None,
    )
    assert worker.turn_failure == "Codex turn failed: unauthorized (refresh token was revoked)"


async def test_model_settings_follow_task_across_resume_and_retry(site):
    project, trace, _, _, build = site
    g = build()
    options = {"model": "fixture-fast", "reasoning_effort": "medium"}
    with pytest.raises(TaskError, match="supply a prompt"):
        await g.codex_session_start(cwd=str(project), **options)
    first = await g.codex_delegate(
        cwd=str(project), task="first", idempotency_key="first", **options
    )
    with pytest.raises(TaskError, match="different parameters"):
        await g.codex_delegate(
            cwd=str(project),
            task="first",
            idempotency_key="first",
            **(options | {"reasoning_effort": "high"}),
        )
    # Start a new gateway on the same ledger: queued selections survive a restart.
    g = build()
    async with running(g):
        result = await state(g, first["task_id"], "succeeded")
        assert (result["requested_model"], result["requested_reasoning_effort"]) == (
            "fixture-fast",
            "medium",
        )
        session = first["bridge_session_id"]
        for opts in [{"model": "fixture-other"}, {"reasoning_effort": "high"}, {}]:
            task = await g.codex_session_continue(bridge_session_id=session, prompt="next", **opts)
            await state(g, task["task_id"], "succeeded")
        (trace / "implicit-defaults").touch()
        task = await g.codex_task_submit(
            bridge_session_id=session, prompt="implicit defaults", idempotency_key="last"
        )
        await state(g, task["task_id"], "succeeded")
    turns = calls(trace, "turn")
    assert len({row["native"] for row in turns}) == 1
    assert [(row["model"], row["effort"]) for row in turns] == [
        ("fixture-fast", "medium"),
        ("fixture-other", "xhigh"),
        ("fixture-default", "high"),
        ("fixture-default", "xhigh"),
        ("fixture-default", "low"),
    ]


@pytest.mark.parametrize(
    "decision,expected", [("allow", "accept"), ("deny", "decline"), ("deny", "cancel")]
)
async def test_task_card_replies_to_the_original_native_request(site, decision, expected):
    from codex_chatgpt_bridge.mcp import call_tool

    project, trace, _, _, build = site
    (trace / "managed-user-only").touch()
    g = build()

    async def tool(name, **arguments):
        return await call_tool(g, {"name": name, "arguments": arguments})

    async with running(g):
        prompt = "cancel-only-fixture" if expected == "cancel" else "human-review-fixture"
        result = await tool("codex_delegate", cwd=str(project), task=prompt)
        tid = result["structuredContent"]["task_id"]
        token = result["_meta"]["experimentCardKey"]
        args = {"task_id": tid, "card_key": token}
        assert token not in str(result["content"]) and token not in str(result["structuredContent"])

        async def pending():
            data = (await tool("experiment_card_refresh", **args))["structuredContent"]
            return data["approvals"]

        approvals = await eventually(pending)
        assert len(approvals) == 1 and "fixture-only" in approvals[0]["details"]
        choice = {"approval_id": approvals[0]["id"], "decision": decision}
        if expected == "cancel":
            assert approvals[0]["deny"] and not approvals[0]["allow"]
            with pytest.raises(TaskError, match="did not offer"):
                await tool("experiment_card_decide", **args, **dict(choice, decision="allow"))
        other = await tool("codex_delegate", cwd=str(project), task="other task")
        other_id = other["structuredContent"]["task_id"]
        with pytest.raises(TaskError):
            await tool("experiment_card_decide", **dict(args, task_id=other_id), **choice)
        with pytest.raises(TaskError):
            await tool(
                "experiment_card_decide",
                task_id=other_id,
                card_key=other["_meta"]["experimentCardKey"],
                **choice,
            )
        with pytest.raises(TaskError):
            await tool("experiment_card_decide", **dict(args, card_key="0" * 64), **choice)
        answers = await asyncio.gather(
            *(tool("experiment_card_decide", **args, **choice) for _ in range(2)),
            return_exceptions=True,
        )
        assert sum(isinstance(r, TaskError) for r in answers) == 1
        await state(g, tid, "succeeded")
        final = (await tool("experiment_card_refresh", **args))["structuredContent"]
        assert final["watch"] is False and not final["approvals"]
        assert [r["decision"] for r in calls(trace, "human_response")] == [expected]
