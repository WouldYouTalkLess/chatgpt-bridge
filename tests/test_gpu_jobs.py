import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from codex_chatgpt_bridge import gpu_jobs, job_mcp
from codex_chatgpt_bridge.config import BridgeConfig, BridgeGrant, load_config, save_config
from codex_chatgpt_bridge.gateway import LocalGateway
from codex_chatgpt_bridge.mcp import call_tool, tool_definitions
from codex_chatgpt_bridge.project_job_worker import supervise
from codex_chatgpt_bridge.task_store import TaskError
from codex_chatgpt_bridge.task_tools import Command


def test_schemas_and_ordinary_defaults():
    tools = tool_definitions(True) + job_mcp.definitions()
    for tool in ("command_run", "command_start", "project_job_start"):
        schema = next(x for x in tools if x["name"] == tool)["inputSchema"]
        assert {"execution_mode", "gpu_ids"} <= schema["properties"].keys()
        assert not set(schema["required"]) & {"execution_mode", "gpu_ids"}
    assert Command(cwd="/project", argv=["true"]).execution_mode == "codex"
    assert not BridgeConfig().gpu_projects


@pytest.mark.parametrize(
    "args",
    [
        {"execution_mode": "gpu"},
        {"execution_mode": "auto", "gpu_ids": [0]},
        {"gpu_ids": [0]},
        *[
            {"execution_mode": "gpu", "gpu_ids": v}
            for v in ([0, 0], [-1], [True], ["2"], [2.5], list(range(33)), [65536])
        ],
    ],
)
def test_reject_bad_device_choices(args):
    with pytest.raises(ValidationError):
        Command(cwd="/project", argv=["true"], **args)


@pytest.fixture
def enabled(tmp_path, monkeypatch):
    monkeypatch.setattr(gpu_jobs, "BWRAP", "/bin/true")
    monkeypatch.setattr(sys, "platform", "linux")
    runtime = tmp_path / "runtime"
    (runtime / "bin").mkdir(parents=True)
    (runtime / "bin/python").touch()
    projects = [tmp_path / "one", tmp_path / "two"]
    for project in projects:
        project.mkdir()
    cfg = BridgeConfig(
        gpu_projects=projects,
        gpu_runtime=runtime,
        codex_executable="/bin/true",
        grants=[BridgeGrant(path=p, write=True, execute=True) for p in projects],
    )
    path = tmp_path / "state/config.toml"
    save_config(cfg, path)
    assert load_config(path) == cfg
    g = LocalGateway(cfg, config_path=path)
    monkeypatch.setattr(g.project_jobs, "launch", lambda *_: None)
    return g, projects


async def test_gpu_admission_idempotency_exclusive_and_revocation(enabled):
    g, (a, b) = enabled
    args = dict(
        cwd=str(a), argv=["true"], execution_mode="gpu", gpu_ids=[3, 2], idempotency_key="a"
    )
    job = await g.command_start(**args)
    assert job["gpu_ids"] == [3, 2] and job["execution_mode"] == "gpu"
    assert (await g.project_job_list())["jobs"] == [job]
    assert job == await g.command_start(**args)
    with pytest.raises(TaskError, match="already used"):
        await g.command_start(**(args | {"gpu_ids": [2, 3]}))
    with pytest.raises(TaskError, match="holds"):
        await g.command_start(**(args | {"cwd": str(b), "gpu_ids": [2], "idempotency_key": "b"}))
    normal = await g.command_start(cwd=str(b), argv=["true"], idempotency_key="codex")
    assert "gpu_ids" not in normal
    cfg = g.task_config()
    cfg.gpu_projects = []
    save_config(cfg, g._config_path)
    await supervise(g, job["job_id"])
    result = await g.project_job_result(job_id=job["job_id"])
    assert result["status"] == "failed" and "enabled" in result["error"]


async def test_gpu_fail_closed_and_no_fallback(enabled, monkeypatch):
    g, (a, _) = enabled
    args = dict(cwd=str(a), argv=["true"], execution_mode="gpu", gpu_ids=[0])
    sub = a / "sub"
    sub.mkdir()
    with pytest.raises(TaskError, match="enabled"):
        await g.command_run(**(args | {"cwd": str(sub)}))
    cfg = g.task_config()
    cfg.grants[0].execute = False
    save_config(cfg, g._config_path)
    with pytest.raises(TaskError, match="grant"):
        await g.command_run(**args)
    cfg.grants[0].execute = True
    cfg.gpu_read_paths = [a]
    save_config(cfg, g._config_path)
    with pytest.raises(TaskError):
        await g.command_run(**args)
    cfg.gpu_read_paths = []
    save_config(cfg, g._config_path)
    monkeypatch.setattr(gpu_jobs, "SMI", "/missing/nvidia-smi")
    result = (await call_tool(g, {"name": "command_run", "arguments": args}))["structuredContent"]
    assert result["status"] == "failed" and "unavailable" in result["error"]
    assert not (a / ".codex").exists()


def test_uuid_and_minor_mapping(monkeypatch):
    uid = "GPU-11111111-1111-1111-1111-111111111111"
    monkeypatch.setattr(
        gpu_jobs.subprocess, "check_output", lambda *_a, **_kw: f"3, {uid}, 00000000:AB:00.0\n"
    )
    monkeypatch.setattr(Path, "read_text", lambda _p: f"GPU UUID: {uid}\nDevice Minor: 5\n")
    assert gpu_jobs.device_info([3]) == [(uid, 5, "0000:ab:00.0")]
    with pytest.raises(TaskError):
        gpu_jobs.device_info([1])
    monkeypatch.setattr(Path, "read_text", lambda _p: "GPU UUID: changed\nDevice Minor: 5\n")
    with pytest.raises(TaskError):
        gpu_jobs.device_info([3])
