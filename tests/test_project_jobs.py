import asyncio
import time
from datetime import UTC, datetime

import pytest

from codex_chatgpt_bridge import project_job_worker
from codex_chatgpt_bridge.config import BridgeConfig, BridgeGrant, save_config
from codex_chatgpt_bridge.gateway import LocalGateway
from codex_chatgpt_bridge.project_job_worker import JobOutput, supervise
from codex_chatgpt_bridge.project_jobs import LOG_LIMIT
from codex_chatgpt_bridge.task_runtime import AttemptSink
from codex_chatgpt_bridge.task_store import TaskError


@pytest.fixture
async def site(tmp_path, monkeypatch):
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


def start(site, **extra):
    g, task, _ = site
    args = {"argv": ["/bin/true"], "timeout_s": 600, "idempotency_key": "experiment"} | extra
    return g.project_jobs.start(task, args, g.project_jobs.permissions(task))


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
    if outcome == "failed":
        assert result["exit_code"] == 7
    elif outcome == "succeeded":
        assert result["exit_code"] == 0


async def test_output_redaction_and_cursor(site):
    g, _, _ = site
    job = start(site)["job_id"]
    dest = JobOutput(g.task_store, job)
    assert dest.feed(b"token=sk-") == ""
    assert dest.feed(b"abcdefghij\n") == "token=[REDACTED]\n"
    assert dest.feed(b"-----BEGIN PRIVATE KEY-----\n") == "[REDACTED]\n"
    assert dest.feed(b"sensitive\n-----END PRIVATE KEY-----\n") == ""
    dest.append("a" * LOG_LIMIT + "123")
    page = await g.project_job_logs(job_id=job, cursor=0, limit=3)
    assert page["text"] == "aaa" and page["truncated"] and page["next_cursor"] == 6
    page = await g.project_job_logs(job_id=job, cursor=LOG_LIMIT)
    assert page["text"] == "123" and not page["has_more"]
