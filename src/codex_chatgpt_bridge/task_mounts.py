"""Own the temporary mount targets needed by Linux Codex on writable project roots."""

import os
import stat
import sys
from contextlib import ExitStack, suppress
from pathlib import Path

from .security import SENSITIVE_NAMES, SENSITIVE_SEGMENTS
from .task_store import TaskError

PRIVATE_MOUNT_NAMES = frozenset({".agents", ".aws", ".codex"})
DIRECTORIES = PRIVATE_MOUNT_NAMES | (SENSITIVE_SEGMENTS - {"login.keychain-db"}) | {".git"}
FILES = SENSITIVE_NAMES | {"login.keychain-db"}


class MountTargets:
    def __init__(self):
        self.cleanup = ExitStack()

    def prepare(self, filesystem):
        if sys.platform != "linux":
            return
        for root, access in filesystem.items():
            if access != "write" or not Path(root).is_dir():
                continue
            # Open once per writable root. Never traverse a redirected root or
            # create a path outside it, including during cleanup.
            root = Path(root)
            try:
                fd = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW)
                self.cleanup.callback(os.close, fd)
                if os.readlink(f"/proc/self/fd/{fd}") != str(root):
                    raise TaskError("Writable mount root changed during startup")
                for name in sorted(DIRECTORIES | FILES):
                    rule = filesystem.get(str(root / name))
                    if rule != "deny" and not (name == ".git" and rule == "read"):
                        continue
                    parent = fd
                    if name == ".config/gh":
                        self._ensure(fd, ".config", directory=True)
                        parent = os.open(".config", os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                        self.cleanup.callback(os.close, parent)
                    self._ensure(parent, Path(name).name, directory=name in DIRECTORIES)
            except OSError as exc:
                raise TaskError(
                    f"Cannot prepare protected workspace mounts (errno {exc.errno})"
                ) from exc

    def _ensure(self, parent, name, *, directory):
        # Existing .git pointer files and all other existing entries remain intact.
        # For missing entries, materialize the right type before bubblewrap can
        # synthesize a file or leave unmanaged placeholders after its helper exits.
        try:
            if directory:
                os.mkdir(name, mode=0o700, dir_fd=parent)
                created = os.open(name, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            else:
                created = os.open(
                    name, os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o400, dir_fd=parent
                )
        except FileExistsError:
            existing = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if stat.S_ISLNK(existing.st_mode):
                raise TaskError(f"Protected mount target {name} is a symbolic link") from None
            if name == ".config" and not stat.S_ISDIR(existing.st_mode):
                raise TaskError(
                    "Protected mount .config/gh requires a real .config directory"
                ) from None
            return
        self.cleanup.callback(os.close, created)
        self.cleanup.callback(
            self._remove_empty, parent, name, created, directory, os.fstat(created)
        )

    @staticmethod
    def _remove_empty(parent, name, created, directory, initial):
        # Retain replaced or populated entries, and even a touched empty file.
        with suppress(OSError):
            current = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if os.path.samestat(current, os.fstat(created)):
                if directory:
                    os.rmdir(name, dir_fd=parent)
                elif current.st_size == 0 and current.st_ctime_ns == initial.st_ctime_ns:
                    os.unlink(name, dir_fd=parent)

    def close(self):
        self.cleanup.close()
