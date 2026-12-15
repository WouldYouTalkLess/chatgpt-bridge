import json
import sqlite3

from fastapi.testclient import TestClient

from codex_chatgpt_bridge.config import BridgeConfig, BridgeGrant, save_config
from codex_chatgpt_bridge.gateway import LocalGateway
from codex_chatgpt_bridge.mcp import create_app
from codex_chatgpt_bridge.monitor import MONITOR_PATH, MONITOR_TOOL
from codex_chatgpt_bridge.task_store import DEFAULT_OWNER, canonical


def test_monitor_returns_only_currently_authorized_read_only_metadata(tmp_path, monkeypatch):
    allowed, hidden = tmp_path / "project", tmp_path / "hidden"
    allowed.mkdir()
    hidden.mkdir()
    path = tmp_path / "config.toml"
    config = BridgeConfig(
        grants=[BridgeGrant(path=allowed, name="Sionna")],
        enable_codex_tasks=True,
        auth_token="private-bearer-token",
        connector_secret="private-tunnel-secret",
    )
    save_config(config, path)
    gateway = LocalGateway(config, config_path=path)
    gateway.task_store.setup()
    stamp = "2026-12-01T00:00:00+00:00"
    with gateway.task_store.transaction() as db:
        for number, root, owner, state in [
            (1, allowed, DEFAULT_OWNER, "succeeded"),
            (2, hidden, DEFAULT_OWNER, "running"),
            (3, allowed, "other-owner", "running"),
        ]:
            scope = canonical({"cwd": str(root), "target_paths": []})
            session, task = f"session-{number}", f"task-{number}"
            db.execute(
                "INSERT INTO sessions(id,owner,scope,created,updated) VALUES(?,?,?,?,?)",
                (session, owner, scope, stamp, stamp),
            )
            db.execute(
                "INSERT INTO tasks(id,session,scope,prompt,state,created,updated,deadline,"
                "request,key_hash) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    task,
                    session,
                    scope,
                    f"api key: {config.auth_token}\n# 核对 SAE 指标\nprivate task body",
                    state,
                    stamp,
                    stamp,
                    60,
                    "fixture",
                    str(number),
                ),
            )
            db.execute(
                "INSERT INTO project_jobs(id,task,session,key_hash,signature,argv,permissions,"
                "state,created,deadline,log) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    f"job-{number}",
                    task,
                    session,
                    str(number),
                    "fixture",
                    '["private argv"]',
                    "{}",
                    "running",
                    1.0,
                    60.0,
                    "private job output",
                ),
            )
            message = f"公开进展 {config.auth_token}" if number == 1 else "unauthorized progress"
            db.executemany(
                "INSERT INTO events(task,at,kind,data) VALUES(?,?,'message',?)",
                [
                    (task, stamp, canonical({"phase": "commentary", "offset": 0, "text": message})),
                    (
                        task,
                        stamp,
                        canonical({"phase": "commentary", "offset": 4000, "text": "tail"}),
                    ),
                    (
                        task,
                        stamp,
                        canonical({"phase": "final_answer", "offset": 0, "text": "result"}),
                    ),
                ],
            )
    client = TestClient(create_app(gateway))
    headers = {"Authorization": f"Bearer {config.auth_token}"}
    assert client.get(MONITOR_PATH).status_code == 401
    tunnel = {"Authorization": f"Bearer {config.connector_secret}"}
    assert client.get(MONITOR_PATH, headers=tunnel).status_code == 401
    assert client.post(MONITOR_PATH, headers=headers).status_code == 405
    assert (
        client.post(
            f"/mcp/{config.connector_secret}",
            json={
                "id": 1,
                "method": "tools/call",
                "params": {"name": MONITOR_TOOL, "arguments": {}},
            },
        ).json()["error"]["code"]
        == -32602
    )

    response = client.get(MONITOR_PATH, headers=headers)
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    snapshot = response.json()
    assert [
        (task["task_id"], task["task_title"], task["finished_at"]) for task in snapshot["tasks"]
    ] == [("task-1", "核对 SAE 指标", stamp)]
    assert snapshot["active_tasks_count"] == 0
    assert snapshot["active_jobs_count"] == 1
    assert snapshot["active_jobs"][0]["job_id"] == "job-1"
    assert snapshot["active_jobs"][0]["task_title"] == "核对 SAE 指标"
    assert snapshot["active_jobs"][0]["project_name"] == "Sionna"
    assert snapshot["tasks"][0]["activity"] == {
        "message": {"at": stamp, "text": "公开进展 [REDACTED]"}
    }
    for private in (
        str(allowed),
        config.auth_token,
        "private task body",
        "private job output",
        "private argv",
        "unauthorized progress",
    ):
        assert private not in response.text

    with gateway.task_store.transaction() as db:
        db.execute(
            "INSERT INTO events(task,at,kind,data) VALUES('task-1',?,'task.metadata',?)",
            (stamp, canonical({"title": "实验指标"})),
        )
        db.execute(
            "INSERT INTO tasks(id,session,scope,prompt,state,created,updated,deadline,"
            "request,key_hash) SELECT 'newer-task',session,scope,'Newer task',state,"
            "created,?,deadline,request,'newer' "
            "FROM tasks WHERE id='task-1'",
            ("2026-12-02T00:00:00+00:00",),
        )
    monkeypatch.setattr("codex_chatgpt_bridge.monitor.VISIBLE_PER_STATE", 1)
    snapshot = client.get(MONITOR_PATH, headers=headers).json()
    assert [task["task_id"] for task in snapshot["tasks"]] == ["newer-task", "task-1"]
    assert snapshot["tasks"][1]["status"] == "succeeded"
    assert snapshot["active_jobs"][0]["parent_task_id"] == "task-1"
    assert snapshot["tasks"][1]["task_title"] == "实验指标"
    assert snapshot["active_jobs"][0]["task_title"] == "实验指标"

    # Revocation affects both tasks and their jobs on the next read.
    config.grants = []
    save_config(config, path)
    response = client.get(MONITOR_PATH, headers=headers)
    assert response.json()["tasks"] == response.json()["active_jobs"] == []

    with sqlite3.connect(gateway.task_store.path) as db:
        assert db.execute("SELECT count(*) FROM tasks").fetchone() == (4,)
        assert json.loads(
            db.execute("SELECT argv FROM project_jobs WHERE id='job-1'").fetchone()[0]
        ) == ["private argv"]


def test_monitor_skips_older_finished_jobs_but_counts_all_active_jobs(tmp_path, monkeypatch):
    from codex_chatgpt_bridge.monitor import monitor_overview

    cfg = BridgeConfig()
    gateway = LocalGateway(cfg, config_path=tmp_path / "config.toml")
    gateway.task_store.setup()
    with gateway.task_store.transaction() as db:
        for i, state in enumerate(["running", "queued", "failed", "succeeded", "succeeded"]):
            scope = canonical({"cwd": str(tmp_path / str(i)), "permission_level": "native"})
            db.execute(
                "INSERT INTO project_jobs(id,key_hash,signature,argv,permissions,state,"
                "created,deadline,direct_scope) VALUES(?,?,'test','[]','{}',?,?,60,?)",
                (str(i), str(i), state, i, scope),
            )

    checked = []
    check = gateway.check_scope

    def track(scope, **kwargs):
        checked.append(scope["cwd"])
        return check(scope, **kwargs)

    monkeypatch.setattr(gateway, "check_scope", track)
    monkeypatch.setattr("codex_chatgpt_bridge.monitor.VISIBLE_PER_STATE", 1)
    snapshot = monitor_overview(gateway, cfg)
    assert snapshot["truncated"] and snapshot["active_jobs_count"] == 2
    assert [row["job_id"] for row in snapshot["active_jobs"]] == ["1"]
    assert [row["job_id"] for row in snapshot["recent_jobs"]] == ["4"]
    assert str(tmp_path / "2") not in checked


def test_stdio_uses_ledger_only_during_old_service_rollout(tmp_path, monkeypatch):
    from codex_chatgpt_bridge.monitor import local_snapshot

    project = tmp_path / "project"
    project.mkdir()
    path = tmp_path / "config.toml"
    config = BridgeConfig(enable_codex_tasks=True, grants=[BridgeGrant(path=project)])
    save_config(config, path)
    LocalGateway(config, config_path=path).task_store.setup()

    class Connection:
        status = 404

        def __init__(self, host, port, timeout):
            assert host == "127.0.0.1" and port == config.port

        def request(self, method, path, headers):
            assert method == "GET" and path == MONITOR_PATH
            assert headers["Authorization"] == f"Bearer {config.auth_token}"

        def getresponse(self):
            return self

        def read(self, size):
            return b'{"detail":"Not Found"}'

        def close(self):
            pass

    monkeypatch.setattr("codex_chatgpt_bridge.monitor.http.client.HTTPConnection", Connection)
    assert local_snapshot(path)["tasks"] == []
    Connection.status = 401
    import pytest

    with pytest.raises(ValueError):
        local_snapshot(path)
