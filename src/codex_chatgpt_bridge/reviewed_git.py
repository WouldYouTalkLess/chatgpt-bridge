"""Authorization and publication of reviewed changes to a registered Git worktree."""

import asyncio
import hashlib
import os
import re
import signal
import stat
import tempfile
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

from .git_compat import (
    RefCreation,
    StageSelection,
    add_selection,
    commit_message,
    local_identity_key,
    local_ref_creation,
)
from .project_command import spawn_project_command
from .task_policy import review_project
from .task_worktree import (
    CommandFailure,
    check_write,
    directory,
    has_nested_git_repository,
    invalid,
    safe_path,
)

GIT = [
    "/usr/bin/git",
    "--no-optional-locks",
    "--no-replace-objects",
    "--literal-pathspecs",
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    # An empty override disables both the old hook-path form and newer booleans.
    "core.fsmonitor=",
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


def index_snapshot(path, *, unborn=False):
    # A never-staged repository has no index. Missing and present indexes are
    # different review states, including when a present index happens to be empty.
    if unborn and not os.path.lexists(path):
        return None
    return index_bytes(path)


def config_snapshot(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_size > 1024 * 1024
            or info.st_nlink != 1
            or info.st_uid != os.geteuid()
        ):
            invalid("Expected an ordinary repository config no larger than 1 MiB")
        data = stream.read(1024 * 1024 + 1)
        if len(data) != info.st_size:
            invalid("Repository config changed while reading")
        return data, info


def packed_oid(common, name):
    packed = common / "packed-refs"
    if not os.path.lexists(packed):
        return None
    safe_path(common.parent, packed)
    fd = os.open(packed, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > 64 * 1024 * 1024:
            invalid("Cannot verify packed Git refs")
        expected = os.fsencode(name)
        for line in stream:
            raw, _, ref = line.rstrip(b"\n").partition(b" ")
            if ref == expected:
                value = raw.decode("ascii")
                if not OID.fullmatch(value):
                    invalid("Invalid packed Git object ID")
                return value
    return None


def require_absent_ref(common, name, *, unborn=False):
    label = "Expected an unborn branch, but the branch ref" if unborn else "The requested local ref"
    if os.path.lexists(common / name):
        invalid(label + " already exists")
    if packed_oid(common, name) is not None:
        invalid(label + " is packed")


def require_unborn_ref(common, branch):
    require_absent_ref(common, "refs/heads/" + branch, unborn=True)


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


async def publish_ref(
    run, temp, readonly, common, worktree, name, old, commit, reason, *, head_admin=None
):
    ref = common / name
    log = common / "logs" / name
    for path in (ref, log, common / "packed-refs"):
        safe_path(common.parent, path)
    # Git's ref transaction also needs HEAD.lock even when advancing a named
    # branch. Keep the real HEAD pinned; let Git lock a private copy of HEAD
    # and use the common repository for the atomic old-OID -> new-OID update.
    with ExitStack() as stack:
        if old is None:
            # Fresh repositories have no reflog directories (and a branch may
            # have a new namespace). Prepare only the reviewed ref/log parents.
            for parent in (ref.parent, log.parent):
                stack.enter_context(directory(common, parent, rollback=True))
        transaction = temp / ("ref-rollback" if commit is None else "ref-transaction")
        transaction.mkdir()
        (transaction / "HEAD").write_text(("ref: " + name if head_admin else commit or old) + "\n")
        if commit is None:
            # The caller holds the shared packed-refs lock. Only this freshly
            # created loose ref and its reflog can need removal. Let Git take
            # its additional packed-refs.lock in a private files backend.
            if packed_oid(common, name) is not None:
                invalid("Cannot roll back a packed branch")
            (transaction / "objects").symlink_to(common / "objects", target_is_directory=True)
            (transaction / "refs").mkdir()
            for prefix in ("refs/heads", "logs/refs/heads"):
                path = transaction / prefix
                path.parent.mkdir(parents=True, exist_ok=True)
                path.symlink_to(common / prefix, target_is_directory=True)
            if len(old) == 64:
                (transaction / "config").write_text(
                    "[core]\nrepositoryformatversion=1\n[extensions]\nobjectformat=sha256\n"
                )
        else:
            (transaction / "commondir").write_text(str(common) + "\n")
        updates = {**readonly, str(transaction): "write", str(ref.parent): "write"}
        if log.parent.is_dir():
            updates[str(log.parent)] = "write"
        if head_admin is not None and (head_admin / "logs").is_dir():
            headlogs = head_admin / "logs"
            (transaction / "logs").symlink_to(headlogs, target_is_directory=True)
            updates[str(headlogs)] = "write"
            if head_admin == common and (headlogs / "refs").is_dir():
                updates[str(headlogs / "refs")] = "read"
        await run(
            [
                *GIT,
                "--git-dir=" + str(transaction),
                "--work-tree=" + str(worktree),
                "update-ref",
                "--no-deref",
                "-m",
                reason,
                *(
                    ["-d", name, old]
                    if commit is None
                    else [name, commit, old or "0" * len(commit)]
                ),
            ],
            "publish reviewed ref",
            updates,
        )


@dataclass(frozen=True)
class GitChange:
    worktree: Path
    common: Path
    admin: Path
    branch: str
    head: str | None
    paths: tuple
    message: str | None
    index_hash: str | None
    file_stats: tuple
    command: tuple = ()
    network: bool = False
    private_network: bool = False
    scope_policy: tuple = ()
    target_head: str | None = None
    affected: tuple | None = None
    stage_selection: StageSelection | None = None
    ref_creation: RefCreation | None = None
    config_keys: tuple[str, ...] = ()
    config_hash: str | None = None
    argv: tuple[str, ...] = ()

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
                "syntax_mode",
                "config_keys",
                "create_ref",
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
        mode = args.get("syntax_mode", "compatible")
        if mode not in ("compatible", "strict"):
            invalid("syntax_mode must be compatible or strict")
        command = ()
        stage_selection = None
        if argv[:2] == ["git", "add"] and "staged_paths" not in args:
            raw, message = None, None
        elif argv[1] == "commit":
            message, raw = commit_message(argv, mode), args.get("staged_paths")
        else:
            if "staged_paths" in args or argv[1] in {"add", "commit"}:
                invalid("Use literal add paths or commit -m MESSAGE with exact staged_paths")
            from .git_operation import validate_command

            validate_command(argv, cfg.task_network_access)
            command, raw, message = tuple(argv), [], None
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
        if argv[1] == "add" and not command:
            raw, stage_selection = add_selection(argv, wt, mode, args.get("affected_paths"))
        if (
            not isinstance(raw, list)
            or not (0 if command else 1) <= len(raw) <= 128
            or not all(isinstance(s, str) and s for s in raw)
            or len(set(raw)) != len(raw)
        ):
            invalid("Specify 1 to 128 distinct literal file paths")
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
        if (
            "expected_head" not in args
            or head is not None
            and (not isinstance(head, str) or not OID.fullmatch(head))
        ):
            invalid("expected_head must be the full current commit ID or explicit null")
        identity = local_identity_key(argv, mode) if command else None
        from .git_effects import config_scope, declared_ref

        keys = config_scope(args, identity)
        creation = declared_ref(args) or (local_ref_creation(argv, head, mode) if command else None)
        metadata = bool(keys or creation)
        if command and command[1] == "pull" and mode == "strict":
            invalid("Pull requires compatible syntax mode")
        if metadata:
            if not command or mode != "compatible" or command[1] in {*REMOTE, "worktree"}:
                invalid("Metadata effects require a compatible native Git transaction")
            if keys and creation:
                invalid("Publish configuration or a new ref in one atomic transaction")
            if admin != common or not any(wt.is_relative_to(t) for t in targets):
                invalid("Repository metadata changes require the entire primary worktree")
            if args.get("affected_paths") not in (None, []):
                invalid("A metadata transaction cannot also publish worktree files")
        if command and mode == "compatible" and not metadata:
            from .git_operation import ADMIN, readonly_argv

            if (
                command[1] in ADMIN
                and not readonly_argv(command)
                and command[:3] != ("git", "worktree", "add")
            ):
                invalid(
                    "Git operation has effects outside the supported reviewed compatibility scope; "
                    "declare config_keys for repository configuration changes"
                )
        config_hash = None
        if metadata:
            safe_path(base, common / "config")
            config_hash = hashlib.sha256(config_snapshot(common / "config")[0]).hexdigest()
        if head is None and (command and not keys or admin != common):
            invalid("An unborn branch supports only reviewed add or commit and local configuration")
        if creation is not None:
            validate_branch(creation.name)
            if creation.name == "HEAD":
                invalid("Use an unambiguous new local ref name")
            if len(creation.target) != len(head):
                invalid("Use the repository object format for the new ref target")
            for path in (common / creation.ref, common / "logs" / creation.ref):
                safe_path(base, path)
            require_absent_ref(common, creation.ref)
        for p in (
            common / "objects",
            common / "refs/heads" / branch,
            common / "logs/refs/heads" / branch,
            admin / "logs/HEAD",
            admin / "index",
        ):
            safe_path(base, p)
        ref = common / "refs/heads" / branch
        if head is None:
            require_unborn_ref(common, branch)
        elif (
            one_line(ref) if ref.exists() else packed_oid(common, "refs/heads/" + branch)
        ) != head:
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
                from .git_operation import REMOTE, asset, readonly_argv
                from .git_transaction import verify_affected_paths

                if readonly_argv(command) or command[1] in REMOTE - {"pull"}:
                    verify_affected_paths(affected, ())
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
            if has_nested_git_repository(wt, path):
                invalid("Nested repositories require their own authorized worktree")
            if os.path.lexists(path):
                st = path.lstat()
                if not stat.S_ISREG(st.st_mode):
                    invalid("Stage explicit ordinary files or tracked deletions")
                stats.append((st.st_dev, st.st_ino, st.st_size, st.st_ctime_ns))
            else:
                stats.append(None)
        data = index_snapshot(admin / "index", unborn=head is None)
        if message is not None and data is None:
            invalid("First commit requires an existing staged index")
        return cls(
            wt,
            common,
            admin,
            branch,
            head,
            tuple(raw),
            message,
            hashlib.sha256(data).hexdigest() if data is not None else None,
            tuple(stats) if message is None else (),
            command,
            cfg.task_network_access,
            cfg.task_private_network_access,
            tuple(sorted(policy.items())) if command else (),
            target_head,
            tuple(sorted(affected)) if affected is not None else None,
            stage_selection,
            creation,
            keys,
            config_hash,
            tuple(argv),
        )

    async def execute(self, policy, executable, redact, refresh):
        if self.config_keys or self.ref_creation:
            from .git_effects import execute_metadata

            return await execute_metadata(self, policy, executable, redact, refresh)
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
            if self.head is None:
                refs = await run(
                    [*real, "for-each-ref", "--format=%(refname)", branch_ref], "verify unborn HEAD"
                )
                if branch_ref.encode() in refs.splitlines():
                    invalid("Branch advanced after review")
                object_format = (
                    (await run([*real, "rev-parse", "--show-object-format"], "read object format"))
                    .decode()
                    .strip()
                )
                if object_format not in {"sha1", "sha256"}:
                    invalid("Unsupported Git object format")
            else:
                actual = (
                    await run(
                        [*real, "rev-parse", "--verify", branch_ref + "^{commit}"], "verify HEAD"
                    )
                ).strip()
                if actual.decode() != self.head:
                    invalid("Branch advanced after review")
                object_format = "sha256" if len(self.head) == 64 else "sha1"
            temp = Path(
                stack.enter_context(
                    tempfile.TemporaryDirectory(prefix="bridge-git-txn-", dir="/tmp")
                )
            )
            from .git_operation import broker_rules, transfer
            from .git_transaction import NativeGitTransaction, verify_affected_paths

            readonly = broker_rules(readonly, temp)
            view = temp / "view"
            view.mkdir()
            (view / "refs").mkdir()
            (view / "objects").mkdir()
            (view / "HEAD").write_text((self.head or "ref: " + branch_ref) + "\n")
            data = index_snapshot(self.admin / "index", unborn=self.head is None)
            if data is not None:
                (view / "index").write_bytes(data)
            if object_format == "sha256":
                (view / "config").write_text(
                    "[core]\nrepositoryFormatVersion = 1\n[extensions]\nobjectFormat = sha256\n"
                )
            objects = self.common / "objects"
            (view / "objects/info").mkdir()
            (view / "objects/info/alternates").write_text(str(objects) + "\n")
            rules = {**readonly, str(temp): "write"}
            object_directory = view / "objects"
            # The native command writes its objects and index in this private gitdir.
            git = [
                "/usr/bin/env",
                "GIT_OBJECT_DIRECTORY=" + str(object_directory),
                "GIT_ATTR_NOSYSTEM=1",
                *GIT,
                "-c",
                "core.attributesFile=/dev/null",
                "--git-dir=" + str(view),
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

            async def check_stage_selection():
                selection = self.stage_selection
                if selection is None:
                    return
                operands = list(selection.operands)
                tracked = await run(
                    [
                        *real,
                        "diff",
                        "--name-only",
                        "-z",
                        "--no-renames",
                        "--no-ext-diff",
                        "--",
                        *operands,
                    ],
                    "resolve reviewed tracked selection",
                )
                paths = {p for p in tracked.split(b"\0") if p}
                if not selection.tracked_only:
                    untracked = await run(
                        [
                            *real,
                            "ls-files",
                            "--others",
                            "--exclude-standard",
                            "-z",
                            "--",
                            *operands,
                        ],
                        "resolve reviewed untracked selection",
                    )
                    paths.update(p for p in untracked.split(b"\0") if p)
                if paths != declared:
                    invalid("Native staging effects do not match the reviewed affected_paths")

            if self.message is None:
                await check_stage_selection()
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
            else:
                initial_tree = await write_tree()
                parent_tree = (
                    self.head
                    or (
                        await run(
                            [*git, "hash-object", "-t", "tree", "-w", "--", "/dev/null"],
                            "empty parent tree",
                            rules,
                        )
                    )
                    .decode()
                    .strip()
                )
                if await changed_paths(parent_tree, initial_tree) != declared:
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
                git.extend(["-c", "user.name=" + match[1], "-c", "user.email=" + match[2]])

            async def snapshot():
                tree = await write_tree()
                head = (
                    (
                        await run(
                            [*git, "rev-parse", "--verify", "-q", "HEAD"],
                            "snapshot HEAD",
                            rules,
                            allowed=(0, 1),
                        )
                    )
                    .decode()
                    .strip()
                )
                return tree, head or None

            async def validate(before, after):
                tree, tip = after
                if before[1] != self.head:
                    invalid("Projected HEAD differs from the reviewed branch")
                if self.message is None:
                    changed = await changed_paths(before[0], tree)
                    if (
                        tip != self.head
                        or not changed <= declared
                        or (self.stage_selection and changed != declared)
                    ):
                        invalid("Staging also changes files outside the reviewed list")
                    verify_affected_paths(self.affected, map(os.fsdecode, changed))
                    await check_stage_selection()
                    return tree, tip, len(changed)
                else:
                    record = (
                        await run(
                            [*git, "show", "-s", "--format=%T%n%P", tip],
                            "verify commit tree and parents",
                            rules,
                        )
                    ).splitlines()
                    if (
                        not OID.fullmatch(tip)
                        or before[0] != tree
                        or record != [tree.encode(), (self.head or "").encode()]
                    ):
                        invalid("Native commit differs from the reviewed index or parent")
                return tree, tip, 0

            async def publish(effect):
                tree, tip, count = effect
                importer = temp / "importer"
                await run(
                    [
                        *GIT,
                        "init",
                        "--bare",
                        "--template=",
                        "--object-format=" + object_format,
                        str(importer),
                    ],
                    "init importer",
                    rules,
                )
                await transfer(
                    run,
                    git,
                    [*GIT, "--git-dir=" + str(importer)],
                    objects,
                    [tree if self.message is None else tip],
                    temp,
                    rules,
                    local=True,
                )
                recheck()
                if self.message is None:
                    index_lock.write(index_bytes(view / "index"))
                    index_lock.flush()
                    os.fsync(index_lock.fileno())
                    os.replace("index.lock", "index", src_dir_fd=admin_fd, dst_dir_fd=admin_fd)
                    return "Staged " + str(count) + " file(s) on " + self.branch
                await self.update_branch(
                    run, temp, readonly, tip, "commit: " + self.message.splitlines()[0]
                )
                return "Committed " + tip + " on " + self.branch

            reads = {
                path: access
                for path, access in readonly.items()
                if access == "deny"
                or path == "glob_scan_max_depth"
                or path.startswith("/")
                and Path(path).is_relative_to(self.worktree)
            }
            if readonly.get(":root") == "read" or any(
                path.startswith("/")
                and self.worktree.is_relative_to(Path(path))
                and access == "read"
                for path, access in readonly.items()
            ):
                reads[str(self.worktree)] = "read"
            transaction = NativeGitTransaction(
                view,
                view,
                (objects,),
                snapshot,
                validate,
                publish,
                lambda: refresh(locked=True) == self,
                reads,
            )
            return await transaction.execute(run, [*git, *self.argv[1:]], self.argv[1])

    async def update_branch(self, run, temp, readonly, commit, reason):
        await publish_ref(
            run,
            temp,
            readonly,
            self.common,
            self.worktree,
            "refs/heads/" + self.branch,
            self.head,
            commit,
            reason,
            head_admin=self.admin,
        )

    def runner(self, readonly, executable, redact):
        return git_runner(self.worktree, readonly, executable, redact, self.private_network)


def git_runner(worktree, readonly, executable, redact, private_network=False):
    async def run(argv, phase, rules=readonly, *, allowed=(0,), network=False, cwd=None):
        proc = await spawn_project_command(
            cwd or worktree,
            rules,
            argv,
            executable,
            network,
            network and private_network,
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
