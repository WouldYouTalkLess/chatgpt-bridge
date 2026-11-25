"""The single Git metadata operation available through the official review gate."""

import os
import re
from contextlib import contextmanager, suppress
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
        plan = cls(dest, start, branch, checkout is not False)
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
        meta = root / ".git"
        admin = meta / "worktrees"
        # The no-checkout phase runs fixed Git builtins. Checkout filters never receive
        # write access to shared worktree registrations or branch/reflog namespaces.
        readonly = {p: ("read" if v == "write" else v) for p, v in policy.items()}
        git = [
            "/usr/bin/git",
            "--no-replace-objects",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "branch.autoSetupMerge=false",
            "-c",
            "submodule.recurse=false",
        ]
        if self.start != "HEAD":
            kind = await run(dict(readonly), [*git, "cat-file", "-t", self.start], "verify commit")
            if kind.strip() != "commit":
                raise CommandFailure(
                    "execution",
                    f"Git object {self.start} is {kind.strip()}, expected commit",
                    phase="verify commit",
                )
        register = dict(policy)
        for path in [admin, *(p.parent for p in self.ref_paths(meta))]:
            with directory(root, path):
                register[str(path)] = "write"
        mode = ["-b", self.branch] if self.branch else ["--detach"]
        with directory(root, self.dest, exclusive=True) as fd:
            try:
                await run(
                    register,
                    [
                        *git,
                        "worktree",
                        "add",
                        *mode,
                        "--no-checkout",
                        "--",
                        str(self.dest),
                        self.start,
                    ],
                    "worktree add",
                )
            except BaseException:
                with suppress(OSError):
                    if os.path.samestat(os.fstat(fd), self.dest.lstat()):
                        self.dest.rmdir()  # Only the empty destination created by this request.
                raise
            if self.checkout:
                if refresh() != policy:
                    invalid("Task permissions changed before checkout; the worktree was registered")
                pointer = self.dest / ".git"
                safe_path(root, pointer)
                line = pointer.read_text().rstrip("\n")
                linked = Path(line.removeprefix("gitdir: "))
                if not line.startswith("gitdir: ") or linked.parent != admin:
                    invalid("Unexpected Git registration after worktree add")
                safe_path(root, linked / "gitdir")
                if (linked / "gitdir").read_text().rstrip("\n") != str(pointer):
                    invalid("Git registration does not point back to the new worktree")
                checkout = {
                    **readonly,
                    str(linked): "write",
                    str(self.dest): "write",
                    str(pointer): "read",
                }
                await run(
                    checkout,
                    [*git, "-C", str(self.dest), "read-tree", "--reset", "-u", "HEAD"],
                    "checkout of registered worktree",
                )
        return True, f"Created worktree {self.dest} ({self.branch or 'detached'}, {self.start})"
