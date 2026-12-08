"""Validate and publish a new linked checkout produced inside the Git transaction."""

import hashlib
import os
import shutil
import stat
import tempfile
from contextlib import ExitStack
from pathlib import Path

from .git_checkout import checkout_options
from .git_checkout import rename_entry as rename_new
from .git_operation import SAFE_GIT, broker_rules
from .git_transaction import NativeGitTransaction, verify_affected_paths
from .reviewed_git import OID, git_lock, publish_ref
from .task_worktree import check_write, directory, invalid, safe_path


def manifest(root):
    files = {}
    if not root.exists():
        return files
    if root.resolve(strict=True) != root:
        invalid("Indirect worktree transaction directory")
    for file in root.rglob("*"):
        mode = file.lstat().st_mode
        if stat.S_ISDIR(mode):
            continue
        if not stat.S_ISREG(mode):
            invalid("New worktrees may publish ordinary files only")
        with file.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").digest()
        files[file.relative_to(root)] = (mode, digest)
    return files


async def register_worktree(change, root, policy, run, refresh):
    common = root / ".git"
    objects = common / "objects"
    safe_path(root, objects)
    readonly = {p: ("read" if v == "write" else v) for p, v in policy.items()}
    real = [*SAFE_GIT, "--git-dir=" + str(common)]
    kind = await run(readonly, [*real, "cat-file", "-t", change.start], "verify commit")
    if kind.strip() != "commit":
        invalid("The worktree start must resolve to a commit")
    target = (
        await run(readonly, [*real, "rev-parse", "--verify", change.start], "pin commit")
    ).strip()
    if not OID.fullmatch(target) or target != change.pinned_start:
        invalid("Worktree start differs from the reviewed commit")
    branch = "refs/heads/" + change.branch if change.branch else None
    with tempfile.TemporaryDirectory(prefix="bridge-git-txn-", dir="/tmp") as tmp:
        view = Path(tmp)
        repo = view / "admin"
        dest = view / "trees" / change.dest.name
        dest.parent.mkdir()
        registration = repo / "worktrees" / dest.name
        real_registration = common / "worktrees" / dest.name
        readonly = broker_rules(readonly, view)
        prep = {**readonly, str(view): "write"}
        await run(
            prep,
            [
                *SAFE_GIT,
                "init",
                "--bare",
                "--template=",
                "-q",
                "--object-format=" + ("sha256" if len(target) == 64 else "sha1"),
                str(repo),
            ],
            "prepare isolated worktree",
        )
        (repo / "objects/info/alternates").write_text(str(objects) + "\n")
        (repo / "HEAD").write_text(target + "\n")
        log_policy = (
            await run(
                readonly,
                [*real, "config", "--default", "true", "--get", "core.logAllRefUpdates"],
                "inspect reflog policy",
            )
        ).strip()
        if log_policy.lower() not in {
            "true",
            "false",
            "always",
            "yes",
            "no",
            "on",
            "off",
            "0",
            "1",
        }:
            invalid("Unsupported local reflog policy")

        async def setting(key, default):
            return await run(
                readonly,
                [
                    "/usr/bin/git",
                    "--git-dir=" + str(common),
                    "config",
                    "--default",
                    default,
                    "--get",
                    key,
                ],
                "read checkout setting",
            )

        options = await checkout_options(setting, common) if change.checkout else []

        async def check_hooks():
            raw = await run(
                readonly,
                ["/usr/bin/git", "--git-dir=" + str(common), "rev-parse", "--git-path", "hooks"],
                "inspect worktree hooks",
            )
            hooks = Path(raw.rstrip("\n"))
            names = []
            if change.checkout:
                names.extend(("post-checkout", "post-index-change"))
            if branch:
                names.append("reference-transaction")
            if any(
                os.access(base / hooks / name, os.X_OK) for base in (root, dest) for name in names
            ):
                invalid(
                    "Worktree creation has a local Git hook; use the repository's local workflow"
                )

        native = [
            *SAFE_GIT,
            "-c",
            "core.logAllRefUpdates=" + log_policy,
            *options,
            "--git-dir=" + str(repo),
            *change.argv[1:-2],
            str(dest),
            change.start,
        ]

        async def snapshot():
            return manifest(view)

        async def validate(before, after):
            if any(after.get(path) != value for path, value in before.items()):
                invalid("Worktree registration changed existing repository metadata")
            registered_files = {"HEAD", "gitdir", "commondir", "logs/HEAD"}
            if change.checkout:
                registered_files.update({"index", "ORIG_HEAD"})
            files = set()
            for path in after.keys() - before.keys():
                location = view / path
                if location.is_relative_to(dest):
                    rel = location.relative_to(dest)
                    if rel != Path(".git"):
                        if ".git" in (p.lower() for p in rel.parts) or not change.checkout:
                            invalid("Unexpected metadata or file in projected checkout")
                        safe_path(root, change.dest / rel)
                        check_write(policy, change.dest / rel)
                        files.add(str((change.dest / rel).relative_to(root)))
                elif location.is_relative_to(registration):
                    if str(location.relative_to(registration)) not in registered_files:
                        invalid("Unexpected worktree registration file")
                elif not branch or path not in {
                    Path("admin") / branch,
                    Path("admin/logs") / branch,
                }:
                    invalid("Worktree creation changed an unrelated Git ref or file")
            verify_affected_paths(change.affected_paths, files)
            expected_head = "ref: " + branch if branch else target
            if (
                (registration / "HEAD").read_text().strip() != expected_head
                or (registration / "commondir").read_text().strip() != "../.."
                or (registration / "gitdir").read_text().strip() != str(dest / ".git")
                or (dest / ".git").read_text().strip() != "gitdir: " + str(registration)
                or (registration / "ORIG_HEAD").exists()
                and (registration / "ORIG_HEAD").read_text().strip() != target
                or branch
                and (repo / branch).read_text().strip() != target
            ):
                invalid("Projected worktree is not registered at the reviewed commit")
            if change.checkout:
                names = sorted(str((root / name).relative_to(change.dest)) for name in files)
                for offset in range(0, len(names), 32):
                    batch = names[offset : offset + 32]
                    attrs = await run(
                        prep,
                        [
                            *SAFE_GIT,
                            *options,
                            "-C",
                            str(dest),
                            "check-attr",
                            "-z",
                            "filter",
                            "--",
                            *batch,
                        ],
                        "verify checkout filters",
                    )
                    rows = attrs.split("\0")
                    if (
                        rows.pop()
                        or rows[::3] != batch
                        or any(v not in ("unspecified", "unset") for v in rows[2::3])
                    ):
                        invalid("Checkout filter requires the repository's local workflow")
                await run(
                    prep,
                    [
                        *SAFE_GIT,
                        *options,
                        "-C",
                        str(dest),
                        "diff-index",
                        "--cached",
                        "--quiet",
                        target,
                    ],
                    "verify checkout index",
                )
                await run(
                    prep,
                    [*SAFE_GIT, *options, "-C", str(dest), "diff-files", "--quiet"],
                    "verify checkout files",
                )
            return after

        async def native_run(argv, phase, rules, *, cwd=None, network=False):
            return await run(rules, argv, phase, cwd=cwd)

        async def install(candidate):
            with ExitStack() as stack:
                # Prepare both directories on their destination filesystems. The
                # checkout becomes visible only after its registration is ready.
                dest_fd = stack.enter_context(directory(root, change.dest.parent, rollback=True))
                reg_fd = stack.enter_context(
                    directory(root, real_registration.parent, rollback=True)
                )
                staged = []
                for parent_fd, source in ((reg_fd, registration), (dest_fd, dest)):
                    parent = Path(f"/proc/self/fd/{parent_fd}")
                    staging = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=parent)))
                    stage_fd = os.open(staging, os.O_DIRECTORY | os.O_NOFOLLOW)
                    stack.callback(os.close, stage_fd)
                    candidate_dir = staging / "candidate"
                    shutil.copytree(source, candidate_dir)
                    if manifest(candidate_dir.resolve()) != {
                        (view / name).relative_to(source): value
                        for name, value in candidate.items()
                        if (view / name).is_relative_to(source)
                    }:
                        invalid("Staged worktree differs from the verified native result")
                    if source == registration:
                        (candidate_dir / "gitdir").write_text(str(change.dest / ".git") + "\n")
                    else:
                        (candidate_dir / ".git").write_text(
                            "gitdir: " + str(real_registration) + "\n"
                        )
                    staged.append((stage_fd, parent_fd, source.name))
                await check_hooks()
                if change.checkout and await checkout_options(setting, common) != options:
                    invalid("Checkout settings changed before publication")
                if manifest(view) != candidate or refresh() != policy:
                    invalid("Worktree candidate or grant changed before publication")
                if (
                    await run(
                        readonly, [*real, "rev-parse", "--verify", change.start], "recheck start"
                    )
                ).strip() != target:
                    invalid("Worktree start advanced during review")
                # No user checkout is visible until every other publish step succeeds.
                # The ref CAS also protects rollback against a concurrent branch advance.
                if branch:
                    common_fd = stack.enter_context(directory(root, common))
                    stack.enter_context(git_lock(common_fd, "packed-refs.lock"))
                ref_created = False
                reg_placed = False
                reg_stage, reg_parent, reg_name = staged[0]
                try:
                    if branch:
                        await publish_ref(
                            native_run,
                            view,
                            readonly,
                            common,
                            root,
                            branch,
                            None,
                            target,
                            "worktree add: " + change.start,
                        )
                        ref_created = True
                    rename_new(reg_stage, "candidate", reg_parent, reg_name)
                    reg_placed = True
                    dest_stage, dest_parent, dest_name = staged[1]
                    rename_new(dest_stage, "candidate", dest_parent, dest_name)
                except BaseException:
                    if reg_placed:
                        # The checkout was never published. Roll back only our registration.
                        rename_new(reg_parent, reg_name, reg_stage, "candidate")
                    if ref_created:
                        await publish_ref(
                            native_run,
                            view,
                            readonly,
                            common,
                            root,
                            branch,
                            target,
                            None,
                            "rollback failed worktree add",
                        )
                    raise
            return f"Created worktree {change.dest} ({change.branch or 'detached'}, {target})"

        transaction = NativeGitTransaction(
            view, view, (objects,), snapshot, validate, install, lambda: refresh() == policy
        )
        return True, await transaction.execute(native_run, native, "worktree add")
