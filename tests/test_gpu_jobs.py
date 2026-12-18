import os
import socket
import subprocess
import sys
from contextlib import ExitStack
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


def test_shared_reads_opt_in_and_legacy_mounts(enabled, tmp_path):
    g, (a, b) = enabled
    cfg = g.task_config()
    cfg.gpu_shared_reads = True
    with pytest.raises(TaskError, match="global_read"):
        gpu_jobs.gpu_policy(cfg, a, [0])
    cfg.gpu_shared_reads = False
    cfg.global_read = True
    cfg.gpu_read_paths = [tmp_path / "sample.pt"]
    cfg.gpu_read_paths[0].touch()
    legacy = gpu_jobs.gpu_policy(cfg, a, [0])
    assert "mounts" not in legacy and legacy["read_paths"] == [str(cfg.gpu_read_paths[0])]
    cfg.gpu_shared_reads = True
    cfg.gpu_projects = [a]
    cfg.grants[1].write = cfg.grants[1].execute = False
    save_config(cfg, g._config_path)
    shared = gpu_jobs.gpu_policy(load_config(g._config_path), a, [0])
    assert set(shared["mounts"]) == {str(b), str(cfg.gpu_runtime), *legacy["read_paths"]}
    with pytest.raises(TaskError, match="explicitly enabled"):
        gpu_jobs.gpu_policy(cfg, b, [0])


def test_shared_mounts_follow_denials_and_avoid_aliases(enabled, tmp_path):
    g, (a, b) = enabled
    cfg = g.task_config()
    cfg.global_read = cfg.gpu_shared_reads = True
    denied = b / "restricted"
    denied.mkdir()
    cfg.grants.append(BridgeGrant(path=denied, read=False))
    cfg.global_read_exclude = [b / "private"]
    cfg.global_read_exclude[0].touch()
    assert gpu_jobs.gpu_policy(cfg, a, [0])["hidden"] == sorted(
        map(str, [denied, cfg.global_read_exclude[0]])
    )
    cfg.global_read_exclude = [b]
    assert str(b) not in gpu_jobs.gpu_policy(cfg, a, [0])["mounts"]
    cfg.gpu_read_paths = [denied]
    with pytest.raises(TaskError, match="excluded"):
        gpu_jobs.gpu_policy(cfg, a, [0])
    link = tmp_path / "alias"
    link.symlink_to(b)
    cfg.global_read_exclude = []
    for path in (a, tmp_path, link, Path.home(), Path("/")):
        cfg.gpu_read_paths = [path]
        with pytest.raises(TaskError):
            gpu_jobs.gpu_policy(cfg, a, [0])


async def test_shared_project_revocation_stops_job_before_launch(enabled):
    g, (a, _) = enabled
    cfg = g.task_config()
    cfg.global_read = cfg.gpu_shared_reads = True
    save_config(cfg, g._config_path)
    job = await g.command_start(
        cwd=str(a), argv=["true"], execution_mode="gpu", gpu_ids=[0], idempotency_key="shared"
    )
    cfg.grants.pop()
    save_config(cfg, g._config_path)
    await supervise(g, job["job_id"])
    result = await g.project_job_result(job_id=job["job_id"])
    assert result["status"] == "failed" and "permissions changed" in result["error"]


@pytest.mark.skipif(
    not os.getenv("BRIDGE_TEST_SYSTEMD") or not Path(gpu_jobs.BWRAP).exists(),
    reason="requires Linux bubblewrap with user namespaces",
)
@pytest.mark.parametrize("read_only", [True, False])
def test_shared_real_sandbox(enabled, tmp_path, monkeypatch, read_only):
    g, (a, b) = enabled
    monkeypatch.setattr(gpu_jobs, "BWRAP", "/usr/bin/bwrap")
    monkeypatch.setattr(gpu_jobs, "_devices", lambda *args: None)
    cfg = g.task_config()
    cfg.global_read = cfg.gpu_shared_reads = True
    envs, models = tmp_path / "envs", tmp_path / "models"
    envs.mkdir()
    models.mkdir()
    cfg.gpu_runtime = cfg.gpu_runtime.rename(envs / "default")
    cfg.gpu_read_paths = [envs, models]
    (a / ".git").mkdir()
    (a / ".git/HEAD").write_text("fixture")
    (b / "results").write_text("ok")
    (b / ".git").mkdir()
    (b / ".git/config").write_text("private")
    (b / "excluded").mkdir()
    (b / "excluded/data").touch()
    cfg.global_read_exclude = [b / "excluded"]
    (b / "denied").write_text("unreadable")
    cfg.grants.append(BridgeGrant(path=b / "denied", read=False))
    (a / "link").symlink_to(b)
    policy = gpu_jobs.gpu_policy(cfg, a, [0], read_only=read_only)
    assert str(cfg.gpu_runtime) not in policy["mounts"]
    (models / "new.pt").write_text("model")
    (envs / "alternate/assets").mkdir(parents=True)
    (envs / "alternate/assets/data").write_text("asset")
    assert gpu_jobs.gpu_policy(cfg, a, [0], read_only=read_only) == policy
    code = """
import os, socket, sys
from pathlib import Path
b, envs, models = map(Path, sys.argv[1:4])
with socket.create_connection(('127.0.0.1', int(sys.argv[5])), timeout=3):
    pass
assert (b / 'results').read_text() == 'ok'
assert (models / 'new.pt').read_text() == 'model'
assert (envs / 'alternate/assets/data').read_text() == 'asset'
assert Path(os.environ['CONDA_PREFIX']) == envs / 'default'
assert not (b / '.git/config').exists() and not (b / 'excluded/data').exists()
assert (b / 'denied').stat().st_size == 0
assert not (b.parent / 'state/config.toml').exists()
for path in [b, envs, models, Path('link')] + ([Path.cwd()] if sys.argv[4] == 'True' else []):
    try:
        (path / 'unexpected').touch()
    except OSError:
        continue
    raise AssertionError(path)
if sys.argv[4] == 'False':
    Path('saved').touch()
    Path('.git/ORIG_HEAD.lock').write_text('ref')
else:
    assert not os.access('.git', os.W_OK)
"""
    argv = ["/usr/bin/python3", "-IB", "-c", code, str(b), str(envs), str(models), str(read_only)]
    with ExitStack() as stack:
        cmd, env, fds = gpu_jobs.build_command(a, argv, policy, [], stack)
        assert "--unshare-net" not in cmd
        assert "/etc/resolv.conf" in cmd and "/etc/ssl/certs" in cmd
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            cmd.append(str(listener.getsockname()[1]))
            subprocess.run(cmd, env=env, pass_fds=fds, check=True, timeout=10)
    assert (a / "saved").exists() != read_only
    assert (a / ".git/ORIG_HEAD.lock").exists() != read_only
