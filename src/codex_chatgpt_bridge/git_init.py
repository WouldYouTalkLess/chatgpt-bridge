"""Initialize only new Git metadata, without exposing a general Git write operation."""

import os
import shutil
import stat
import tempfile
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

from .git_checkout import rename_entry
from .git_transaction import NativeGitTransaction
from .reviewed_git import git_runner, validate_branch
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


@dataclass(frozen=True)
class GitInit:
    worktree: Path
    branch: str
    device: int
    inode: int

    operation = "git_init"

    @property
    def command(self):
        return ("git", "init", "--initial-branch=" + self.branch)

    @property
    def arguments(self):
        return {
            "worktree": str(self.worktree),
            "branch": self.branch,
            "expected_head": None,
            "argv": list(self.command),
            "justification": "Initialize the requested empty Git repository",
        }

    @classmethod
    def plan(cls, root, branch):
        validate_branch(branch)
        if len(branch) > 128:
            raise TaskError("Invalid Git initial branch")
        info = root.stat()
        return cls(root, branch, info.st_dev, info.st_ino)

    async def execute(self, policy, executable, redact, refresh):
        run = git_runner(self.worktree, policy, executable, redact)
        with ExitStack() as stack:
            parent = _open_directory(self.worktree)
            stack.callback(os.close, parent)
            _check_directory(self.worktree, parent)
            _check_absent(parent)
            view = Path(
                stack.enter_context(
                    tempfile.TemporaryDirectory(prefix="bridge-git-txn-", dir="/tmp")
                )
            )

            project = view / "project"
            project.mkdir()

            def snapshot_at(root):
                entries = {}
                for item in root.rglob("*"):
                    mode = item.lstat().st_mode
                    name = item.relative_to(root).as_posix()
                    if stat.S_ISDIR(mode):
                        entries[name] = None
                    elif stat.S_ISREG(mode) and item.stat().st_size <= 8192:
                        entries[name] = item.read_bytes()
                    else:
                        raise TaskError("Unexpected Git initialization effect")
                return entries

            async def snapshot():
                if set(view.iterdir()) != {project} or project.resolve() != project:
                    raise TaskError("Unexpected initialization output outside the private project")
                return snapshot_at(project)

            async def validate(before, after):
                dirs = {
                    ".git",
                    ".git/objects",
                    ".git/objects/info",
                    ".git/objects/pack",
                    ".git/refs",
                    ".git/refs/heads",
                    ".git/refs/tags",
                }
                if (
                    before
                    or set(after) != dirs | {".git/HEAD", ".git/config"}
                    or any(after[path] is not None for path in dirs)
                    or after[".git/HEAD"] != ("ref: refs/heads/" + self.branch + "\n").encode()
                ):
                    raise TaskError("Unexpected files or HEAD in initialized repository")
                raw = await run(
                    [
                        "/usr/bin/git",
                        "config",
                        "--no-includes",
                        "--null",
                        "--file",
                        str(project / ".git/config"),
                        "--list",
                    ],
                    "verify initial config",
                    {":minimal": "read", str(view): "read"},
                    cwd=view,
                )
                values = raw.split(b"\0")
                required = {
                    b"core.repositoryformatversion\n0",
                    b"core.bare\nfalse",
                    b"core.logallrefupdates\ntrue",
                }
                if (
                    values.pop()
                    or len(values) != 4
                    or set(values) - required
                    not in ({b"core.filemode\ntrue"}, {b"core.filemode\nfalse"})
                    or not required <= set(values)
                ):
                    raise TaskError("Unexpected configuration in initialized repository")
                return after

            async def publish(expected):
                pinned = Path(f"/proc/self/fd/{parent}")
                with tempfile.TemporaryDirectory(dir=pinned) as name:
                    stage = Path(name)
                    shutil.copytree(project / ".git", stage / ".git")
                    if snapshot_at(stage) != expected or refresh() != self:
                        raise TaskError("Git initialization candidate or authorization changed")
                    _check_directory(self.worktree, parent)
                    fd = os.open(stage, DIRECTORY)
                    try:
                        rename_entry(fd, ".git", parent, ".git")
                    finally:
                        os.close(fd)
                return "Initialized empty repository on " + self.branch

            txn = NativeGitTransaction(
                view, view, (), snapshot, validate, publish, lambda: refresh() == self
            )
            return await txn.execute(
                run,
                [
                    "/usr/bin/git",
                    "init",
                    "--quiet",
                    "--template=",
                    "--object-format=sha1",
                    self.command[-1],
                    str(project),
                ],
                "init",
            )
