from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from codex_chatgpt_bridge.cli import main
from codex_chatgpt_bridge.config import BridgeConfig, BridgeGrant, load_config, save_config
from codex_chatgpt_bridge.gateway import LocalGateway
from codex_chatgpt_bridge.mcp import create_app


def test_tools_list_includes_core_tools(tmp_path: Path) -> None:
    config = BridgeConfig(auth_token="test-token", grants=[BridgeGrant(path=tmp_path)])
    app = create_app(LocalGateway(config))
    client = TestClient(app)

    response = client.post(
        "/mcp",
        headers={"Authorization": "Bearer test-token"},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )

    assert response.status_code == 200
    names = {tool["name"] for tool in response.json()["result"]["tools"]}
    assert {
        "bridge_status",
        "grant_path",
        "list_grants",
        "revoke_grant",
        "search_files",
        "set_bridge_mode",
        "read_file",
        "write_file",
    } <= names
    assert "codex_task_run" in names


def test_tools_list_requires_bearer_token(tmp_path: Path) -> None:
    config = BridgeConfig(auth_token="test-token", grants=[BridgeGrant(path=tmp_path)])
    app = create_app(LocalGateway(config))
    client = TestClient(app)

    response = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})

    assert response.status_code == 401


def test_connector_secret_url_allows_noauth_tools_list(tmp_path: Path) -> None:
    config = BridgeConfig(
        auth_token="test-token",
        connector_secret="connector-secret",
        grants=[BridgeGrant(path=tmp_path)],
    )
    app = create_app(LocalGateway(config))
    client = TestClient(app)

    response = client.post(
        "/mcp/connector-secret",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )

    assert response.status_code == 200
    tools = response.json()["result"]["tools"]
    assert tools[0]["securitySchemes"] == [{"type": "noauth"}]


def test_connector_secret_url_rejects_wrong_secret(tmp_path: Path) -> None:
    config = BridgeConfig(
        auth_token="test-token",
        connector_secret="connector-secret",
        grants=[BridgeGrant(path=tmp_path)],
    )
    app = create_app(LocalGateway(config))
    client = TestClient(app)

    response = client.post(
        "/mcp/wrong-secret",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )

    assert response.status_code == 401


def test_initialize_succeeds_with_bearer_token(tmp_path: Path) -> None:
    config = BridgeConfig(auth_token="test-token", grants=[BridgeGrant(path=tmp_path)])
    app = create_app(LocalGateway(config))
    client = TestClient(app)

    response = client.post(
        "/mcp",
        headers={"Authorization": "Bearer test-token"},
        json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
    )

    assert response.status_code == 200
    assert response.json()["result"]["capabilities"] == {"tools": {}, "resources": {}}
    response = client.post(
        "/mcp",
        headers={"Authorization": "Bearer test-token"},
        json={"id": 2, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
    )
    assert response.json()["result"]["protocolVersion"] == "2025-11-25"
    initialized = client.post(
        "/mcp",
        headers={"Authorization": "Bearer test-token"},
        json={"method": "notifications/initialized"},
    )
    assert initialized.status_code == 202 and initialized.content == b""


def test_codex_task_tool_requires_explicit_enable(tmp_path: Path) -> None:
    config = BridgeConfig(
        auth_token="test-token",
        enable_codex_tasks=True,
        grants=[BridgeGrant(path=tmp_path, execute=True)],
    )
    app = create_app(LocalGateway(config))
    client = TestClient(app)

    response = client.post(
        "/mcp",
        headers={"Authorization": "Bearer test-token"},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )

    names = {tool["name"] for tool in response.json()["result"]["tools"]}
    assert "codex_task_run" in names
    assert {
        "codex_delegate",
        "codex_session_start",
        "codex_session_continue",
        "codex_session_list",
        "codex_session_status",
    } <= names


def test_delegate_tool_profile_exposes_single_action_tool(tmp_path: Path) -> None:
    config = BridgeConfig(
        auth_token="test-token",
        enable_codex_tasks=True,
        tool_profile="delegate",
        trust_mode="full_delegate",
    )
    app = create_app(LocalGateway(config))
    client = TestClient(app)

    response = client.post(
        "/mcp",
        headers={"Authorization": "Bearer test-token"},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )

    assert response.status_code == 200
    names = {tool["name"] for tool in response.json()["result"]["tools"]}
    assert {
        "bridge_status",
        "codex_delegate",
        "codex_task_submit",
        "codex_task_status",
        "codex_task_cancel",
        "codex_task_result",
        "codex_session_status",
    } <= names
    assert not {"write_file", "grant_path", "codex_task_run", "git_init"} & names


@pytest.mark.parametrize(
    "settings", [{"tool_profile": "delegate"}, {"trust_mode": "full_delegate"}]
)
def test_git_init_hidden_outside_restricted_full_profile(tmp_path, settings):
    config = BridgeConfig(
        auth_token="test-token",
        directory_grant_roots=[tmp_path],
        grants=[BridgeGrant(path=tmp_path, read=True, write=True, execute=True)],
        **settings,
    )
    client = TestClient(create_app(LocalGateway(config)))
    headers = {"Authorization": "Bearer test-token"}
    tools = client.post("/mcp", headers=headers, json={"id": 1, "method": "tools/list"}).json()[
        "result"
    ]["tools"]
    assert "git_init" not in {tool["name"] for tool in tools}
    response = client.post(
        "/mcp",
        headers=headers,
        json={
            "id": 2,
            "method": "tools/call",
            "params": {"name": "git_init", "arguments": {"path": str(tmp_path)}},
        },
    ).json()
    assert response["error"]["code"] == -32602
    assert not (tmp_path / ".git").exists()


def test_codex_delegate_schema_uses_structured_scope(tmp_path: Path) -> None:
    config = BridgeConfig(
        auth_token="test-token",
        enable_codex_tasks=True,
        tool_profile="delegate",
        trust_mode="full_delegate",
    )
    app = create_app(LocalGateway(config))
    client = TestClient(app)

    response = client.post(
        "/mcp",
        headers={"Authorization": "Bearer test-token"},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )

    assert response.status_code == 200
    tools = response.json()["result"]["tools"]
    delegate_tool = next(tool for tool in tools if tool["name"] == "codex_delegate")
    schema = delegate_tool["inputSchema"]
    assert {
        "prompt",
        "task",
        "idempotency_key",
        "cwd",
        "expected_result",
        "execution_timeout_s",
    } <= schema["properties"].keys()
    assert {"permission_level", "approval_mode", "target_paths"}.isdisjoint(schema["properties"])
    assert "receipt" in delegate_tool["description"]
    assert not delegate_tool["annotations"]["readOnlyHint"]


def test_tools_call_codex_delegate_accepts_legacy_prompt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = BridgeConfig(
        auth_token="test-token",
        enable_codex_tasks=True,
        tool_profile="delegate",
        trust_mode="full_delegate",
    )
    gateway = LocalGateway(config, config_path=tmp_path / "config.toml")
    app = create_app(gateway)
    client = TestClient(app)

    response = client.post(
        "/mcp",
        headers={"Authorization": "Bearer test-token"},
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "codex_delegate",
                "arguments": {
                    "prompt": "legacy prompt",
                    "cwd": str(tmp_path),
                },
            },
        },
    )

    assert response.status_code == 200
    structured = response.json()["result"]["structuredContent"]
    assert structured["status"] == "queued" and structured["task_id"]
    assert structured["permission_level"] == "native"
    assert structured["bridge_session_id"]


def test_delegate_tool_profile_blocks_hidden_low_level_tools(tmp_path: Path) -> None:
    config = BridgeConfig(
        auth_token="test-token",
        enable_codex_tasks=True,
        tool_profile="delegate",
        trust_mode="full_delegate",
    )
    app = create_app(LocalGateway(config))
    client = TestClient(app)

    response = client.post(
        "/mcp",
        headers={"Authorization": "Bearer test-token"},
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "read_file", "arguments": {"path": str(tmp_path / "x.txt")}},
        },
    )

    assert response.status_code == 200
    assert "unknown tool" in response.json()["error"]["message"]


def test_tools_call_read_file(tmp_path: Path) -> None:
    note = tmp_path / "note.md"
    note.write_text("local text", encoding="utf-8")
    config = BridgeConfig(auth_token="test-token", grants=[BridgeGrant(path=tmp_path)])
    app = create_app(LocalGateway(config))
    client = TestClient(app)

    response = client.post(
        "/mcp",
        headers={"Authorization": "Bearer test-token"},
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "read_file", "arguments": {"path": str(note)}},
        },
    )

    assert response.status_code == 200
    assert response.json()["result"]["structuredContent"]["text"] == "local text"


@pytest.mark.parametrize("global_read", [False, True])
def test_running_bridge_uses_saved_grant_changes(tmp_path: Path, monkeypatch, global_read) -> None:
    config_path = tmp_path / "state" / "config.toml"
    project = tmp_path / "project"
    project.mkdir()
    note = project / "note.txt"
    note.write_text("initial text", encoding="utf-8")
    config = BridgeConfig(auth_token="test-token", enable_codex_tasks=True, global_read=global_read)
    save_config(config, config_path)
    client = TestClient(create_app(LocalGateway(config, config_path=config_path)))

    def call(name, **arguments):
        response = client.post(
            "/mcp",
            headers={"Authorization": "Bearer test-token"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            },
        )
        assert response.status_code == 200
        body = response.json()
        return body.get("error") or body["result"]["structuredContent"]

    session = {"cwd": str(project)}
    assert call("list_grants")["grants"] == []
    assert call("write_file", path=str(note), content="denied")["code"] == -32000
    assert call("codex_session_start", **session)["permission_level"] == "native"

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "codex-chatgpt-bridge",
            "--config",
            str(config_path),
            "grant",
            str(project),
            "--write",
            "--execute",
        ],
    )
    main()
    assert call("bridge_status")["grant_count"] == 1
    assert call("list_grants")["grants"] == [
        {
            "name": None,
            "path": str(project),
            "read": True,
            "write": True,
            "execute": True,
        }
    ]
    assert call("write_file", path=str(note), content="live grant")["bytes"] == 10
    assert call("read_file", path=str(note))["text"] == "live grant"
    assert [m["path"] for m in call("search_files", query="live grant")["matches"]] == [str(note)]
    assert call("codex_session_start", **session)["bridge_session_id"]

    config_path.write_text("[[grants]", encoding="utf-8")
    assert call("read_file", path=str(note))["message"] == (
        "Bridge configuration could not be loaded"
    )
    config_path.unlink()
    assert call("list_grants")["message"] == "Bridge configuration is no longer available"

    save_config(config, config_path)
    assert call("bridge_status")["grant_count"] == 0
    assert call("search_files", query="live grant")["matches"] == []
    assert call("write_file", path=str(note), content="denied")["code"] == -32000
    assert call("codex_session_start", **session)["permission_level"] == "native"
    if global_read:
        assert call("read_file", path=str(note))["text"] == "live grant"
    else:
        assert call("read_file", path=str(note))["code"] == -32000
    assert note.read_text(encoding="utf-8") == "live grant"


def test_tools_call_set_bridge_mode_and_grant_path(tmp_path: Path) -> None:
    config_path = tmp_path / "bridge.toml"
    project = tmp_path / "project"
    project.mkdir()
    config = BridgeConfig(auth_token="test-token")
    save_config(config, config_path)
    app = create_app(LocalGateway(config, config_path=config_path))
    client = TestClient(app)

    local = tmp_path / "local-project"
    save_config(config.model_copy(update={"grants": [BridgeGrant(path=local)]}), config_path)

    mode_response = client.post(
        "/mcp",
        headers={"Authorization": "Bearer test-token"},
        json={
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "set_bridge_mode",
                "arguments": {"mode": "full_delegate"},
            },
        },
    )
    grant_response = client.post(
        "/mcp",
        headers={"Authorization": "Bearer test-token"},
        json={
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "grant_path",
                "arguments": {
                    "path": str(project),
                    "name": "project",
                    "read": True,
                    "write": True,
                    "execute": True,
                },
            },
        },
    )

    assert mode_response.status_code == 200
    assert grant_response.status_code == 200
    assert mode_response.json()["result"]["structuredContent"]["trust_mode"] == "full_delegate"
    assert grant_response.json()["result"]["structuredContent"]["grant"]["execute"] is True
    assert {grant.path for grant in load_config(config_path).grants} == {local, project}


def test_tools_call_grant_path_defaults_to_read_only(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    config = BridgeConfig(auth_token="test-token")
    app = create_app(LocalGateway(config, config_path=tmp_path / "bridge.toml"))
    client = TestClient(app)

    response = client.post(
        "/mcp",
        headers={"Authorization": "Bearer test-token"},
        json={
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {
                "name": "grant_path",
                "arguments": {"path": str(project)},
            },
        },
    )

    grant = response.json()["result"]["structuredContent"]["grant"]
    assert grant["read"] is True
    assert grant["write"] is False
    assert grant["execute"] is False


def test_grant_path_merge_over_mcp_preserves_omitted_permissions(tmp_path):
    path = tmp_path / "script.py"
    path.touch()
    config_path = tmp_path / "bridge.toml"
    cfg = BridgeConfig(auth_token="test-token", grants=[BridgeGrant(path=path, write=True)])
    save_config(cfg, config_path)
    client = TestClient(create_app(LocalGateway(cfg, config_path=config_path)))
    response = client.post(
        "/mcp",
        headers={"Authorization": "Bearer test-token"},
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "grant_path",
                "arguments": {"path": str(path), "update_mode": "merge", "execute": True},
            },
        },
    )
    grant = response.json()["result"]["structuredContent"]["grant"]
    assert grant["read"] and grant["write"] and grant["execute"]
    assert load_config(config_path).grants[0].write


def test_chat_only_keeps_chrome_dispatch_and_direct_commands(tmp_path):
    from codex_chatgpt_bridge import task_card

    cfg = BridgeConfig(enable_status_cards=False, auth_token="fixture")
    client = TestClient(create_app(LocalGateway(cfg, config_path=tmp_path / "config.toml")))

    def rpc(method):
        return client.post(
            "/mcp",
            headers={"Authorization": "Bearer fixture"},
            json={"id": 1, "method": method},
        ).json()["result"]

    assert "resources" not in rpc("initialize")["capabilities"]
    assert rpc("resources/list")["resources"] == []
    tools = {tool["name"]: tool for tool in rpc("tools/list")["tools"]}
    assert not task_card.TOOLS.keys() & tools.keys()
    assert {"experiment_dispatch", "project_job_list", "command_run"} <= tools.keys()
    assert "ui" not in tools["experiment_start"]["_meta"]
    backend = tools["experiment_start"]["inputSchema"]["properties"]["review_backend"]
    assert "chatgpt_chrome" in backend["enum"]


@pytest.mark.parametrize("profile", ["full", "delegate"])
def test_disabled_cards_return_text_status_and_reject_stale_clients(tmp_path, profile):
    from codex_chatgpt_bridge import task_card

    cfg = BridgeConfig(tool_profile=profile, enable_status_cards=False)
    path = tmp_path / "config.toml"
    save_config(cfg, path)
    client = TestClient(create_app(LocalGateway(cfg, config_path=path)))

    def rpc(method, **params):
        return client.post(
            f"/mcp/{cfg.connector_secret}", json={"id": 1, "method": method, "params": params}
        ).json()

    assert rpc("initialize")["result"]["capabilities"] == {"tools": {}}
    assert rpc("resources/list")["result"]["resources"] == []
    for version in range(1, 8):
        uri = f"ui://bridge/experiment-status-v{version}.html"
        assert rpc("resources/read", uri=uri)["error"]["code"] == -32002
    tools = {t["name"]: t for t in rpc("tools/list")["result"]["tools"]}
    assert task_card.TOOLS.keys().isdisjoint(tools)
    for name in task_card.TOOLS:
        assert "unknown tool" in rpc("tools/call", name=name, arguments={})["error"]["message"]
    for tool in tools.values():
        assert "ui" not in tool["_meta"] and "openai/outputTemplate" not in tool["_meta"]
    start = rpc(
        "tools/call",
        name="experiment_start",
        arguments={
            "cwd": str(tmp_path),
            "review_backend": "chatgpt_chrome",
            "first_task": "check",
            "conversation_url": "https://chatgpt.com/c/10000000-0000-0000-0000-000000000001",
            "idempotency_key": "card-off",
        },
    )["result"]
    assert "_meta" not in start
    eid = start["structuredContent"]["experiment_id"]
    result = rpc("tools/call", name="experiment_status", arguments={"experiment_id": eid})["result"]
    assert "_meta" not in result and result["structuredContent"]["status"] == "active"
    assert result["content"][0]["type"] == "text"


@pytest.mark.parametrize("profile", ["full", "delegate"])
def test_experiment_card_resource_and_app_only_tools(tmp_path, profile):
    from codex_chatgpt_bridge import task_card

    cfg = BridgeConfig(tool_profile=profile, auth_token="fixture")
    client = TestClient(create_app(LocalGateway(cfg, config_path=tmp_path / "config.toml")))

    def rpc(method, **params):
        return client.post(
            "/mcp",
            headers={"Authorization": "Bearer fixture"},
            json={"id": 1, "method": method, "params": params},
        ).json()

    assert rpc("resources/list")["result"]["resources"] == [task_card.RESOURCE]
    contents = rpc("resources/read", uri=task_card.URI)["result"]["contents"][0]
    previous = rpc("resources/read", uri=task_card.PREVIOUS_URI)["result"]["contents"][0]
    assert previous["uri"] == task_card.PREVIOUS_URI and previous["text"] == contents["text"]
    assert contents["mimeType"] == "text/html;profile=mcp-app"
    assert "ui/notifications/tool-result" in contents["text"] and "允许一次" in contents["text"]
    tools = {t["name"]: t for t in rpc("tools/list")["result"]["tools"]}
    for name in ("codex_delegate", "codex_task_status", "codex_session_continue"):
        assert tools[name]["_meta"]["ui"]["resourceUri"] == task_card.URI
    for name in task_card.TOOLS:
        assert tools[name]["_meta"]["ui"]["visibility"] == ["app"]
        assert tools[name]["_meta"]["openai/visibility"] == "private"
    assert "error" in rpc("resources/read", uri="ui://other/unknown")
    assert (
        client.post(
            "/mcp", json={"id": 1, "method": "resources/read", "params": {"uri": task_card.URI}}
        ).status_code
        == 401
    )
