import os
import shutil
import subprocess
from pathlib import Path

import pytest

from codex_chatgpt_bridge.config import BridgeConfig, BridgeGrant
from codex_chatgpt_bridge.reviewed_git import GitChange
from codex_chatgpt_bridge.task_policy import authorize, scope_for
from codex_chatgpt_bridge.task_store import TaskError

CODEX = os.getenv("BRIDGE_TEST_CODEX") or shutil.which("codex")


def git(wt, *argv):
    return subprocess.check_output(["git", "-C", str(wt), *argv], text=True).strip()


@pytest.fixture(params=["primary", "linked"])
def site(tmp_path, request):
    project = tmp_path / "primary"
    project.mkdir()
    git(project, "init", "-b", "main")
    git(project, "config", "user.name", "Fixture")
    git(project, "config", "user.email", "fixture@localhost")
    git(project, "commit", "--allow-empty", "-m", "seed")
    branch = "main"
    wt = project
    if request.param == "linked":
        wt = project / "trees" / "test"
        branch = "topic/demo"
        git(project, "worktree", "add", "-b", branch, str(wt))
    cfg = BridgeConfig(
        enable_codex_tasks=True,
        grants=[
            BridgeGrant(
                path=project,
                write=True,
                execute=True,
                review_git_changes=True,
                default_approval_mode="auto_review",
            )
        ],
    )
    scope = scope_for(None, cwd=str(wt), permission_level="repo_edit", approval_mode="auto_review")
    (wt / "note.txt").write_text("fixture\n")
    args = dict(
        worktree=str(wt),
        branch=branch,
        expected_head=git(wt, "rev-parse", "HEAD"),
        argv=["git", "add", "--", "note.txt"],
        justification="fixture",
    )
    return cfg, scope, args


def make(site, args):
    cfg, scope, _ = site
    policy = authorize(cfg, scope)

    def refresh(*, locked=False):
        return GitChange.authorize(cfg, scope, policy, args, locked=locked)

    return refresh(), policy, refresh


@pytest.fixture(params=[("sha1", "main"), ("sha256", "review/initial")])
def unborn_site(tmp_path, request):
    object_format, branch = request.param
    project = tmp_path / "empty"
    project.mkdir()
    if object_format == "sha1":
        git(project, "init", "--template=", "-b", branch)
    else:
        git(project, "init", "--template=", "--object-format=" + object_format, "-b", branch)
    git(project, "config", "user.name", "Fixture")
    git(project, "config", "user.email", "fixture@localhost")
    cfg = BridgeConfig(
        enable_codex_tasks=True,
        grants=[
            BridgeGrant(
                path=project,
                write=True,
                execute=True,
                review_git_changes=True,
                default_approval_mode="auto_review",
            )
        ],
    )
    scope = scope_for(
        None, cwd=str(project), permission_level="repo_edit", approval_mode="auto_review"
    )
    (project / "note.txt").write_text("initial\n")
    args = dict(
        worktree=str(project),
        branch=branch,
        expected_head=None,
        argv=["git", "add", "--", "note.txt"],
        justification="fixture",
    )
    return cfg, scope, args


@pytest.mark.skipif(not CODEX, reason="native sandbox required")
async def test_reviewed_first_commit_on_unborn_branch(unborn_site):
    _, _, args = unborn_site
    root = Path(args["worktree"])
    (root / "unrelated.txt").write_text("keep untracked\n")
    assert not (root / ".git/index").exists()
    plan, policy, refresh = make(unborn_site, args)
    assert policy[str(root / ".git")] == "read"
    await plan.execute(policy, CODEX, str, refresh)
    assert git(root, "diff", "--cached", "--name-only") == "note.txt"
    ref = root / ".git/refs/heads" / args["branch"]
    assert not ref.exists()
    commit = args | {"argv": ["git", "commit", "-m", "initial"], "staged_paths": ["note.txt"]}

    git(root, "add", "unrelated.txt")
    invalid_plan, policy, refresh = make(unborn_site, commit)
    with pytest.raises(TaskError, match="staged_paths must exactly match"):
        await invalid_plan.execute(policy, CODEX, str, refresh)
    assert not ref.exists()
    assert git(root, "diff", "--cached", "--name-only").splitlines() == [
        "note.txt",
        "unrelated.txt",
    ]
    git(root, "rm", "--cached", "--", "unrelated.txt")

    plan, policy, refresh = make(unborn_site, commit)
    await plan.execute(policy, CODEX, str, refresh)
    assert git(root, "rev-list", "--parents", "HEAD") == git(root, "rev-parse", "HEAD")
    assert git(root, "log", "-1", "--format=%s") == "initial"
    assert git(root, "ls-tree", "--name-only", "HEAD") == "note.txt"
    assert git(root, "status", "--porcelain") == "?? unrelated.txt"
    assert git(root, "reflog", "-1", "--format=%H", "HEAD") == git(root, "rev-parse", "HEAD")
    assert git(root, "reflog", "-1", "--format=%H", args["branch"]) == git(
        root, "rev-parse", "HEAD"
    )


def test_unborn_requires_explicit_state_and_git_review_grant(unborn_site):
    from codex_chatgpt_bridge import review_mcp

    cfg, scope, args = unborn_site
    schema = next(t["inputSchema"] for t in review_mcp.definitions() if t["name"] == review_mcp.GIT)
    assert "expected_head" in schema["required"]
    assert "null" in schema["properties"]["expected_head"]["type"]
    missing = {k: v for k, v in args.items() if k != "expected_head"}
    with pytest.raises(TaskError, match="explicit null"):
        make(unborn_site, missing)
    with pytest.raises(TaskError, match="only reviewed add or commit"):
        make(unborn_site, args | {"argv": ["git", "status"]})
    with pytest.raises(TaskError, match="existing staged index"):
        make(
            unborn_site,
            args | {"argv": ["git", "commit", "-m", "early"], "staged_paths": ["note.txt"]},
        )
    with pytest.raises(TaskError, match="current checked-out local branch"):
        make(unborn_site, args | {"branch": "other"})
    cfg.grants[0].review_git_changes = False
    with pytest.raises(TaskError):
        make(unborn_site, args)
    cfg.grants[0].review_git_changes = True
    scope["approval_mode"] = "never"
    with pytest.raises(TaskError, match="reviewed repo_edit"):
        make(unborn_site, args)
    assert not (Path(args["worktree"]) / ".git/index").exists()


async def test_unborn_review_refuses_index_or_branch_created_after_review(unborn_site):
    _, _, args = unborn_site
    root = Path(args["worktree"])
    plan, policy, refresh = make(unborn_site, args)
    # Another authorized local operation creates an index before execution.
    git(root, "add", "note.txt")
    with pytest.raises(TaskError, match="changed after review"):
        await plan.execute(policy, "/usr/bin/false", str, refresh)
    assert git(root, "diff", "--cached", "--name-only") == "note.txt"

    commit = args | {"argv": ["git", "commit", "-m", "initial"], "staged_paths": ["note.txt"]}
    plan, policy, refresh = make(unborn_site, commit)
    git(root, "commit", "-m", "external first commit")
    head = git(root, "rev-parse", "HEAD")
    with pytest.raises(TaskError, match="branch ref already exists"):
        await plan.execute(policy, "/usr/bin/false", str, refresh)
    assert git(root, "rev-parse", "HEAD") == head
    git(root, "pack-refs", "--all", "--prune")
    assert not (root / ".git/refs/heads" / args["branch"]).exists()
    with pytest.raises(TaskError, match="branch ref is packed"):
        make(unborn_site, args)
    assert git(root, "rev-parse", "HEAD") == head


@pytest.mark.parametrize("verb", ["add", "commit"])
def test_affected_paths_accepts_matching_scoped_add_or_commit(site, verb):
    _, _, args = site
    request = args | {"affected_paths": ["note.txt"]}
    if verb == "commit":
        request |= {
            "argv": ["git", "commit", "-m", "reviewed fixture"],
            "staged_paths": ["note.txt"],
        }

    plan, _, _ = make(site, request)

    assert plan.operation == f"git_{verb}"
    assert plan.paths == ("note.txt",)

    for wrong in ([], ["other.txt"], ["note.txt", "other.txt"]):
        with pytest.raises(TaskError, match="affected_paths must match"):
            make(site, request | {"affected_paths": wrong})
    with pytest.raises(TaskError, match="distinct worktree-relative paths"):
        make(site, request | {"affected_paths": ["note.txt", "note.txt"]})


@pytest.mark.skipif(not CODEX, reason="native sandbox required")
async def test_stage_commit_and_unrelated_staging(site):
    _, _, args = site
    wt = Path(args["worktree"])
    (wt / ".agents").mkdir(exist_ok=True)
    # Git reports unreadable ignore files on stderr while returning an empty list
    # of ignored names on stdout. The protected directory must remain unreadable.
    private = wt / ".agents" / "local-ignore"
    private.write_text("other-ignored-file\n")
    git(wt, "config", "core.excludesFile", str(private))
    args = args | {"affected_paths": ["note.txt"]}
    plan, policy, refresh = make(site, args)
    assert policy[str(wt / ".git")] == "read"
    await plan.execute(policy, CODEX, lambda s: s, refresh)
    assert git(wt, "diff", "--cached", "--name-only") == "note.txt"
    commit = args | dict(
        argv=["git", "commit", "-m", "reviewed fixture"], staged_paths=["note.txt"]
    )
    (wt / "other.txt").write_text("unrelated")
    git(wt, "add", "other.txt")
    plan, policy, refresh = make(site, commit)
    with pytest.raises(TaskError, match="exactly match"):
        await plan.execute(policy, CODEX, lambda s: s, refresh)
    assert git(wt, "rev-parse", "HEAD") == args["expected_head"]
    git(wt, "reset", "--quiet", "HEAD", "--", "other.txt")
    plan, policy, refresh = make(site, commit)
    await plan.execute(policy, CODEX, lambda s: s, refresh)
    assert git(wt, "log", "-1", "--format=%s") == "reviewed fixture"
    assert git(wt, "show", "HEAD:note.txt") == "fixture"
    assert git(wt, "reflog", "-1", "--format=%H", "HEAD") == git(wt, "rev-parse", "HEAD")
    assert git(wt, "diff", "--cached", "--name-only") == ""
    if args["branch"] != "main":
        assert git(wt, "rev-parse", "main") == args["expected_head"]


def test_scope_and_state_preflight(site):
    cfg, scope, args = site
    wt = Path(args["worktree"])
    for path in (".git/HEAD", ".codex/notes", ".agents/rules", ".ssh/key", "../outside", "."):
        with pytest.raises(TaskError):
            make(site, args | dict(argv=["git", "add", "--", path]))
    (wt / "redirect").symlink_to(wt / "note.txt")
    with pytest.raises(TaskError, match="Symbolic"):
        make(site, args | dict(argv=["git", "add", "--", "redirect"]))
    for extra in [
        dict(branch="not-current"),
        dict(argv=["git", "push"]),
        dict(argv=["git", "commit", "--amend"]),
        dict(worktree=str(wt.parent)),
        dict(argv=["git", "add", "-A"]),
    ]:
        with pytest.raises(TaskError):
            make(site, args | extra)
    plan, _, refresh = make(site, args)
    (wt / "note.txt").write_text("changed during review")
    assert refresh() != plan
    scope["target_paths"] = [str(wt / "other.txt")]
    with pytest.raises(TaskError, match="deny writes"):
        make(site, args)
    scope["target_paths"] = []
    cfg.grants[0].review_git_changes = False
    with pytest.raises(TaskError):
        make(site, args)


@pytest.mark.parametrize(
    "argv",
    [
        ["git", "commit", "-m", "Subject", "-m", "Body"],
        ["git", "commit", "--message=Subject", "--message", "Body"],
        ["git", "commit", "-mSubject", "-mBody"],
    ],
)
def test_compatible_commit_message_forms(site, argv):
    _, _, args = site
    request = args | {"argv": argv, "staged_paths": ["note.txt"]}
    assert make(site, request)[0].message == "Subject\n\nBody"
    with pytest.raises(TaskError):
        make(site, request | {"syntax_mode": "strict"})


def test_compatible_operations_still_require_explicit_safe_effects(site):
    from codex_chatgpt_bridge import review_mcp
    from codex_chatgpt_bridge.git_operation import readonly_argv

    _, _, args = site
    schema = next(t["inputSchema"] for t in review_mcp.definitions() if t["name"] == review_mcp.GIT)
    assert schema["properties"]["syntax_mode"]["default"] == "compatible"
    assert readonly_argv(["git", "var", "GIT_AUTHOR_IDENT"])
    assert readonly_argv(["git", "config", "--local", "--get", "user.name"])
    for argv in (
        ["git", "config", "--global", "user.name", "X"],
        ["git", "config", "--local", "core.filemode", "false"],
    ):
        with pytest.raises(TaskError, match="outside the supported reviewed compatibility scope"):
            make(site, args | {"argv": argv})
    for argv in (
        ["git", "add", "."],
        ["git", "add", "-A"],
        ["git", "add", "-f", "note.txt"],
        ["git", "commit", "--amend", "-m", "X"],
    ):
        with pytest.raises(TaskError):
            make(site, args | {"argv": argv})
    assert make(site, args | {"argv": ["git", "add", "."], "affected_paths": ["note.txt"]})[
        0
    ].paths == ("note.txt",)


@pytest.mark.skipif(not CODEX, reason="native sandbox required")
async def test_compatible_additive_local_ref_effects(site):
    _, _, args = site
    wt = Path(args["worktree"])
    request = args | {"argv": ["git", "branch", "feature/new"]}
    if args["branch"] != "main":
        with pytest.raises(TaskError, match="primary"):
            make(site, request)
        return
    head = args["expected_head"]
    index = (wt / ".git/index").read_bytes()
    plan, policy, refresh = make(site, request)
    await plan.execute(policy, CODEX, str, refresh)
    assert git(wt, "rev-parse", "refs/heads/feature/new") == head
    with pytest.raises(TaskError, match="already exists"):
        make(site, request)
    request = args | {"argv": ["git", "tag", "local-v1", head]}
    plan, policy, refresh = make(site, request)
    await plan.execute(policy, CODEX, str, refresh)
    assert git(wt, "rev-parse", "refs/tags/local-v1") == head
    assert git(wt, "rev-parse", "HEAD") == head
    assert (wt / ".git/index").read_bytes() == index
    assert git(wt, "status", "--porcelain") == "?? note.txt"


@pytest.mark.skipif(not CODEX, reason="native sandbox required")
async def test_compatible_repository_local_identity_on_unborn_branch(unborn_site):
    _, _, args = unborn_site
    wt = Path(args["worktree"])
    git(wt, "config", "--local", "core.logallrefupdates", "true")
    request = args | {"argv": ["git", "config", "--local", "user.name", "Test Identity"]}
    plan, policy, refresh = make(unborn_site, request)
    await plan.execute(policy, CODEX, str, refresh)
    assert git(wt, "config", "--local", "--get", "user.name") == "Test Identity"
    assert git(wt, "config", "--local", "--get", "user.email") == "fixture@localhost"
    assert git(wt, "config", "--local", "--get", "core.logallrefupdates") == "true"
    assert not (wt / ".git/index").exists()
    assert not (wt / ".git/refs/heads" / args["branch"]).exists()
    request = args | {"argv": ["git", "config", "--local", "user.email", "new@example.invalid"]}
    plan, _, refresh = make(unborn_site, request)
    git(wt, "config", "--local", "core.filemode", "false")
    assert refresh() != plan


@pytest.mark.skipif(not CODEX, reason="native sandbox required")
async def test_native_metadata_effects(site):
    _, _, args = site
    if args["branch"] != "main":
        pytest.skip("repository config belongs to the primary worktree")
    wt = Path(args["worktree"])
    url = "https://example.org/fixture.git"
    keys = ["remote.origin.url", "remote.origin.fetch"]

    async def apply(argv, **effects):
        plan, policy, refresh = make(site, args | {"argv": ["git", *argv], **effects})
        return await plan.execute(policy, CODEX, str, refresh)

    original = (wt / ".git/config").read_bytes()
    with pytest.raises(TaskError, match="exceed"):
        await apply(["remote", "add", "origin", url], config_keys=keys[:1])
    assert (wt / ".git/config").read_bytes() == original
    await apply(["remote", "add", "origin", url], config_keys=keys)
    assert git(wt, "remote", "get-url", "origin") == url
    updated = "https://example.org/new.git"
    await apply(["remote", "set-url", "origin", updated], config_keys=keys[:1])
    assert git(wt, "remote", "get-url", "origin") == updated
    with pytest.raises(TaskError, match="HTTPS"):
        await apply(["config", keys[0], "/local/path"], config_keys=keys[:1])
    assert git(wt, "remote", "get-url", "origin") == updated
    git(wt, "update-ref", "refs/remotes/origin/main", args["expected_head"])
    with pytest.raises(TaskError, match="outside the reviewed effects"):
        await apply(["remote", "remove", "origin"], config_keys=keys)
    assert git(wt, "remote", "get-url", "origin") == updated
    assert git(wt, "rev-parse", "refs/remotes/origin/main") == args["expected_head"]
    git(wt, "update-ref", "-d", "refs/remotes/origin/main")
    await apply(["remote", "remove", "origin"], config_keys=keys)
    assert git(wt, "remote") == ""
    name = "refs/heads/effect-test"
    await apply(
        ["update-ref", name, "HEAD"], create_ref={"name": name, "target": args["expected_head"]}
    )
    assert git(wt, "rev-parse", name) == args["expected_head"]
    assert git(wt, "status", "--porcelain") == "?? note.txt"


@pytest.mark.skipif(not CODEX, reason="native sandbox required")
async def test_compatible_directory_and_update_staging_checks_exact_effects(site):
    _, _, args = site
    wt = Path(args["worktree"])
    sub = wt / "module"
    sub.mkdir()
    (sub / "one.txt").write_text("one\n")
    (sub / "two.txt").write_text("two\n")
    paths = ["module/one.txt", "module/two.txt"]
    broad = args | {"argv": ["git", "add", "--all", "module"], "affected_paths": paths}
    bad, policy, refresh = make(site, broad | {"affected_paths": paths[:1]})
    with pytest.raises(TaskError, match="effects do not match"):
        await bad.execute(policy, CODEX, str, refresh)
    assert git(wt, "diff", "--cached", "--name-only") == ""
    plan, policy, refresh = make(site, broad)
    await plan.execute(policy, CODEX, str, refresh)
    assert git(wt, "diff", "--cached", "--name-only").splitlines() == paths
    commit = args | {
        "argv": ["git", "commit", "-m", "Subject", "--message=Body"],
        "staged_paths": paths,
    }
    plan, policy, refresh = make(site, commit)
    await plan.execute(policy, CODEX, str, refresh)
    assert git(wt, "log", "-1", "--format=%B") == "Subject\n\nBody"
    assert git(wt, "status", "--porcelain") == "?? note.txt"
    (sub / "one.txt").write_text("updated\n")
    (sub / "new.txt").write_text("untracked\n")
    request = args | {
        "expected_head": git(wt, "rev-parse", "HEAD"),
        "argv": ["git", "add", "-u", "--", "module"],
        "affected_paths": ["module/one.txt"],
    }
    plan, policy, refresh = make(site, request)
    await plan.execute(policy, CODEX, str, refresh)
    assert git(wt, "diff", "--cached", "--name-only") == "module/one.txt"
    assert "?? module/new.txt" in git(wt, "status", "--porcelain")


def test_empty_nested_git_placeholder_does_not_block_reviewed_changes(site):
    _, _, args = site
    wt = Path(args["worktree"])
    sub = wt / "component" / "sources"
    sub.mkdir(parents=True)
    marker = sub / ".git"
    marker.mkdir()
    path = sub / "part.txt"
    path.write_text("ordinary file\n")
    relative = path.relative_to(wt).as_posix()
    request = args | {"argv": ["git", "add", "--", relative]}
    plan, _, refresh = make(site, request)
    assert plan.paths == (relative,)
    generic = args | {
        "argv": ["git", "merge", "--ff-only", args["expected_head"]],
        "affected_paths": [relative],
    }
    assert make(site, generic)[0].operation == "git_merge"
    assert marker.is_dir() and not list(marker.iterdir())
    (marker / "HEAD").write_text("ref: refs/heads/main\n")
    with pytest.raises(TaskError, match="[Nn]ested repositor"):
        refresh()
    with pytest.raises(TaskError, match="[Nn]ested repositor"):
        make(site, generic)


@pytest.mark.skipif(not CODEX, reason="native sandbox required")
async def test_reviewed_add_with_empty_nested_placeholder(site):
    _, _, args = site
    wt = Path(args["worktree"])
    sub = wt / "some-component"
    sub.mkdir()
    (sub / ".git").mkdir()
    (sub / "part.txt").write_text("reviewed ordinary file\n")
    request = args | {"argv": ["git", "add", "--", "some-component/part.txt"]}
    plan, policy, refresh = make(site, request)
    await plan.execute(policy, CODEX, str, refresh)
    assert git(wt, "diff", "--cached", "--name-only") == "some-component/part.txt"
    assert (sub / ".git").is_dir() and not list((sub / ".git").iterdir())


@pytest.mark.parametrize("kind", ["repository", "file", "symlink", "dangling"])
def test_non_placeholder_nested_git_markers_still_block(site, kind):
    _, _, args = site
    wt = Path(args["worktree"])
    sub = wt / "component"
    sub.mkdir()
    marker = sub / ".git"
    if kind == "repository":
        git(sub, "init", "-b", "main")
    elif kind == "file":
        marker.write_text("gitdir: elsewhere\n")
    elif kind == "symlink":
        marker.symlink_to(wt / ".git")
    else:
        marker.symlink_to(sub / "absent")
    (sub / "part.txt").write_text("content\n")
    with pytest.raises(TaskError, match="[Nn]ested repositor"):
        make(site, args | {"argv": ["git", "add", "--", "component/part.txt"]})


async def assert_git_review_denied(site, args, operation):
    import asyncio
    from types import SimpleNamespace

    from codex_chatgpt_bridge import review_mcp
    from codex_chatgpt_bridge.task_review import ReviewedTurn

    _, scope, _ = site
    events = []
    sink = SimpleNamespace(
        reviewed_git=lambda a: make(site, a)[0],
        redact=lambda text: text,
        output=lambda name, data: events.append((name, data)),
    )
    turn = ReviewedTurn(scope, sink, "/usr/bin/false")
    turn.notice(
        "item/started",
        {
            "item": {
                "id": "git-1",
                "type": "mcpToolCall",
                "server": review_mcp.SERVER,
                "tool": review_mcp.GIT,
                "arguments": args,
            }
        },
    )
    action = {
        "reviewId": "review-git-1",
        "targetItemId": "git-1",
        "action": {"type": "mcpToolCall", "server": review_mcp.SERVER, "toolName": review_mcp.GIT},
    }
    turn.notice("item/autoApprovalReview/started", action | {"review": {"status": "inProgress"}})
    with pytest.raises(TaskError, match="denied"):
        turn.notice(
            "item/autoApprovalReview/completed",
            action | {"review": {"status": "denied"}, "decisionSource": "agent"},
        )
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(turn.claim(review_mcp.GIT, args), 0.03)
    assert events[-1][1]["operation"] == operation and events[-1][1]["failure_stage"] == "review"


@pytest.mark.parametrize("merge", [False, True])
async def test_official_git_review_denial_never_executes(site, merge):
    cfg, _, args = site
    if merge:
        args = args | {"argv": ["git", "merge", "--ff-only", args["expected_head"]]}
    await assert_git_review_denied(site, args, "git_merge" if merge else "git_add")
    assert git(Path(args["worktree"]), "diff", "--cached", "--name-only") == ""
    plan, _, refresh = make(site, args)
    assert plan == refresh()
    cfg.grants[0].review_git_changes = False
    with pytest.raises(TaskError):
        refresh()


@pytest.mark.parametrize("commit", [False, True])
async def test_official_git_review_denial_on_unborn_branch_never_executes(unborn_site, commit):
    _, _, args = unborn_site
    root = Path(args["worktree"])
    if commit:
        git(root, "add", "note.txt")
        args = args | {"argv": ["git", "commit", "-m", "initial"], "staged_paths": ["note.txt"]}
    await assert_git_review_denied(unborn_site, args, "git_commit" if commit else "git_add")
    assert git(root, "diff", "--cached", "--name-only") == ("note.txt" if commit else "")
    assert (root / ".git/index").exists() == commit
    assert not (root / ".git/refs/heads" / args["branch"]).exists()


def test_readonly_and_ordinary_metadata_policy(site):
    cfg, _, args = site
    wt = Path(args["worktree"])
    readonly = scope_for(None, cwd=str(wt), permission_level="read_only")
    policy = authorize(cfg, readonly)
    with pytest.raises(TaskError, match="reviewed repo_edit"):
        GitChange.authorize(cfg, readonly, policy, args)
    _, policy, _ = make(site, args)
    assert policy[str(wt / ".git")] == "read"
    assert all(policy[str(wt / p)] == "deny" for p in [".codex", ".agents", ".aws", ".ssh"])


def next_commit(wt, content=b"fast-forward\n"):
    blob = subprocess.check_output(
        ["git", "-C", str(wt), "hash-object", "-w", "--stdin"], input=content
    ).strip()
    tree = (
        subprocess.check_output(
            ["git", "-C", str(wt), "mktree"], input=b"100644 blob " + blob + b"\tincoming.txt\n"
        )
        .decode()
        .strip()
    )
    return git(wt, "commit-tree", tree, "-p", "HEAD", "-m", "incoming")


@pytest.mark.skipif(not CODEX, reason="native sandbox required")
async def test_scoped_fast_forward(site):
    _, scope, args = site
    wt = Path(args["worktree"])
    target = next_commit(wt)
    args = args | {"argv": ["git", "merge", "--ff-only", target]}
    narrow = wt / "allowed"
    narrow.mkdir()
    scope["target_paths"] = [str(narrow)]
    plan, policy, refresh = make(site, args)
    with pytest.raises(TaskError, match="deny writes"):
        await plan.execute(policy, CODEX, str, refresh)
    assert git(wt, "rev-parse", "HEAD") == args["expected_head"]
    scope["target_paths"] = []
    (wt / "incoming.txt").write_text("local\n")
    plan, policy, refresh = make(site, args)
    with pytest.raises(TaskError, match="already exists"):
        await plan.execute(policy, CODEX, str, refresh)
    assert (wt / "incoming.txt").read_text() == "local\n"
    (wt / "incoming.txt").unlink()
    from codex_chatgpt_bridge.task_mounts import MountTargets

    mounts = MountTargets()
    try:
        mounts.prepare(policy)
        await plan.execute(policy, CODEX, str, refresh)
        assert (wt / "incoming.txt").read_text() == "fast-forward\n"
        # A second native checkout must accept the index published by the first.
        followup = next_commit(wt, b"second checkout\n")
        plan, policy, refresh = make(
            site, args | {"argv": ["git", "merge", "--ff-only", followup], "expected_head": target}
        )
        await plan.execute(policy, CODEX, str, refresh)
    finally:
        mounts.close()
    assert git(wt, "rev-parse", "HEAD") == followup
    assert git(wt, "diff", "--cached", "--name-only") == ""
    assert (wt / "incoming.txt").read_text() == "second checkout\n"
    assert (wt / "note.txt").read_text() == "fixture\n"


def test_git_query_and_remote_routes(site):
    from codex_chatgpt_bridge.git_operation import direct_git

    cfg, scope, args = site
    policy = authorize(cfg, scope)
    _, readonly = direct_git(["git", "-C", args["worktree"], "status"], policy)
    assert "write" not in readonly.values()
    for verb in ("fetch", "push", "ls-remote", "reset", "merge", "commit"):
        with pytest.raises(TaskError, match="require bridge_project.reviewed_git"):
            direct_git(["git", verb], policy)
    remote = args | {
        "argv": ["git", "ls-remote", "https://example.org/fixture.git", "refs/heads/main"]
    }
    with pytest.raises(TaskError, match="network grant"):
        make(site, remote)
    cfg.task_network_access = True
    assert make(site, remote)[0].operation == "git_ls-remote"
    for request in (remote, args | {"argv": ["git", "status"]}):
        with pytest.raises(TaskError, match="affected_paths"):
            make(site, request | {"affected_paths": ["note.txt"]})
        assert make(site, request | {"affected_paths": []})[0].affected == ()
    narrow = Path(args["worktree"]) / "allowed"
    narrow.mkdir()
    scope["target_paths"] = [str(narrow)]
    with pytest.raises(TaskError, match="cover the worktree"):
        make(site, remote)


@pytest.mark.skipif(not CODEX, reason="native sandbox required")
async def test_reviewed_cherry_pick_no_commit(site):
    from codex_chatgpt_bridge.task_mounts import MountTargets

    _, _, args = site
    wt = Path(args["worktree"])
    (wt / "note.txt").unlink()
    target = next_commit(wt)
    args = args | {"argv": ["git", "cherry-pick", "--no-commit", target]}
    plan, policy, refresh = make(site, args)
    mounts = MountTargets()
    try:
        mounts.prepare(policy)
        await plan.execute(policy, CODEX, str, refresh)
    finally:
        mounts.close()
    assert git(wt, "rev-parse", "HEAD") == args["expected_head"]
    assert git(wt, "diff", "--cached", "--name-only") == "incoming.txt"
    assert (wt / "incoming.txt").read_text() == "fast-forward\n"


@pytest.mark.skipif(not CODEX, reason="native sandbox required")
async def test_reviewed_switch_pins_branch_and_preserves_refs(site):
    from codex_chatgpt_bridge.task_mounts import MountTargets

    _, _, args = site
    wt = Path(args["worktree"])
    (wt / "note.txt").unlink()
    target = next_commit(wt)
    git(wt, "branch", "topic/available", target)
    request = args | {"argv": ["git", "switch", "topic/available"], "target_head": target}
    plan, policy, refresh = make(site, request)
    mounts = MountTargets()
    try:
        mounts.prepare(policy)
        await plan.execute(policy, CODEX, str, refresh)
    finally:
        mounts.close()
    assert git(wt, "branch", "--show-current") == "topic/available"
    assert git(wt, "rev-parse", args["branch"]) == args["expected_head"]
    assert git(wt, "reflog", "-1", "--format=%H", "HEAD") == target
    assert git(wt, "status", "--porcelain") == ""


@pytest.mark.skipif(
    not CODEX or not shutil.which("openssl"), reason="native sandbox and TLS fixture"
)
async def test_https_remote_operations(site, tmp_path, monkeypatch):
    import ssl
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import urlsplit

    cfg, _, args = site
    if args["branch"] != "main":
        pytest.skip("one loopback server covers the shared remote transport")
    cfg.task_network_access = cfg.task_private_network_access = True
    wt = Path(args["worktree"])
    remote = tmp_path / "server.git"
    git(wt, "clone", "--bare", "--quiet", str(wt), str(remote))
    git(remote, "config", "user.name", "Fixture")
    git(remote, "config", "user.email", "fixture@localhost")
    git(remote, "config", "http.receivepack", "true")
    target = next_commit(remote)
    git(remote, "update-ref", "refs/heads/incoming", target)
    ca, key = tmp_path / "test.crt", tmp_path / "test.key"
    subprocess.run(
        [
            "openssl",
            "req",
            "-newkey",
            "rsa:2048",
            "-x509",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
            "-keyout",
            str(key),
            "-out",
            str(ca),
        ],
        check=True,
        capture_output=True,
    )
    backend = Path(git(wt, "--exec-path")) / "git-http-backend"

    class Handler(BaseHTTPRequestHandler):
        def handle_git(self):
            url = urlsplit(self.path)
            env = {
                **os.environ,
                "GIT_PROJECT_ROOT": str(tmp_path),
                "GIT_HTTP_EXPORT_ALL": "1",
                "PATH_INFO": url.path,
                "QUERY_STRING": url.query,
                "REQUEST_METHOD": self.command,
                "CONTENT_TYPE": self.headers.get("Content-Type", ""),
                "CONTENT_LENGTH": self.headers.get("Content-Length", "0"),
            }
            data = self.rfile.read(int(env["CONTENT_LENGTH"]))
            out = subprocess.run(
                [str(backend)], env=env, input=data, capture_output=True, check=True
            ).stdout
            headers, body = out.split(b"\r\n\r\n", 1)
            fields = dict(line.decode().split(": ", 1) for line in headers.split(b"\r\n"))
            self.send_response(int(fields.pop("Status", "200").split()[0]))
            fields["Content-Length"] = str(len(body))
            for name, value in fields.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = handle_git

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(ca, key)
    server.socket = tls.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"https://127.0.0.1:{server.server_port}/server.git"
    runner = GitChange.runner
    network_fault = {"lose_ack": True, "verification": False}

    def with_test_ca(self, *params):
        run = runner(self, *params)

        async def call(argv, phase, rules=None, **kw):
            if kw.get("network"):
                # Trust only the disposable test server's certificate in this invocation.
                assert str(self.common / "objects") not in rules and not rules.get(":root")
                argv = ["/usr/bin/env", "GIT_SSL_CAINFO=" + str(ca), *argv]
                rules = {**rules, str(ca): "read"}
            if rules is None:
                return await run(argv, phase, **kw)
            from codex_chatgpt_bridge.task_worktree import CommandFailure

            if kw.get("network") and phase == "ls-remote" and network_fault.get("after_push"):
                raise CommandFailure("execution", "simulated connection loss during verification")
            data = await run(argv, phase, rules, **kw)
            if kw.get("network") and phase == "push":
                network_fault["after_push"] = network_fault["verification"]
                if network_fault["lose_ack"]:
                    network_fault["lose_ack"] = False
                    raise CommandFailure("execution", "simulated lost acknowledgement")
            return data

        return call

    monkeypatch.setattr(GitChange, "runner", with_test_ca)
    try:
        for verb, ref in (
            ("ls-remote", "refs/heads/incoming"),
            ("fetch", "refs/heads/main"),
            ("push", "HEAD:refs/heads/test-push"),
        ):
            plan, policy, refresh = make(site, args | {"argv": ["git", verb, url, ref]})
            output = await plan.execute(policy, CODEX, str, refresh)
            if verb != "push":
                assert (target if verb == "ls-remote" else args["expected_head"]) in output
        assert git(remote, "rev-parse", "refs/heads/test-push") == args["expected_head"]
        network_fault["verification"] = True
        request = args | {"argv": ["git", "push", url, "HEAD:refs/heads/unconfirmed"]}
        plan, policy, refresh = make(site, request)
        with pytest.raises(TaskError, match="unconfirmed") as exc:
            await plan.execute(policy, CODEX, str, refresh)
        assert exc.value.details["retry_safe"] is False
        assert git(remote, "rev-parse", "refs/heads/unconfirmed") == args["expected_head"]
        network_fault["after_push"] = False

        def changed_grant():
            if network_fault.get("after_push"):
                raise TaskError("Git grant revoked after publication")
            return refresh()

        request = args | {"argv": ["git", "push", url, "HEAD:refs/heads/revoked"]}
        plan, policy, refresh = make(site, request)
        with pytest.raises(TaskError, match="unconfirmed") as exc:
            await plan.execute(policy, CODEX, str, changed_grant)
        assert exc.value.details["retry_safe"] is False
        assert git(remote, "rev-parse", "refs/heads/revoked") == args["expected_head"]
        network_fault["after_push"] = False
        assert git(wt, "rev-parse", "HEAD") == args["expected_head"]
        from codex_chatgpt_bridge.task_mounts import MountTargets

        mounts = MountTargets()
        mounts.prepare(policy)
        try:
            request = args | {"argv": ["git", "pull", "--ff-only", url, "refs/heads/incoming"]}
            plan, policy, refresh = make(site, request | {"affected_paths": []})
            with pytest.raises(TaskError, match="affected_paths"):
                await plan.execute(policy, CODEX, str, refresh)
            assert git(wt, "rev-parse", "HEAD") == args["expected_head"]
            plan, policy, refresh = make(site, request | {"affected_paths": ["incoming.txt"]})
            await plan.execute(policy, CODEX, str, refresh)
            assert git(wt, "rev-parse", "HEAD") == target
            assert (wt / "incoming.txt").read_text() == "fast-forward\n"
            # Both integration strategies must handle genuine divergence.
            for mode, branch in [("--no-rebase", "local-merge"), ("--rebase", "local-rebase")]:
                git(wt, "switch", "-c", branch, args["expected_head"])
                (wt / "note.txt").write_text("local edit\n")
                git(wt, "add", "note.txt")
                git(wt, "commit", "-m", "local")
                local = git(wt, "rev-parse", "HEAD")
                plan, policy, refresh = make(
                    site,
                    args
                    | {
                        "branch": branch,
                        "expected_head": local,
                        "argv": ["git", "pull", mode, url, "refs/heads/incoming"],
                        "affected_paths": ["incoming.txt"],
                    },
                )
                await plan.execute(policy, CODEX, str, refresh)
                parents = git(wt, "show", "-s", "--format=%P", "HEAD").split()
                assert parents == ([target] if mode == "--rebase" else [local, target])
                assert (wt / "note.txt").read_text() == "local edit\n"
        finally:
            mounts.close()
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


async def test_native_transaction_rechecks_grant_before_publishing(tmp_path):
    from codex_chatgpt_bridge.git_transaction import NativeGitTransaction

    observed = []
    granted = True

    async def snapshot():
        observed.append("snapshot")
        return (tmp_path / "effect").exists()

    async def run(argv, phase, rules, *, cwd, network):
        assert argv == ["git", "fixture"]
        assert cwd == tmp_path and not network
        assert [k for k, access in rules.items() if access == "write"] == [str(tmp_path)]
        observed.append("git")
        (tmp_path / "effect").touch()

    async def validate(before, after):
        nonlocal granted
        assert (before, after) == (False, True)
        observed.append("validate")
        granted = False
        return after

    async def publish(effect):
        pytest.fail("Revoked authorization reached the publisher")

    transaction = NativeGitTransaction(
        tmp_path, tmp_path, (), snapshot, validate, publish, lambda: granted
    )
    with pytest.raises(TaskError, match="changed before publication"):
        await transaction.execute(run, ["git", "fixture"], "fixture")
    assert observed == ["snapshot", "git", "snapshot", "validate"]


def test_packed_current_branch_is_pinned_during_authorization(site):
    _, _, args = site
    wt = Path(args["worktree"])
    git(wt, "pack-refs", "--all", "--prune")
    assert make(site, args)[0].head == args["expected_head"]
    with pytest.raises(TaskError, match="differs from expected_head"):
        make(site, args | {"expected_head": "1" * len(args["expected_head"])})


@pytest.mark.skipif(not CODEX, reason="native sandbox required")
async def test_unchanged_merge_checks_exact_path_manifest(site):
    _, _, args = site
    request = args | {"argv": ["git", "merge", "--ff-only", args["expected_head"]]}
    plan, policy, refresh = make(site, request | {"affected_paths": ["note.txt"]})
    with pytest.raises(TaskError, match="affected_paths"):
        await plan.execute(policy, CODEX, str, refresh)
    plan, policy, refresh = make(site, request | {"affected_paths": []})
    assert "No current branch" in await plan.execute(policy, CODEX, str, refresh)


@pytest.mark.skipif(not CODEX, reason="native sandbox required")
async def test_checkout_validates_attributes_first_introduced_by_target(site):
    _, _, args = site
    wt = Path(args["worktree"])
    git(wt, "switch", "-c", "introduce-filter")
    (wt / ".gitattributes").write_text("incoming.txt filter=fixture\n")
    (wt / "incoming.txt").write_text("contents\n")
    git(wt, "add", "--", ".gitattributes", "incoming.txt")
    git(wt, "commit", "-m", "Introduce checkout attribute")
    target = git(wt, "rev-parse", "HEAD")
    git(wt, "switch", args["branch"])
    plan, policy, refresh = make(site, args | {"argv": ["git", "merge", "--ff-only", target]})
    with pytest.raises(TaskError, match="Checkout conversion"):
        await plan.execute(policy, CODEX, str, refresh)
    assert git(wt, "rev-parse", "HEAD") == args["expected_head"]
    assert not (wt / "incoming.txt").exists()


@pytest.mark.skipif(not CODEX, reason="native sandbox required")
async def test_literal_add_counts_actual_changes(site):
    _, _, args = site
    wt = Path(args["worktree"])
    git(wt, "add", "--", "note.txt")
    plan, policy, refresh = make(site, args | {"affected_paths": ["note.txt"]})
    with pytest.raises(TaskError, match="affected_paths"):
        await plan.execute(policy, CODEX, str, refresh)
    plan, policy, refresh = make(site, args)
    assert "Staged 0 file(s)" in await plan.execute(policy, CODEX, str, refresh)


@pytest.mark.skipif(not CODEX, reason="native sandbox required")
@pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
async def test_unpublishable_index_flag_is_reported(site, flag):
    _, _, args = site
    wt = Path(args["worktree"])
    git(wt, "add", "note.txt")
    git(wt, "commit", "-m", "tracked")
    plan, policy, refresh = make(
        site,
        args
        | {
            "argv": ["git", "update-index", flag, "note.txt"],
            "expected_head": git(wt, "rev-parse", "HEAD"),
        },
    )
    with pytest.raises(TaskError, match="index flags"):
        await plan.execute(policy, CODEX, str, refresh)
    assert git(wt, "ls-files", "-v", "note.txt") == "H note.txt"


@pytest.mark.skipif(not CODEX, reason="native sandbox required")
@pytest.mark.parametrize("failure", ["checkout", "ref"])
async def test_partial_checkout_error_restores_worktree_index_and_head(site, failure, monkeypatch):
    from codex_chatgpt_bridge.task_mounts import MountTargets

    _, _, args = site
    wt = Path(args["worktree"])
    (wt / "a.txt").write_text("original\n")
    (wt / "b.txt").write_text("keep on failure\n")
    git(wt, "add", "a.txt", "b.txt")
    git(wt, "commit", "-m", "baseline")
    base = git(wt, "rev-parse", "HEAD")
    git(wt, "switch", "-c", "new-tree")
    (wt / "a.txt").write_text("replacement\n")
    git(wt, "rm", "b.txt")
    (wt / "new.txt").write_text("incoming\n")
    blocked = wt / "z-readonly"
    blocked.mkdir()
    (blocked / "last.txt").write_text("last file\n")
    git(wt, "add", "a.txt", "new.txt", "z-readonly/last.txt")
    git(wt, "commit", "-m", "multi-file change")
    target = git(wt, "rev-parse", "HEAD")
    git(wt, "switch", args["branch"])
    if failure == "checkout":
        blocked.mkdir()
        blocked.chmod(0o555)
    else:

        async def fail_ref(self, *unused):
            assert (wt / "a.txt").read_text() == "replacement\n"
            assert not (wt / "b.txt").exists()
            assert (blocked / "last.txt").read_text() == "last file\n"
            assert git(wt, "diff", "--cached", "--name-only", target) == ""
            raise OSError("simulated ref failure after installing the index")

        monkeypatch.setattr(GitChange, "update_branch", fail_ref)
    mounts = MountTargets()
    try:
        if failure == "checkout" and os.access(blocked, os.W_OK):
            pytest.skip("requires a filesystem enforcing normal directory permissions")
        plan, policy, refresh = make(
            site, args | {"expected_head": base, "argv": ["git", "merge", "--ff-only", target]}
        )
        mounts.prepare(policy)
        old_index = (plan.admin / "index").read_bytes()
        with pytest.raises((TaskError, PermissionError) if failure == "checkout" else OSError):
            await plan.execute(policy, CODEX, str, refresh)
        assert (wt / "a.txt").read_text() == "original\n"
        assert (wt / "b.txt").read_text() == "keep on failure\n"
        assert not (wt / "new.txt").exists()
        assert not (blocked / "last.txt").exists()
        assert blocked.exists() == (failure == "checkout")
        assert list(wt.rglob(".bridge-checkout-*")) == []
        assert (plan.admin / "index").read_bytes() == old_index
        assert git(wt, "rev-parse", "HEAD") == base
    finally:
        if failure == "checkout":
            blocked.chmod(0o755)
        mounts.close()


@pytest.mark.parametrize("scope", ["project", "file_only", "untracked_sibling"])
def test_checkout_prunes_only_authorized_empty_parents(tmp_path, scope):
    from codex_chatgpt_bridge.git_checkout import install_checkout

    root = tmp_path / "repo"
    leaf = root / "src/module/old"
    leaf.parent.mkdir(parents=True)
    leaf.write_text("old")
    policy = {str(root): "write"}
    if scope == "file_only":
        policy = {str(root): "read", str(leaf): "write"}
    if scope == "untracked_sibling":
        (root / "src/local").write_text("local edits")
    with install_checkout(root, {"src/module/old": leaf.stat()}, tmp_path, set(), policy):
        assert not leaf.exists()
    assert (root / "src/module").exists() == (scope == "file_only")
    assert (root / "src").exists() == (scope != "project")
    if scope == "untracked_sibling":
        assert (root / "src/local").read_text() == "local edits"


@pytest.mark.skipif(not CODEX, reason="native sandbox required")
async def test_publish_index_format_change(site):
    _, _, args = site
    wt = Path(args["worktree"])
    git(wt, "add", "note.txt")
    git(wt, "commit", "-qm", "track note")
    head = git(wt, "rev-parse", "HEAD")
    for version in (4, 2):
        plan, policy, refresh = make(
            site,
            args
            | {
                "expected_head": head,
                "argv": ["git", "update-index", f"--index-version={version}"],
                "affected_paths": [],
            },
        )
        assert "Applied" in await plan.execute(policy, CODEX, str, refresh)
        assert int.from_bytes((plan.admin / "index").read_bytes()[4:8], "big") == version
        assert git(wt, "rev-parse", "HEAD") == head
        assert (wt / "note.txt").read_text() == "fixture\n"


async def test_required_tag_signing_rejects_lightweight_publication(site, monkeypatch):
    _, _, args = site
    wt = Path(args["worktree"])
    if args["branch"] != "main":
        pytest.skip("metadata creation requires the primary checkout")
    git(wt, "config", "tag.gpgSign", "true")
    request = args | {"argv": ["git", "tag", "release"]}
    plan, policy, refresh = make(site, request)

    def runner(*params):
        async def run(argv, phase, *rules, **kw):
            return subprocess.check_output(argv, cwd=wt)

        return run

    monkeypatch.setattr(GitChange, "runner", runner)
    with pytest.raises(TaskError, match="signed tags"):
        await plan.execute(policy, CODEX, str, refresh)
    assert git(wt, "tag", "--list", "release") == ""


@pytest.mark.skipif(not CODEX, reason="native sandbox required")
async def test_reject_unrepresented_repository_metadata(site):
    _, _, args = site
    wt = Path(args["worktree"])
    (wt / "note.txt").unlink()
    plan, policy, refresh = make(
        site, args | {"argv": ["git", "update-ref", "REVIEW_MARK", "HEAD"]}
    )
    with pytest.raises(TaskError, match="metadata outside"):
        await plan.execute(policy, CODEX, str, refresh)
    assert not (plan.admin / "REVIEW_MARK").exists()
