import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from codex_chatgpt_bridge.config import BridgeConfig, BridgeGrant, load_config, save_config
from codex_chatgpt_bridge.gateway import LocalGateway
from codex_chatgpt_bridge.mcp import create_app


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
        git_repo_grant_roots=[projects],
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
    assert "grant_path" not in tools and "revoke_grant" not in tools
    assert not tools["grant_git_repo"]["annotations"]["readOnlyHint"]
    assert "grant_git_repo" in call("bridge_status")["tools"]

    requested = {"path": str(existing), "write": True, "execute": True}
    result = call("grant_git_repo", **requested)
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
    assert call("grant_git_repo", path=str(existing)) == {**result, "changed": False}
    session = call("codex_session_start", cwd=str(existing), permission_level="repo_edit")
    assert session.get("approval_mode") == "auto_review", session

    assert (
        call("codex_session_start", cwd=str(repo), permission_level="repo_edit")["code"] == -32000
    )
    new_grant = call("grant_git_repo", path=str(repo), write=True, execute=True)
    assert new_grant["grant"]["path"] == str(repo), new_grant
    assert call("codex_session_start", cwd=str(repo), permission_level="repo_edit")[
        "bridge_session_id"
    ]
    updated = load_config(config_path)
    assert updated.global_read and updated.global_file_review
    assert updated.grants[0].review_write_paths == ["review"]
    assert updated.grants[0].default_approval_mode == "auto_review"


def test_mcp_rejects_paths_outside_allowed_git_checkouts(site):
    root, repo, _, config_path, _, call = site
    outside = create_repo(root / "projects-other")
    symlink = repo.parent / "link"
    symlink.symlink_to(outside, target_is_directory=True)
    subdir = repo / "subdir"
    subdir.mkdir()
    not_git = repo.parent / "plain"
    not_git.mkdir()
    worktree = repo.parent / "worktree"
    git(outside, "worktree", "add", "--detach", str(worktree), "HEAD")
    excluded = create_repo(repo.parent / "excluded")
    denied = create_repo(repo.parent / "denied")
    config = load_config(config_path)
    config.global_read_exclude = [excluded]
    config.grants.append(BridgeGrant(path=denied, read=False))
    save_config(config, config_path)

    for path in (outside, symlink, subdir, not_git, worktree, excluded, denied, Path("repo")):
        result = call("grant_git_repo", path=str(path), write=True, execute=True)
        assert result["code"] == -32000, (path, result)
    assert call("grant_git_repo", path=str(repo), write="true")["code"] == -32602
    assert load_config(config_path) == config


def test_mcp_disables_chat_grants_when_operator_removes_roots(site):
    _, repo, _, config_path, rpc, call = site
    config = load_config(config_path)
    config.git_repo_grant_roots = []
    save_config(config, config_path)
    assert "grant_git_repo" not in {tool["name"] for tool in rpc("tools/list")["result"]["tools"]}
    assert call("grant_git_repo", path=str(repo))["code"] == -32602
    assert load_config(config_path) == config
