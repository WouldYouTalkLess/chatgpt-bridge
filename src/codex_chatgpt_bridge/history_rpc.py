"""A per-request, read-only connection to the local Codex App Server."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any

READ_METHODS = {"thread/list", "thread/read", "thread/turns/list", "thread/items/list"}
MAX_FRAME = 32 * 1024 * 1024


class HistoryError(RuntimeError):
    """Safe, caller-facing history error. Raw RPC errors can contain private data."""


class AppServerError(HistoryError):
    """The app server rejected a permitted RPC."""

    def __init__(self, method: str, error: Any) -> None:
        super().__init__(f"Codex could not complete {method}")
        details = error if isinstance(error, dict) else {}
        message = str(details.get("message", "")).lower()
        self.unsupported_paging = details.get("code") == -32601 or any(
            term in message
            for term in (
                "not supported",
                "unsupported",
                "requires paginated",
                "only supported for paginated",
            )
        )
        self.missing_thread = any(
            term in message
            for term in (
                "not found",
                "unknown thread",
                "no rollout",
                "does not exist",
                "not materialized",
            )
        )


class AppServer:
    def __init__(self, process: asyncio.subprocess.Process) -> None:
        self.process = process
        self.sequence = 0

    async def _send(self, frame: dict[str, Any]) -> None:
        assert self.process.stdin is not None
        self.process.stdin.write(json.dumps(frame).encode() + b"\n")
        await self.process.stdin.drain()

    async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method not in READ_METHODS and method != "initialize":
            raise HistoryError("Unsupported history operation")
        self.sequence += 1
        await self._send({"id": self.sequence, "method": method, "params": params})
        assert self.process.stdout is not None
        try:
            while line := await self.process.stdout.readline():
                frame = json.loads(line)
                if not isinstance(frame, dict):
                    raise HistoryError("Invalid history protocol response")
                if "method" in frame:
                    if "id" in frame:
                        await self._send(
                            {
                                "id": frame["id"],
                                "error": {"code": -32601, "message": "Unsupported client request"},
                            }
                        )
                    continue
                if frame.get("id") != self.sequence:
                    continue
                if "error" in frame:
                    raise AppServerError(method, frame["error"])
                result = frame.get("result")
                if not isinstance(result, dict):
                    raise HistoryError("Invalid history protocol response")
                return result
        except (ValueError, UnicodeError):
            raise HistoryError("Invalid or oversized history protocol response") from None
        raise HistoryError("Codex history connection closed")

    async def initialize(self) -> None:
        await self.request(
            "initialize",
            {
                "clientInfo": {"name": "codex_bridge_history", "version": "1"},
                "capabilities": {},
            },
        )
        await self._send({"method": "initialized", "params": {}})


@asynccontextmanager
async def open_app_server() -> AsyncIterator[AppServer]:
    try:
        process = await asyncio.create_subprocess_exec(
            "codex",
            "app-server",
            "--listen",
            "stdio://",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            cwd=Path.home(),
            limit=MAX_FRAME,
        )
    except OSError:
        raise HistoryError("Could not start the local Codex App Server") from None
    try:
        client = AppServer(process)
        await client.initialize()
        yield client
    except OSError:
        raise HistoryError("Codex history connection failed") from None
    finally:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.terminate()
        try:
            await asyncio.wait_for(process.communicate(), 1.5)
        except TimeoutError:
            with suppress(ProcessLookupError):
                process.kill()
            await process.communicate()
