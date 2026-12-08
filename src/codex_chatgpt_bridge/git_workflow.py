"""Durable private Git integration across reviewed turns.

Each approved step works on a disposable copy of the last accepted candidate.
Only a completed, separately reviewed result can reach the actual checkout.
"""

import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from .git_checkout import rename_entry
from .git_compat import commit_message
from .git_operation import REF_FORMAT, GitProjection, asset, check_workflow, oid
from .git_transaction import NativeGitTransaction, verify_affected_paths
from .reviewed_git import BUSY, OID, GitChange, config_snapshot
from .task_policy import review_project
from .task_store import TaskError, canonical
from .task_worktree import CommandFailure, invalid, safe_path

WORKFLOWS = {"merge", "rebase", "cherry-pick"}
ID = re.compile(r"[A-Za-z0-9_-]{1,96}")
OPEN = {"pending", "ready"}
STATE_FILES = set(BUSY) - {"index.lock", "HEAD.lock", "BISECT_START"}
TRANSIENT = {
    "ORIG_HEAD",
    "MERGE_HEAD",
    "MERGE_MSG",
    "MERGE_MODE",
    "AUTO_MERGE",
    "COMMIT_EDITMSG",
    "SQUASH_MSG",
    "CHERRY_PICK_HEAD",
    "REBASE_HEAD",
    "REVERT_HEAD",
}


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def real_fingerprint(plan):
    paths = (plan.worktree, plan.common, plan.admin)
    identities = [(str(p), p.stat().st_dev, p.stat().st_ino) for p in paths]
    config = hashlib.sha256(config_snapshot(plan.common / "config")[0]).hexdigest()
    local = plan.admin / "config.worktree"
    worktree_config = (
        hashlib.sha256(config_snapshot(local)[0]).hexdigest() if local.exists() else None
    )
    return fingerprint((asdict(plan), identities, config, worktree_config))


def manifest(root):
    """An integrity seal for ordinary files and directories in a private projection."""
    if not root.is_dir() or root.resolve(strict=True) != root:
        invalid("Invalid private Git transaction directory")
    files = {}

    def walk_error(exc):
        raise exc

    for directory, dirs, names in os.walk(root, onerror=walk_error, followlinks=False):
        for name in (*dirs, *names):
            p = Path(directory) / name
            info = p.lstat()
            rel = p.relative_to(root).as_posix()
            if stat.S_ISDIR(info.st_mode):
                files[rel] = [info.st_mode, None]
            elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                with p.open("rb") as stream:
                    files[rel] = [info.st_mode, hashlib.file_digest(stream, "sha256").hexdigest()]
            else:
                invalid("Git transaction contains an indirect or special file")
    return files


def changed(before, after):
    return {p for p in before.keys() | after.keys() if before.get(p) != after.get(p)}


def index_entries(raw):
    entries = {}
    for entry in raw.split(b"\0"):
        if not entry:
            continue
        header, sep, name = entry.partition(b"\t")
        values = header.split()
        if (
            not sep
            or len(values) != 3
            or values[0] not in {b"100644", b"100755"}
            or not OID.fullmatch(values[1].decode("ascii"))
            or values[2] not in {b"0", b"1", b"2", b"3"}
        ):
            invalid("Unsupported Git index entry in integration transaction")
        entries.setdefault(os.fsdecode(name), []).append(header.decode("ascii"))
    return entries


@dataclass(frozen=True)
class Snapshot:
    head_ref: str
    tip: str
    refs: str
    index: dict
    files: dict
    pending: tuple
    dirty: bool

    @property
    def conflicts(self):
        return sorted(p for p, rows in self.index.items() if any(r[-1] != "0" for r in rows))

    @property
    def tree(self):
        return {
            p.removeprefix("tree/"): value
            for p, value in self.files.items()
            if p.startswith("tree/") and value[1] is not None
        }

    @property
    def ready(self):
        return not (self.pending or self.conflicts or self.dirty)

    @property
    def seal(self):
        return fingerprint(self.files)

    def effects(self, after):
        return changed(self.tree, after.tree) | changed(self.index, after.index)


async def snapshot(ws):
    pending = tuple(sorted(n for n in STATE_FILES if (ws.meta / n).exists()))
    if any((ws.meta / n).exists() for n in ("index.lock", "HEAD.lock", "BISECT_START")):
        invalid("Unexpected Git lock or operation in private transaction")
    ref = (await ws.git("symbolic-ref", "-q", "HEAD", allowed=(0, 1))).decode().strip()
    tip = oid(await ws.git("rev-parse", "--verify", "HEAD^{commit}"))
    refs = (await ws.git("for-each-ref", REF_FORMAT)).decode()
    index = index_entries(await ws.git("ls-files", "--stage", "-z"))
    dirty = bool(
        await ws.git("diff", "--name-only", "-z", "--no-ext-diff")
        or await ws.git("diff", "--cached", "--name-only", "-z", "--no-ext-diff", "HEAD")
        or await ws.git("ls-files", "--others", "-z")
    )
    return Snapshot(ref, tip, refs, index, manifest(ws.view), pending, dirty)


def validate_snapshot(base, before, after, workflow, branch, worktree, policy):
    if after.head_ref not in ({branch, ""} if workflow == "rebase" else {branch}):
        invalid("Git transaction changed the checked-out branch")
    if after.ready and after.head_ref != branch:
        invalid("Completed integration must restore the original branch")

    def others(refs):
        return {r for r in refs.splitlines() if r.split(" ")[1] != branch}

    if others(base["refs"]) != others(after.refs):
        invalid("Git transaction changed refs outside the reviewed branch")
    pending = {
        "merge": {"MERGE_HEAD"},
        "rebase": {"rebase-merge", "rebase-apply", "CHERRY_PICK_HEAD"},
        "cherry-pick": {"CHERRY_PICK_HEAD", "sequencer"},
    }[workflow]
    if set(after.pending) - pending:
        invalid("Unsupported Git integration state")
    fixed = ("admin/config", "admin/objects/info/alternates")
    if any(before.files.get(name) != after.files.get(name) for name in fixed):
        invalid("Git transaction changed repository configuration or object sources")
    for path in changed(before.files, after.files):
        if not path.startswith("admin/"):
            continue
        name = path.removeprefix("admin/")
        if (
            name in {"HEAD", "index", "packed-refs", "refs", "logs", "objects", *TRANSIENT}
            or name == branch
            or name == "logs/HEAD"
            or name == "logs/" + branch
            or name.startswith("objects/")
            or name in {str(p) for p in Path(branch).parents if str(p) != "."}
            or name in {str(p) for p in Path("logs/" + branch).parents if str(p) != "."}
            or name.startswith(("rebase-merge/", "rebase-apply/", "sequencer/"))
            or name in {"rebase-merge", "rebase-apply", "sequencer"}
        ):
            continue
        invalid("Git transaction changed unsupported repository metadata: " + name)
    effects = before.effects(after)
    for path in effects:
        asset(worktree / path, worktree, policy)
    # Check directory-only effects as well, even when they contain no files.
    for name in changed(before.files, after.files):
        if name.startswith("tree/"):
            asset(worktree / name.removeprefix("tree/"), worktree, policy)
    return effects


def start_targets(argv):
    if len(argv) < 3 or argv[0] != "git" or argv[1] not in WORKFLOWS:
        invalid("Start a durable transaction with native git merge, rebase or cherry-pick")
    verb = argv[1]
    options = {
        "merge": {"--no-ff", "--ff", "--ff-only", "--no-commit", "--no-edit"},
        "rebase": {
            "--no-autostash",
            "--reapply-cherry-picks",
            "--keep-empty",
            "--no-rebase-merges",
            "--onto",
        },
        "cherry-pick": {"--no-commit", "-n", "-x", "--no-edit"},
    }[verb]
    targets = []
    words = iter(argv[2:])
    for word in words:
        if OID.fullmatch(word):
            targets.append(word)
        elif word in options:
            if word == "--onto":
                target = next(words, "")
                if not OID.fullmatch(target):
                    invalid("Pin --onto to a full commit ID")
                targets.append(target)
        elif verb == "merge" and word in {"-m", "--message"}:
            if not next(words, "").strip():
                invalid("Specify a nonempty merge message")
        elif verb == "merge" and word.startswith("--message=") and word[10:].strip():
            continue
        elif verb == "cherry-pick" and word in {"-m", "--mainline"}:
            parent = next(words, "")
            if not parent.isascii() or not parent.isdigit() or int(parent) < 1:
                invalid("Specify a positive cherry-pick mainline parent")
        else:
            invalid("Durable Git integration requires pinned commits and noninteractive options")
    if (
        not targets
        or verb == "merge"
        and len(targets) != 1
        or verb == "rebase"
        and len(targets) != (2 if "--onto" in argv else 1)
    ):
        invalid("Specify full commit IDs for the integration")
    return targets


def step_kind(argv, workflow, state):
    if len(argv) == 2 and argv[0] == "apply_patch" and argv[1].startswith("*** Begin Patch"):
        return "patch"
    if argv[:2] in (["git", "add"], ["git", "rm"]) and argv[2:3] == ["--"] and len(argv) > 3:
        return "paths"
    if (
        argv[:2] in (["git", "checkout"], ["git", "restore"])
        and argv[2:3] in (["--ours"], ["--theirs"])
        and argv[3:4] == ["--"]
        and len(argv) > 4
    ):
        return "paths"
    if argv[:2] == ["git", workflow] and argv[2:] in (
        ["--continue"],
        ["--skip"],
        ["--abort"],
    ):
        return "abort" if argv[-1] == "--abort" else "continue"
    if argv[:2] == ["git", "commit"] and (
        workflow == "merge" or workflow == "cherry-pick" and not state["pending"]
    ):
        commit_message(argv, "compatible")
        return "commit"
    invalid("Use native add/rm, ours/theirs, commit, continue/skip/abort or a private apply_patch")


class GitWorkflowStore:
    """Store session-owned candidates with atomic replacement and a publication fence."""

    def __init__(self, root):
        self.root = Path(root).absolute()

    def directory(self, session, transaction):
        if not isinstance(transaction, str) or not ID.fullmatch(transaction):
            invalid("Use a literal transaction_id of at most 96 characters")
        return self.root / fingerprint([session, transaction])

    def record(self, session, transaction):
        folder = self.directory(session, transaction)
        if not (folder / "current").exists():
            return None
        if folder.resolve() != folder or (folder / "current").resolve() != folder / "current":
            invalid("Invalid private Git transaction storage")
        path = folder / "current/record.json"
        if path.is_symlink():
            invalid("Invalid private Git transaction record")
        data = json.loads(path.read_text())
        if data["session"] != session or data["transaction_id"] != transaction:
            invalid("Git transaction is unavailable in this session")
        return data

    @contextmanager
    def lock(self, session, transaction, *, create=False):
        folder = self.directory(session, transaction)
        if create:
            self.root.mkdir(mode=0o700, exist_ok=True, parents=True)
        for p in (self.root, folder):
            if create and p == folder:
                p.mkdir(mode=0o700, exist_ok=True)
            if not p.is_dir() or p.resolve() != p:
                invalid("Git transaction is unavailable")
            info = p.stat()
            if info.st_uid != os.geteuid() or info.st_mode & 0o077:
                invalid("Git transaction storage must be private")
        fd = os.open(folder / "lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                invalid("Another Git transaction step is still running")
            yield folder
        finally:
            os.close(fd)

    def save(self, folder, record, view=None):
        with tempfile.TemporaryDirectory(
            prefix=".stage-", dir=folder, ignore_cleanup_errors=True
        ) as name:
            stage = Path(name) / "current"
            stage.mkdir()
            if view is not None:
                shutil.copytree(view, stage / "view")
                if fingerprint(manifest(stage / "view")) != record["seal"]:
                    invalid("Durable candidate differs from the validated Git result")
            with (stage / "record.json").open("w") as f:
                f.write(canonical(record))
                f.flush()
                os.fsync(f.fileno())
            parent = os.open(folder, os.O_DIRECTORY | os.O_NOFOLLOW)
            source = os.open(stage.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                rename_entry(
                    source, "current", parent, "current", exchange=(folder / "current").exists()
                )
                os.fsync(parent)
            finally:
                os.close(source)
                os.close(parent)

    @staticmethod
    def public(record, folder):
        state = record["state"]
        if state in OPEN and (folder / "publishing").exists():
            state = "publication_unconfirmed"
        return {
            "transaction_id": record["transaction_id"],
            "revision": record["revision"],
            "state": state,
            "worktree": record["base_args"]["worktree"],
            "branch": record["base_args"]["branch"],
            "expected_head": record["base_args"]["expected_head"],
            "candidate_head": record["tip"],
            "conflicts": record["conflicts"],
            "pending": record["pending"],
            "affected_paths": record["affected_paths"],
            "native_exit_code": record.get("native_exit_code", 0),
            **({"retry_safe": False} if state == "publication_unconfirmed" else {}),
        }

    @staticmethod
    def check_access(cfg, scope, record):
        root = Path(record["base_args"]["worktree"])
        grant = review_project(cfg, root)
        if (
            cfg.trust_mode != "restricted"
            or scope.get("approval_mode") != "auto_review"
            or scope["permission_level"] != "repo_edit"
            or scope["sandbox_mode"] != "workspace_write"
            or not root.is_relative_to(Path(scope["cwd"]))
            or not grant
            or not (grant.read and grant.write and grant.execute and grant.review_git_changes)
        ):
            invalid("Git transaction is outside the current reviewed project scope")
        return root

    def inspect(self, cfg, scope, policy, session, args):
        if set(args) - {"transaction_id", "path"}:
            invalid("Invalid Git transaction inspection")
        key = args.get("transaction_id")
        with self.lock(session, key) as folder:
            record = self.record(session, key)
            if not record:
                invalid("Git transaction is unavailable in this session")
            root = self.check_access(cfg, scope, record)
            result = self.public(record, folder)
            if "path" in args:
                if result["state"] not in OPEN:
                    invalid("Candidate files are available only while the transaction is open")
                name = args["path"]
                validate_paths(root, policy, [name])
                tree = folder / "current/view/tree"
                target = tree / name
                safe_path(tree, target)
                seal = manifest(folder / "current/view")
                if fingerprint(seal) != record["seal"]:
                    invalid("Stored Git candidate has changed")
                if not target.is_file() or target.stat().st_size > 512 * 1024:
                    invalid("Expected a candidate text file of at most 512 KiB")
                result.update(path=name, content=target.read_text(encoding="utf-8"))
            return result

    def authorize(self, cfg, scope, policy, session, args, *, locked=False):
        fields = {
            "transaction_id",
            "transaction_action",
            "revision",
            "worktree",
            "branch",
            "expected_head",
            "argv",
            "affected_paths",
            "justification",
        }
        if (
            set(args) - fields
            or not {"worktree", "branch", "expected_head", "transaction_id", "transaction_action"}
            <= args.keys()
            or not isinstance(args.get("justification"), str)
            or not args["justification"].strip()
        ):
            invalid("Specify a durable Git transaction action and justification")
        key, action = args.get("transaction_id"), args.get("transaction_action")
        record = self.record(session, key)
        argv = args.get("argv", [])
        if (
            not isinstance(argv, list)
            or len(argv) > 130
            or not all(isinstance(a, str) and "\0" not in a for a in argv)
        ):
            invalid("Invalid durable Git argv")
        if action == "start":
            if record is not None or "revision" in args:
                invalid("Transaction already exists; inspect its current revision")
            start_targets(argv)
            original = {
                k: args[k] for k in ("worktree", "branch", "expected_head", "argv", "justification")
            }
            base = GitChange.authorize(cfg, scope, policy, original, locked=locked)
            if base.head is None:
                invalid("A durable integration requires a committed branch")
            kind = "start"
            base_fingerprint = real_fingerprint(base)
        else:
            if not record or record["state"] not in OPEN:
                invalid("Git transaction is not open in this session")
            self.check_access(cfg, scope, record)
            if type(args.get("revision")) is not int or args["revision"] != record["revision"]:
                invalid("Git transaction revision changed; inspect it before another step")
            original = record["base_args"]
            if any(args.get(k) != original[k] for k in ("worktree", "branch", "expected_head")):
                invalid("Git transaction project, branch or original HEAD differs")
            if action == "discard":
                if argv or "affected_paths" in args:
                    invalid("Discard uses no Git argv or file effects")
                base = None
                base_fingerprint = None
                kind = "discard"
            else:
                base = GitChange.authorize(cfg, scope, policy, original, locked=locked)
                base_fingerprint = real_fingerprint(base)
                if base_fingerprint != record["base_fingerprint"]:
                    invalid(
                        "Original Git state or authorization changed since the transaction started"
                    )
                if action == "step" and record["state"] == "pending":
                    kind = step_kind(argv, original["argv"][1], record)
                elif action == "publish" and record["state"] == "ready" and not argv:
                    kind = "publish"
                else:
                    invalid("Git transaction action is incompatible with its current state")
        root = Path(original["worktree"])
        affected = args.get("affected_paths")
        if affected is not None:
            validate_paths(root, policy, affected)
        if kind == "patch" and not affected:
            invalid("Private patches require their exact affected_paths")
        if kind == "publish" and (affected is None or sorted(affected) != record["affected_paths"]):
            invalid("Publish must declare the candidate's exact affected_paths")
        if kind == "paths":
            validate_paths(root, policy, argv[argv.index("--") + 1 :])
        return GitWorkflowAction(
            self,
            session,
            key,
            action,
            kind,
            dict(args),
            base,
            base_fingerprint,
            record["revision"] if record else 0,
            original,
        )


def validate_paths(root, policy, paths):
    if (
        not isinstance(paths, list)
        or len(paths) > 512
        or not all(
            isinstance(p, str)
            and p
            and not Path(p).is_absolute()
            and Path(p).as_posix() == p
            and p != "."
            and "\0" not in p
            for p in paths
        )
        or len(set(paths)) != len(paths)
    ):
        invalid("Specify distinct literal worktree-relative paths")
    for name in paths:
        asset(root / name, root, policy)


@dataclass(frozen=True)
class GitWorkflowAction:
    store: GitWorkflowStore
    session: str
    transaction_id: str
    action: str
    kind: str
    args: dict
    base: GitChange | None
    base_fingerprint: str | None
    revision: int
    original: dict

    @property
    def command(self):
        return tuple(self.args.get("argv", ()))

    @property
    def operation(self):
        return "git_transaction_" + self.action

    @property
    def worktree(self):
        return Path(self.original["worktree"])

    async def execute(self, policy, executable, redact, refresh):
        with self.store.lock(
            self.session, self.transaction_id, create=self.kind == "start"
        ) as folder:
            if refresh() != self:
                invalid("Git transaction changed after review")
            if (folder / "publishing").exists():
                invalid("Git publication outcome is unconfirmed; inspect before any retry")
            record = self.store.record(self.session, self.transaction_id)
            if self.kind == "discard":
                result = {
                    **record,
                    "state": "aborted",
                    "revision": self.revision + 1,
                    "tip": record["base_args"]["expected_head"],
                    "conflicts": [],
                    "pending": [],
                    "affected_paths": [],
                    "native_exit_code": 0,
                }
                self.store.save(folder, result)
                return canonical(self.store.public(result, folder))
            with tempfile.TemporaryDirectory(prefix="bridge-git-txn-", dir="/tmp") as name:
                ws = await GitProjection.open(self.base, policy, executable, redact, Path(name))
                workflow = self.original["argv"][1]
                await check_workflow(self.base, ws.run, workflow, False, ws.real)
                if self.kind == "commit" or workflow == "merge" and self.kind == "continue":
                    await check_workflow(self.base, ws.run, "commit", False, ws.real)
                branch = "refs/heads/" + self.base.branch
                if self.kind == "start":
                    refs, _, version = await ws.initialize()
                    for target in start_targets(list(self.command)):
                        if (await ws.git("cat-file", "-t", target)).strip() != b"commit":
                            invalid("Integration targets must be existing commits")
                    before = await snapshot(ws)
                    if (
                        before.head_ref != branch
                        or before.tip != self.base.head
                        or not before.ready
                    ):
                        invalid("Projected base differs from the original clean branch")
                    record = {
                        "session": self.session,
                        "transaction_id": self.transaction_id,
                        "revision": 0,
                        "base_args": self.original,
                        "base_fingerprint": self.base_fingerprint,
                        "refs": refs.decode(),
                        "baseline_tree": before.tree,
                        "baseline_index": before.index,
                        "options": ws.options,
                        "index_version": version,
                    }
                else:
                    if ws.options != record["options"]:
                        invalid("Original checkout settings changed")
                    source = folder / "current/view"
                    saved = manifest(source)
                    if fingerprint(saved) != record["seal"]:
                        invalid("Stored Git candidate has changed")
                    shutil.copytree(source, ws.view)
                    if manifest(ws.view) != saved:
                        invalid("Copied Git candidate differs from its accepted snapshot")
                    before = await snapshot(ws)
                    if changed(saved, before.files) - {"admin/index"}:
                        invalid(
                            "Reading the candidate changed repository data outside index caches"
                        )
                if self.kind == "publish":
                    return await self.publish(ws, before, record, folder, refresh)

                async def validate(previous, after):
                    effects = validate_snapshot(
                        record, previous, after, workflow, branch, self.base.worktree, policy
                    )
                    verify_affected_paths(self.args.get("affected_paths"), effects)
                    if self.kind == "paths" and "affected_paths" not in self.args:
                        declared = set(self.command[self.command.index("--") + 1 :])
                        if effects - declared:
                            invalid("Broad staging requires its exact affected_paths")
                    if self.kind == "patch" and previous.index != after.index:
                        invalid("Private file edits cannot change Git metadata")
                    if self.kind == "abort" and (
                        not after.ready
                        or after.tip != self.base.head
                        or after.tree != record["baseline_tree"]
                        or after.index != record["baseline_index"]
                    ):
                        invalid("Native abort did not restore the original candidate")
                    if native_failure and (
                        not (after.pending or after.conflicts)
                        or previous.tip == after.tip
                        and previous.pending == after.pending
                        and previous.index == after.index
                        and previous.tree == after.tree
                    ):
                        raise native_failure[0]
                    return after

                async def save(after):
                    state = (
                        "aborted" if self.kind == "abort" else "ready" if after.ready else "pending"
                    )
                    paths = changed(record["baseline_index"], after.index)
                    if state == "pending":
                        paths |= changed(record["baseline_tree"], after.tree)
                    result = {
                        **record,
                        "state": state,
                        "revision": self.revision + 1,
                        "tip": after.tip,
                        "conflicts": after.conflicts,
                        "pending": list(after.pending),
                        "affected_paths": sorted(paths),
                        "seal": after.seal,
                        "native_exit_code": 1 if native_failure else 0,
                    }
                    self.store.save(folder, result, ws.view if state in OPEN else None)
                    return canonical(self.store.public(result, folder))

                native_failure = []

                async def run(argv, phase, rules, *, cwd, network):
                    try:
                        await ws.run(argv, phase, rules, cwd=cwd, network=False)
                    except CommandFailure as exc:
                        if (
                            self.kind not in {"start", "continue"}
                            or exc.details.get("exit_code") != 1
                        ):
                            raise
                        native_failure.append(exc)

                # File patches have only the checkout mount; the Git administration
                # directory is accessible solely to the isolated native Git command.
                view = ws.tree if self.kind == "patch" else ws.view
                argv = (
                    list(self.command)
                    if self.kind == "patch"
                    else [
                        "/usr/bin/env",
                        "GIT_EDITOR=/usr/bin/true",
                        "GIT_MERGE_AUTOEDIT=no",
                        *ws.shadow,
                        *self.command[1:],
                    ]
                )
                transaction = NativeGitTransaction(
                    view,
                    ws.tree,
                    () if self.kind == "patch" else (self.base.common / "objects",),
                    lambda: snapshot(ws),
                    validate,
                    save,
                    lambda: refresh() == self,
                )
                return await transaction.execute(run, argv, self.kind)

    async def publish(self, ws, before, record, folder, refresh):
        branch = "refs/heads/" + self.base.branch
        if not before.ready or before.head_ref != branch or before.tip != record["tip"]:
            invalid("Git transaction is not a clean completed branch")
        if self.original["argv"][1] == "merge":
            target = start_targets(self.original["argv"])[0]
            if before.tip not in {self.base.head, target}:
                if "--ff-only" in self.original["argv"]:
                    invalid("Fast-forward-only merge produced a new merge commit")
                parents = (await ws.git("show", "-s", "--format=%P", before.tip)).decode().split()
                if parents != [self.base.head, target]:
                    invalid("Native merge parents differ from the reviewed commits")
            else:
                if before.tip == target != self.base.head and "--no-ff" in self.original["argv"]:
                    invalid("No-fast-forward merge did not produce a merge commit")
                ancestor, descendant = (
                    (target, self.base.head)
                    if before.tip == self.base.head
                    else (self.base.head, target)
                )
                await ws.git("merge-base", "--is-ancestor", ancestor, descendant)
        tree = oid(await ws.git("rev-parse", before.tip + "^{tree}"))
        final_plan = replace(self.base, affected=tuple(sorted(self.args["affected_paths"])))
        ws.plan = final_plan
        effect = (branch, before.tip, tree, tree, record["index_version"])

        async def validate(old, new):
            if old != new:
                invalid("Candidate changed before publication")
            return effect

        def refresh_base(*, locked=False):
            current = refresh(locked=locked)
            if current != self:
                invalid("Git transaction authorization changed during publication")
            return final_plan

        def fence():
            # A crash after this fence never causes an automatic replay of publication.
            refresh_base(locked=True)
            fd = os.open(
                folder / "publishing", os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600
            )
            with os.fdopen(fd, "w") as stream:
                stream.write(before.tip + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            dfd = os.open(folder, os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)

        async def publish_effect(candidate):
            if before.tip == self.base.head and not final_plan.affected:
                if refresh() != self:
                    invalid("Git state changed before no-op publication")
                result = {**record, "state": "published", "revision": self.revision + 1}
                self.store.save(folder, result)
                return canonical(self.store.public(result, folder))
            try:
                await ws.publish(candidate, refresh_base, before_write=fence)
                tip = oid(
                    await ws.run(
                        [*ws.real, "rev-parse", "--verify", "HEAD"], "verify published HEAD"
                    )
                )
                if tip != before.tip:
                    invalid("Published Git branch differs from the reviewed result")
                await ws.run(
                    [*ws.real, "diff", "--cached", "--quiet", "--no-ext-diff", "HEAD"],
                    "verify published index",
                )
                if final_plan.affected:
                    await ws.run(
                        [*ws.real, "diff", "--quiet", "--no-ext-diff", "--", *final_plan.affected],
                        "verify published files",
                    )
                result = {**record, "state": "published", "revision": self.revision + 1}
                self.store.save(folder, result)
                with suppress(OSError):
                    (folder / "publishing").unlink()
            except (TaskError, OSError) as exc:
                if not (folder / "publishing").exists():
                    raise
                raise CommandFailure(
                    "verification",
                    "Git publication outcome unconfirmed; inspect the real checkout",
                    publication_outcome="unconfirmed",
                    retry_safe=False,
                ) from exc
            return canonical(self.store.public(result, folder))

        async def prepare():
            return None

        # The original native operations were separately reviewed, and this final
        # action reviews the complete effect set before invoking the shared publisher.
        transaction = NativeGitTransaction(
            ws.view,
            ws.tree,
            (self.base.common / "objects",),
            lambda: snapshot(ws),
            validate,
            publish_effect,
            lambda: refresh() == self,
        )
        return await transaction.apply(prepare)
