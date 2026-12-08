"""The single Git metadata operation available through the official review gate."""

import os
import re
import stat
import subprocess
import sys
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

from .security import is_sensitive_path
from .task_store import TaskError


class CommandFailure(TaskError):
    def __init__(self, stage, reason, **details):
        super().__init__(reason)
        self.details = {"failure_stage": stage, **details}


def invalid(reason):
    raise CommandFailure("preflight", reason)


def safe_path(root, path):
    if not path.is_relative_to(root) or path == root or ".." in path.parts:
        invalid("Worktree path must be strictly inside the authorized project")
    for p in (path, *path.parents):
        if p == root:
            break
        if p.is_symlink():
            invalid(f"Symbolic link in worktree operation: {p}")
        if p != path and os.path.lexists(p) and not p.is_dir():
            invalid(f"Expected a directory in worktree path: {p}")
        if is_sensitive_path(p) or p.name.lower() in {".agents", ".codex"}:
            invalid(f"Protected worktree path: {p}")
        if any(c in p.name for c in "*?[]{}") or any(ord(c) < 32 or ord(c) == 127 for c in p.name):
            invalid("Worktree paths must be literal filesystem paths")


def _mount_id(fd):
    for line in Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines():
        if line.startswith("mnt_id:"):
            return line.split(":", 1)[1].strip()
    raise OSError("Cannot identify mount")


def _empty_git_placeholder(root, parent, marker, initial):
    """Recognize an ordinary empty directory only, not damaged or redirected Git metadata."""
    if not stat.S_ISDIR(initial.st_mode) or os.path.ismount(marker):
        return False
    with ExitStack() as stack:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        parent_fd = os.open(parent, flags)
        stack.callback(os.close, parent_fd)
        fd = os.open(".git", flags, dir_fd=parent_fd)
        stack.callback(os.close, fd)
        if (
            not os.path.samestat(initial, os.fstat(fd))
            or os.listdir(fd)
            or sys.platform == "linux"
            and _mount_id(parent_fd) != _mount_id(fd)
        ):
            return False
        # Ask Git only for its read-only discovery result, without inherited Git
        # overrides or global configuration. Ambiguity is never treated as a placeholder.
        result = subprocess.run(
            [
                "/usr/bin/git",
                "--no-optional-locks",
                "-C",
                str(parent),
                "rev-parse",
                "--show-toplevel",
            ],
            env={
                "PATH": os.defpath,
                "HOME": str(Path.home()),
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "LC_ALL": "C",
            },
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
        return (
            result.returncode == 0
            and result.stdout.rstrip(b"\n") == os.fsencode(root)
            and os.path.samestat(marker.lstat(), os.fstat(fd))
            and not os.listdir(fd)
        )


def has_nested_git_repository(root, path):
    """Block actual or ambiguous nested Git markers, ignoring verified empty placeholders."""
    for parent in path.parents:
        if parent == root or not parent.is_relative_to(root):
            break
        marker = parent / ".git"
        try:
            info = marker.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return True
        try:
            if not _empty_git_placeholder(root, parent, marker, info):
                return True
        except (OSError, subprocess.SubprocessError, ValueError):
            return True
    return False


def check_write(policy, path, *, gitdir=None):
    # The general .git read rule is replaced only for the typed Git effects below.
    rules = [(Path(p), v) for p, v in policy.items() if p.startswith("/") and Path(p) != gitdir]
    parents = [(len(p.parts), v) for p, v in rules if path.is_relative_to(p)]
    if max(parents, default=(0, "deny"))[1] != "write" or any(
        p.is_relative_to(path) and v != "write" for p, v in rules
    ):
        invalid(f"Task targets or a restricted grant deny writes to {path}")


@contextmanager
def directory(root, path, *, exclusive=False):
    """Create missing components beneath pinned real directories, never following symlinks."""
    fd = os.open(root, os.O_NOFOLLOW | os.O_DIRECTORY)
    current = root
    try:
        for part in path.relative_to(root).parts:
            if os.readlink(f"/proc/self/fd/{fd}") != str(current):
                invalid("Project directory moved during worktree preparation")
            current = current / part
            try:
                child = os.open(part, os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=fd)
            except FileNotFoundError:
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                except FileExistsError:
                    if exclusive and current == path:
                        invalid("Worktree destination already exists")
                child = os.open(part, os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=fd)
            else:
                if exclusive and current == path:
                    os.close(child)
                    invalid("Worktree destination already exists")
            os.close(fd)
            fd = child
        if os.readlink(f"/proc/self/fd/{fd}") != str(path):
            invalid("Project directory moved during worktree preparation")
        yield fd
    finally:
        os.close(fd)


@dataclass(frozen=True)
class WorktreeAdd:
    dest: Path
    start: str
    branch: str | None
    checkout: bool
    argv: tuple[str, ...]

    @classmethod
    def parse(cls, root, argv, policy):
        if argv[:3] != ["git", "worktree", "add"]:
            invalid("The Git review grant permits only git worktree add")
        options = iter(argv[3:])
        branch = None
        detached = False
        checkout = None
        for flag in options:
            if flag == "--":
                positions = list(options)
                break
            if not flag.startswith("-"):
                positions = [flag, *options]
                break
            if flag == "--detach" and not detached and branch is None:
                detached = True
            elif flag == "-b" and not detached and branch is None:
                branch = next(options, "")
                # Git refs have further rules (including packed/existing refs), enforced by Git.
                if (
                    not branch
                    or branch.startswith("-")
                    or branch in {"HEAD", "@"}
                    or any(
                        not part or part.startswith(".") or part.endswith(".lock")
                        for part in branch.split("/")
                    )
                    or branch.endswith(".")
                    or ".." in branch
                    or "@{" in branch
                    or any(c in " ~^:?*[\\]{}" or ord(c) < 32 or ord(c) == 127 for c in branch)
                ):
                    invalid("Invalid literal new Git branch name after -b")
            elif flag in {"--checkout", "--no-checkout"} and checkout is None:
                checkout = flag == "--checkout"
            else:
                invalid(f"Unsupported or conflicting worktree option: {flag}")
        else:
            positions = []
        if not detached and branch is None:
            invalid("Select --detach or -b NEW_BRANCH explicitly")
        if len(positions) != 2:
            invalid("Specify one new destination and one start commit")
        raw, start = positions
        if start != "HEAD" and not re.fullmatch(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})", start):
            invalid("Worktree start must be HEAD or a full commit SHA")
        dest = root / raw
        safe_path(root, dest)
        if ".git" in (s.lower() for s in dest.relative_to(root).parts):
            invalid("Worktree destination cannot be inside Git metadata")
        check_write(policy, dest)
        for parent in dest.parents:
            if parent.exists():
                break
            check_write(policy, parent)
        if os.path.lexists(dest):
            invalid(f"Worktree destination already exists: {dest}")
        meta = root / ".git"
        admin = meta / "worktrees"
        safe_path(root, admin / dest.name)
        if os.path.lexists(admin / dest.name):
            invalid(f"Git worktree registration already exists for {dest.name}")
        safe_path(root, meta / "HEAD")
        if os.path.lexists(meta / "commondir") or not (meta / "HEAD").is_file():
            invalid("Worktree creation requires a primary Git checkout")
        plan = cls(dest, start, branch, checkout is not False, tuple(argv))
        for ref in plan.ref_paths(meta):
            safe_path(root, ref)
            if os.path.lexists(ref):
                invalid(f"New branch ref or reflog already exists: {ref.relative_to(meta)}")
            check_write(policy, ref.parent, gitdir=meta)
        return plan

    def ref_paths(self, meta):
        return (
            [meta / prefix / self.branch for prefix in ("refs/heads", "logs/refs/heads")]
            if self.branch
            else []
        )

    async def execute(self, root, policy, run, refresh):
        from .git_registration import register_worktree

        return await register_worktree(self, root, policy, run, refresh)
