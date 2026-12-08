"""Initialize only new Git metadata, without exposing a general Git write operation."""

import os
import stat
import subprocess
import tempfile
from pathlib import Path

from .task_store import TaskError

DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _open_directory(path: Path) -> int:
    """Pin a canonical absolute directory without following any path component."""
    fd = os.open(path.anchor, DIRECTORY)
    try:
        for part in path.parts[1:]:
            child = os.open(part, DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def _check_directory(root: Path, fd: int) -> None:
    if root.resolve(strict=True) != root or not os.path.samestat(root.stat(), os.fstat(fd)):
        raise TaskError("Project directory changed during Git initialization")


def _check_absent(fd: int) -> None:
    try:
        os.stat(".git", dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    raise TaskError("Git metadata already exists; refusing to reinitialize")


def _copy_metadata(source: Path, fd: int) -> None:
    """Publish only the freshly generated metadata with exclusive, no-follow writes."""
    for entry in sorted(source.iterdir(), key=lambda p: (p.name == "HEAD", p.name)):
        mode = entry.lstat().st_mode
        if stat.S_ISDIR(mode):
            os.mkdir(entry.name, dir_fd=fd)
            child = os.open(entry.name, DIRECTORY, dir_fd=fd)
            try:
                _copy_metadata(entry, child)
            finally:
                os.close(child)
        elif stat.S_ISREG(mode):
            target = os.open(
                entry.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o666, dir_fd=fd
            )
            with os.fdopen(target, "wb") as stream:
                stream.write(entry.read_bytes())
        else:
            raise TaskError("Unexpected file type in generated Git metadata")


def initialize_repository(root: Path, initial_branch: str) -> None:
    """Generate an empty non-bare repo in isolation, then create .git without clobbering."""
    if not initial_branch or len(initial_branch) > 128 or "\0" in initial_branch:
        raise TaskError("Invalid Git initial branch")
    try:
        root_fd = _open_directory(root)
    except OSError:
        raise TaskError("Unable to open the approved project directory") from None
    created = False
    try:
        _check_directory(root, root_fd)
        _check_absent(root_fd)
        # Neither the worktree nor its Git configuration is passed to the Git process.
        # Suppress inherited Git settings and templates (including any installed hooks).
        with tempfile.TemporaryDirectory(prefix="bridge-git-txn-") as staging:
            result = subprocess.run(
                [
                    "/usr/bin/git",
                    "init",
                    "--quiet",
                    "--template=",
                    f"--initial-branch={initial_branch}",
                ],
                cwd=staging,
                env={
                    "PATH": os.defpath,
                    "HOME": staging,
                    "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_CONFIG_GLOBAL": os.devnull,
                    "LC_ALL": "C",
                },
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
                check=False,
            )
            if result.returncode != 0:
                raise TaskError(
                    "Git initialization failed; check the initial branch and Git version"
                )
            _check_directory(root, root_fd)
            _check_absent(root_fd)
            # mkdir is exclusive: even an empty directory or symlink is never replaced.
            os.mkdir(".git", dir_fd=root_fd)
            created = True
            fd = os.open(".git", DIRECTORY, dir_fd=root_fd)
            try:
                _copy_metadata(Path(staging) / ".git", fd)
                _check_directory(root, root_fd)
                current = os.stat(".git", dir_fd=root_fd, follow_symlinks=False)
                if not os.path.samestat(current, os.fstat(fd)):
                    raise TaskError("Git metadata changed during initialization")
            finally:
                os.close(fd)
    except FileExistsError:
        if not created:
            raise TaskError("Git metadata already exists; refusing to reinitialize") from None
        raise TaskError(
            "Git initialization incomplete; inspect .git locally before retrying"
        ) from None
    except (OSError, subprocess.TimeoutExpired):
        # Never recursively delete project data, even after a partial publish.
        message = (
            "Git initialization incomplete; inspect .git locally before retrying"
            if created
            else "Git initialization could not be completed"
        )
        raise TaskError(message) from None
    finally:
        os.close(root_fd)
