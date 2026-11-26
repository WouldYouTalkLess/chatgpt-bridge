import asyncio
import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from codex_chatgpt_bridge import review_mcp
from codex_chatgpt_bridge.config import BridgeConfig, BridgeGrant, save_config
from codex_chatgpt_bridge.gateway import LocalGateway
from codex_chatgpt_bridge.reviewed_file import FileChange
from codex_chatgpt_bridge.task_review import ReviewedTurn
from codex_chatgpt_bridge.task_store import TaskError


def args(path, operation="create", **kwargs):
    return {"path": str(path), "operation": operation, "justification": "test note", **kwargs}


@pytest.fixture
def site(tmp_path, monkeypatch):
    home = tmp_path / "home"
    project = home / "project"
    worktree = project / "worktree"
    worktree.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    cfg = BridgeConfig(
        global_read=True,
        global_file_review=True,
        enable_codex_tasks=True,
        grants=[
            BridgeGrant(
                path=project,
                read=True,
                write=True,
                execute=True,
                default_approval_mode="auto_review",
            )
        ],
    )
    path = home / "bridge/state/config.toml"
    save_config(cfg, path)
    return cfg, LocalGateway(cfg, config_path=path), worktree


async def test_scopes_and_account_notes(site):
    cfg, g, wt = site
    opts = dict(cwd=str(wt), permission_level="repo_edit", target_paths=[str(wt)])
    new = await g.codex_session_start(**opts)
    assert new["global_file_review"] and new["approval_mode"] == "auto_review"
    task = await g.codex_task_submit(
        bridge_session_id=new["bridge_session_id"], prompt="audit", idempotency_key="resume"
    )
    assert task["global_file_review"]
    ro = await g.codex_session_start(cwd=str(wt), permission_level="read_only")
    assert "global_file_review" not in ro
    policies = g.check_scope(new)
    assert {k for k, v in policies.items() if v == "write"} == {str(wt)}
    home = Path.home()
    note = home / ".codex/review-note.txt"
    note.parent.mkdir()
    change = FileChange.parse(args(note, content="123"))
    change.authorize(cfg, new, g.private_state_paths())
    change.apply()
    assert note.read_text() == "123" and policies[str(note.parent)] == "deny"
    for p in (home / ".codex/research/parameters.json", home / ".ssh/notes/experiment.json"):
        p.parent.mkdir(parents=True)
        data = FileChange.parse(args(p, content='{"length": 2}'))
        data.authorize(cfg, new, g.private_state_paths())
        data.apply()
        assert p.read_text() == '{"length": 2}'
    for p in (
        wt / "new.txt",
        wt.parent / "sibling.txt",
        home / ".codex/auth.json",
        home / ".codex/config.toml",
        home / ".codex/skills/new.txt",
        g._config_path,
        home / ".ssh/authorized_keys",
        home / ".ssh/notes/credentials.json",
        home / ".codex/sessions/foo.txt",
    ):
        with pytest.raises(TaskError):
            FileChange.parse(args(p, content="")).authorize(cfg, new, g.private_state_paths())
    for s in (ro, dict(new, global_file_review=False), dict(new, approval_mode="never")):
        with pytest.raises(TaskError):
            change.authorize(cfg, s, g.private_state_paths())
    cfg.global_file_review = False
    with pytest.raises(TaskError):
        change.authorize(cfg, new, g.private_state_paths())


def test_exact_file_effects(tmp_path):
    dest = tmp_path / "one"
    FileChange.parse(args(dest, "mkdir")).apply()
    f = dest / "example"

    def edit(op, **kw):
        FileChange.parse(args(f, op, **kw)).apply()

    def digest(s):
        return hashlib.sha256(s.encode()).hexdigest()

    edit("create", content="before")
    with pytest.raises(FileExistsError):
        edit("create", content="unexpected")
    f.chmod(0o640)
    with pytest.raises(TaskError, match="SHA-256"):
        edit("replace", content="oops", expected_sha256=digest("other"))
    edit("replace", content="after", expected_sha256=digest("before"))
    assert f.read_text() == "after" and f.stat().st_mode & 0o777 == 0o640
    edit("delete", expected_sha256=digest("after"))
    assert not list(dest.iterdir())


@pytest.mark.parametrize("status", ["denied", "timedOut", "approved"])
async def test_file_review_one_use(site, status):
    _, _, wt = site
    events = []
    change = args(wt.parent.parent / "probe.txt", content="ok")
    turn = ReviewedTurn(
        {"cwd": str(wt), "global_file_review": True},
        SimpleNamespace(output=lambda k, d: events.append((k, d)), redact=str),
        "/usr/bin/false",
    )
    notice = {
        "item": {
            "id": "item1",
            "type": "mcpToolCall",
            "server": review_mcp.SERVER,
            "tool": review_mcp.FILE,
            "arguments": change,
        }
    }
    turn.notice("item/started", notice)
    native = {
        "reviewId": "official-1",
        "targetItemId": "item1",
        "action": {"type": "mcpToolCall", "server": review_mcp.SERVER, "toolName": review_mcp.FILE},
        "review": {"status": "inProgress"},
    }
    turn.notice("item/autoApprovalReview/started", native)
    decision = {**native, "decisionSource": "agent", "review": {"status": status}}
    if status == "approved":
        turn.notice("item/autoApprovalReview/completed", decision)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(
                turn.claim(review_mcp.FILE, dict(change, content="altered")), 0.02
            )
        assert await turn.claim(review_mcp.FILE, change) == "official-1"
    else:
        with pytest.raises(TaskError):
            turn.notice("item/autoApprovalReview/completed", decision)
        assert events[-1][1]["failure_stage"] == "review"
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(turn.claim(review_mcp.FILE, change), 0.02)
    assert events[-1][1]["operation"] == "global_file"
