"""Authorization and publication of reviewed changes to a registered Git worktree."""

import asyncio
import hashlib
import os
import re
import shutil
import signal
import stat
import tempfile
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

from .project_command import spawn_project_command
from .task_policy import review_project
from .task_worktree import CommandFailure, check_write, invalid, safe_path

GIT = [
    "/usr/bin/git",
    "--no-optional-locks",
    "--no-replace-objects",
    "--literal-pathspecs",
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "gc.auto=0",
    "-c",
    "maintenance.auto=false",
    "-c",
    "submodule.recurse=false",
    "-c",
    "protocol.allow=never",
]
OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
BUSY = (
    "MERGE_HEAD",
    "CHERRY_PICK_HEAD",
    "REVERT_HEAD",
    "rebase-apply",
    "rebase-merge",
    "sequencer",
    "BISECT_START",
    "index.lock",
    "HEAD.lock",
)


def validate_branch(branch):
    if (
        not isinstance(branch, str)
        or not re.fullmatch(r"[\w/-][\w./-]{0,199}", branch, re.ASCII)
        or branch.startswith(("-", "/"))
        or branch.endswith(".")
        or ".." in branch
        or any(not p or p.startswith(".") or p.endswith(".lock") for p in branch.split("/"))
    ):
        invalid("Specify a literal local branch name")


def one_line(path):
    if not path.is_file() or path.is_symlink() or path.stat().st_size > 8192:
        invalid(f"Invalid Git metadata file: {path.name}")
    return path.read_text().removesuffix("\n")


def index_bytes(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 64 * 1024 * 1024:
        invalid("Expected an existing ordinary Git index no larger than 64 MiB")
    return path.read_bytes()


@contextmanager
def git_lock(directory_fd, name):
    try:
        fd = os.open(
            name, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o666, dir_fd=directory_fd
        )
    except FileExistsError:
        invalid(f"Git is busy: {name}")
    with os.fdopen(fd, "wb") as f:
        try:
            yield f
        finally:
            with suppress(FileNotFoundError):
                if os.path.samestat(
                    os.stat(name, dir_fd=directory_fd, follow_symlinks=False), os.fstat(f.fileno())
                ):
                    os.unlink(name, dir_fd=directory_fd)


@dataclass(frozen=True)
class GitChange:
    worktree: Path
    common: Path
    admin: Path
    branch: str
    head: str
    paths: tuple
    message: str | None
    index_hash: str
    file_stats: tuple
    command: tuple = ()
    network: bool = False
    private_network: bool = False
    scope_policy: tuple = ()
    target_head: str | None = None
    affected: tuple | None = None

    @property
    def operation(self):
        return "git_" + (
            self.command[1] if self.command else "add" if self.message is None else "commit"
        )

    @classmethod
    def authorize(cls, cfg, scope, policy, args, *, locked=False):
        if (
            cfg.trust_mode != "restricted"
            or scope.get("approval_mode") != "auto_review"
            or scope["permission_level"] != "repo_edit"
            or scope["sandbox_mode"] != "workspace_write"
        ):
            invalid("Git changes require a reviewed repo_edit task")
        if (
            not isinstance(args, dict)
            or set(args)
            - {
                "worktree",
                "branch",
                "expected_head",
                "argv",
                "staged_paths",
                "justification",
                "target_head",
                "affected_paths",
            }
            or not isinstance(args.get("justification"), str)
            or not args["justification"].strip()
        ):
            invalid("Specify one Git action and justification")
        argv = args.get("argv")
        if (
            not isinstance(argv, list)
            or not 2 <= len(argv) <= 130
            or any(not isinstance(s, str) or "\0" in s for s in argv)
        ):
            invalid("Invalid Git argument list")
        if argv[0] != "git" or not re.fullmatch(r"[a-z][a-z0-9-]{0,50}", argv[1]):
            invalid("Specify one Git subcommand directly, without global overrides")
        command = ()
        if argv[:2] == ["git", "add"] and "staged_paths" not in args:
            raw = argv[3:] if argv[2:3] == ["--"] else argv[2:]
            if argv[2:3] != ["--"] and any(p.startswith("-") for p in raw):
                invalid("Use git add -- FILE ... for literal file names")
            message = None
        elif (
            argv[:3] == ["git", "commit", "-m"]
            and len(argv) == 4
            and argv[3].strip()
            and len(argv[3]) <= 8192
        ):
            message, raw = argv[3], args.get("staged_paths")
        else:
            if "staged_paths" in args or argv[1] in {"add", "commit"}:
                invalid("Use literal add paths or commit -m MESSAGE with exact staged_paths")
            from .git_operation import validate_command

            validate_command(argv, cfg.task_network_access)
            command, raw, message = tuple(argv), [], None
        if (
            not isinstance(raw, list)
            or not (0 if command else 1) <= len(raw) <= 128
            or not all(isinstance(s, str) and s for s in raw)
            or len(set(raw)) != len(raw)
        ):
            invalid("Specify 1 to 128 distinct literal file paths")
        cwd = Path(scope["cwd"])
        if not isinstance(args.get("worktree"), str):
            invalid("Expected the absolute worktree root")
        wt = Path(args["worktree"])
        grant = review_project(cfg, wt)
        if (
            not wt.is_absolute()
            or str(wt) != args.get("worktree")
            or wt.resolve() != wt
            or not wt.is_relative_to(cwd)
            or not grant
            or not grant.review_git_changes
            or not (grant.read and grant.write and grant.execute)
        ):
            invalid("Worktree is outside the authorized Git change grant or task cwd")
        if command:
            from .git_operation import REMOTE

            targets = [Path(t) for t in scope["target_paths"]] or [cwd]
            if not any(wt.is_relative_to(t) or t.is_relative_to(wt) for t in targets):
                invalid("Worktree is outside task targets")
            if command[1] in REMOTE and not any(wt.is_relative_to(t) for t in targets):
                invalid("Remote Git requires the task target to cover the worktree")
        base = grant.resolved_path
        common = base / ".git"
        if not common.is_dir() or common.resolve() != common:
            invalid("Git change grant must identify the primary repository root")
        if wt == base:
            admin = common
        else:
            safe_path(base, wt)
            if ".git" in wt.relative_to(base).parts:
                invalid("Worktree cannot be inside Git metadata")
            pointer = wt / ".git"
            line = one_line(pointer)
            admin = Path(line.removeprefix("gitdir: "))
            if (
                not line.startswith("gitdir: ")
                or admin.parent != common / "worktrees"
                or admin.resolve() != admin
                or one_line(admin / "gitdir") != str(pointer)
                or (admin / one_line(admin / "commondir")).resolve() != common
            ):
                invalid("Worktree is not registered back to this repository")
        for grant_path in cfg.grants:
            p = grant_path.resolved_path
            if (p.is_relative_to(common) or common.is_relative_to(p)) and not (
                grant_path.read and grant_path.write and grant_path.execute
            ):
                invalid("Restricted grant overlaps Git metadata")
        if any(
            common.is_relative_to(p.resolve()) or p.resolve().is_relative_to(common)
            for p in cfg.global_read_exclude
        ):
            invalid("Git metadata overlaps a private exclusion")
        branch = args.get("branch")
        validate_branch(branch)
        target_head = args.get("target_head")
        if target_head is not None:
            if not (
                len(command) == 3
                and command[1] in {"switch", "checkout"}
                and isinstance(target_head, str)
                and OID.fullmatch(target_head)
            ):
                invalid("target_head pins a literal switch/checkout destination branch")
            validate_branch(command[2])
            if not any(wt.is_relative_to(t) for t in targets):
                invalid("Switching branches requires a task target covering this worktree")
        if one_line(admin / "HEAD") != "ref: refs/heads/" + branch:
            invalid("Requested branch is not the current checked-out local branch")
        head = args.get("expected_head")
        if not isinstance(head, str) or not OID.fullmatch(head):
            invalid("expected_head must be the full current commit ID")
        for p in (
            common / "objects",
            common / "refs/heads" / branch,
            common / "logs/refs/heads" / branch,
            admin / "logs/HEAD",
            admin / "index",
        ):
            safe_path(base, p)
        ref = common / "refs/heads" / branch
        if ref.exists() and one_line(ref) != head:
            invalid("Branch tip differs from expected_head")
        if any(
            os.path.lexists(admin / name)
            for name in BUSY
            if not (locked and name.endswith(".lock"))
        ):
            invalid("Cannot stage or commit during another Git operation")
        affected = args.get("affected_paths")
        if affected is not None:
            if (
                not isinstance(affected, list)
                or len(affected) > 512
                or not all(isinstance(path, str) and path for path in affected)
                or len(affected) != len(set(affected))
            ):
                invalid("affected_paths must list distinct worktree-relative paths")
            if command:
                from .git_operation import asset

                for name in affected:
                    path = wt / name
                    if Path(name).is_absolute() or Path(name).as_posix() != name:
                        invalid("Expected worktree-relative affected_paths")
                    asset(path, wt, policy)
            elif set(affected) != set(raw):
                source = "the literal git add paths" if message is None else "staged_paths"
                invalid(f"affected_paths must match {source}")
        stats = []
        for name in raw:
            path = wt / name
            if Path(name).is_absolute() or Path(name).as_posix() != name or name == ".":
                invalid("Expected a worktree-relative literal file path")
            safe_path(wt, path)
            if ".git" in [p.lower() for p in Path(name).parts]:
                invalid("Protected Git metadata path")
            check_write(policy, path)
            if any(
                (par / ".git").exists()
                for par in path.parents
                if par != wt and par.is_relative_to(wt)
            ):
                invalid("Nested repositories require their own authorized worktree")
            if os.path.lexists(path):
                st = path.lstat()
                if not stat.S_ISREG(st.st_mode):
                    invalid("Stage explicit ordinary files or tracked deletions")
                stats.append((st.st_dev, st.st_ino, st.st_size, st.st_ctime_ns))
            else:
                stats.append(None)
        data = index_bytes(admin / "index")
        return cls(
            wt,
            common,
            admin,
            branch,
            head,
            tuple(raw),
            message,
            hashlib.sha256(data).hexdigest(),
            tuple(stats) if message is None else (),
            command,
            cfg.task_network_access,
            cfg.task_private_network_access,
            tuple(sorted(policy.items())) if command else (),
            target_head,
            tuple(sorted(affected)) if affected is not None else None,
        )

    async def execute(self, policy, executable, redact, refresh):
        if self.command:
            from .git_operation import execute_git

            return await execute_git(self, policy, executable, redact, refresh)
        readonly = {p: "read" if v == "write" else v for p, v in policy.items()}
        readonly[str(self.common)] = "read"
        branch_ref = "refs/heads/" + self.branch
        real = [*GIT, "--git-dir=" + str(self.admin), "--work-tree=" + str(self.worktree)]

        run = self.runner(readonly, executable, redact)

        def recheck():
            if refresh(locked=True) != self:
                invalid("Branch, index, files or authorization changed after review")

        with ExitStack() as stack:
            admin_fd = os.open(self.admin, os.O_DIRECTORY | os.O_NOFOLLOW)
            stack.callback(os.close, admin_fd)
            if os.readlink(f"/proc/self/fd/{admin_fd}") != str(self.admin):
                invalid("Git registration moved before execution")
            stack.enter_context(git_lock(admin_fd, "HEAD.lock"))
            index_lock = stack.enter_context(git_lock(admin_fd, "index.lock"))
            recheck()
            config_git = [
                "/usr/bin/git",
                "--git-dir=" + str(self.admin),
                "--work-tree=" + str(self.worktree),
            ]
            hookdir = (
                (
                    await run(
                        [*config_git, "rev-parse", "--git-path", "hooks"],
                        "inspect repository hooks",
                    )
                )
                .decode()
                .strip()
            )
            hooks = self.worktree / hookdir
            hook_names = (
                ("post-index-change",)
                if self.message is None
                else (
                    "pre-commit",
                    "prepare-commit-msg",
                    "commit-msg",
                    "post-commit",
                    "reference-transaction",
                )
            )
            if any(os.access(hooks / name, os.X_OK) for name in hook_names):
                invalid("This operation has local Git hooks; use the repository's local workflow")
            actual = (
                await run([*real, "rev-parse", "--verify", branch_ref + "^{commit}"], "verify HEAD")
            ).strip()
            if actual.decode() != self.head:
                invalid("Branch advanced after review")
            temp = Path(
                stack.enter_context(tempfile.TemporaryDirectory(prefix="bridge-git-", dir="/tmp"))
            )
            (temp / "refs").mkdir()
            (temp / "objects").mkdir()
            (temp / "HEAD").write_text(self.head + "\n")
            (temp / "index").write_bytes(index_bytes(self.admin / "index"))
            if len(self.head) == 64:
                (temp / "config").write_text(
                    "[core]\nrepositoryFormatVersion = 1\n[extensions]\nobjectFormat = sha256\n"
                )
            objects = self.common / "objects"
            rules = {**readonly, str(temp): "write", str(objects): "write"}
            for subdir in ("pack", "info"):
                if (objects / subdir).is_dir():
                    rules[str(objects / subdir)] = "read"
            # Only fixed builtins see the object store. The temporary gitdir has no
            # repository aliases, filters, hooks, remotes, or alternate signing programs.
            git = [
                "/usr/bin/env",
                "GIT_OBJECT_DIRECTORY=" + str(objects),
                "GIT_ATTR_NOSYSTEM=1",
                *GIT,
                "-c",
                "core.attributesFile=/dev/null",
                "--git-dir=" + str(temp),
                "--work-tree=" + str(self.worktree),
            ]

            async def write_tree():
                tree = (await run([*git, "write-tree"], "write tree", rules)).decode().strip()
                if not OID.fullmatch(tree):
                    invalid("Invalid staged tree object")
                return tree

            async def changed_paths(before, after):
                raw = await run(
                    [
                        *git,
                        "diff-tree",
                        "-r",
                        "--raw",
                        "-z",
                        "--no-renames",
                        "--no-ext-diff",
                        before,
                        after,
                    ],
                    "inspect tree changes",
                    rules,
                )
                items = raw.split(b"\0")
                if items.pop() != b"" or len(items) % 2:
                    invalid("Incomplete Git diff")
                for header in items[::2]:
                    modes = header.lstrip(b":").split()[:2]
                    if len(modes) != 2 or any(
                        m not in {b"000000", b"100644", b"100755"} for m in modes
                    ):
                        invalid("Only regular files and their deletions can be recorded")
                return set(items[1::2])

            declared = {os.fsencode(s) for s in self.paths}
            if self.message is None:
                ignore = await run(
                    [
                        *real,
                        "ls-files",
                        "-z",
                        "--others",
                        "--ignored",
                        "--exclude-standard",
                        "--",
                        *self.paths,
                    ],
                    "check ignored paths",
                )
                if ignore:
                    invalid("A selected file is ignored by this repository")
                settings = await run(
                    [
                        *real,
                        "config",
                        "-z",
                        "--get-regexp",
                        r"^core\.(autocrlf|safecrlf|eol|filemode|ignorecase)$",
                    ],
                    "read staging settings",
                    allowed=(0, 1),
                )
                for line in settings.split(b"\0"):
                    if line:
                        key, value = line.decode().split("\n", 1)
                        git += ["-c", key + "=" + value]
                attrs = ["check-attr", "-z", "--all", "--", *self.paths]
                if await run([*real, *attrs], "read repository attributes") != await run(
                    [*git, *attrs], "read staging attributes", rules
                ):
                    invalid("These files use additional repository-specific attributes")
                filters = await run(
                    [*real, "check-attr", "-z", "filter", "--", *self.paths], "check attributes"
                )
                if any(v not in {b"unspecified", b"unset"} for v in filters.split(b"\0")[2::3]):
                    invalid("A selected file requires a repository filter; stage it locally")
                before = await write_tree()
                await run([*git, "add", "--", *self.paths], "add", rules)
                if not (await changed_paths(before, await write_tree())) <= declared:
                    invalid("Staging also changes files outside the reviewed list")
                recheck()
                with (temp / "index").open("rb") as src:
                    shutil.copyfileobj(src, index_lock)
                index_lock.flush()
                os.fsync(index_lock.fileno())
                os.replace("index.lock", "index", src_dir_fd=admin_fd, dst_dir_fd=admin_fd)
                return "Staged " + str(len(self.paths)) + " file(s) on " + self.branch
            tree = await write_tree()
            if await changed_paths(self.head, tree) != declared:
                invalid("staged_paths must exactly match all changes in the current index")
            signed = await run(
                [*real, "config", "--bool", "--get", "commit.gpgsign"],
                "check signing policy",
                allowed=(0, 1),
            )
            if signed.strip() == b"true":
                invalid("Repository requests signed commits; commit with the local signer")
            ident = (
                (await run([*real, "var", "GIT_AUTHOR_IDENT"], "read repository identity"))
                .decode()
                .strip()
            )
            match = re.fullmatch(r"([^<>\n]+) <([^<>\n]+)> \d+ [+-]\d{4}", ident)
            if not match:
                invalid("Configure a Git author identity in the local repository")
            commit = (
                (
                    await run(
                        [
                            *git,
                            "-c",
                            "user.name=" + match[1],
                            "-c",
                            "user.email=" + match[2],
                            "commit-tree",
                            tree,
                            "-p",
                            self.head,
                            "-m",
                            self.message,
                        ],
                        "create commit",
                        rules,
                    )
                )
                .decode()
                .strip()
            )
            if not OID.fullmatch(commit):
                invalid("Invalid commit object")
            recheck()
            await self.update_branch(
                run, temp, readonly, commit, "commit: " + self.message.splitlines()[0]
            )
            return "Committed " + commit + " on " + self.branch

    async def update_branch(self, run, temp, readonly, commit, reason):
        branch_ref = "refs/heads/" + self.branch
        ref = self.common / branch_ref
        log = self.common / "logs" / branch_ref
        # Git's ref transaction also needs HEAD.lock even when advancing a named
        # branch. Keep the real HEAD pinned; let Git lock a private copy of HEAD
        # and use the common repository for the atomic old-OID -> new-OID update.
        transaction = temp / "ref-transaction"
        transaction.mkdir()
        (transaction / "HEAD").write_text("ref: " + branch_ref + "\n")
        (transaction / "commondir").write_text(str(self.common) + "\n")
        (transaction / "logs").symlink_to(self.admin / "logs", target_is_directory=True)
        updates = {**readonly, str(transaction): "write", str(ref.parent): "write"}
        if log.parent.is_dir():
            updates[str(log.parent)] = "write"
        headlogs = self.admin / "logs"
        if headlogs.is_dir():
            updates[str(headlogs)] = "write"
            if self.admin == self.common and (headlogs / "refs").is_dir():
                updates[str(headlogs / "refs")] = "read"
        await run(
            [
                *GIT,
                "--git-dir=" + str(transaction),
                "--work-tree=" + str(self.worktree),
                "update-ref",
                "--no-deref",
                "-m",
                reason,
                branch_ref,
                commit,
                self.head,
            ],
            "advance current branch",
            updates,
        )

    def runner(self, readonly, executable, redact):
        async def run(argv, phase, rules=readonly, *, allowed=(0,), network=False, cwd=None):
            proc = await spawn_project_command(
                cwd or self.worktree,
                rules,
                argv,
                executable,
                network,
                network and self.private_network,
                merge_stderr=False,
            )

            async def capture(stream):
                data = bytearray()
                while block := await stream.read(65536):
                    data.extend(block)
                    if len(data) > 1024 * 1024:
                        raise CommandFailure("execution", f"Git {phase} output exceeds 1 MiB")
                return bytes(data)

            readers = [asyncio.create_task(capture(s)) for s in (proc.stdout, proc.stderr)]
            try:
                stdout, stderr = await asyncio.gather(*readers)
                code = await proc.wait()
            finally:
                with suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                await asyncio.gather(*readers, return_exceptions=True)
                await proc.wait()
            if code not in allowed:
                reason = redact(stderr.decode(errors="replace").strip())[:800]
                raise CommandFailure(
                    "execution", f"Git {phase} exited {code}: {reason}", exit_code=code
                )
            return stdout

        return run
