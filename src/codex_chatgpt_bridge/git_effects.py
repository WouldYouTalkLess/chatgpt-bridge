"""Project local metadata into an offline repository and publish validated effects."""

import hashlib
import os
import re
import stat
import tempfile
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

from .git_compat import RefCreation
from .git_operation import SAFE_GIT, broker_rules, validate_https
from .git_transaction import NativeGitTransaction
from .reviewed_git import OID, config_snapshot, git_lock, publish_ref, validate_branch
from .task_worktree import invalid, safe_path

REMOTE_KEY = re.compile(r"remote\.([A-Za-z0-9_][A-Za-z0-9_-]{0,79})\.(url|pushurl|fetch)")
IDENTITY = {"user.name", "user.email"}


def config_scope(args, identity):
    if "config_keys" not in args:
        return (identity,) if identity else ()
    keys = args["config_keys"]
    if (
        not isinstance(keys, list)
        or not 1 <= len(keys) <= 32
        or not all(isinstance(k, str) and (k in IDENTITY or REMOTE_KEY.fullmatch(k)) for k in keys)
        or len(set(keys)) != len(keys)
        or identity
        and identity not in keys
    ):
        invalid("Declare distinct local identity or remote url, pushurl and fetch config_keys")
    return tuple(sorted(keys))


def declared_ref(args):
    if "create_ref" not in args:
        return None
    effect = args["create_ref"]
    if not isinstance(effect, dict) or set(effect) != {"name", "target"}:
        invalid("create_ref requires a full local ref name and its target commit")
    name, target = effect["name"], effect["target"]
    match = isinstance(name, str) and re.fullmatch(r"refs/(heads|tags)/(.+)", name)
    if not match or not isinstance(target, str) or not OID.fullmatch(target):
        invalid("create_ref requires a full local branch or tag ref and a full target commit ID")
    return RefCreation(match[1], match[2], target)


def check_values(key, values):
    for value in values:
        if value is None or len(value) > 4096 or not value.isprintable():
            invalid("Unsupported repository config value for " + key)
        if key in IDENTITY:
            if not value.strip() or len(value) > 320 or any(c in value for c in "<>"):
                invalid("Invalid Git commit identity")
            continue
        match = REMOTE_KEY.fullmatch(key)
        if match[2] in {"url", "pushurl"}:
            validate_https(value)
        elif value != f"+refs/heads/*:refs/remotes/{match[1]}/*":
            invalid("Fetch refspec must track branches under the same remote name")


def file_manifest(root):
    """Fingerprint ordinary files in the private, template-free projection only."""
    result = {}
    total = 0
    if root.resolve(strict=True) != root:
        invalid("Projected repository moved")
    for p in root.rglob("*"):
        info = p.lstat()
        if stat.S_ISDIR(info.st_mode):
            continue
        total += info.st_size
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or len(result) >= 8192
            or total > 16 * 1024 * 1024
        ):
            invalid("Unexpected file type or size in projected Git metadata")
        result[str(p.relative_to(root))] = hashlib.sha256(p.read_bytes()).digest()
    return result


def project_refs(view, refs):
    packed = bytearray()
    for row in refs.splitlines():
        obj, name, sym = row.decode().split(" ")
        path = view / name
        if not OID.fullmatch(obj) or not name.startswith("refs/"):
            invalid("Unsupported ref in metadata projection")
        safe_path(view, path)
        if sym:
            if not sym.startswith("refs/"):
                invalid("Unsupported symbolic ref target")
            safe_path(view, view / sym)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("ref: " + sym + "\n")
        else:
            packed.extend(f"{obj} {name}\n".encode())
    (view / "packed-refs").write_bytes(packed)


@dataclass(frozen=True)
class MetadataSnapshot:
    files: dict[str, bytes]
    config: dict[str, list[str | None]]

    def validated_delta(self, result, plan):
        keys = {
            k
            for k in self.config.keys() | result.config.keys()
            if self.config.get(k) != result.config.get(k)
        }
        if keys - set(plan.config_keys):
            invalid("Native configuration effects exceed the reviewed config_keys")
        changed = {
            p
            for p in self.files.keys() | result.files.keys()
            if self.files.get(p) != result.files.get(p)
        }
        permitted = {"config"} if plan.config_keys else set()
        creation = plan.ref_creation
        if creation:
            permitted.update((creation.ref, "logs/" + creation.ref))
            if (
                result.files.get(creation.ref)
                != hashlib.sha256((creation.target + "\n").encode()).digest()
            ):
                invalid("Native ref effects differ from the declared target")
        if changed - permitted:
            invalid("Native Git also changed refs or metadata outside the reviewed effects")
        return keys


async def execute_metadata(plan, policy, executable, redact, refresh):
    readonly = {k: "read" if v == "write" else v for k, v in policy.items()}
    readonly[str(plan.common)] = "read"
    run = plan.runner(readonly, executable, redact)
    real = [*SAFE_GIT, "--git-dir=" + str(plan.common), "--work-tree=" + str(plan.worktree)]
    refs_query = [*real, "for-each-ref", "--format=%(objectname) %(refname) %(symref)"]
    original, info = config_snapshot(plan.common / "config")
    if refresh() != plan or hashlib.sha256(original).hexdigest() != plan.config_hash:
        invalid("Git authorization or repository configuration changed after review")
    creation = plan.ref_creation

    async def check_tag_policy():
        if creation and creation.namespace == "tags":
            signed = await run(
                [*real, "config", "--bool", "--get", "tag.gpgSign"],
                "inspect tag signing policy",
                allowed=(0, 1),
            )
            if signed.strip() == b"true":
                invalid("Repository requires signed tags; use its local signing workflow")

    if creation:
        await check_tag_policy()
        hooks = await run(
            ["/usr/bin/git", "--git-dir=" + str(plan.common), "rev-parse", "--git-path", "hooks"],
            "inspect repository hooks",
        )
        if os.access(plan.worktree / os.fsdecode(hooks.strip()) / "reference-transaction", os.X_OK):
            invalid("Local reference-transaction hook requires the repository workflow")
        if (
            await run([*real, "cat-file", "-t", creation.target], "verify ref target")
        ).strip() != b"commit":
            invalid("A new ref must point to an existing commit")
    with tempfile.TemporaryDirectory(prefix="bridge-git-txn-", dir="/tmp") as tmp:
        temp = Path(tmp)
        view = temp / "repo"
        readonly = broker_rules(readonly, temp)
        trusted = {**readonly, str(temp): "write"}
        objects = plan.common / "objects"
        fmt = (await run([*real, "rev-parse", "--show-object-format"], "object format")).strip()
        if fmt not in {b"sha1", b"sha256"}:
            invalid("Unsupported Git object format")
        await run(
            [
                *SAFE_GIT,
                "init",
                "--bare",
                "--template=",
                "-q",
                "-b",
                plan.branch,
                "--object-format=" + fmt.decode(),
                str(view),
            ],
            "project metadata",
            trusted,
        )
        (view / "objects/info/alternates").write_text(str(objects) + "\n")
        refs = await run(refs_query, "snapshot refs")
        project_refs(view, refs)
        staged = temp / "candidate"
        staged.write_bytes(original)
        config = view / "config"

        async def edit(file, *args, allowed=(0,)):
            return await run(
                ["/usr/bin/git", "config", "--file", str(file), "--no-includes", *args],
                "inspect or stage config",
                trusted,
                cwd=temp,
                allowed=allowed,
            )

        async def entries(file):
            values = {}
            for row in (await edit(file, "--null", "--list")).split(b"\0"):
                if row:
                    key, sep, value = row.decode().partition("\n")
                    values.setdefault(key, []).append(value if sep else None)
            return values

        source = await entries(staged)
        remotes = any(REMOTE_KEY.fullmatch(k) for k in plan.config_keys)
        if remotes and any(
            os.path.lexists(p) and (not p.is_dir() or any(p.iterdir()))
            for p in (plan.common / "branches", plan.common / "remotes")
        ):
            invalid("Legacy remote files require the local Git workflow")
        # Only inert configuration is visible to the native command. Preserve unrelated
        # settings verbatim in the broker's private publication candidate.
        for key, values in source.items():
            if key in IDENTITY or remotes and REMOTE_KEY.fullmatch(key):
                check_values(key, values)
            elif remotes and key.startswith("branch.") and key.endswith((".merge", ".remote")):
                for value in values:
                    validate_branch(value)
            elif remotes and (
                key.startswith(("remote.", "url.", "include.", "includeif."))
                or key.startswith("branch.")
                and key.endswith(".pushremote")
                or key == "extensions.worktreeconfig"
            ):
                invalid("Remote configuration has additional settings outside the projection")
            else:
                continue
            for value in values:
                await edit(config, "--add", "--", key, value)

        async def snapshot():
            return MetadataSnapshot(file_manifest(view), await entries(config))

        builtins = await run(["/usr/bin/git", "--list-cmds=builtins"], "list native Git builtins")
        if plan.command[1].encode() not in builtins.splitlines():
            invalid("Metadata transactions require a native Git builtin")

        async def validate(before, result):
            keys = before.validated_delta(result, plan)
            after = result.config
            for key in sorted(keys):
                values = after.get(key, [])
                check_values(key, values)
                await edit(staged, "--unset-all", "--", key, allowed=(0, 5))
                for value in values:
                    await edit(staged, "--add", "--", key, value)
            expected = {**source, **{k: after[k] for k in keys if k in after}}
            for key in keys - after.keys():
                expected.pop(key, None)
            if await entries(staged) != expected:
                invalid("Publication candidate differs from the verified native config delta")
            return keys, config_snapshot(staged)[0]

        async def publish(effect):
            keys, candidate = effect
            with ExitStack() as stack:
                fd = os.open(plan.common, os.O_DIRECTORY | os.O_NOFOLLOW)
                stack.callback(os.close, fd)
                if os.readlink(f"/proc/self/fd/{fd}") != str(plan.common):
                    invalid("Git registration moved before publication")
                stack.enter_context(git_lock(fd, "HEAD.lock"))
                stack.enter_context(git_lock(fd, "index.lock"))
                lock = stack.enter_context(git_lock(fd, "config.lock"))
                if plan.head:
                    actual = await run([*real, "rev-parse", "--verify", "HEAD"], "verify HEAD")
                    if actual.decode().strip() != plan.head:
                        invalid("HEAD changed after review")
                if await run(refs_query, "recheck refs") != refs or refresh(locked=True) != plan:
                    invalid("Git state or authorization changed before metadata publication")
                if creation:
                    await check_tag_policy()
                    await publish_ref(
                        run,
                        temp,
                        readonly,
                        plan.common,
                        plan.worktree,
                        creation.ref,
                        None,
                        creation.target,
                        "reviewed create local ref",
                    )
                    return f"Created {creation.ref} at {creation.target}"
                if not keys:
                    return "No repository configuration changes"
                if os.fstat(lock.fileno()).st_gid != info.st_gid:
                    os.fchown(lock.fileno(), -1, info.st_gid)
                os.fchmod(lock.fileno(), stat.S_IMODE(info.st_mode))
                lock.write(candidate)
                lock.flush()
                os.fsync(lock.fileno())
                os.replace("config.lock", "config", src_dir_fd=fd, dst_dir_fd=fd)
                return "Updated repository configuration: " + ", ".join(sorted(keys))

        transaction = NativeGitTransaction(
            view, view, (objects,), snapshot, validate, publish, lambda: refresh() == plan
        )
        return await transaction.execute(
            run, [*SAFE_GIT, "--git-dir=" + str(view), *plan.command[1:]], plan.command[1]
        )
