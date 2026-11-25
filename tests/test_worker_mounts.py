import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from codex_chatgpt_bridge.config import BridgeConfig, BridgeGrant
from codex_chatgpt_bridge.task_mounts import MountTargets
from codex_chatgpt_bridge.task_policy import authorize, scope_for
from codex_chatgpt_bridge.task_store import TaskError
from codex_chatgpt_bridge.task_worker import AppWorker, rpc_rejection


@pytest.mark.skipif(
    sys.platform != "linux" or not shutil.which("codex"), reason="needs Linux Codex"
)
def test_real_workspace_mounts(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / ".codex").mkdir()
    (project / ".codex" / "private").write_text("fixture")
    neighbor = tmp_path / "neighbor"
    neighbor.mkdir()
    cfg = BridgeConfig(
        enable_codex_tasks=True, grants=[BridgeGrant(path=project, write=True, execute=True)]
    )
    fs = authorize(cfg, scope_for(None, cwd=str(project), sandbox_mode="workspace_write"))
    binary = str(Path(shutil.which("codex")).resolve())
    fs[binary] = "read"
    conf = (
        "permissions.check.filesystem={"
        + ", ".join(json.dumps(k) + "=" + json.dumps(v) for k, v in fs.items())
        + "}"
    )
    worker = AppWorker()
    try:
        worker.mount_targets.prepare(fs)
        command = """
            set -eu
            printf OK > ordinary
            for d in .agents .aws .codex; do
                if (printf bad > "$d/write") 2>/dev/null; then exit 21; fi
                if ls -A "$d" >/dev/null 2>&1; then exit 22; fi
            done
            if (printf bad > .config/gh) 2>/dev/null; then exit 25; fi
            if cat .codex/private >/dev/null 2>&1; then exit 23; fi
            if (printf bad > "$1/file") 2>/dev/null; then exit 24; fi
        """
        result = subprocess.run(
            [
                binary,
                "sandbox",
                "-C",
                str(project),
                "-P",
                "check",
                "-c",
                conf,
                "-c",
                "permissions.check.network.enabled=false",
                "--",
                "/bin/sh",
                "-c",
                command,
                "sh",
                str(neighbor),
            ],
            cwd=project,
            text=True,
            capture_output=True,
            timeout=20,
        )
        assert result.returncode == 0, result.stderr
        assert (project / "ordinary").read_text() == "OK"
        assert not (neighbor / "file").exists()
    finally:
        worker.mount_targets.close()
    assert not (project / ".agents").exists() and not (project / ".aws").exists()
    assert sorted(p.name for p in project.iterdir()) == [".codex", "ordinary"]
    assert (project / ".codex" / "private").read_text() == "fixture"


@pytest.mark.skipif(sys.platform != "linux", reason="Linux mount targets")
def test_mount_target_lifetime(tmp_path):
    policy = {
        str(tmp_path): "write",
        str(tmp_path / ".agents"): "deny",
        str(tmp_path / ".aws"): "deny",
    }
    targets = MountTargets()
    (tmp_path / ".aws").symlink_to(tmp_path / "elsewhere")
    try:
        with pytest.raises(TaskError, match="symbolic link"):
            targets.prepare(policy)
    finally:
        targets.close()
    assert not (tmp_path / ".agents").exists()
    assert (tmp_path / ".aws").is_symlink()
    (tmp_path / ".aws").unlink()
    targets = MountTargets()
    targets.prepare(policy)
    (tmp_path / ".agents").rename(tmp_path / "moved")
    (tmp_path / ".agents").mkdir()
    (tmp_path / ".aws" / "user-file").touch()
    targets.close()
    assert (tmp_path / ".agents").is_dir()
    assert (tmp_path / ".aws" / "user-file").is_file()
    (tmp_path / ".agents").rmdir()
    policy[str(tmp_path)] = "read"
    targets.prepare(policy)
    targets.close()
    assert not (tmp_path / ".agents").exists()


def test_safe_mount_error():
    private = "/path-with-private-data"
    for message, summary in [
        (
            f"bwrap: Can't create file at {private}/.agents: Is a directory",
            ": sandbox mount type conflict at .agents",
        ),
        (
            f"bwrap: Can't mkdir parents for {private}/.config/gh: Not a directory",
            ": invalid sandbox mount parent for .config/gh",
        ),
        (f"unrecognized error at {private}", ""),
    ]:
        err = rpc_rejection("thread/start", {"code": -32603, "message": message})
        assert str(err) == "Codex rejected thread/start (RPC -32603)" + summary
