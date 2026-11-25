from __future__ import annotations

import sys
from contextlib import asynccontextmanager
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from codex_chatgpt_bridge import cli
from codex_chatgpt_bridge import history as history_module
from codex_chatgpt_bridge.config import BridgeConfig, BridgeGrant, load_config, save_config
from codex_chatgpt_bridge.gateway import LocalGateway
from codex_chatgpt_bridge.history import CodexHistory
from codex_chatgpt_bridge.history_rpc import AppServerError
from codex_chatgpt_bridge.history_text import REDACTED, HistoryText
from codex_chatgpt_bridge.history_tools import HISTORY_TOOLS
from codex_chatgpt_bridge.mcp import create_app

FIRST, SECOND, FOREIGN, ARCHIVED, FORK = [str(UUID(int=n)) for n in range(1, 6)]
TOKEN = "sk-proj-" + "a" * 40


def item(index, kind, text=""):
    value = {"type": kind, "id": f"item-{index}"}
    if kind == "userMessage":
        value["content"] = [{"type": "text", "text": text}]
    else:
        value["text"] = text
    return {"turnId": "turn-1", "item": value}


class Store:
    def __init__(self, project):
        self.project = str(project)
        self.outside = str(project) + "-other"
        self.calls = []
        self.rows = {}
        self.items = {}
        self.legacy_fallback = False
        for session, root in [
            (FIRST, self.project),
            (SECOND, self.project),
            (FOREIGN, self.outside),
            (ARCHIVED, self.project),
            (FORK, self.project),
        ]:
            self.rows[session] = {
                "id": session,
                "cwd": root,
                "source": "vscode",
                "name": "topic " + TOKEN,
                "createdAt": 1,
                "updatedAt": 2,
                "historyMode": "paginated",
            }
            self.items[session] = []

    @asynccontextmanager
    async def connection(self):
        yield self

    @staticmethod
    def page(rows, params):
        start = int(params.get("cursor") or "0")
        end = start + min(params["limit"], 3)
        return {"data": rows[start:end], "nextCursor": str(end) if end < len(rows) else None}

    async def request(self, method, params):
        self.calls.append((method, params))
        if method == "thread/list":
            assert params["cwd"] == self.project
            rows = [r for k, r in self.rows.items() if (k == ARCHIVED) == params["archived"]]
            # Deliberately return a foreign row to exercise the bridge's own scope check.
            return self.page(rows, params)
        session = params["threadId"]
        if method == "thread/read":
            if session not in self.rows:
                raise AppServerError(method, {"code": -32000, "message": "thread not found"})
            row = dict(self.rows[session])
            if params["includeTurns"]:
                row["turns"] = [{"id": "turn-1", "items": [e["item"] for e in self.items[session]]}]
            return {"thread": row}
        assert session != FOREIGN
        rows = list(self.items[session])
        if method == "thread/items/list":
            if params["sortDirection"] == "desc":
                rows.reverse()
            return self.page(rows, params)
        assert method == "thread/turns/list"
        if self.legacy_fallback:
            raise AppServerError(method, {"code": -32601})
        return {"data": [{"id": "turn-1", "items": [e["item"] for e in rows]}], "nextCursor": None}


def service(tmp_path, *, enabled=True, profile="full"):
    project = tmp_path / "project"
    project.mkdir(exist_ok=True)
    store = Store(project)
    config = BridgeConfig(
        auth_token="fixture-auth-token",
        connector_secret="fixture-connector-secret",
        trust_mode="full_delegate",
        tool_profile=profile,
        history_projects=[project] if enabled else [],
    )
    gateway = LocalGateway(config, config_path=tmp_path / "config.toml")
    gateway.history = CodexHistory(
        config.history_projects,
        (config.auth_token, config.connector_secret),
        store.connection,
    )
    client = TestClient(create_app(gateway))

    def request(method, params=None):
        result = client.post(
            "/mcp/fixture-connector-secret",
            json={
                "id": 1,
                "method": method,
                "params": params or {},
            },
        )
        assert result.status_code == 200
        return result.json()

    def tool(name, **args):
        return request("tools/call", {"name": name, "arguments": args})

    def call(name, **args):
        return tool(name, **args)["result"]["structuredContent"]

    return store, gateway, client, request, tool, call


@pytest.mark.parametrize("profile", ["full", "delegate"])
def test_history_discovery_and_auth(tmp_path, profile):
    _, _, client, get, _, call = service(tmp_path, profile=profile)
    catalog = get("tools/list")["result"]["tools"]
    history = [t for t in catalog if t["name"] in HISTORY_TOOLS]
    assert {t["name"] for t in history} == set(HISTORY_TOOLS)
    assert all(
        t["annotations"]["readOnlyHint"] and not t["annotations"]["openWorldHint"] for t in history
    )
    assert all(t["securitySchemes"] == [{"type": "noauth"}] for t in history)
    assert set(HISTORY_TOOLS) <= set(call("bridge_status")["tools"])
    body = {"id": 1, "method": "tools/call", "params": {"name": "codex_history_list"}}
    assert client.post("/mcp", json=body).status_code == 401
    assert client.post("/mcp/wrong-secret", json=body).status_code == 401
    assert client.post(
        "/mcp", json=body, headers={"Authorization": "Bearer fixture-auth-token"}
    ).json()["result"]


def test_disabled_even_in_full_delegate_and_after_file_grant(tmp_path):
    store, _, _, get, tool, call = service(tmp_path, enabled=False)
    call("grant_path", path=store.project, read=True, write=True, execute=True)
    assert not set(HISTORY_TOOLS) & {t["name"] for t in get("tools/list")["result"]["tools"]}
    assert "unknown tool" in tool("codex_history_list")["error"]["message"]
    assert store.calls == []


def test_scope_forks_archives_and_cursor_binding(tmp_path):
    store, _, _, _, tool, call = service(tmp_path)
    store.rows[FORK]["forkedFromId"] = FOREIGN
    data = call("codex_history_list", limit=1)
    assert data["sessions"][0]["session_id"] == FIRST
    assert TOKEN not in str(data) and REDACTED in data["sessions"][0]["title"]
    assert tool("codex_history_list", archived=True, cursor=data["next_cursor"])["error"]
    assert tool("codex_history_list", order="asc", cursor=data["next_cursor"])["error"]
    assert tool("codex_history_search", query="topic", cursor=data["next_cursor"])["error"]
    ids = [FIRST]
    while data["next_cursor"]:
        data = call("codex_history_list", cursor=data["next_cursor"])
        ids.extend(r["session_id"] for r in data["sessions"])
    assert ids == [FIRST, SECOND]
    assert [r["session_id"] for r in call("codex_history_list", archived=True)["sessions"]] == [
        ARCHIVED
    ]
    for session in (FOREIGN, FORK, str(UUID(int=999))):
        assert "unavailable" in tool("codex_history_read", session_id=session)["error"]["message"]
    assert not any(m == "thread/items/list" for m, _ in store.calls)
    before = len(store.calls)
    assert tool("codex_history_list", project=store.outside)["error"]
    assert tool("codex_history_read", session_id="../private")["error"]
    assert tool("codex_history_list", limit=999)["error"]
    assert len(store.calls) == before


def test_message_projection_chunking_and_secret_boundaries(tmp_path):
    store, _, _, _, tool, call = service(tmp_path)
    content = "a" * 3996 + " " + TOKEN + " " + "z" * 6000
    store.items[FIRST] = [
        item(1, "userMessage", "hello"),
        item(2, "reasoning", "PRIVATE REASONING"),
        item(3, "commandExecution", "PRIVATE STDOUT"),
        item(4, "agentMessage", content),
        item(5, "userMessage", "<environment_context>private</environment_context>"),
        {
            "turnId": "t",
            "item": {
                "id": "image",
                "type": "userMessage",
                "content": [
                    {"type": "image", "url": "PRIVATE DATA"},
                    {"type": "text", "text": "see figure"},
                ],
            },
        },
    ]
    args = {"session_id": FIRST, "order": "asc", "limit": 1}
    page = call("codex_history_read", **args)
    rows = list(page["messages"])
    while cursor := page["next_cursor"]:
        assert tool("codex_history_read", session_id=SECOND, cursor=cursor)["error"]
        page = call("codex_history_read", **args, cursor=cursor)
        rows.extend(page["messages"])
    assert [(r["role"], r["text"]) for r in rows if r["role"] == "user"] == [
        ("user", "hello"),
        ("user", "see figure"),
    ]
    chunks = [r for r in rows if r["role"] == "assistant"]
    assert len(chunks) >= 2
    assert [r["offset"] for r in chunks] == [
        sum(len(c["text"]) for c in chunks[:i]) for i in range(len(chunks))
    ]
    assert "".join(r["text"] for r in chunks) == content.replace(TOKEN, REDACTED)
    assert "PRIVATE" not in str(rows)


def test_search_body_continuations_and_redaction(tmp_path):
    store, _, _, _, tool, call = service(tmp_path)
    store.items[FIRST] = [item(i, "reasoning", "needle") for i in range(42)]
    store.items[SECOND] = [item(1, "userMessage", "We chose the NeeDLe benchmark " + TOKEN)]
    args = {"query": "needle", "order": "asc", "limit": 1}
    page = call("codex_history_search", **args)
    assert not page["matches"] and page["next_cursor"]
    hits = []
    while cursor := page["next_cursor"]:
        assert tool("codex_history_search", cursor=cursor, query="different")["error"]
        page = call("codex_history_search", cursor=cursor, **args)
        hits.extend(page["matches"])
    assert len(hits) == 1 and hits[0]["session_id"] == SECOND
    assert "NeeDLe" in hits[0]["snippet"] and TOKEN not in str(hits)
    assert not call("codex_history_search", query=TOKEN, session_id=SECOND)["matches"]
    assert tool("codex_history_search", query="   ")["error"]


@pytest.mark.parametrize("fallback", [True, False])
def test_legacy_store_and_recheck_between_pages(tmp_path, fallback):
    store, _, _, _, tool, call = service(tmp_path)
    store.legacy_fallback = fallback
    store.rows[FIRST]["historyMode"] = "legacy"
    store.items[FIRST] = [item(1, "userMessage", "one"), item(2, "agentMessage", "two")]
    first = call("codex_history_read", session_id=FIRST, limit=1)
    assert first["messages"][0]["text"] == "two"
    assert (
        call("codex_history_read", session_id=FIRST, cursor=first["next_cursor"])["messages"][0][
            "text"
        ]
        == "one"
    )
    store.rows[FIRST]["cwd"] = store.outside
    before = len(store.calls)
    assert tool("codex_history_read", session_id=FIRST, cursor=first["next_cursor"])["error"]
    assert [m for m, _ in store.calls[before:]] == ["thread/read"]


def test_secrets_and_private_key_blocks():
    t = HistoryText(("saved-connector-string",))
    sensitive = [
        "Authorization: Bearer sample-bearer-value",
        '{"password": "private phrase"}',
        "OPENAI_API_KEY=another-private-string",
        "-----BEGIN PRIVATE KEY-----\nprivate block\n-----END PRIVATE KEY-----",
        "-----BEGIN RSA PRIVATE KEY-----\nprivate unfinished block",
        "https://user:pass@domain.example/path",
        "/mcp/saved-connector-string",
    ]
    for line in sensitive:
        assert REDACTED in t.redact(line)
    assert "private" not in t.redact("\n".join(sensitive))
    assert t.redact("api key : " + TOKEN) == "api key : " + REDACTED
    assert t.redact("测试密钥是" + TOKEN) == "测试密钥是" + REDACTED


@pytest.mark.parametrize("mode", ["paginated", "legacy", "legacy-fallback"])
def test_read_only_the_matched_turn(tmp_path, mode):
    store, _, _, _, tool, call = service(tmp_path)
    store.items[FIRST] = [
        item(1, "userMessage", "why this benchmark"),
        item(2, "agentMessage", "our reasoning about the benchmark"),
    ]
    if mode == "paginated":
        store.items[FIRST].append({**item(3, "userMessage", "another turn"), "turnId": "turn-2"})
    store.rows[FIRST]["historyMode"] = "paginated" if mode == "paginated" else "legacy"
    store.legacy_fallback = mode == "legacy-fallback"
    hit = call("codex_history_search", query="benchmark", session_id=FIRST)["matches"][0]
    args = {"session_id": hit["session_id"], "turn_id": hit["turn_id"], "order": "asc", "limit": 1}
    first = call("codex_history_read", **args)
    assert first["messages"][0]["text"] == "why this benchmark"
    cursor = first["next_cursor"]
    assert tool("codex_history_read", session_id=FIRST, cursor=cursor)["error"]
    second = call("codex_history_read", **args, cursor=cursor)
    assert [x["text"] for x in second["messages"]] == ["our reasoning about the benchmark"]
    assert not second["next_cursor"]


def test_expiry_and_invalid_tool_arguments(tmp_path, monkeypatch):
    store, _, _, get, tool, call = service(tmp_path)
    page = call("codex_history_list", limit=1)
    monkeypatch.setattr(
        history_module, "time", type("Clock", (), {"monotonic": lambda: float("inf")})
    )
    before = len(store.calls)
    assert "expired" in tool("codex_history_list", cursor=page["next_cursor"])["error"]["message"]
    for args in ([], "", 0, {"path": store.outside}, {"limit": "2"}):
        assert get("tools/call", {"name": "codex_history_list", "arguments": args})["error"]
    assert len(store.calls) == before


def test_stale_message_and_invalid_fork(tmp_path):
    store, _, _, _, tool, call = service(tmp_path)
    store.items[FIRST] = [item(1, "userMessage", "first"), item(2, "userMessage", "second")]
    data = call("codex_history_read", session_id=FIRST, limit=1)
    store.items[FIRST].clear()
    assert (
        "changed"
        in tool("codex_history_read", session_id=FIRST, cursor=data["next_cursor"])["error"][
            "message"
        ]
    )
    for parent in ("bad-id", FORK):
        store.rows[FORK]["forkedFromId"] = parent
        assert "unavailable" in tool("codex_history_read", session_id=FORK)["error"]["message"]


def test_local_cli_enable_and_disable_preserves_settings(tmp_path, monkeypatch):
    state = tmp_path / "config.toml"
    original = BridgeConfig(grants=[BridgeGrant(path=tmp_path, write=True, execute=True)])
    save_config(original, state)
    argv = ["bridge", "--config", str(state), "set-history-projects"]
    monkeypatch.setattr(sys, "argv", [*argv, str(tmp_path), str(tmp_path)])
    cli.main()
    updated = load_config(state)
    assert updated.history_projects == [tmp_path] and updated.grants == original.grants
    assert updated.connector_secret == original.connector_secret
    monkeypatch.setattr(sys, "argv", argv)
    cli.main()
    assert load_config(state) == original
