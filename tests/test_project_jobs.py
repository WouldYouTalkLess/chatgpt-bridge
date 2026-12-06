import asyncio
import json
import shutil
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from codex_chatgpt_bridge import project_job_worker, review_mcp
from codex_chatgpt_bridge.config import BridgeConfig, BridgeGrant, save_config
from codex_chatgpt_bridge.gateway import LocalGateway
from codex_chatgpt_bridge.project_job_worker import JobOutput, supervise
from codex_chatgpt_bridge.project_jobs import LOG_LIMIT
from codex_chatgpt_bridge.security import private_global_path
from codex_chatgpt_bridge.task_review import ProjectTurn
from codex_chatgpt_bridge.task_runtime import AttemptSink
from codex_chatgpt_bridge.task_store import TaskError


@pytest.fixture
async def site(tmp_path, monkeypatch, request):
    if getattr(request, "param", None) == "local_file_write":
        return await ordinary_site(tmp_path, monkeypatch)
    project, state = tmp_path / "project", tmp_path / "state/config.toml"
    project.mkdir()
    (project / "review").mkdir()
    cfg = BridgeConfig(
        enable_codex_tasks=True,
        codex_executable="/bin/true",
        grants=[
            BridgeGrant(
                path=project, read=True, write=True, execute=True, review_write_paths=["review"]
            )
        ],
    )
    save_config(cfg, state)
    g = LocalGateway(cfg, config_path=state)
    await g.codex_delegate(
        cwd=str(project),
        task="experiment",
        permission_level="repo_edit",
        approval_mode="auto_review",
        execution_timeout_s=300,
    )
    task = g.task_store.claim()
    AttemptSink(g.runtime, task).running("turn")
    launched = []
    monkeypatch.setattr(g.project_jobs, "launch", lambda job, budget: launched.append(job))
    return g, task, launched


async def ordinary_site(
    tmp_path, monkeypatch, *, level="local_file_write", mode=None, executable=None
):
    project, state = tmp_path / "project", tmp_path / "state/config.toml"
    (project / "results").mkdir(parents=True)
    (project / "source").mkdir()
    cfg = BridgeConfig(
        enable_codex_tasks=True,
        codex_executable=executable or "/bin/true",
        grants=[BridgeGrant(path=project, read=True, write=True, execute=True)],
    )
    save_config(cfg, state)
    g = LocalGateway(cfg, config_path=state)
    await g.codex_delegate(
        cwd=str(project),
        task="experiment without review grants",
        permission_level=level,
        sandbox_mode=mode,
        target_paths=[str(project / "results")],
        execution_timeout_s=300,
    )
    task = g.task_store.claim()
    AttemptSink(g.runtime, task).running("turn")
    launched = []
    monkeypatch.setattr(g.project_jobs, "launch", lambda job, budget: launched.append(job))
    return g, task, launched


def start(site, **extra):
    g, task, _ = site
    args = {"argv": ["/bin/true"], "timeout_s": 600, "idempotency_key": "experiment"} | extra
    return g.project_jobs.start(task, args, g.project_jobs.permissions(task))


@pytest.mark.parametrize("site", ["auto_review", "local_file_write"], indirect=True)
async def test_retry_deadline_lock_and_interruption(site):
    g, task, launches = site
    first = start(site)
    assert start(site) == first
    job = first["job_id"]
    assert launches == [job]
    assert 295 < datetime.fromisoformat(first["deadline_at"]).timestamp() - time.time() <= 300
    with pytest.raises(TaskError, match="key already used"):
        start(site, timeout_s=50)
    with pytest.raises(TaskError, match="already owns"):
        start(site, idempotency_key="different")
    with g.task_store.transaction() as db:
        g.task_store.finish(db, task, "succeeded", result="accepted")
    assert (await g.codex_task_status(task_id=task["id"]))["project_job_ids"] == [job]
    await g.codex_delegate(cwd=g.task_config().grants[0].path.as_posix(), task="unrelated")
    assert g.task_store.claim() is None
    with g.task_store.transaction() as db:
        db.execute("UPDATE project_jobs SET created=0 WHERE id=?", (job,))
    assert (await g.project_job_status(job_id=job))["status"] == "interrupted"
    assert g.task_store.claim() and launches == [job]
    await supervise(g, job)
    assert (await g.project_job_result(job_id=job))["status"] == "interrupted"


async def test_submission_checks_and_grants(site):
    g, task, _ = site
    for extra in (
        {"deadline_at": datetime.now(UTC).isoformat()},
        {"deadline_at": "2026-05-01"},
        {"timeout_s": True},
        {"argv": []},
        {"write_path": "/"},
    ):
        with pytest.raises(TaskError):
            start(site, **extra)
    permissions = g.project_jobs.permissions(task)
    protected = str(g.task_config().grants[0].path / "review")
    assert permissions["policy"][protected] == "read"
    with pytest.raises(TaskError, match="changed"):
        g.project_jobs.start(
            task,
            {"argv": ["/bin/true"], "idempotency_key": "key", "timeout_s": 4},
            permissions | {"network_access": True},
        )
    with g.task_store.transaction() as db:
        db.execute("UPDATE tasks SET state='succeeded' WHERE id=?", (task["id"],))
    with pytest.raises(TaskError, match="owning running"):
        start(site)


@pytest.mark.parametrize(
    ("level", "mode"), [("read_only", None), ("local_file_write", "read_only")]
)
async def test_read_only_task_cannot_register_background_job(tmp_path, monkeypatch, level, mode):
    site = await ordinary_site(tmp_path, monkeypatch, level=level, mode=mode)
    g, task, launched = site
    with pytest.raises(TaskError, match="workspace-write"):
        start(site)
    assert not launched
    assert (await g.codex_task_status(task_id=task["id"]))["project_job_ids"] == []


async def test_ordinary_job_tool_requires_exact_single_use_native_call(tmp_path, monkeypatch):
    g, task, launched = await ordinary_site(tmp_path, monkeypatch)
    turn = ProjectTurn(json.loads(task["scope"]), AttemptSink(g.runtime, task), "/bin/true")
    args = {"argv": ["/bin/true"], "idempotency_key": "correlated", "timeout_s": 30}
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(turn.claim(review_mcp.JOB, args), 0.02)
    with pytest.raises(TaskError, match="Unknown project operation"):
        await turn.claim(review_mcp.REVIEW, {})
    with pytest.raises(TaskError, match="Unknown project operation"):
        await turn.execute(review_mcp.REVIEW, {})
    turn.notice(
        "item/started",
        {
            "item": {
                "id": "job",
                "type": "mcpToolCall",
                "tool": review_mcp.JOB,
                "server": review_mcp.SERVER,
                "arguments": args,
            }
        },
    )
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(turn.claim(review_mcp.JOB, {**args, "timeout_s": 31}), 0.02)
    assert await turn.claim(review_mcp.JOB, args) is None
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(turn.claim(review_mcp.JOB, args), 0.02)
    assert not launched


async def test_ordinary_job_socket_is_private_and_rejects_review_tools(tmp_path, monkeypatch):
    g, task, launched = await ordinary_site(tmp_path, monkeypatch)
    turn = ProjectTurn(json.loads(task["scope"]), AttemptSink(g.runtime, task), "/bin/true")
    try:
        config = await turn.start()
        address = config["args"][2]
        assert private_global_path(Path(address), set())
        reader, writer = await asyncio.open_unix_connection(address)
        try:
            writer.write(json.dumps({"name": review_mcp.REVIEW, "arguments": {}}).encode() + b"\n")
            await writer.drain()
            reply = json.loads(await asyncio.wait_for(reader.readline(), 2))
            assert reply["isError"]
            assert reply["content"][0]["text"] == "Unknown project operation"
        finally:
            writer.close()
            await writer.wait_closed()
        assert not launched
    finally:
        await turn.close()


async def private_call(turn, address, name, args, item_id):
    item = {
        "id": item_id,
        "type": "mcpToolCall",
        "server": review_mcp.SERVER,
        "tool": name,
        "arguments": args,
    }
    turn.notice("item/started", {"item": item})
    reader, writer = await asyncio.open_unix_connection(address)
    try:
        writer.write(json.dumps({"name": name, "arguments": args}).encode() + b"\n")
        await writer.drain()
        return json.loads(await asyncio.wait_for(reader.readline(), 2))
    finally:
        writer.close()
        await writer.wait_closed()
        turn.notice("item/completed", {"item": item})


async def test_private_job_queries_bound_to_session_and_running_attempt(tmp_path, monkeypatch):
    site = await ordinary_site(tmp_path, monkeypatch)
    g, task, _ = site
    first = AttemptSink(g.runtime, task)
    job = start(site)["job_id"]
    args = {"job_id": job}
    assert (await first.query_project_job("status", args))["status"] == "queued"
    assert not (await first.query_project_job("result", args))["ready"]
    with pytest.raises(TaskError, match="only query jobs"):
        await first.query_project_job("cancel", args)
    with pytest.raises(TaskError, match="owning running"):
        g.project_jobs.query_for_turn(
            {**task, "attempt": "stale"}, "status", args, g.check_execution(task)
        )
    for operation, invalid in (
        ("status", {**args, "bridge_session_id": task["session"]}),
        ("result", {**args, "cursor": 0}),
        ("logs", {**args, "cursor": True}),
        ("logs", {**args, "limit": 16001}),
        ("logs", {**args, "cursor": -1}),
    ):
        with pytest.raises(TaskError, match="Invalid project job query arguments"):
            await first.query_project_job(operation, invalid)

    async def fixture_spawn(**kwargs):
        return await asyncio.create_subprocess_exec(
            "/bin/echo", "previous result", stdout=asyncio.subprocess.PIPE, start_new_session=True
        )

    monkeypatch.setattr(project_job_worker, "spawn_project_command", fixture_spawn)
    with g.task_store.transaction() as db:
        g.task_store.finish(db, task, "succeeded", result="submitted")
    await supervise(g, job)
    with pytest.raises(TaskError, match="owning running"):
        await first.query_project_job("result", args)
    project = tmp_path / "project"
    await g.codex_delegate(
        cwd=str(project), task="different session", permission_level="local_file_write"
    )
    foreign = g.task_store.claim()
    assert foreign["session"] != task["session"]
    foreign_sink = AttemptSink(g.runtime, foreign)
    foreign_sink.running("other-turn")
    turn = ProjectTurn(json.loads(foreign["scope"]), foreign_sink, "/bin/true")
    try:
        config = await turn.start()
        address = config["args"][2]
        for name in review_mcp.JOB_QUERIES:
            for candidate in (job, "nonexistent-job"):
                reply = await private_call(
                    turn, address, name, {"job_id": candidate}, name + candidate
                )
                assert reply["isError"]
                assert reply["content"][0]["text"] == "Project job unavailable"
        # The authenticated coordinating API can still retrieve this job.
        assert (await g.project_job_result(job_id=job))["ready"]
    finally:
        await turn.close()
    with g.task_store.transaction() as db:
        g.task_store.finish(db, foreign, "succeeded", result="isolated")

    narrowed = project / "results" / "continuation"
    narrowed.mkdir()
    await g.codex_task_submit(
        bridge_session_id=task["session"],
        prompt="query earlier result in same session",
        permission_level="read_only",
        target_paths=[str(narrowed)],
        idempotency_key="previous-session-job",
    )
    current = g.task_store.claim()
    current_sink = AttemptSink(g.runtime, current)
    current_sink.running("continuation-turn")
    assert current["session"] == task["session"] and current["id"] != task["id"]
    result = await current_sink.query_project_job("result", args)
    assert result["ready"] and result["exit_code"] == 0
    first_page = await current_sink.query_project_job("logs", {**args, "limit": 8})
    assert first_page["text"] == "previous" and first_page["has_more"]
    last_page = await current_sink.query_project_job(
        "logs", {**args, "cursor": first_page["next_cursor"]}
    )
    assert last_page["text"] == " result\n" and not last_page["has_more"]
    with pytest.raises(TaskError, match="Invalid log cursor"):
        await current_sink.query_project_job(
            "logs", {**args, "cursor": last_page["next_cursor"] + 1}
        )

    # Revoking the historical job's grant prevents retrieval even though the current narrow
    # task still has its own read/execute grant and remains in the same session.
    cfg = g.task_config()
    cfg.grants += [
        BridgeGrant(path=project / "results", read=False),
        BridgeGrant(path=narrowed, read=True, execute=True),
    ]
    save_config(cfg, g._config_path)
    assert g.check_execution(current) == current_sink.profile_snapshot
    with pytest.raises(TaskError, match="Current grant denies"):
        await current_sink.query_project_job("result", args)
    cfg.grants[0].execute = False
    save_config(cfg, g._config_path)
    with pytest.raises(TaskError, match="Current grant denies"):
        await current_sink.query_project_job("status", args)


@pytest.mark.parametrize("level", ["local_file_write", "repo_edit", "shell_command"])
async def test_ordinary_job_preserves_scope_and_lifecycle(tmp_path, monkeypatch, level):
    site = await ordinary_site(tmp_path, monkeypatch, level=level)
    g, task, launched = site
    project = tmp_path / "project"
    permissions = g.project_jobs.permissions(task)
    assert {p for p, mode in permissions["policy"].items() if mode == "write"} == {
        str(project / "results")
    }
    with pytest.raises(TaskError, match="changed"):
        g.project_jobs.start(
            task,
            {"argv": ["/bin/true"], "idempotency_key": "fixture", "timeout_s": 30},
            permissions | {"policy": {**permissions["policy"], str(project / "source"): "write"}},
        )
    with pytest.raises(TaskError, match="Unexpected project job arguments"):
        start(site, write_path=str(project / "source"))
    with pytest.raises(TaskError, match="Git mutations"):
        start(site, argv=["git", "commit", "-m", "not a job"])
    with pytest.raises(TaskError, match="owning running"):
        g.project_jobs.start(
            {**task, "attempt": "stale"},
            {"argv": ["/bin/true"], "idempotency_key": "fixture", "timeout_s": 30},
            permissions,
        )
    receipt = start(site)
    assert start(site) == receipt
    job = receipt["job_id"]
    assert launched == [job]

    async def fixture_spawn(**kwargs):
        assert kwargs == {"root": project, "argv": ["/bin/true"], **permissions}
        return await asyncio.create_subprocess_exec(
            "/bin/echo", "ordinary job", stdout=asyncio.subprocess.PIPE, start_new_session=True
        )

    monkeypatch.setattr(project_job_worker, "spawn_project_command", fixture_spawn)
    with g.task_store.transaction() as db:
        g.task_store.finish(db, task, "succeeded", result="submitted")
    await supervise(g, job)
    assert (await g.project_job_status(job_id=job))["status"] == "succeeded"
    result = await g.project_job_result(job_id=job)
    assert result["ready"] and result["exit_code"] == 0
    assert (await g.project_job_logs(job_id=job))["text"] == "ordinary job\n"


@pytest.mark.skipif(not shutil.which("codex"), reason="needs native Codex sandbox")
async def test_local_file_write_job_enforces_native_sandbox(tmp_path, monkeypatch):
    site = await ordinary_site(tmp_path, monkeypatch, executable=shutil.which("codex"))
    g, _, _ = site
    project = tmp_path / "project"
    result = project / "results" / "output"
    sentinel = project / "source" / "sentinel"
    sentinel.write_text("keep")
    job = start(
        site,
        argv=[
            "/bin/sh",
            "-c",
            'printf allowed > "$1" && ! printf blocked > "$2"',
            "scope",
            str(result),
            str(sentinel),
        ],
        timeout_s=30,
    )["job_id"]
    await supervise(g, job)
    final = await g.project_job_result(job_id=job)
    assert final["status"] == "succeeded", final
    assert result.read_text() == "allowed"
    assert sentinel.read_text() == "keep"


@pytest.mark.parametrize("site", ["auto_review", "local_file_write"], indirect=True)
@pytest.mark.parametrize("outcome", ["succeeded", "failed", "cancelled", "timed_out", "revoked"])
async def test_worker_lifecycle(site, monkeypatch, outcome):
    g, task, _ = site
    # Exercise supervision, deadlines, cancellation and the real output pipe with a fixed fixture.
    child = asyncio.Event()

    async def fixture_spawn(**kwargs):
        assert kwargs["policy"] == g.check_execution(task)
        proc = await asyncio.create_subprocess_exec(
            "/bin/sh",
            "-c",
            "echo ready; exit 7"
            if outcome == "failed"
            else "echo ready; exit 0"
            if outcome == "succeeded"
            else "echo ready; exec sleep 60",
            start_new_session=True,
            stdout=asyncio.subprocess.PIPE,
        )
        child.set()
        return proc

    monkeypatch.setattr(project_job_worker, "spawn_project_command", fixture_spawn)
    job = start(site, timeout_s=1 if outcome == "timed_out" else 60)["job_id"]
    runner = asyncio.create_task(supervise(g, job))
    await asyncio.wait_for(child.wait(), 3)
    await supervise(g, job)  # duplicate supervisor cannot run the command
    if outcome == "cancelled":
        assert (await g.project_job_cancel(job_id=job))["cancel_requested"]
    if outcome == "revoked":
        cfg = g.task_config()
        cfg.grants[0].execute = False
        save_config(cfg, g._config_path)
    await asyncio.wait_for(runner, 5)
    result = await g.project_job_result(job_id=job)
    assert result["ready"] and result["output_tail"] == "ready\n"
    assert result["status"] == ("failed" if outcome == "revoked" else outcome)
    sink = AttemptSink(g.runtime, task)
    if outcome == "revoked":
        with pytest.raises(TaskError, match="Current grant denies"):
            await sink.query_project_job("result", {"job_id": job})
    else:
        assert await sink.query_project_job("result", {"job_id": job}) == result
    if outcome == "failed":
        assert result["exit_code"] == 7
    elif outcome == "succeeded":
        assert result["exit_code"] == 0


async def test_output_redaction_and_cursor(site):
    g, task, _ = site
    job = start(site)["job_id"]
    dest = JobOutput(g.task_store, job)
    assert dest.feed(b"token=sk-") == ""
    assert dest.feed(b"abcdefghij\n") == "token=[REDACTED]\n"
    assert dest.feed(b"-----BEGIN PRIVATE KEY-----\n") == "[REDACTED]\n"
    assert dest.feed(b"sensitive\n-----END PRIVATE KEY-----\n") == ""
    dest.append("a" * LOG_LIMIT + "123")
    page = await g.project_job_logs(job_id=job, cursor=0, limit=3)
    assert page["text"] == "aaa" and page["truncated"] and page["next_cursor"] == 6
    sink = AttemptSink(g.runtime, task)
    assert await sink.query_project_job("logs", {"job_id": job, "cursor": 0, "limit": 3}) == page
    page = await g.project_job_logs(job_id=job, cursor=LOG_LIMIT)
    assert page["text"] == "123" and not page["has_more"]
    assert await sink.query_project_job("logs", {"job_id": job, "cursor": LOG_LIMIT}) == page
