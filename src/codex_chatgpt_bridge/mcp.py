"""Minimal HTTP MCP-compatible server for ChatGPT connectors."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Annotated, Any, Literal

from fastapi import FastAPI, Header
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field, ValidationError

from . import __version__, task_card
from .config import ToolProfile
from .gateway import BridgeError, LocalGateway
from .history_rpc import HistoryError
from .history_tools import HISTORY_TOOLS, history_tool_definitions
from .monitor import MAX_RESPONSE, MONITOR_PATH, monitor_overview
from .task_http import RequestAudit
from .task_service import REQUEST_ID
from .task_store import TaskError, audit, digest
from .task_tools import (
    COMMAND_TOOLS,
    LOCAL_TOOLS,
    TOOLS,
    Inputs,
    PathArg,
    definitions,
    visible_tool_names,
)

EXTRA_TOOLS = LOCAL_TOOLS | COMMAND_TOOLS

JsonObject = dict[str, Any]


class JsonRpcRequest(BaseModel):
    """A JSON-RPC request used by MCP over HTTP."""

    jsonrpc: str = "2.0"
    id: int | str | None = None
    method: str
    params: JsonObject = Field(default_factory=dict)


class PathGrantArgs(Inputs):
    path: Annotated[str, Field(min_length=1, max_length=1000)]
    name: str | None = None
    update_mode: Literal["replace", "merge"] = Field(
        "replace", description="Use merge to change only supplied fields of an exact grant."
    )
    read: bool = True
    write: bool = False
    execute: bool = False


class DirectoryGrantArgs(Inputs):
    path: PathArg
    write: bool = False
    execute: bool = False


def create_app(gateway: LocalGateway) -> FastAPI:
    """Create the FastAPI app."""

    @asynccontextmanager
    async def lifespan(app):
        if gateway.config.enable_codex_tasks:
            await gateway.runtime.start()
        try:
            yield
        finally:
            await gateway.runtime.close()

    app = FastAPI(title="Codex ChatGPT Bridge", version=__version__, lifespan=lifespan)
    app.add_middleware(RequestAudit)

    @app.get("/healthz")
    async def healthz() -> JsonObject:
        return {"status": "ok", "server": "codex-chatgpt-bridge"}

    @app.get(MONITOR_PATH)
    async def monitor_endpoint(
        authorization: str | None = Header(default=None),
    ) -> Response:
        auth_error = _auth_error(gateway.config.auth_token, authorization)
        if auth_error is not None:
            return auth_error
        headers = {"Cache-Control": "no-store"}
        try:
            cfg = gateway.task_config()
            if not cfg.enable_codex_tasks:
                return JSONResponse({"error": "Task monitoring is disabled"}, 404, headers=headers)
            snapshot = await asyncio.to_thread(monitor_overview, gateway, cfg)
            reply = JSONResponse(snapshot, headers=headers)
            if len(reply.body) <= MAX_RESPONSE:
                return reply
        except (OSError, sqlite3.Error, ValueError, TaskError):
            pass
        return JSONResponse({"error": "Task overview unavailable"}, 503, headers=headers)

    @app.post("/mcp")
    async def mcp_endpoint(
        request: JsonRpcRequest,
        authorization: str | None = Header(default=None),
    ) -> Response:
        auth_error = _auth_error(gateway.config.auth_token, authorization)
        if auth_error is not None:
            return auth_error
        return await _handle_mcp_request(gateway, request, auth_mode="bearer")

    @app.post("/mcp/{connector_secret}")
    async def mcp_connector_secret_endpoint(
        connector_secret: str,
        request: JsonRpcRequest,
    ) -> Response:
        if connector_secret != gateway.config.connector_secret:
            return _auth_error(gateway.config.connector_secret, None)
        return await _handle_mcp_request(gateway, request, auth_mode="connector_secret")

    return app


async def call_tool(gateway: LocalGateway, params: JsonObject) -> JsonObject:
    """Dispatch a tool call."""

    name = str(params.get("name", ""))
    arguments = params.get("arguments")
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        raise ValueError("tools/call params.arguments must be an object")
    cfg = gateway.task_config()
    if name in task_card.TOOLS:
        if not gateway.status_cards_enabled(cfg):
            raise ValueError(f"unknown tool: {name}")
        view = await asyncio.to_thread(task_card.call, gateway, name, arguments)
        return {"structuredContent": view, "content": [{"type": "text", "text": "实验状态已更新"}]}
    handlers: dict[str, Callable[..., Awaitable[JsonObject]]] = {
        **{name: getattr(gateway, name) for name in EXTRA_TOOLS},
        "bridge_status": gateway.bridge_status,
        "set_bridge_mode": gateway.set_bridge_mode,
        "grant_path": gateway.grant_path,
        "grant_directory": gateway.grant_directory,
        "revoke_grant": gateway.revoke_grant,
        "list_grants": gateway.list_grants,
        "search_files": gateway.search_files,
        "read_file": gateway.read_file,
        "write_file": gateway.write_file,
    }
    if gateway.config.enable_codex_tasks:
        handlers.update({name: getattr(gateway, name) for name in TOOLS})
    if gateway.history.projects:
        handlers.update(
            {
                "codex_history_list": gateway.history.list_sessions,
                "codex_history_read": gateway.history.read_session,
                "codex_history_search": gateway.history.search,
            }
        )
    handler = handlers.get(name)
    if handler is None or name not in visible_tool_names(**gateway.tool_options(cfg)):
        raise ValueError(f"unknown tool: {name}")
    schema = TOOLS.get(name) or HISTORY_TOOLS.get(name) or EXTRA_TOOLS.get(name)
    input_model = {
        "grant_path": PathGrantArgs,
        "grant_directory": DirectoryGrantArgs,
    }.get(name)
    if schema:
        input_model = schema[0]
    if input_model:
        try:
            arguments = input_model.model_validate(arguments).model_dump(
                exclude_unset=name == "grant_path"
            )
        except ValidationError:
            raise ValueError(f"Invalid arguments for {name}; see its input schema") from None
    structured = await handler(**arguments)
    result = {
        "structuredContent": structured,
        "content": [{"type": "text", "text": json.dumps(structured, ensure_ascii=False, indent=2)}],
    }
    if name in task_card.ATTACHED_TO and gateway.status_cards_enabled(cfg):
        bound = structured.get("task_id")
        if structured.get("experiment_id"):
            bound = "workflow/" + structured["experiment_id"]
        if bound:
            result["_meta"] = {"experimentCardKey": task_card.key(gateway, bound)}
    return result


async def _handle_mcp_request(
    gateway: LocalGateway,
    request: JsonRpcRequest,
    *,
    auth_mode: str,
) -> Response:
    try:
        if request.method == "tools/list":
            cfg = gateway.task_config()
            result = {
                "tools": tool_definitions(
                    auth_mode=auth_mode,
                    enable_status_cards=gateway.status_cards_enabled(cfg),
                    **gateway.tool_options(cfg),
                )
            }
        elif request.method == "tools/call":
            tool_name = request.params.get("name")
            audit(
                "rpc_received",
                request_id=REQUEST_ID.get(),
                rpc_id_hash=digest(str(request.id)),
                tool=tool_name
                if isinstance(tool_name, str)
                and (
                    tool_name in TOOLS or tool_name in EXTRA_TOOLS or tool_name == "grant_directory"
                )
                else "other",
            )
            result = await call_tool(gateway, request.params)
        elif request.method in {"resources/list", "resources/read"}:
            enabled = gateway.status_cards_enabled(gateway.task_config())
            if request.method == "resources/list":
                result = {"resources": [task_card.RESOURCE] if enabled else []}
            elif enabled and request.params.get("uri") in (
                task_card.URI,
                task_card.PREVIOUS_URI,
                "ui://bridge/experiment-status-v1.html",
                "ui://bridge/experiment-status-v2.html",
                "ui://bridge/experiment-status-v3.html",
                "ui://bridge/experiment-status-v4.html",
                "ui://bridge/experiment-status-v5.html",
            ):
                result = {"contents": [task_card.resource(request.params["uri"])]}
            else:
                return _jsonrpc_error(request.id, -32002, "Resource unavailable")
        elif request.method == "initialize":
            requested = request.params.get("protocolVersion", "2024-11-05")
            versions = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
            result = {
                "protocolVersion": requested if requested in versions else versions[-1],
                "capabilities": {"tools": {}, "resources": {}}
                if gateway.status_cards_enabled(gateway.task_config())
                else {"tools": {}},
                "serverInfo": {"name": "codex-chatgpt-bridge", "version": __version__},
            }
        elif request.method == "notifications/initialized" and request.id is None:
            return Response(status_code=202)
        elif request.method == "notifications/initialized" or request.method == "ping":
            result = {}
        else:
            return _jsonrpc_error(request.id, -32601, f"unknown method: {request.method}")
    except (BridgeError, HistoryError) as exc:
        return _jsonrpc_error(request.id, -32000, str(exc))
    except ValueError as exc:
        return _jsonrpc_error(request.id, -32602, str(exc))
    return JSONResponse({"jsonrpc": "2.0", "id": request.id, "result": result})


def tool_definitions(
    enable_codex_tasks: bool,
    *,
    auth_mode: str = "bearer",
    enable_status_cards: bool = True,
    tool_profile: ToolProfile = "full",
    history_enabled: bool = False,
    local_grant_admin: bool = False,
    orca_enabled: bool = False,
    directory_grants_enabled: bool = False,
) -> list[JsonObject]:
    """Return tool schemas visible to ChatGPT."""

    tools: list[JsonObject] = [
        {
            "name": "bridge_status",
            "title": "Bridge status",
            "description": (
                "Check whether the local bridge is alive and which capabilities are available."
            ),
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
        },
        {
            "name": "set_bridge_mode",
            "title": "Set bridge trust mode",
            "description": (
                "Switch the local bridge between restricted grants and full delegate mode. "
                "full_delegate gives this connector broad local read, write, and execute access."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "mode": {
                        "type": "string",
                        "enum": ["restricted", "full_delegate"],
                    }
                },
                "required": ["mode"],
                "additionalProperties": False,
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": False},
        },
        {
            "name": "grant_path",
            "title": "Grant local path",
            "description": (
                "Authorize a file or directory. Use update_mode=merge when adding permissions "
                "to an existing grant. The legacy default replaces its settings."
            ),
            "inputSchema": PathGrantArgs.model_json_schema(),
            "annotations": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": False},
        },
        {
            "name": "revoke_grant",
            "title": "Revoke local path grant",
            "description": "Remove a persisted local path grant by path.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "minLength": 1, "maxLength": 1000},
                },
                "required": ["path"],
                "additionalProperties": False,
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": False},
        },
        {
            "name": "grant_directory",
            "title": "Authorize a local directory",
            "description": (
                "Grant persistent read access to an existing absolute local directory within "
                "approved grant roots. A Git repository is not required. Use only when the user "
                "explicitly asks to authorize that directory. Select the needed direct access."
            ),
            "inputSchema": DirectoryGrantArgs.model_json_schema(),
            "annotations": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": False},
        },
        {
            "name": "list_grants",
            "title": "List local grants",
            "description": (
                "List user-approved local directories and their read, write and execute settings."
            ),
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
        },
        {
            "name": "search_files",
            "title": "Search approved local files",
            "description": "Search a readable path. Defaults to the configured project grants.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "minLength": 1, "maxLength": 240},
                    "root": {"type": ["string", "null"], "default": None},
                    "max_results": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
        },
        {
            "name": "read_file",
            "title": "Read approved local file",
            "description": "Read a text file allowed by the local read policy.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "minLength": 1, "maxLength": 1000},
                    "max_chars": {"type": ["integer", "null"], "minimum": 1, "default": None},
                },
                "required": ["path"],
                "additionalProperties": False,
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
        },
        {
            "name": "write_file",
            "title": "Write approved local file",
            "description": "Write UTF-8 text to a file inside a user-approved writable directory.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "minLength": 1, "maxLength": 1000},
                    "content": {"type": "string", "maxLength": 400000},
                    "create_parents": {"type": "boolean", "default": False},
                },
                "required": ["path", "content"],
                "additionalProperties": False,
            },
            "annotations": {
                "readOnlyHint": False,
                "destructiveHint": True,
                "openWorldHint": False,
            },
        },
    ]
    tools.extend(definitions(EXTRA_TOOLS))
    if enable_codex_tasks:
        tools.extend(definitions())
    if history_enabled:
        tools.extend(history_tool_definitions())
    names = visible_tool_names(
        enable_codex_tasks,
        tool_profile=tool_profile,
        history_enabled=history_enabled,
        local_grant_admin=local_grant_admin,
        orca_enabled=orca_enabled,
        directory_grants_enabled=directory_grants_enabled,
    )
    tools = [tool for tool in tools if tool["name"] in names]
    if enable_codex_tasks and enable_status_cards:
        tools.extend(task_card.definitions())
    for tool in tools:
        security_schemes = (
            [{"type": "noauth"}]
            if auth_mode == "connector_secret"
            else [{"type": "http", "scheme": "bearer"}]
        )
        tool["securitySchemes"] = security_schemes
        tool["_meta"] = {
            "securitySchemes": security_schemes,
            "openai/visibility": "public",
            "openai/toolInvocation/invoking": f"Running {tool['name']}",
            "openai/toolInvocation/invoked": f"{tool['name']} finished",
            **tool.get("_meta", {}),
        }
        if enable_status_cards and tool["name"] in task_card.ATTACHED_TO:
            tool["_meta"].update(
                {
                    "ui": {"resourceUri": task_card.URI},
                    "openai/outputTemplate": task_card.URI,
                }
            )
    return tools


def _auth_error(expected_token: str, authorization: str | None) -> JSONResponse | None:
    if authorization == f"Bearer {expected_token}":
        return None
    return JSONResponse(
        {"error": "missing or invalid bearer token"},
        status_code=401,
        headers={"WWW-Authenticate": "Bearer"},
    )


def _jsonrpc_error(request_id: int | str | None, code: int, message: str) -> JSONResponse:
    return JSONResponse(
        {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}},
        status_code=200,
    )
