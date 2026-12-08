import asyncio
import json
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient

from codex_chatgpt_bridge.config import BridgeConfig, BridgeGrant, load_config, save_config
from codex_chatgpt_bridge.gateway import LocalGateway
from codex_chatgpt_bridge.mcp import create_app
from codex_chatgpt_bridge.reviewed_git import GitChange
from codex_chatgpt_bridge.task_policy import authorize, scope_for


def git(cwd, *args):
    return subprocess.check_output(["git", "-C", str(cwd), *args], stderr=subprocess.PIPE)


def create_repo(path):
    path.mkdir()
    git(path, "init", "-q")
    git(path, "config", "user.name", "Bridge fixture")
    git(path, "config", "user.email", "fixture@example.invalid")
    (path / "main.py").write_text("value = 1\n", encoding="utf-8")
    git(path, "add", ".")
    git(path, "commit", "-qm", "Fixture")
    return path


@pytest.fixture
def init_reviewer(monkeypatch):
    from codex_chatgpt_bridge import git_init, review_mcp
    from codex_chatgpt_bridge.task_review import ReviewedTurn
    from codex_chatgpt_bridge.task_worker import AppWorker

    decision = {"status": "approved"}

    async def reviewed(worker, task, sink):
        scope = json.loads(task["scope"])
        args = git_init.GitInit.plan(Path(scope["cwd"]), scope["git_init_branch"]).arguments
        sink.before_turn()
        sink.running("fixture-turn")
        with sink.store.transaction(False) as db:
            current = sink.store.task(db, task["id"])
            assert sink.store.view(db, current)["initialized"] is None
        turn = ReviewedTurn(scope, sink, "/usr/bin/git")
        assert turn.tools == (review_mcp.GIT,)
        turn.notice(
            "item/started",
            {
                "item": {
                    "type": "mcpToolCall",
                    "server": review_mcp.SERVER,
                    "id": "init",
                    "tool": review_mcp.GIT,
                    "arguments": args,
                }
            },
        )
        event = {
            "reviewId": "fixture-review",
            "targetItemId": "init",
            "decisionSource": "agent",
            "action": {
                "type": "mcpToolCall",
                "server": review_mcp.SERVER,
                "toolName": review_mcp.GIT,
            },
        }
        turn.notice("item/autoApprovalReview/started", event | {"review": {"status": "inProgress"}})
        turn.notice("item/autoApprovalReview/completed", event | {"review": decision})
        with sink.store.transaction(False) as db:
            current = sink.store.task(db, task["id"])
            assert sink.store.view(db, current | {"state": "interrupted"})["initialized"] is None
        reader = asyncio.StreamReader()
        reader.feed_data(json.dumps({"name": review_mcp.GIT, "arguments": args}).encode() + b"\n")
        await turn.handle(reader, Mock(drain=AsyncMock()))
        if turn.error:
            from codex_chatgpt_bridge.task_store import TaskError

            raise TaskError(turn.error)
        assert turn.initialized
        return "Initialized"

    def runner(*params):
        async def run(argv, phase, rules, *, cwd, network=False):
            assert not network and not any(k != str(cwd) and v == "write" for k, v in rules.items())
            return subprocess.run(
                argv,
                cwd=cwd,
                capture_output=True,
                check=True,
                env={
                    "PATH": "/usr/bin:/bin",
                    "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_CONFIG_GLOBAL": "/dev/null",
                },
            ).stdout

        return run

    monkeypatch.setattr(AppWorker, "run", reviewed)
    monkeypatch.setattr(git_init, "git_runner", runner)
    return decision


@pytest.fixture
def site(tmp_path):
    projects = tmp_path / "projects"
    projects.mkdir()
    repo = create_repo(projects / "repo")
    existing = create_repo(projects / "existing")
    (existing / "review").mkdir()
    config = BridgeConfig(
        auth_token="test-grant-token",
        global_read=True,
        global_file_review=True,
        enable_codex_tasks=True,
        directory_grant_roots=[projects],
        grants=[
            BridgeGrant(
                path=existing,
                name="existing grant",
                default_approval_mode="auto_review",
                review_git_changes=True,
                review_write_paths=["review"],
            )
        ],
    )
    config_path = tmp_path / "state" / "config.toml"
    save_config(config, config_path)
    assert load_config(config_path) == config
    app = create_app(LocalGateway(config, config_path=config_path))
    with TestClient(app) as client:

        def rpc(method, params=None):
            reply = client.post(
                "/mcp",
                headers={"Authorization": "Bearer " + config.auth_token},
                json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
            )
            assert reply.status_code == 200
            return reply.json()

        def call(name, **arguments):
            response = rpc("tools/call", {"name": name, "arguments": arguments})
            return response.get("error") or response["result"]["structuredContent"]

        yield tmp_path, repo, existing, config_path, rpc, call


def test_mcp_grant_retains_global_read_and_approval_settings(site):
    _, repo, existing, config_path, rpc, call = site
    tools = {tool["name"]: tool for tool in rpc("tools/list")["result"]["tools"]}
    assert {"grant_path", "revoke_grant", "grant_git_repo"}.isdisjoint(tools)
    assert not tools["grant_directory"]["annotations"]["readOnlyHint"]
    assert "grant_directory" in call("bridge_status")["tools"]

    requested = {"path": str(existing), "write": True, "execute": True}
    result = call("grant_directory", **requested)
    assert result == {
        "changed": True,
        "grant": {
            **requested,
            "name": "existing grant",
            "read": True,
            "default_approval_mode": "auto_review",
            "review_git_changes": True,
            "review_write_paths": ["review"],
        },
    }
    assert call("grant_directory", path=str(existing)) == {**result, "changed": False}
    session = call("codex_session_start", cwd=str(existing), permission_level="repo_edit")
    assert session.get("approval_mode") == "auto_review", session

    assert (
        call("codex_session_start", cwd=str(repo), permission_level="repo_edit")["code"] == -32000
    )
    new_grant = call("grant_directory", path=str(repo), write=True, execute=True)
    assert new_grant["grant"]["path"] == str(repo), new_grant
    assert call("codex_session_start", cwd=str(repo), permission_level="repo_edit")[
        "bridge_session_id"
    ]
    updated = load_config(config_path)
    assert updated.global_read and updated.global_file_review
    assert updated.grants[0].review_write_paths == ["review"]
    assert updated.grants[0].default_approval_mode == "auto_review"


def test_mcp_grants_plain_directory_and_nested_folder(site):
    _, repo, _, config_path, _, call = site
    plain = repo.parent / "plain"
    plain.mkdir()
    file = plain / "notes.txt"
    file.write_text("original", encoding="utf-8")
    assert call("write_file", path=str(file), content="modified")["code"] == -32000

    result = call("grant_directory", path=str(plain))
    assert result["grant"]["read"] is True
    assert result["grant"]["write"] is False
    assert result["grant"]["execute"] is False
    assert call("read_file", path=str(file))["text"] == "original"
    assert call("write_file", path=str(file), content="modified")["code"] == -32000

    result = call("grant_directory", path=str(plain), write=True)
    assert result["grant"]["write"] is True
    assert result["grant"]["execute"] is False
    assert call("write_file", path=str(file), content="modified")["bytes"] == 8
    assert file.read_text(encoding="utf-8") == "modified"
    assert call("grant_directory", path=str(plain)) == {**result, "changed": False}
    assert call("codex_session_start", cwd=str(plain))["code"] == -32000
    call("grant_directory", path=str(plain), execute=True)
    assert call("codex_session_start", cwd=str(plain), permission_level="local_file_write")[
        "bridge_session_id"
    ]

    subdir = repo / "subdir"
    subdir.mkdir()
    assert call("grant_directory", path=str(subdir), write=True)["grant"]["path"] == str(subdir)
    grants = {grant.resolved_path: grant for grant in load_config(config_path).grants}
    assert grants[plain].read and grants[plain].write and grants[plain].execute
    assert grants[subdir].write and not grants[subdir].execute


def test_mcp_grants_reviewed_git_explicitly_without_changing_approval_default(init_reviewer, site):
    _, repo, _, config_path, rpc, call = site
    plain = repo.parent / "git-project"
    plain.mkdir()
    schema = next(
        tool["inputSchema"]
        for tool in rpc("tools/list")["result"]["tools"]
        if tool["name"] == "grant_directory"
    )
    assert schema["properties"]["review_git_changes"]["default"] is False
    before = load_config(config_path)
    result = call("grant_directory", path=str(plain), write=True, review_git_changes=True)
    assert result["code"] == -32000
    assert load_config(config_path) == before

    basic = call("grant_directory", path=str(plain), write=True, execute=True)
    assert not basic["grant"]["review_git_changes"]
    upgraded = call("grant_directory", path=str(plain), review_git_changes=True)
    assert upgraded["changed"]
    assert upgraded["grant"]["review_git_changes"] is True
    assert upgraded["grant"]["default_approval_mode"] == "never"
    assert call("grant_directory", path=str(plain), review_git_changes=False) == {
        **upgraded,
        "changed": False,
    }
    listed = next(g for g in call("list_grants")["grants"] if g["path"] == str(plain))
    assert listed["review_git_changes"] is True and listed["default_approval_mode"] == "never"
    assert call("git_init", path=str(plain))["initialized"]
    session = call(
        "codex_session_start",
        cwd=str(plain),
        permission_level="repo_edit",
        approval_mode="auto_review",
    )
    assert session["approval_mode"] == "auto_review", session
    cfg = load_config(config_path)
    assert cfg.grants[0] == before.grants[0]
    (plain / "note.txt").write_text("first commit\n", encoding="utf-8")
    scope = scope_for(
        None, cwd=str(plain), permission_level="repo_edit", approval_mode="auto_review"
    )
    plan = GitChange.authorize(
        cfg,
        scope,
        authorize(cfg, scope),
        {
            "worktree": str(plain),
            "branch": "main",
            "expected_head": None,
            "argv": ["git", "add", "--", "note.txt"],
            "justification": "fixture",
        },
    )
    assert plan.operation == "git_add"
    assert call(
        "grant_directory", path=str(repo), write=True, execute=True, review_git_changes=True
    )["grant"]["review_git_changes"]


def test_mcp_reviewed_git_grants_preserve_root_and_metadata_protections(site):
    _, repo, _, config_path, _, call = site
    alias = repo.parent / "alias"
    alias.symlink_to(repo, target_is_directory=True)
    linked = repo.parent / "linked"
    git(repo, "worktree", "add", "--detach", str(linked), "HEAD")
    excluded = create_repo(repo.parent / "excluded-metadata")
    denied = create_repo(repo.parent / "restricted-metadata")
    config = load_config(config_path)
    config.global_read_exclude = [excluded / ".git/config"]
    config.grants.append(BridgeGrant(path=denied / ".git/HEAD", read=False))
    save_config(config, config_path)
    for path in (alias, linked, excluded, denied):
        result = call(
            "grant_directory", path=str(path), write=True, execute=True, review_git_changes=True
        )
        assert result["code"] == -32000, (path, result)
        assert load_config(config_path) == config
    assert call("grant_directory", path=str(repo), review_git_changes="true")["code"] == -32602
    assert load_config(config_path) == config


def test_mcp_rejects_paths_outside_allowed_directories_and_protected_paths(site):
    root, repo, _, config_path, _, call = site
    outside = create_repo(root / "projects-other")
    symlink = repo.parent / "link"
    symlink.symlink_to(outside, target_is_directory=True)
    worktree = repo.parent / "worktree"
    git(outside, "worktree", "add", "--detach", str(worktree), "HEAD")
    excluded = create_repo(repo.parent / "excluded")
    denied = create_repo(repo.parent / "denied")
    sensitive = repo.parent / ".ssh"
    sensitive.mkdir()
    agents = repo / ".agents"
    agents.mkdir()
    missing = repo.parent / "missing"
    config = load_config(config_path)
    config.global_read_exclude = [excluded]
    config.grants.append(BridgeGrant(path=denied, read=False))
    save_config(config, config_path)

    for path in (
        outside,
        symlink,
        repo / "main.py",
        repo / ".git",
        sensitive,
        agents,
        missing,
        worktree,
        excluded,
        denied,
        Path("repo"),
    ):
        result = call("grant_directory", path=str(path), write=True, execute=True)
        assert result["code"] == -32000, (path, result)
        result = call(
            "grant_directory", path=str(path), write=True, execute=True, review_git_changes=True
        )
        assert result["code"] == -32000, (path, result)
    assert call("grant_directory", path=str(repo), write="true")["code"] == -32602
    assert call("grant_git_repo", path=str(repo))["code"] == -32602
    assert load_config(config_path) == config


def test_mcp_disables_chat_grants_when_operator_removes_roots(site):
    _, repo, _, config_path, rpc, call = site
    config = load_config(config_path)
    config.directory_grant_roots = []
    save_config(config, config_path)
    names = {tool["name"] for tool in rpc("tools/list")["result"]["tools"]}
    assert {"grant_directory", "git_init"}.isdisjoint(names)
    assert call("grant_directory", path=str(repo))["code"] == -32602
    assert call("git_init", path=str(repo))["code"] == -32602
    assert load_config(config_path) == config


def test_git_init_creates_empty_repo_without_changing_grants_or_files(
    init_reviewer, site, monkeypatch
):
    root, repo, _, config_path, rpc, call = site
    project = repo.parent / "new-project"
    project.mkdir()
    source = project / "main.py"
    source.write_text("value = 2\n", encoding="utf-8")
    tools = {tool["name"]: tool for tool in rpc("tools/list")["result"]["tools"]}
    assert not tools["git_init"]["annotations"]["readOnlyHint"]
    assert tools["git_init"]["inputSchema"]["additionalProperties"] is False
    assert "git_init" in call("bridge_status")["tools"]
    assert call("git_init", path=str(project))["code"] == -32000
    call("grant_directory", path=str(project), write=True, execute=True)
    before = load_config(config_path)

    # A bridge process may have inherited Git environment settings. Initialization
    # must not use those settings to select another Git directory or copy templates.
    template = root / "template"
    template.mkdir()
    (template / "unexpected").write_text("do not copy", encoding="utf-8")
    with monkeypatch.context() as env:
        env.setenv("GIT_DIR", str(repo / ".git"))
        env.setenv("GIT_TEMPLATE_DIR", str(template))
        assert call("git_init", path=str(project)) == {
            "path": str(project),
            "initial_branch": "main",
            "initialized": True,
        }

    assert git(project, "rev-parse", "--show-toplevel").strip() == str(project).encode()
    assert git(project, "symbolic-ref", "HEAD").strip() == b"refs/heads/main"
    assert git(project, "status", "--porcelain") == b"?? main.py\n"
    assert not (project / ".git" / "unexpected").exists()
    assert source.read_text(encoding="utf-8") == "value = 2\n"
    assert load_config(config_path) == before

    head = (project / ".git/HEAD").read_bytes()
    assert call("git_init", path=str(project), initial_branch="other")["code"] == -32000
    assert call("write_file", path=str(project / ".git/HEAD"), content="bad")["code"] == -32000
    assert (project / ".git/HEAD").read_bytes() == head


def test_git_init_requires_explicit_full_grant_and_valid_branch(init_reviewer, site):
    _, repo, _, config_path, _, call = site
    project = repo.parent / "new-project"
    project.mkdir()
    nested = project / "nested"
    nested.mkdir()

    for permissions in ({}, {"write": True}, {"execute": True}):
        # Rebuild from the original config so each case lacks at least one permission.
        config = load_config(config_path)
        config.grants = [g for g in config.grants if g.resolved_path != project]
        save_config(config, config_path)
        call("grant_directory", path=str(project), **permissions)
        assert call("git_init", path=str(project))["code"] == -32000
        assert not (project / ".git").exists()

    call("grant_directory", path=str(project), write=True, execute=True)
    assert call("git_init", path=str(nested))["code"] == -32000
    assert call("git_init", path=str(project), initial_branch="bad..branch")["code"] == -32000
    assert call("git_init", path=str(project), initial_branch=True)["code"] == -32602
    assert call("git_init", path=str(project), args=["--bare"])["code"] == -32602
    assert not (project / ".git").exists()
    assert call("git_init", path=str(project), initial_branch="dev/topic")["initialized"]
    assert git(project, "symbolic-ref", "HEAD").strip() == b"refs/heads/dev/topic"


def test_git_init_denies_outside_and_protected_paths_and_existing_metadata(site):
    root, repo, _, config_path, _, call = site
    projects = repo.parent
    outside = root / "outside"
    excluded = projects / "excluded"
    restricted = projects / "restricted"
    sensitive = projects / ".ssh"
    state = config_path.parent
    link = projects / "link"
    for path in (outside, excluded, restricted, sensitive):
        path.mkdir()
    link.symlink_to(outside, target_is_directory=True)
    config = load_config(config_path)
    config.global_read_exclude = [excluded]
    config.grants.extend(
        BridgeGrant(path=path, read=True, write=True, execute=True)
        for path in (outside, excluded, restricted, sensitive, state, repo)
    )
    config.grants.append(BridgeGrant(path=restricted / ".git/HEAD", read=False))
    save_config(config, config_path)

    for path in (outside, excluded, restricted, sensitive, state, link, repo, repo / ".git"):
        assert call("git_init", path=str(path))["code"] == -32000, path

    for kind in ("directory", "file", "symlink"):
        project = projects / kind
        project.mkdir()
        metadata = project / ".git"
        assert call("grant_directory", path=str(project), write=True, execute=True)["grant"]
        if kind == "directory":
            metadata.mkdir()
        elif kind == "file":
            metadata.write_text("original", encoding="utf-8")
        else:
            metadata.symlink_to(outside / "missing")
        assert call("git_init", path=str(project))["code"] == -32000
        if kind == "directory":
            assert not list(metadata.iterdir())
        elif kind == "file":
            assert metadata.read_text(encoding="utf-8") == "original"
        else:
            assert metadata.is_symlink() and not metadata.exists()


def test_git_init_does_not_replace_metadata_appearing_during_staging(
    init_reviewer, site, monkeypatch
):
    _, repo, _, _, _, call = site
    project = repo.parent / "new-project"
    project.mkdir()
    assert call("grant_directory", path=str(project), write=True, execute=True)["grant"]
    run = subprocess.run

    def concurrent_init(argv, **kwargs):
        result = run(argv, **kwargs)
        if argv[:2] == ["/usr/bin/git", "init"]:
            (project / ".git").mkdir()
            (project / ".git/marker").write_text("keep this", encoding="utf-8")
        return result

    monkeypatch.setattr(subprocess, "run", concurrent_init)
    assert call("git_init", path=str(project))["code"] == -32000
    assert [p.name for p in (project / ".git").iterdir()] == ["marker"]
    assert (project / ".git/marker").read_text(encoding="utf-8") == "keep this"


def test_git_init_official_denial_prevents_publication(init_reviewer, site):
    _, repo, _, _, _, call = site
    dest = repo.parent / "denied-init"
    dest.mkdir()
    call("grant_directory", path=str(dest), write=True, execute=True)
    init_reviewer["status"] = "denied"
    assert "denied" in call("git_init", path=str(dest))["message"]
    assert not (dest / ".git").exists()
