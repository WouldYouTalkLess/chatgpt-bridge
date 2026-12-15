import shlex
import sys
from pathlib import Path

import pytest

from codex_chatgpt_bridge.config import BridgeConfig, BridgeGrant, save_config
from codex_chatgpt_bridge.gateway import LocalGateway
from codex_chatgpt_bridge.task_worker import AppWorker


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
