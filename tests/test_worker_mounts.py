import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from codex_chatgpt_bridge.config import BridgeConfig, BridgeGrant
from codex_chatgpt_bridge.task_mounts import MountTargets
from codex_chatgpt_bridge.task_policy import authorize, orca_scope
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
    (project / ".env").write_text("fixture")
    subprocess.run(["git", "init", "-q", str(project)], check=True)
    neighbor = tmp_path / "neighbor"
    neighbor.mkdir()
    cfg = BridgeConfig(
        enable_codex_tasks=True, grants=[BridgeGrant(path=project, write=True, execute=True)]
    )
    fs = authorize(cfg, orca_scope(str(project)))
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
            if cat .env >/dev/null 2>&1; then exit 26; fi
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
        visible = subprocess.check_output(
            ["git", "-C", str(project), "ls-files", "--others"], text=True
        ).splitlines()
        assert visible == [".codex/private", ".env", "ordinary"]
        assert (project / "ordinary").read_text() == "OK"
        assert not (neighbor / "file").exists()
    finally:
        worker.mount_targets.close()
    assert not (project / ".agents").exists() and not (project / ".aws").exists()
    assert sorted(p.name for p in project.iterdir()) == [".codex", ".env", ".git", "ordinary"]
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


@pytest.mark.skipif(sys.platform != "linux", reason="Linux mount targets")
def test_arbitrary_writable_subdirectories_own_git_mount_placeholders(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    targets = [project / "component-x", project / "different-results"]
    for target in targets:
        target.mkdir()
    cfg = BridgeConfig(
        enable_codex_tasks=True, grants=[BridgeGrant(path=project, write=True, execute=True)]
    )
    scope = {**orca_scope(str(project)), "target_paths": [str(p) for p in targets]}
    policy = authorize(cfg, scope)
    for target in targets:
        assert policy[str(target / ".git")] == "read"
        assert policy[str(target / ".agents")] == policy[str(target / ".codex")] == "deny"
        assert not (target / ".git").exists()
    mounts = MountTargets()
    try:
        mounts.prepare(policy)
        assert all((target / ".git").is_dir() for target in targets)
        assert not (project / ".git").exists()
    finally:
        mounts.close()
    assert all(not (target / ".git").exists() for target in targets)
    assert all(not (target / ".agents").exists() for target in targets)
    assert all(not (target / ".codex").exists() for target in targets)
    with pytest.raises(TaskError, match="Git metadata is read-only"):
        authorize(
            cfg,
            {**orca_scope(str(project)), "target_paths": [str(targets[0] / ".git")]},
        )


@pytest.mark.skipif(sys.platform != "linux", reason="Linux mount targets")
def test_mount_targets_preserve_existing_and_concurrently_used_git_markers(tmp_path):
    root = tmp_path / "component"
    root.mkdir()
    policy = {str(root): "write", str(root / ".git"): "read"}
    first, second = MountTargets(), MountTargets()
    try:
        first.prepare(policy)
        second.prepare(policy)
        first.close()
        assert (root / ".git").is_dir(), "another mount owner is still using the placeholder"
    finally:
        first.close()
        second.close()
    assert (root / ".git").is_dir(), "non-creator must not remove the existing directory"
    (root / ".git" / "HEAD").write_text("existing metadata\n")
    first.prepare(policy)
    first.close()
    assert (root / ".git" / "HEAD").read_text() == "existing metadata\n"
    another = tmp_path / "another"
    another.mkdir()
    first.prepare({str(another): "write", str(another / ".git"): "read"})
    (another / ".git" / "user-data").write_text("preserve\n")
    first.close()
    assert (another / ".git" / "user-data").read_text() == "preserve\n"


@pytest.mark.skipif(
    sys.platform != "linux" or not (os.getenv("BRIDGE_TEST_CODEX") or shutil.which("codex")),
    reason="needs Linux Codex",
)
def test_real_scoped_mounts_cleanup_all_writable_subdirectories(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    targets = [project / "design-data", project / "another-component"]
    for target in targets:
        target.mkdir()
    subprocess.run(["git", "-C", str(project), "init", "-q"], check=True)
    cfg = BridgeConfig(
        enable_codex_tasks=True, grants=[BridgeGrant(path=project, write=True, execute=True)]
    )
    policy = authorize(
        cfg,
        {**orca_scope(str(project)), "target_paths": [str(p) for p in targets]},
    )
    binary = str(Path(os.getenv("BRIDGE_TEST_CODEX") or shutil.which("codex")).resolve())
    policy[binary] = "read"
    conf = (
        "permissions.check.filesystem={"
        + ", ".join(json.dumps(k) + "=" + json.dumps(v) for k, v in policy.items())
        + "}"
    )
    mounts = MountTargets()
    try:
        mounts.prepare(policy)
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
                'set -eu; for p in "$@"; do printf OK > "$p/ordinary"; '
                'if (printf bad > "$p/.git/metadata") 2>/dev/null; then exit 21; fi; '
                'if (ls -A "$p/.agents") >/dev/null 2>&1; then exit 22; fi; done',
                "sh",
                *[str(p) for p in targets],
            ],
            cwd=project,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stderr
    finally:
        mounts.close()
    assert (project / ".git/HEAD").is_file()
    for target in targets:
        assert sorted(p.name for p in target.iterdir()) == ["ordinary"]
        assert (target / "ordinary").read_text() == "OK"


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
