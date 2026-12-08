import json
import os
import shutil
import subprocess

import pytest

from codex_chatgpt_bridge.config import BridgeConfig, BridgeGrant
from codex_chatgpt_bridge.git_workflow import GitWorkflowStore
from codex_chatgpt_bridge.task_mounts import MountTargets
from codex_chatgpt_bridge.task_policy import authorize, scope_for
from codex_chatgpt_bridge.task_store import TaskError

CODEX = os.getenv("BRIDGE_TEST_CODEX") or shutil.which("codex")
pytestmark = pytest.mark.skipif(not CODEX, reason="native sandbox required")


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


@pytest.fixture
def integration(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    git(root, "init", "-b", "main")
    git(root, "config", "user.name", "Fixture")
    git(root, "config", "user.email", "fixture@localhost")
    (root / "file.txt").write_text("base\n")
    git(root, "add", "file.txt")
    git(root, "commit", "-m", "base")
    git(root, "switch", "-c", "topic")
    (root / "file.txt").write_text("topic\n")
    git(root, "commit", "-am", "topic")
    topic = git(root, "rev-parse", "HEAD")
    git(root, "switch", "main")
    (root / "file.txt").write_text("main\n")
    git(root, "commit", "-am", "main")
    head = git(root, "rev-parse", "HEAD")
    cfg = BridgeConfig(
        enable_codex_tasks=True,
        grants=[
            BridgeGrant(
                path=root,
                read=True,
                write=True,
                execute=True,
                review_git_changes=True,
                default_approval_mode="auto_review",
            )
        ],
    )
    scope = scope_for(
        None, cwd=str(root), permission_level="repo_edit", approval_mode="auto_review"
    )
    policy = authorize(cfg, scope)
    args = dict(
        worktree=str(root),
        branch="main",
        expected_head=head,
        transaction_id="integration",
        justification="test native integration",
    )
    state = tmp_path / "durable"
    session = "session"
    mounts = MountTargets()
    mounts.prepare(policy)

    async def action(kind, argv=None, revision=None, affected=None):
        # Fresh store object for each call mimics a restarted service.
        store = GitWorkflowStore(state)
        values = args | {"transaction_action": kind}
        if argv is not None:
            values["argv"] = argv
        if revision is not None:
            values["revision"] = revision
        if affected is not None:
            values["affected_paths"] = affected

        def refresh(*, locked=False):
            return store.authorize(cfg, scope, policy, session, values, locked=locked)

        operation = refresh()
        return json.loads(await operation.execute(policy, CODEX, str, refresh))

    def inspect(path=None, owner=session):
        request = {"transaction_id": args["transaction_id"]}
        if path is not None:
            request["path"] = path
        return GitWorkflowStore(state).inspect(cfg, scope, policy, owner, request)

    try:
        yield root, head, topic, action, inspect, cfg
    finally:
        mounts.close()


@pytest.mark.parametrize("verb", ["merge", "rebase", "cherry-pick"])
async def test_durable_conflict_integration(integration, verb):
    root, head, topic, action, inspect, _ = integration
    argv = ["git", verb, *(["--no-ff", "--no-commit"] if verb == "merge" else []), topic]
    started = await action("start", argv)
    assert started["state"] == "pending"
    assert started["conflicts"] == ["file.txt"]
    assert git(root, "rev-parse", "HEAD") == head
    assert (root / "file.txt").read_text() == "main\n"
    assert not (root / ".git/MERGE_HEAD").exists()
    with pytest.raises(TaskError):
        inspect(owner="different-session")

    content = inspect("file.txt")["content"]
    assert "<<<<<<<" in content
    patch = "*** Begin Patch\n*** Update File: file.txt\n@@\n"
    patch += "".join("-" + line for line in content.splitlines(keepends=True))
    patch += "+resolved\n*** End Patch"
    if verb == "merge":
        with pytest.raises(TaskError, match="affected_paths"):
            await action("step", ["apply_patch", patch], started["revision"], ["unrelated.txt"])
        assert inspect()["revision"] == started["revision"]
        assert inspect("file.txt")["content"] == content
    edited = await action("step", ["apply_patch", patch], started["revision"], ["file.txt"])
    assert edited["state"] == "pending"
    assert inspect("file.txt")["content"] == "resolved\n"
    staged = await action(
        "step", ["git", "add", "--", "file.txt"], edited["revision"], ["file.txt"]
    )
    assert staged["conflicts"] == []
    result = await action("step", ["git", verb, "--continue"], staged["revision"])
    assert result["state"] == "ready"
    assert result["affected_paths"] == ["file.txt"]
    assert git(root, "rev-parse", "HEAD") == head
    with pytest.raises(TaskError, match="exact affected_paths"):
        await action("publish", revision=result["revision"], affected=[])
    finished = await action("publish", revision=result["revision"], affected=["file.txt"])
    assert finished["state"] == "published"
    assert git(root, "rev-parse", "HEAD") == finished["candidate_head"]
    assert (root / "file.txt").read_text() == "resolved\n"
    assert git(root, "status", "--porcelain", "--untracked-files=no") == ""
    parents = git(root, "show", "-s", "--format=%P", "HEAD").split()
    assert parents == (
        [head, topic] if verb == "merge" else [topic] if verb == "rebase" else [head]
    )
    assert inspect()["state"] == "published"


@pytest.mark.parametrize("verb", ["merge", "rebase", "cherry-pick"])
async def test_native_abort_discards_only_candidate(integration, verb):
    root, head, topic, action, inspect, _ = integration
    pending = await action("start", ["git", verb, topic])
    aborted = await action("step", ["git", verb, "--abort"], pending["revision"])
    assert aborted["state"] == inspect()["state"] == "aborted"
    assert git(root, "rev-parse", "HEAD") == head
    assert git(root, "status", "--porcelain", "--untracked-files=no") == ""


async def test_concurrent_change_and_wrong_revision(integration):
    root, head, topic, action, inspect, cfg = integration
    pending = await action("start", ["git", "merge", "--no-ff", "--no-commit", topic])
    with pytest.raises(TaskError, match="revision"):
        await action("step", ["git", "add", "--", "file.txt"], pending["revision"] + 1)
    cfg.grants[0].review_git_changes = False
    with pytest.raises(TaskError):
        await action("step", ["git", "merge", "--abort"], pending["revision"])
    cfg.grants[0].review_git_changes = True
    git(root, "commit", "--allow-empty", "-m", "concurrent user commit")
    with pytest.raises(TaskError, match="Branch tip"):
        await action("step", ["git", "merge", "--abort"], pending["revision"])
    assert git(root, "rev-parse", "HEAD") != head
    assert inspect()["state"] == "pending"
    discarded = await action("discard", revision=pending["revision"])
    assert discarded["state"] == "aborted"


async def test_merge_no_commit_without_conflict(integration):
    root, head, topic, action, inspect, _ = integration
    parent = git(root, "merge-base", head, topic)
    git(root, "switch", "-c", "clean-topic", parent)
    (root / "new.txt").write_text("new\n")
    git(root, "add", "new.txt")
    git(root, "commit", "-m", "clean topic")
    clean = git(root, "rev-parse", "HEAD")
    git(root, "switch", "main")
    started = await action("start", ["git", "merge", "--no-ff", "--no-commit", clean])
    assert started["state"] == "pending"
    assert started["conflicts"] == []
    assert started["native_exit_code"] == 0
    assert "MERGE_HEAD" in started["pending"]
    assert not (root / "new.txt").exists()
    ready = await action("step", ["git", "commit", "-m", "reviewed merge"], started["revision"])
    assert ready["state"] == "ready"
    assert inspect()["affected_paths"] == ["new.txt"]
    published = await action("publish", revision=ready["revision"], affected=["new.txt"])
    assert published["state"] == "published"
    assert git(root, "show", "-s", "--format=%P", "HEAD").split() == [head, clean]


@pytest.mark.parametrize("verb", ["rebase", "cherry-pick"])
async def test_native_skip(integration, verb):
    root, head, topic, action, _, _ = integration
    pending = await action("start", ["git", verb, topic])
    ready = await action("step", ["git", verb, "--skip"], pending["revision"])
    assert ready["state"] == "ready"
    assert ready["candidate_head"] == (topic if verb == "rebase" else head)
    assert git(root, "rev-parse", "HEAD") == head
    finished = await action("publish", revision=ready["revision"], affected=ready["affected_paths"])
    assert finished["state"] == "published"
    assert git(root, "rev-parse", "HEAD") == ready["candidate_head"]


async def test_publication_fence_survives_restart(integration):
    root, head, topic, action, inspect, _ = integration
    pending = await action("start", ["git", "cherry-pick", topic])
    ready = await action("step", ["git", "cherry-pick", "--skip"], pending["revision"])
    store = GitWorkflowStore(root.parent / "durable")
    directory = store.directory("session", "integration")
    (directory / "publishing").write_text(ready["candidate_head"] + "\n")
    observed = inspect()
    assert observed["state"] == "publication_unconfirmed"
    assert observed["retry_safe"] is False
    with pytest.raises(TaskError, match="unconfirmed"):
        await action("publish", revision=ready["revision"], affected=ready["affected_paths"])
    with pytest.raises(TaskError, match="unconfirmed"):
        await action("discard", revision=ready["revision"])
    assert git(root, "rev-parse", "HEAD") == head


async def test_cherry_pick_no_commit(integration):
    root, head, topic, action, _, _ = integration
    started = await action("start", ["git", "cherry-pick", "--no-commit", topic])
    assert started["state"] == "pending"
    selected = await action(
        "step", ["git", "checkout", "--theirs", "--", "file.txt"], started["revision"]
    )
    staged = await action("step", ["git", "add", "--", "file.txt"], selected["revision"])
    ready = await action("step", ["git", "commit", "-m", "reviewed pick"], staged["revision"])
    assert ready["state"] == "ready"
    published = await action("publish", revision=ready["revision"], affected=["file.txt"])
    assert published["state"] == "published"
    assert (root / "file.txt").read_text() == "topic\n"
    assert git(root, "show", "-s", "--format=%P", "HEAD") == head
