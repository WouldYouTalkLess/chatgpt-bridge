import asyncio
import os
import shutil
import socket
import sqlite3
import subprocess

import pytest

from codex_chatgpt_bridge.config import BridgeConfig, BridgeGrant, save_config
from codex_chatgpt_bridge.gateway import BridgeError, LocalGateway
from codex_chatgpt_bridge.mcp import call_tool
from codex_chatgpt_bridge.project_job_worker import supervise
from codex_chatgpt_bridge.task_store import JOB_TABLE, TaskStore


@pytest.fixture
def direct(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    home = tmp_path / "codex-home"
    home.mkdir()
    (home / "config.toml").write_text('default_permissions=":read-only"\n')
    monkeypatch.setenv("CODEX_HOME", str(home))
    cfg = BridgeConfig(codex_executable=shutil.which("codex") or "/bin/false")
    config = tmp_path / "state/config.toml"
    save_config(cfg, config)
    return LocalGateway(cfg, config_path=config), project


async def test_admission_retry_conflicts_and_revocation(direct, monkeypatch):
    g, project = direct
    launched = []
    monkeypatch.setattr(g.project_jobs, "launch", lambda job, budget: launched.append(job))
    sub = project / "sub"
    sub.mkdir()
    args = dict(argv=["/bin/true"], idempotency_key="job")
    for missing in ("relative", str(project / "missing")):
        with pytest.raises(BridgeError):
            await g.command_start(cwd=missing, **args)
    assert not g.task_config().grants
    view = await g.command_start(cwd=str(project), **args)
    assert await g.command_start(cwd=str(project), **args) == view
    assert not view["task_id"] and not view["bridge_session_id"]
    assert launched == [view["job_id"]]
    with pytest.raises(BridgeError, match="key already used"):
        await g.command_start(cwd=str(project), timeout_s=90, **args)
    with pytest.raises(BridgeError, match="already owns"):
        await g.command_run(cwd=str(project), argv=["ls"])
    await g.codex_delegate(cwd=str(sub), task="demo")
    assert g.task_store.claim() is None
    assert (await g.project_job_list(active_only=True))["jobs"] == [view]
    job = view["job_id"]
    await g.project_job_cancel(job_id=job)
    await supervise(g, job)
    assert (await g.project_job_status(job_id=job))["status"] == "cancelled"
    assert not (await g.project_job_list(active_only=True))["jobs"]
    assert g.task_store.claim()
    with pytest.raises(BridgeError, match="already owns"):
        await g.command_run(cwd=str(project), argv=["ls"])
    cfg = g.task_config()
    cfg.enable_codex_tasks = False
    save_config(cfg, g._config_path)
    assert not (await g.project_job_list())["jobs"]
    with pytest.raises(BridgeError):
        await g.project_job_status(job_id=job)


def test_old_ledger_migrates_with_receipts(tmp_path):
    db_path = tmp_path / "jobs.sqlite3"
    original = JOB_TABLE.split("summary TEXT,")[0] + "UNIQUE(session,key_hash))"
    with sqlite3.connect(db_path) as db:
        db.execute(original)
        db.execute(
            "INSERT INTO project_jobs(id,task,session,key_hash,signature,argv,permissions,"
            "state,created,deadline,log) VALUES('id','t','s','k','sig','[]','{}',"
            "'succeeded',1,2,'original')"
        )
    store = TaskStore(db_path)
    # Create the old parent rows before migrating.
    with store.transaction() as db:
        from codex_chatgpt_bridge.task_store import DDL

        db.executescript(DDL)
        db.execute(
            "INSERT INTO sessions(id,owner,scope,created,updated) "
            "VALUES('s','local-bridge','{}','a','b')"
        )
        db.execute(
            "INSERT INTO tasks(id,session,scope,prompt,state,created,updated,deadline,"
            "request,key_hash) VALUES('t','s','{}','','succeeded','a','b',2,'','k')"
        )
    store.setup()
    with store.transaction(False) as db:
        row = db.execute("SELECT * FROM project_jobs").fetchone()
        assert row["log"] == "original" and row["direct_scope"] is None
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


@pytest.mark.skipif(not shutil.which("codex"), reason="needs native Codex")
async def test_direct_native_output_scope_and_retry(direct):
    g, project = direct
    (project.parent / "outside").write_text("sample")
    args = {
        "cwd": str(project),
        "argv": ["/bin/sh", "-c", "echo token=fixture; ! touch blocked && cat ../outside"],
        "idempotency_key": "sync",
    }
    view = (await call_tool(g, {"name": "command_run", "arguments": args}))["structuredContent"]
    assert view["exit_code"] == 0 and view["output"].endswith("sample"), view
    assert "fixture" not in view["output"]
    assert not (project / "blocked").exists()
    assert await g.command_run(**args) == view

    # File grants remain restrictive. Only the local Codex profile changes.
    cfg = g.task_config()
    cfg.grants = [BridgeGrant(path=project, read=False)]
    save_config(cfg, g._config_path)
    (project.parent / "codex-home/config.toml").write_text(
        'default_permissions="research"\n[permissions.research.filesystem]\n'
        f'":root"="read"\n"{project}"="write"\n'
    )
    result = await g.command_run(cwd=str(project), argv=["/bin/touch", "allowed"])
    assert result["exit_code"] == 0 and (project / "allowed").exists(), result
    with pytest.raises(BridgeError):
        await g.read_file(path=str(project / "allowed"))
    assert (await g.project_job_list(limit=1))["next_offset"] == 1
    assert (await g.project_job_list(offset=1))["jobs"][0]["job_id"] == view["job_id"]


@pytest.mark.skipif(not shutil.which("codex"), reason="needs native Codex")
@pytest.mark.parametrize(
    "systemd",
    [
        False,
        pytest.param(
            True,
            marks=pytest.mark.skipif(
                os.getenv("BRIDGE_TEST_SYSTEMD") != "1", reason="requires systemd user service"
            ),
        ),
    ],
)
async def test_direct_interactive_stdin(direct, monkeypatch, systemd):
    g, project = direct
    if not systemd:
        monkeypatch.setattr(g.project_jobs, "launch", lambda *_: None)
    view = await g.command_start(
        cwd=str(project),
        argv=["/bin/sh", "-c", "echo ready; cat"],
        idempotency_key="cat",
        interactive=True,
        timeout_s=20,
    )
    job = view["job_id"]
    if not systemd:
        run = asyncio.create_task(supervise(g, job))
    async with asyncio.timeout(25):
        while True:
            page = await g.project_job_logs(job_id=job)
            assert page["status"] in {"queued", "running"}, page
            if "ready" in page["text"] and page["stdin_ready"]:
                break
            await asyncio.sleep(0.1)
        sent = await g.command_stdin(job_id=job, text="hello 世界\n", close=True)
        assert sent["closed"] and sent["bytes"] == 13
        while not (result := await g.project_job_result(job_id=job))["ready"]:
            await asyncio.sleep(0.1)
    if not systemd:
        await run
    assert result["exit_code"] == 0 and "hello 世界" in result["output_tail"]
    with pytest.raises(BridgeError):
        await g.command_stdin(job_id=job, text="late")


@pytest.mark.skipif(not shutil.which("codex"), reason="needs native Codex")
async def test_direct_exit_and_timeout(direct):
    g, project = direct
    failed = await g.command_run(cwd=str(project), argv=["/bin/sh", "-c", "exit 7"])
    assert failed["exit_code"] == 7 and failed["status"] == "failed"
    late = await g.command_run(cwd=str(project), argv=["/bin/sleep", "30"], timeout_s=1)
    assert late["status"] == "timed_out" and late["ready"]


async def test_sync_retry_waits_and_executes_once(direct, monkeypatch):
    g, project = direct
    calls = []
    started = asyncio.Event()
    release = asyncio.Event()

    async def spawn(**kwargs):
        calls.append(kwargs)
        started.set()
        await release.wait()
        return await asyncio.create_subprocess_exec(
            "/usr/bin/printf", "done", stdout=asyncio.subprocess.PIPE, start_new_session=True
        )

    monkeypatch.setattr("codex_chatgpt_bridge.project_job_worker.spawn_project_command", spawn)
    args = dict(cwd=str(project), argv=["/usr/bin/printf", "done"], idempotency_key="race")
    async with asyncio.timeout(10):
        first = asyncio.create_task(g.command_run(**args))
        await started.wait()
        retry = asyncio.create_task(g.command_run(**args))
        await asyncio.sleep(0.25)
        release.set()
        results = await asyncio.gather(first, retry)
    assert len(calls) == 1 and results[0] == results[1]
    assert results[0]["output"] == "done" and results[0]["ready"]


async def test_monitor_counts_direct_jobs_without_fabricating_tasks(direct, monkeypatch):
    from codex_chatgpt_bridge.monitor import monitor_overview

    g, project = direct
    monkeypatch.setattr(g.project_jobs, "launch", lambda *_: None)
    view = await g.command_start(
        cwd=str(project), argv=["echo", "unpublished"], summary="检查指标", idempotency_key="counts"
    )
    snapshot = monitor_overview(g, g.task_config())
    assert snapshot["active_jobs_count"] == 1 and snapshot["tasks"] == []
    (job,) = snapshot["active_jobs"]
    assert job["parent_task_id"] is None and job["job_id"] == view["job_id"]
    assert job["task_title"] == "检查指标" and "unpublished" not in str(snapshot)
    await g.project_job_cancel(job_id=job["job_id"])
    await supervise(g, job["job_id"])
    snapshot = monitor_overview(g, g.task_config())
    assert (
        snapshot["active_jobs_count"] == 0 and snapshot["recent_jobs"][0]["status"] == "cancelled"
    )


@pytest.mark.skipif(not shutil.which("codex"), reason="needs native Codex")
def test_http_default_direct_commands_require_auth_without_grants(direct):
    from fastapi.testclient import TestClient

    from codex_chatgpt_bridge.mcp import create_app

    g, project = direct
    client = TestClient(create_app(g))
    request = {
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "command_run",
            "arguments": {
                "cwd": str(project),
                "argv": ["/bin/pwd"],
                "idempotency_key": "http-check",
            },
        },
    }
    assert client.post("/mcp", json=request).status_code == 401
    headers = {"Authorization": f"Bearer {g.config.auth_token}"}
    reply = client.post("/mcp", headers=headers, json=request).json()["result"]["structuredContent"]
    assert reply["exit_code"] == 0 and reply["output"] == str(project) + "\n"
    connector = client.post(f"/mcp/{g.config.connector_secret}", json=request).json()
    assert connector["result"]["structuredContent"] == reply


def test_defaults_preserve_explicit_permissions_and_ignore_git_redirects(tmp_path):
    from codex_chatgpt_bridge.project_command import workspace_defaults

    git = tmp_path / ".git"
    for selection in (
        {"default_permissions": ":read-only"},
        {"default_permissions": "custom"},
        {"sandbox_mode": "read-only"},
        {"sandbox_workspace_write": {"network_access": False}},
    ):
        assert workspace_defaults(tmp_path, selection, None) is None
    for key in ("allowedSandboxModes", "allowedPermissionProfiles", "network"):
        assert workspace_defaults(tmp_path, {}, {key: []}) is None
    git.write_text("gitdir: /another/project")
    assert workspace_defaults(tmp_path, {}, None)["writable_roots"] == []
    git.unlink()
    git.symlink_to(tmp_path.parent, target_is_directory=True)
    assert workspace_defaults(tmp_path, {}, None)["writable_roots"] == []


@pytest.mark.skipif(not shutil.which("codex"), reason="needs native Codex")
async def test_direct_network_git_and_protected_directories(direct):
    g, project = direct
    (project.parent / "codex-home/config.toml").write_text("")
    subprocess.run(["git", "init", "-q", str(project)], check=True)
    for name in (".codex", ".aws", ".agents"):
        (project / name).mkdir()
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        result = await g.command_run(
            cwd=str(project),
            argv=[
                "/usr/bin/python3",
                "-IB",
                "-c",
                """import os,socket,subprocess,sys
with socket.create_connection(('127.0.0.1', int(sys.argv[1])), timeout=3):
    pass
assert not any(os.access(d,os.W_OK) for d in ['.aws','.agents','.codex'])
subprocess.run(['git','-c','user.name=Test','-c','user.email=test@localhost',
                'commit','--allow-empty','-qm','test'],check=True)
subprocess.run(['git','update-ref','ORIG_HEAD','HEAD'],check=True)""",
                str(listener.getsockname()[1]),
            ],
        )
    assert result["exit_code"] == 0, result
    assert (project / ".git/ORIG_HEAD").is_file()
