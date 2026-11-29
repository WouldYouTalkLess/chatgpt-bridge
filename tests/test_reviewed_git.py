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


async def test_official_git_review_denial_never_executes(site):
    import asyncio
    from types import SimpleNamespace

    from codex_chatgpt_bridge import review_mcp
    from codex_chatgpt_bridge.task_review import ReviewedTurn

    cfg, scope, args = site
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
    assert events[-1][1]["operation"] == "git_add" and events[-1][1]["failure_stage"] == "review"
    assert git(Path(args["worktree"]), "diff", "--cached", "--name-only") == ""
    plan, _, refresh = make(site, args)
    assert plan == refresh()
    cfg.grants[0].review_git_changes = False
    with pytest.raises(TaskError):
        refresh()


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
