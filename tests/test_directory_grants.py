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
        enable_codex_tasks=True,
        directory_grant_roots=[projects],
        grants=[
            BridgeGrant(
                path=existing,
                name="existing grant",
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
        },
    }
    assert call("grant_directory", path=str(existing)) == {**result, "changed": False}
    session = call("codex_session_start", cwd=str(existing))
    assert session["permission_level"] == "native", session

    assert call("codex_session_start", cwd=str(repo))["permission_level"] == "native"
    new_grant = call("grant_directory", path=str(repo), write=True, execute=True)
    assert new_grant["grant"]["path"] == str(repo), new_grant
    assert call("codex_session_start", cwd=str(repo))["bridge_session_id"]
    updated = load_config(config_path)
    assert updated.global_read and updated.grants[0].write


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
    assert call("codex_session_start", cwd=str(plain))["permission_level"] == "native"
    call("grant_directory", path=str(plain), execute=True)
    assert call("codex_session_start", cwd=str(plain))["bridge_session_id"]

    subdir = repo / "subdir"
    subdir.mkdir()
    assert call("grant_directory", path=str(subdir), write=True)["grant"]["path"] == str(subdir)
    grants = {grant.resolved_path: grant for grant in load_config(config_path).grants}
    assert grants[plain].read and grants[plain].write and grants[plain].execute
    assert grants[subdir].write and not grants[subdir].execute


def test_native_delegation_does_not_need_a_directory_grant(site):
    _, repo, _, config_path, _, call = site
    before = load_config(config_path)
    assert call("codex_session_start", cwd=str(repo))["permission_level"] == "native"
    assert call("grant_directory", path=str(repo), project_edit=True)["code"] == -32602
    assert load_config(config_path) == before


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
        excluded,
        denied,
        Path("repo"),
    ):
        result = call("grant_directory", path=str(path), write=True, execute=True)
        assert result["code"] == -32000, (path, result)
    assert call("grant_directory", path=str(repo), write="true")["code"] == -32602
    assert call("grant_git_repo", path=str(repo))["code"] == -32602
    assert load_config(config_path) == config
    # The project directory is authorized independently of Git's metadata layout.
    assert call("grant_directory", path=str(worktree), write=True)["grant"]["write"]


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
