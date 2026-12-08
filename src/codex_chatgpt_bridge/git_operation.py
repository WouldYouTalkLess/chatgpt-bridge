"""Run reviewed Git in a disposable checkout and publish only scoped Git effects."""

import asyncio
import os
import re
import stat
import tempfile
import uuid
from contextlib import ExitStack
from pathlib import Path
from urllib.parse import urlsplit

from .git_transaction import NativeGitTransaction
from .reviewed_git import BUSY, GIT, OID, git_lock, index_bytes
from .task_worktree import check_write, directory, has_nested_git_repository, invalid, safe_path

READ = frozenset(
    [
        "status",
        "diff",
        "log",
        "show",
        "rev-parse",
        "rev-list",
        "ls-files",
        "ls-tree",
        "show-ref",
        "cat-file",
        "merge-base",
        "describe",
        "blame",
        "grep",
        "check-attr",
        "check-ignore",
        "name-rev",
        "shortlog",
        "diff-tree",
        "diff-files",
        "diff-index",
        "for-each-ref",
        "count-objects",
        "verify-commit",
    ]
)
REMOTE = {"push", "fetch", "ls-remote", "pull"}
# Operations whose effects cannot be represented by a worktree, index and current
# branch transaction. They may still be submitted to the reviewer.
ADMIN = {
    "gc",
    "maintenance",
    "prune",
    "repack",
    "pack-refs",
    "config",
    "worktree",
    "submodule",
    "init",
    "clone",
    "remote",
    "reflog",
    "replace",
    "notes",
    "bundle",
    "credential",
    "credential-store",
    "credential-cache",
    "daemon",
    "clean",
    "svn",
    "send-email",
    "send-pack",
    "receive-pack",
    "upload-pack",
}
REF = re.compile(r"refs/(?:heads|tags)/[A-Za-z0-9_][A-Za-z0-9._/-]*")
SAFE_GIT = [
    *GIT,
    "--no-pager",
    "-c",
    "core.attributesFile=/dev/null",
    "-c",
    "core.excludesFile=/dev/null",
    "-c",
    "advice.detachedHead=false",
]


def readonly_argv(argv):
    if not isinstance(argv, (list, tuple)) or len(argv) < 2 or argv[0] != "git":
        return False
    if argv[1] in READ:
        return True
    if tuple(argv[1:3]) in {
        ("config", "--get"),
        ("config", "--get-all"),
        ("config", "--get-regexp"),
        ("remote", "get-url"),
    }:
        return True
    if tuple(argv[1:4]) in {
        ("config", "--local", "--get"),
        ("config", "--local", "--get-all"),
        ("config", "--local", "--get-regexp"),
    }:
        return True
    return tuple(argv[1:]) in {
        ("branch",),
        ("branch", "--list"),
        ("branch", "-v"),
        ("branch", "--show-current"),
        ("tag",),
        ("tag", "--list"),
        ("worktree", "list"),
        ("worktree", "list", "--porcelain"),
        ("remote",),
        ("remote", "-v"),
        ("--version",),
        ("var", "GIT_AUTHOR_IDENT"),
        ("var", "GIT_COMMITTER_IDENT"),
    }


def direct_git(argv, policy):
    """Resolve literal Git commands on the ordinary project/job entry points."""
    if Path(argv[0]).name != "git":
        return None
    parts = list(argv[1:])
    options = []
    while parts:
        option = parts[0]
        if option in {"--no-optional-locks", "--no-pager", "--literal-pathspecs"}:
            options.append(parts.pop(0))
        elif len(parts) >= 2 and (
            option == "-C" or option == "-c" and parts[1] == "core.attributesFile=/dev/null"
        ):
            options.extend(parts[:2])
            del parts[:2]
        else:
            break
    if not readonly_argv(["git", *parts]):
        invalid("Git mutations and remote operations require bridge_project.reviewed_git")
    # Even an inspection subcommand can have output-file flags or external helpers.
    # The direct route has no writable mounts, transport protocols or network.
    return [*GIT, "--no-pager", *options, *parts], {
        k: "read" if v == "write" else v for k, v in policy.items()
    }


def validate_https(url):
    u = urlsplit(url)
    if (
        u.scheme != "https"
        or not u.hostname
        or u.username is not None
        or u.password is not None
        or u.query
        or u.fragment
        or not u.path.strip("/")
        or any(c.isspace() or ord(c) < 32 or c == chr(92) for c in url)
    ):
        invalid("Specify a credential-free HTTPS repository URL")


def validate_command(argv, network):
    if argv[1] not in REMOTE:
        return
    if not network:
        invalid("Remote Git requires the task network grant")
    if argv[1] == "pull":
        if len(argv) != 5 or argv[2] not in {"--ff-only", "--no-rebase", "--rebase"}:
            invalid("Pull requires an explicit integration mode, HTTPS URL and full branch ref")
        if not argv[-1].startswith("refs/heads/"):
            invalid("Pull requires a full remote branch ref")
    elif len(argv) != 4:
        invalid("Remote Git requires one explicit HTTPS URL and one ref")
    url, ref = argv[-2:]
    validate_https(url)
    if argv[1] == "push":
        if not ref.startswith("HEAD:refs/heads/"):
            invalid("Push requires HEAD:refs/heads/NAME")
        ref = ref[5:]
    if (
        not REF.fullmatch(ref)
        or ".." in ref
        or ref.endswith(".")
        or any(not p or p.startswith(".") or p.endswith(".lock") for p in ref.split("/"))
    ):
        invalid("Specify one explicit full remote ref")


def oid(data):
    value = data.decode("ascii").strip()
    if not OID.fullmatch(value):
        invalid("Expected a full Git object ID")
    return value


def asset(path, root, policy):
    safe_path(root, path)
    if ".git" in (p.lower() for p in path.relative_to(root).parts):
        invalid("Protected Git metadata in worktree changes")
    check_write(policy, path)
    if has_nested_git_repository(root, path):
        invalid("A nested repository is outside this worktree transaction")


def visible_untracked(root, data, policy):
    denied = [Path(k) for k, v in policy.items() if k.startswith("/") and v == "deny"]
    return any(
        not any((root / os.fsdecode(name)).is_relative_to(p) for p in denied)
        for name in data.split(b"\0")
        if name
    )


async def check_workflow(plan, run, verb, ff, real):
    # Ask Git without the broker's hooksPath override to respect local workflows.
    query = ["/usr/bin/git", "--git-dir=" + str(plan.admin), "--work-tree=" + str(plan.worktree)]
    hookdir = (
        (await run([*query, "rev-parse", "--git-path", "hooks"], "locate hooks")).decode().strip()
    )
    hooks = plan.worktree / hookdir
    names = {"reference-transaction", "post-index-change"}
    names.update(
        {
            "merge": {"post-merge", "pre-merge-commit"},
            "rebase": {"pre-rebase", "post-rewrite"},
            "push": {"pre-push"},
            "checkout": {"post-checkout"},
            "switch": {"post-checkout"},
            "cherry-pick": {"prepare-commit-msg", "post-commit"},
            "revert": {"prepare-commit-msg", "post-commit"},
        }.get(verb, set())
    )
    if any(os.access(hooks / name, os.X_OK) for name in names):
        invalid("This operation has a local Git hook; its execution requires the local workflow")
    if verb not in REMOTE and not ff:
        signed = await run(
            [*real, "config", "--bool", "--get", "commit.gpgsign"],
            "inspect signing policy",
            allowed=(0, 1),
        )
        if signed.strip() == b"true":
            invalid("Repository requires its local commit signer")
    if verb == "merge":
        verify = await run(
            [*real, "config", "--bool", "--get", "merge.verifySignatures"],
            "inspect merge policy",
            allowed=(0, 1),
        )
        if verify.strip() == b"true":
            invalid("Repository requires local signature verification")
    if verb not in REMOTE:
        flags = await run([*real, "ls-files", "-v", "-z"], "inspect index flags")
        if any(row[:1] != b"H" for row in flags.split(b"\0") if row):
            invalid("A sparse, unmerged or assume-unchanged index requires its local workflow")
        if (await run([*real, "rev-parse", "--shared-index-path"], "inspect split index")).strip():
            invalid("A split Git index requires its local workflow")


def broker_rules(policy, tmp):
    """Carve out this invocation's private directory for fixed publication helpers."""
    rules = dict(policy)
    if rules.pop("/tmp/bridge-git-txn-*", None) == "deny":
        for sibling in tmp.parent.glob("bridge-git-txn-*"):
            if sibling != tmp and sibling.is_dir() and not sibling.is_symlink():
                rules[str(sibling)] = "deny"
    return rules


def with_input(path, argv, output=None):
    # fd 0 of the broker guard carries liveness. Give the fixed Git child its
    # own input and (for binary packs) a bounded-lifetime file outside its gitdir.
    redirect = """import os, sys
source, dest, program, *args = sys.argv[1:]
os.dup2(os.open(source, os.O_RDONLY | os.O_NOFOLLOW), 0)
if dest:
    os.dup2(os.open(dest, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600), 1)
os.execv(program, [program, *args])
"""
    return ["/usr/bin/python3", "-I", "-c", redirect, str(path), str(output or ""), *argv]


async def transfer(run, src, dst, objects, roots, control, rules, *, local=False):
    revisions = control / "revisions"
    revisions.write_text("".join(value + "\n" for value in sorted(set(roots))))
    packfile = control / "transfer.pack"
    args = [*src, "pack-objects", "--revs", "--stdout", *(["--local"] if local else [])]
    await run(with_input(revisions, args, packfile), "pack approved objects", rules)
    importer = with_input(packfile, [*dst, "unpack-objects", "--strict"])
    await run(
        ["/usr/bin/env", "GIT_OBJECT_DIRECTORY=" + str(objects), *importer],
        "import verified objects",
        {**rules, str(objects): "write"},
    )


async def transport(run, repo, verb, url, ref):
    transport = [
        "/usr/bin/env",
        "GIT_ALLOW_PROTOCOL=https",
        # Loopback inside the command is a separate network namespace. Use
        # the managed proxy for all destinations, including private remotes.
        "NO_PROXY=",
        "no_proxy=",
        *SAFE_GIT,
        "--git-dir=" + str(repo),
        "-c",
        "protocol.https.allow=always",
        "-c",
        "http.followRedirects=false",
        "-c",
        "credential.helper=",
        "-c",
        "fetch.writeCommitGraph=false",
    ]
    extra = ["--no-tags", "--no-recurse-submodules"] if verb == "fetch" else []
    isolated = {":minimal": "read", str(repo): "write", "/etc/ssl/certs": "read"}
    return await run([*transport, verb, *extra, url, ref], verb, isolated, network=True, cwd=repo)


async def remote_git(plan, run, real, readonly, refresh, redact):
    verb, url, ref = plan.command[1:]
    with tempfile.TemporaryDirectory(prefix="bridge-git-txn-", dir="/tmp") as name:
        tmp = Path(name)
        repo, control = tmp / "remote", tmp / "control"
        control.mkdir()
        rules = {**broker_rules(readonly, tmp), str(tmp): "write"}
        fmt = ["--object-format=sha256"] if len(plan.head) == 64 else []
        await run(
            [*SAFE_GIT, "init", "--bare", "-q", "-b", plan.branch, *fmt, str(repo)],
            "init remote transaction",
            rules,
        )
        git = [*SAFE_GIT, "--git-dir=" + str(repo)]
        if verb == "push":
            # The peer only sees history reachable from the reviewed current HEAD.
            await transfer(run, real, git, repo / "objects", [plan.head], control, rules)
            await run(
                [*git, "update-ref", "refs/heads/" + plan.branch, plan.head],
                "pin push source",
                rules,
            )
        if (
            refresh() != plan
            or oid(await run([*real, "rev-parse", "HEAD"], "remote HEAD")) != plan.head
        ):
            invalid("Remote Git authorization or HEAD changed before transport")
        output = await transport(run, repo, verb, url, ref)
        if verb != "fetch":
            return redact(output.decode(errors="replace")) or f"git {verb} completed"
        fetched = oid(
            await run([*git, "rev-parse", "--verify", "FETCH_HEAD^{commit}"], "fetch result", rules)
        )
        if refresh() != plan:
            invalid("Git grant changed during fetch")
        importer = control / "import"
        await run([*SAFE_GIT, "init", "--bare", "-q", *fmt, str(importer)], "init importer", rules)
        await transfer(
            run,
            git,
            [*SAFE_GIT, "--git-dir=" + str(importer)],
            plan.common / "objects",
            [fetched],
            control,
            rules,
        )
        await run([*real, "cat-file", "-e", fetched + "^{commit}"], "verify fetched commit")
        return "Fetched " + fetched + " (use this full commit ID to merge)"


async def execute_git(plan, policy, executable, redact, refresh):
    verb, *args = plan.command[1:]
    readonly = {k: "read" if v == "write" else v for k, v in policy.items()}
    readonly[str(plan.common)] = "read"
    run = plan.runner(readonly, executable, redact)
    real = [*SAFE_GIT, "--git-dir=" + str(plan.admin), "--work-tree=" + str(plan.worktree)]
    ref = "refs/heads/" + plan.branch
    if readonly_argv(plan.command):
        return redact((await run([*real, verb, *args], verb)).decode(errors="replace")) or "OK"
    if verb in ADMIN:
        invalid(f"git {verb} needs effects outside the current-branch transaction")
    pull = verb == "pull"
    ff = (pull or verb == "merge") and args[:1] == ["--ff-only"] and len(args) == (3 if pull else 2)
    if ff and not pull and not OID.fullmatch(args[1]):
        invalid("Pin merge --ff-only to the full target commit ID")
    if (
        refresh() != plan
        or oid(await run([*real, "rev-parse", "--verify", "HEAD"], "HEAD")) != plan.head
    ):
        invalid("Git authorization, index or HEAD changed after review")

    workflow = ("rebase" if args[0] == "--rebase" else "merge") if pull else verb
    await check_workflow(plan, run, workflow, ff, real)
    if verb in REMOTE and not pull:
        return await remote_git(plan, run, real, readonly, refresh, redact)
    with ExitStack() as stack:
        tmp = Path(
            stack.enter_context(tempfile.TemporaryDirectory(prefix="bridge-git-txn-", dir="/tmp"))
        )
        view, control = tmp / "view", tmp / "control"
        view.mkdir()
        control.mkdir()
        tree = view / "tree"
        tree.mkdir()
        meta = view / "admin"
        # User argv sees only the disposable checkout, Git objects and system runtime.
        # Publication commands are fixed builtins and use an independent gitdir.
        isolated = {":minimal": "read", str(view): "write", str(plan.common / "objects"): "read"}
        readonly = broker_rules(readonly, tmp)
        preparer = {**readonly, str(tmp): "write"}
        fmt = ["--object-format=sha256"] if len(plan.head) == 64 else []
        await run(
            [*SAFE_GIT, "init", "-q", "--bare", "-b", plan.branch, *fmt, str(meta)],
            "init",
            preparer,
        )
        alternate = meta / "objects/info/alternates"
        alternate.write_text(str(plan.common / "objects") + "\n")
        from .git_effects import project_refs

        ref_format = "--format=%(objectname) %(refname) %(symref)"
        refs = await run([*real, "for-each-ref", ref_format], "read refs")
        project_refs(meta, refs)
        cfgfile = meta / "config"
        shadow = [*SAFE_GIT, "--git-dir=" + str(meta), "--work-tree=" + str(tree)]

        async def git(*argv, phase=None, net=False, allowed=(0,)):
            return await run(
                [*shadow, *argv], phase or argv[0], isolated, cwd=tree, network=net, allowed=allowed
            )

        await git("config", "--local", "core.bare", "false")
        for key in ("user.name", "user.email"):
            value = await run([*real, "config", "--get", key], key, allowed=(0, 1))
            if value:
                await git("config", "--local", key, value.decode().rstrip("\n"))
        await git("config", "--local", "core.logAllRefUpdates", "true")
        original_config = cfgfile.read_bytes()
        # Git's projected checkout starts at a committed state. Never silently drop a
        # pre-existing index, or run dirty-tree operations against different input.
        await run(
            [*real, "diff", "--cached", "--quiet", "--no-ext-diff", "HEAD"],
            "require clean index",
        )
        if not ff:
            await run([*real, "diff", "--quiet", "--no-ext-diff"], "require clean tracked files")
            untracked = await run(
                [*real, "ls-files", "--others", "--exclude-standard", "-z"],
                "inspect untracked files",
            )
            if visible_untracked(plan.worktree, untracked, policy):
                invalid("This Git operation needs a clean starting worktree")
        await git("read-tree", "--reset", "-u", plan.head)

        native_argv = [*shadow, verb, *args]
        reads = [plan.common / "objects"]
        if pull:
            # Expose one fetched branch to offline Git. Neither repository config nor
            # the real object store is visible to the process making the HTTPS request.
            strategy, url, source_ref = args
            source = control / "upstream"
            await run(
                [*SAFE_GIT, "init", "--bare", "--template=", "-q", *fmt, str(source)],
                "init pull source",
                preparer,
            )
            if refresh() != plan:
                invalid("Pull authorization changed before transport")
            await transport(run, source, "fetch", url, source_ref)
            upstream = [*SAFE_GIT, "--git-dir=" + str(source)]
            fetched = oid(
                await run(
                    [*upstream, "rev-parse", "--verify", "FETCH_HEAD^{commit}"],
                    "resolve fetched branch",
                    preparer,
                )
            )
            await run([*upstream, "update-ref", source_ref, fetched], "pin pull source", preparer)
            native_argv = [
                "/usr/bin/env",
                "GIT_ALLOW_PROTOCOL=file",
                "GIT_MERGE_AUTOEDIT=no",
                *shadow,
                "-c",
                "protocol.file.allow=always",
                "-c",
                f"url.{source}.insteadOf={url}",
                "pull",
                strategy,
                "--no-tags",
                "--no-recurse-submodules",
                "--",
                url,
                source_ref,
            ]
            reads.append(source)

        async def snapshot():
            if any(p.resolve() != p or not p.is_dir() for p in (view, tree, meta)):
                invalid("Projected Git directory moved during execution")
            for directory, dirs, files in os.walk(meta):
                for name in (*dirs, *files):
                    mode = (Path(directory) / name).lstat().st_mode
                    if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
                        invalid("Git operation produced indirect or special metadata")
            if (
                cfgfile.stat().st_size != len(original_config)
                or cfgfile.read_bytes() != original_config
                or alternate.stat().st_size > 8192
                or alternate.read_text() != str(plan.common / "objects") + "\n"
                or (meta / "commondir").exists()
                or (meta / "config.worktree").exists()
            ):
                invalid("Repository configuration is outside the reviewed branch grant")
            if any((meta / name).exists() for name in BUSY):
                invalid("Git left an unfinished operation in the disposable checkout")
            head_ref = (await git("symbolic-ref", "-q", "HEAD")).decode().strip()
            all_refs = await git("for-each-ref", ref_format)
            tip = oid(await git("rev-parse", "--verify", "HEAD^{commit}"))
            index_tree = oid(await git("write-tree"))
            if await git("ls-files", "--others", "--ignored", "--exclude-standard", "-z"):
                invalid("Ignored workspace output is outside this Git transaction")
            # Capture uncommitted worktree effects in a second index. Git cannot
            # alter the index that the requested command actually produced.
            capture_dir = control / "capture"
            capture_dir.mkdir(exist_ok=True)
            secondary = capture_dir / "index"
            capture_rules = {**isolated, str(secondary.parent): "write"}
            secondary.write_bytes(index_bytes(meta / "index"))
            capture = ["/usr/bin/env", "GIT_INDEX_FILE=" + str(secondary), *shadow]
            await run([*capture, "add", "-A"], "capture worktree", capture_rules, cwd=tree)
            work_tree = oid(
                await run([*capture, "write-tree"], "capture tree", capture_rules, cwd=tree)
            )
            return head_ref, all_refs, tip, index_tree, work_tree

        async def validate(before, after):
            after_ref, updated_refs, tip, index_tree, work_tree = after
            switching = after_ref != ref
            if switching and not (
                plan.target_head
                and after_ref == "refs/heads/" + args[0]
                and tip == plan.target_head
            ):
                invalid("Branch switch differs from the reviewed destination")

            def others(blob):
                return {row for row in blob.splitlines() if row.split(b" ")[1] != ref.encode()}

            if before[0] != ref or before[1] != refs or before[2] != plan.head:
                invalid("Starting checkout differs from the reviewed branch")
            if others(refs) != others(updated_refs) or switching and refs != updated_refs:
                invalid("This command would change a ref outside the reviewed current branch")
            return None if before == after else (after_ref, tip, index_tree, work_tree)

        async def publish_checkout(effect):
            if effect is None:
                return "No current branch, index or worktree changes"
            after_ref, tip, index_tree, work_tree = effect
            switching = after_ref != ref
            # Build a trusted, config-free gitdir for object import and checkout. Only
            # trusted Git plumbing receives temporary access to the real object store.
            stage = control / "repo"
            await run(
                [*SAFE_GIT, "init", "-q", "--bare", *fmt, str(stage)], "init publisher", preparer
            )
            gitdir = [*SAFE_GIT, "--git-dir=" + str(stage), "--work-tree=" + str(plan.worktree)]
            (stage / "objects/info/alternates").write_text(str(meta / "objects") + "\n")
            (stage / "HEAD").write_text(plan.head + "\n")
            old_index = index_bytes(plan.admin / "index")
            (stage / "index").write_bytes(old_index)

            async def import_objects():
                if not ff or pull:
                    await transfer(
                        run,
                        shadow,
                        gitdir,
                        plan.common / "objects",
                        [tip, index_tree, work_tree],
                        control,
                        preparer,
                        local=True,
                    )
                    for obj in {tip, index_tree, work_tree}:
                        await run([*real, "cat-file", "-e", obj], "verify published object")

            await publish(
                plan,
                policy,
                readonly,
                preparer,
                run,
                real,
                gitdir,
                control,
                tip,
                index_tree,
                work_tree,
                refresh,
                import_objects,
                after_ref if switching else None,
            )
            return f"Applied git {verb} on {after_ref.removeprefix('refs/heads/')}; HEAD {tip}"

        transaction = NativeGitTransaction(
            view,
            tree,
            tuple(reads),
            snapshot,
            validate,
            publish_checkout,
            lambda: refresh() == plan,
        )
        return await transaction.execute(run, native_argv, verb)


async def changed_paths(plan, policy, preparer, run, gitdir, after, *, check_collisions):
    raw = await run(
        [*gitdir, "diff-tree", "--raw", "--no-renames", "-r", "-z", plan.head, after],
        "inspect changed paths",
        preparer,
    )
    items = raw.split(b"\0")
    if items.pop() != b"" or len(items) % 2:
        invalid("Incomplete changed-path manifest")
    paths = []
    for header, name in zip(items[::2], items[1::2], strict=True):
        modes = header.lstrip(b":").split()[:2]
        if len(modes) != 2 or any(m not in {b"000000", b"100644", b"100755"} for m in modes):
            invalid("Only ordinary file effects may be published in this worktree")
        path = plan.worktree / os.fsdecode(name)
        asset(path, plan.worktree, policy)
        if check_collisions and modes[0] == b"000000" and os.path.lexists(path):
            invalid("Incoming path already exists in worktree: " + os.fsdecode(name))
        paths.append(os.fsdecode(name))
    return paths


async def publish(
    plan,
    policy,
    readonly,
    preparer,
    run,
    real,
    gitdir,
    control,
    tip,
    index_tree,
    work_tree,
    refresh,
    import_objects,
    switch_ref,
):
    """Validate commit, index and checkout effects before acquiring Git's publication locks."""
    paths = set(
        await changed_paths(plan, policy, preparer, run, gitdir, work_tree, check_collisions=True)
    )
    tip_tree = oid(
        await run([*gitdir, "rev-parse", tip + "^{tree}"], "inspect commit tree", preparer)
    )
    for tree in {index_tree, tip_tree} - {work_tree}:
        paths.update(
            await changed_paths(plan, policy, preparer, run, gitdir, tree, check_collisions=False)
        )
    if plan.affected is not None and set(plan.affected) != paths:
        invalid("Git effects do not match the reviewed affected_paths")
    if paths:
        attrs = await run(
            [*real, "check-attr", "-z", "--all", "--", *paths], "check path attributes"
        )
        for attr in attrs.split(b"\0")[1::3]:
            if attr in {b"filter", b"working-tree-encoding", b"ident", b"eol", b"text", b"crlf"}:
                invalid("Checkout conversion requires the repository's local Git environment")
        await run(
            [*real, "diff", "--quiet", "--no-ext-diff", "--", *paths], "check for local changes"
        )
    await import_objects()
    stage = control / "repo"
    writing = {
        **broker_rules(policy, control.parent),
        str(control.parent): "write",
        str(plan.common): "read",
        str(plan.worktree / ".git"): "read",
    }

    async def finish():
        with ExitStack() as stack:
            admin_fd = os.open(plan.admin, os.O_DIRECTORY | os.O_NOFOLLOW)
            stack.callback(os.close, admin_fd)
            if os.readlink(f"/proc/self/fd/{admin_fd}") != str(plan.admin):
                invalid("Worktree registration moved before publication")
            head_lock = stack.enter_context(git_lock(admin_fd, "HEAD.lock"))
            index_lock = stack.enter_context(git_lock(admin_fd, "index.lock"))
            if (
                refresh(locked=True) != plan
                or oid(await run([*real, "rev-parse", "HEAD"], "recheck HEAD")) != plan.head
            ):
                invalid("Git state or authorization changed before publication")
            if switch_ref:
                target = plan.common / switch_ref
                safe_path(plan.common.parent, target)
                ref_parent = stack.enter_context(directory(plan.common, target.parent))
                stack.enter_context(git_lock(ref_parent, target.name + ".lock"))
                if (
                    oid(
                        await run(
                            [*real, "rev-parse", "--verify", switch_ref], "destination branch"
                        )
                    )
                    != tip
                ):
                    invalid("Destination branch advanced during review")
                listing = await run(
                    [*real, "worktree", "list", "--porcelain"], "occupied worktrees"
                )
                if b"branch " + switch_ref.encode() in listing.splitlines():
                    invalid("Destination branch is checked out in another worktree")
                head_lock.write(("ref: " + switch_ref + "\n").encode())
                head_lock.flush()
                os.fsync(head_lock.fileno())
            # read-tree refuses conflicting local changes. All object data and the
            # candidate index belong to the private publisher until the ref CAS succeeds.
            await run(
                [*gitdir, "read-tree", "-m", "-u", plan.head, work_tree],
                "checkout reviewed tree",
                writing,
            )
            installed = False
            try:
                candidate = index_bytes(stage / "index")
                if index_tree != work_tree:
                    clean_index = control / "result-index"
                    await run(
                        [
                            "/usr/bin/env",
                            "GIT_INDEX_FILE=" + str(clean_index),
                            *gitdir,
                            "read-tree",
                            index_tree,
                        ],
                        "prepare reviewed index",
                        preparer,
                    )
                    candidate = index_bytes(clean_index)
                index_lock.write(candidate)
                index_lock.flush()
                os.fsync(index_lock.fileno())
                # Keep the real index.lock held until the ref CAS / HEAD replacement
                # succeeds. Publish its prepared contents via a second directory entry.

                link = ".bridge-index-" + uuid.uuid4().hex
                os.link(
                    "index.lock",
                    link,
                    src_dir_fd=admin_fd,
                    dst_dir_fd=admin_fd,
                    follow_symlinks=False,
                )
                try:
                    original = index_bytes(plan.admin / "index")
                    os.replace(link, "index", src_dir_fd=admin_fd, dst_dir_fd=admin_fd)
                    installed = True
                    if switch_ref:
                        ident = (
                            await run([*real, "var", "GIT_COMMITTER_IDENT"], "switch identity")
                        ).strip()
                        message = (
                            f"checkout: moving from {plan.branch} to {switch_ref[11:]}"
                        ).encode()
                        log = plan.admin / "logs/HEAD"
                        safe_path(plan.common.parent, log)
                        if log.exists():
                            with os.fdopen(
                                os.open(log, os.O_RDWR | os.O_APPEND | os.O_NOFOLLOW), "ab+"
                            ) as f:
                                offset = f.seek(0, os.SEEK_END)
                                f.write(
                                    plan.head.encode()
                                    + b" "
                                    + tip.encode()
                                    + b" "
                                    + ident
                                    + b"\t"
                                    + message
                                    + b"\n"
                                )
                                f.flush()
                                try:
                                    os.replace(
                                        "HEAD.lock",
                                        "HEAD",
                                        src_dir_fd=admin_fd,
                                        dst_dir_fd=admin_fd,
                                    )
                                except OSError:
                                    f.truncate(offset)
                                    raise
                        else:
                            os.replace(
                                "HEAD.lock", "HEAD", src_dir_fd=admin_fd, dst_dir_fd=admin_fd
                            )
                    elif tip != plan.head:
                        await plan.update_branch(
                            run, control, readonly, tip, "reviewed git " + plan.command[1]
                        )
                finally:
                    if os.path.exists(plan.admin / link):
                        os.unlink(link, dir_fd=admin_fd)
            except BaseException:
                if installed:
                    # index.lock and index share the prepared inode; replace the latter
                    # with a separate, fully written copy of its original contents.
                    with git_lock(admin_fd, link) as backup:
                        backup.write(original)
                        backup.flush()
                        os.fsync(backup.fileno())
                        os.replace(link, "index", src_dir_fd=admin_fd, dst_dir_fd=admin_fd)
                await run(
                    [*gitdir, "read-tree", "-m", "-u", work_tree, plan.head],
                    "restore worktree",
                    writing,
                )
                raise

    # Resolve a started ref/index transaction before destroying its private gitdir.
    # Cancellation during preflight still prevents the final grant/HEAD recheck.
    publication = asyncio.create_task(finish())
    try:
        await asyncio.shield(publication)
    except asyncio.CancelledError:
        await publication
        raise
