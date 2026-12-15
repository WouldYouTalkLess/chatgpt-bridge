"""Read project-scoped Codex conversations without resuming them."""

from __future__ import annotations

import asyncio
import hashlib
import re
import secrets
import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from uuid import UUID

from .history_rpc import AppServer, AppServerError, HistoryError, open_app_server
from .history_text import HistoryText
from .history_tools import Order

Json = dict[str, Any]
SOURCES = ("cli", "vscode", "appServer", "exec")
MESSAGE_PART_CHARS = 4000
RESPONSE_CHARS = 16_000
SCAN_PAGES = 12
CURSOR_TTL = 600
CURSOR_CAPACITY = 512


@dataclass(frozen=True)
class Position:
    # For a selected session, catalog points to the following session.
    catalog: str | None = None
    session: str | None = None
    page: str | None = None
    anchor: tuple[str, str] | None = None
    offset: int = 0

    def following_session(self) -> Position | None:
        return Position(catalog=self.catalog) if self.catalog else None


class Cursors:
    """Opaque, scoped bookmarks. Only upstream positions and IDs are retained."""

    def __init__(self) -> None:
        self.entries: OrderedDict[str, tuple[float, tuple, Position]] = OrderedDict()

    def load(self, token: str | None, scope: tuple, initial: Position) -> Position:
        if token is None:
            return initial
        entry = self.entries.get(token)
        if entry is None or entry[0] <= time.monotonic() or entry[1] != scope:
            raise HistoryError("Invalid or expired history cursor; restart with the same filters")
        return entry[2]

    def save(self, scope: tuple, position: Position | None) -> str | None:
        if position is None:
            return None
        now = time.monotonic()
        while self.entries:
            first = next(iter(self.entries.values()))
            if first[0] > now and len(self.entries) < CURSOR_CAPACITY:
                break
            self.entries.popitem(last=False)
        token = secrets.token_urlsafe(24)
        self.entries[token] = (now + CURSOR_TTL, scope, position)
        return token


@dataclass(frozen=True)
class Message:
    turn_id: str
    item_id: str
    role: str
    text: str

    @property
    def key(self) -> tuple[str, str]:
        return self.turn_id, self.item_id


class MessagePage:
    def __init__(self, limit: int, pattern: re.Pattern | None) -> None:
        self.rows: list[Json] = []
        self.remaining = RESPONSE_CHARS
        self.limit = limit
        self.pattern = pattern

    @property
    def full(self) -> bool:
        return len(self.rows) >= self.limit or self.remaining == 0

    def add(self, session: str, message: Message, offset: int) -> int | None:
        """Return a resume offset if the current message did not fit."""
        record = {
            "session_id": session,
            "turn_id": message.turn_id,
            "message_id": message.item_id,
            "role": message.role,
        }
        if self.pattern is not None:
            match = self.pattern.search(message.text)
            if match:
                snippet = message.text[max(0, match.start() - 100) : match.end() + 100]
                self.rows.append({**record, "snippet": snippet})
            return None
        while offset < len(message.text) and not self.full:
            piece = message.text[offset : offset + min(self.remaining, MESSAGE_PART_CHARS)]
            end = offset + len(piece)
            self.rows.append(
                {
                    **record,
                    "text": piece,
                    "offset": offset,
                    "continues": end < len(message.text),
                }
            )
            self.remaining -= len(piece)
            offset = end
        return offset if offset < len(message.text) else None


def _uuid(value: str) -> str:
    try:
        return str(UUID(value))
    except (ValueError, TypeError, AttributeError):
        raise HistoryError("Invalid Codex session ID") from None


def _page(response: Json, cursor: str | None) -> tuple[list, str | None]:
    rows = response.get("data")
    after = response.get("nextCursor")
    if not isinstance(rows, list) or (
        after is not None
        and (not isinstance(after, str) or not after or len(after) > 16384 or after == cursor)
    ):
        raise HistoryError("Invalid pagination response from Codex")
    return rows, after


def _authorized(thread: Json, project: str, session: str | None = None) -> bool:
    cwd = thread.get("cwd")
    if (
        not isinstance(cwd, str)
        or not Path(cwd).is_absolute()
        or thread.get("source") not in SOURCES
    ):
        return False
    try:
        return (
            str(Path(cwd).resolve()) == project
            and _uuid(thread.get("id")) == thread.get("id")
            and (session is None or thread["id"] == session)
        )
    except (OSError, RuntimeError, ValueError):
        return False


class CodexHistory:
    def __init__(
        self,
        projects: list[Path],
        private_values: tuple[str, ...],
        rpc_factory: Callable[[], AbstractAsyncContextManager[AppServer]] = open_app_server,
    ) -> None:
        self.projects = tuple(dict.fromkeys(str(p.resolve()) for p in projects if p.is_absolute()))
        self.text = HistoryText(private_values)
        self.rpc_factory = rpc_factory
        self.cursors = Cursors()
        self.slots = asyncio.Semaphore(3)

    def _project(self, supplied: str | None) -> str:
        if supplied is None and len(self.projects) == 1:
            return self.projects[0]
        try:
            if supplied and Path(supplied).is_absolute():
                resolved = str(Path(supplied).resolve())
                if resolved in self.projects:
                    return resolved
        except (OSError, RuntimeError, ValueError):
            pass
        raise HistoryError("Select an explicitly approved history project")

    @asynccontextmanager
    async def _client(self) -> AsyncIterator[AppServer]:
        try:
            async with asyncio.timeout(16), self.slots, self.rpc_factory() as rpc:
                yield rpc
        except TimeoutError:
            raise HistoryError("Local Codex history timed out; retry this page") from None

    async def _catalog(
        self,
        rpc: AppServer,
        project: str,
        archived: bool,
        order: Order,
        limit: int,
        cursor: str | None,
    ) -> tuple[list[Json], str | None]:
        response = await rpc.request(
            "thread/list",
            {
                "cwd": project,
                "archived": archived,
                "sourceKinds": list(SOURCES),
                "modelProviders": [],
                "useStateDbOnly": True,
                "sortKey": "created_at",
                "sortDirection": order,
                "limit": limit,
                "cursor": cursor,
            },
        )
        rows, after = _page(response, cursor)
        approved = []
        for row in rows:
            if (
                isinstance(row, dict)
                and _authorized(row, project)
                and await self._allowed_fork(rpc, project, row)
            ):
                approved.append(row)
        return approved, after

    async def _allowed_fork(self, rpc: AppServer, project: str, thread: Json) -> bool:
        # Forks can carry turns copied from a different project.
        seen = {thread["id"]}
        while parent := thread.get("forkedFromId"):
            if not isinstance(parent, str) or parent in seen or len(seen) >= 16:
                return False
            try:
                if str(UUID(parent)) != parent:
                    return False
                result = await rpc.request(
                    "thread/read", {"threadId": parent, "includeTurns": False}
                )
            except ValueError:
                return False
            except AppServerError as exc:
                if exc.missing_thread:
                    return False
                raise
            thread = result.get("thread", {})
            if not isinstance(thread, dict) or not _authorized(thread, project, parent):
                return False
            seen.add(parent)
        return True

    async def approve_import(self, project: str, session: str) -> None:
        root = self._project(project)
        async with self._client() as rpc:
            if await self._metadata(rpc, root, session) is None:
                raise HistoryError("Session unavailable in the selected project")

    async def recover_turn(self, project: str, session: str, turn_id: str):
        """Read only the exact native turn previously bound to an authorized bridge attempt."""
        async with self._client() as rpc:
            if await self._metadata(rpc, project, session) is None:
                return None
            cursor = None
            for _ in range(4):
                data = await rpc.request(
                    "thread/turns/list",
                    {
                        "threadId": session,
                        "sortDirection": "desc",
                        "itemsView": "notLoaded",
                        "limit": 20,
                        "cursor": cursor,
                    },
                )
                turns, cursor = _page(data, cursor)
                target = next((t for t in turns if t.get("id") == turn_id), None)
                if target:
                    break
                if cursor is None:
                    return None
            if not target:
                return None
            if target.get("status") == "failed":
                return "failed", None
            if target.get("status") != "completed":
                return None
            cursor = None
            for _ in range(4):
                data = await rpc.request(
                    "thread/items/list",
                    {
                        "threadId": session,
                        "turnId": turn_id,
                        "sortDirection": "desc",
                        "limit": 20,
                        "cursor": cursor,
                    },
                )
                entries, cursor = _page(data, cursor)
                for entry in entries:
                    item = entry.get("item", {})
                    if (
                        entry.get("turnId") == turn_id
                        and item.get("type") == "agentMessage"
                        and item.get("phase") == "final_answer"
                        and isinstance(item.get("text"), str)
                    ):
                        return "succeeded", self.text.redact(item["text"])
                if cursor is None:
                    break
            return None

    async def list_sessions(
        self,
        *,
        project: str | None,
        cursor: str | None,
        limit: int,
        order: Order,
        archived: bool,
    ) -> Json:
        root = self._project(project)
        scope = ("list", root, archived, order)
        start = self.cursors.load(cursor, scope, Position())
        async with self._client() as rpc:
            rows, after = await self._catalog(rpc, root, archived, order, limit, start.catalog)
        return {
            "project": root,
            "archived": archived,
            "sessions": [
                {
                    "session_id": row["id"],
                    "title": self.text.title(row),
                    "created_at": row.get("createdAt"),
                    "updated_at": row.get("updatedAt"),
                }
                for row in rows
            ],
            "next_cursor": self.cursors.save(scope, Position(catalog=after) if after else None),
        }

    async def _metadata(self, rpc: AppServer, project: str, session: str) -> Json | None:
        try:
            result = await rpc.request("thread/read", {"threadId": session, "includeTurns": False})
        except AppServerError as exc:
            if exc.missing_thread:
                return None
            raise
        thread = result.get("thread")
        if (
            isinstance(thread, dict)
            and _authorized(thread, project, session)
            and await self._allowed_fork(rpc, project, thread)
        ):
            return thread
        return None

    def _messages(self, entries: list) -> list[Message]:
        messages = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            item = entry.get("item")
            turn = entry.get("turnId")
            if not isinstance(turn, str) or not isinstance(item, dict):
                continue
            item_id = item.get("id")
            if not isinstance(item_id, str) or not item_id:
                continue
            projection = self.text.message(item)
            if projection:
                messages.append(Message(turn, item_id, *projection))
        return messages

    async def _batch(
        self,
        rpc: AppServer,
        project: str,
        thread: Json,
        order: Order,
        pos: Position,
        turn_id: str | None,
    ) -> tuple[list[Message], str | None]:
        params = {"threadId": thread["id"], "sortDirection": order, "cursor": pos.page}
        if thread.get("historyMode") == "paginated":
            response = await rpc.request(
                "thread/items/list", {**params, "turnId": turn_id, "limit": 16}
            )
            entries, after = _page(response, pos.page)
        else:
            try:
                response = await rpc.request(
                    "thread/turns/list",
                    {
                        **params,
                        "itemsView": "full",
                        "limit": 1,
                    },
                )
                turns, after = _page(response, pos.page)
            except AppServerError as exc:
                if pos.page is not None or not exc.unsupported_paging:
                    raise
                # Older stores can only hydrate a legacy thread as a single bounded frame.
                data = await rpc.request(
                    "thread/read", {"threadId": thread["id"], "includeTurns": True}
                )
                legacy = data.get("thread", {})
                if not isinstance(legacy, dict) or not _authorized(legacy, project, thread["id"]):
                    raise HistoryError("Session unavailable in the selected project") from None
                turns = legacy.get("turns")
                if not isinstance(turns, list):
                    raise HistoryError("Invalid legacy history from Codex") from None
                if order == "desc":
                    turns = list(reversed(turns))
                after = None
            entries = []
            for turn in turns:
                if not isinstance(turn, dict) or not isinstance(turn.get("items"), list):
                    raise HistoryError("Invalid history turn from Codex")
                if turn_id is not None:
                    if turn.get("id") != turn_id:
                        continue
                    after = None
                items = turn["items"]
                for item in reversed(items) if order == "desc" else items:
                    entries.append({"turnId": turn.get("id"), "item": item})
        if turn_id is not None:
            entries = [e for e in entries if isinstance(e, dict) and e.get("turnId") == turn_id]
        messages = self._messages(entries)
        if pos.anchor:
            for index, message in enumerate(messages):
                if message.key == pos.anchor and pos.offset < len(message.text):
                    return messages[index:], after
            raise HistoryError("Conversation changed during pagination; start a new read or search")
        return messages, after

    async def read_session(
        self,
        *,
        project: str | None,
        session_id: str,
        cursor: str | None,
        limit: int,
        order: Order,
        turn_id: str | None = None,
    ) -> Json:
        return await self._scan(project, session_id, cursor, limit, order, False, None, turn_id)

    async def search(
        self,
        *,
        project: str | None,
        session_id: str | None,
        cursor: str | None,
        limit: int,
        order: Order,
        archived: bool,
        query: str,
    ) -> Json:
        if not query.strip():
            raise HistoryError("Enter a nonblank search query")
        return await self._scan(project, session_id, cursor, limit, order, archived, query)

    async def _scan(
        self,
        project: str | None,
        session_id: str | None,
        cursor: str | None,
        limit: int,
        order: Order,
        archived: bool,
        query: str | None,
        turn_id: str | None = None,
    ) -> Json:
        root = self._project(project)
        session = _uuid(session_id) if session_id is not None else None
        signature = hashlib.sha256(query.encode()).digest() if query is not None else None
        pattern = re.compile(re.escape(query), re.I) if query is not None else None
        scope = ("scan", root, session, archived, order, signature, turn_id)
        pos: Position | None = self.cursors.load(cursor, scope, Position(session=session))
        result = MessagePage(limit, pattern)
        async with self._client() as rpc:
            thread = None
            for _ in range(SCAN_PAGES):
                if pos is None or result.full:
                    break
                if pos.session is None:
                    candidates, following = await self._catalog(
                        rpc, root, archived, order, 1, pos.catalog
                    )
                    if not candidates:
                        pos = Position(catalog=following) if following else None
                        continue
                    pos = Position(catalog=following, session=candidates[0]["id"])
                if thread is None or thread["id"] != pos.session:
                    thread = await self._metadata(rpc, root, pos.session)
                    if thread is None:
                        if session is not None:
                            raise HistoryError("Session unavailable in the selected project")
                        pos = pos.following_session()
                        continue
                messages, after = await self._batch(rpc, root, thread, order, pos, turn_id)
                following_pos = (
                    replace(pos, page=after, anchor=None, offset=0)
                    if after
                    else pos.following_session()
                )
                for index, message in enumerate(messages):
                    offset = pos.offset if index == 0 else 0
                    pending_offset = result.add(pos.session, message, offset)
                    if pending_offset is not None:
                        following_pos = replace(pos, anchor=message.key, offset=pending_offset)
                        break
                    if result.full:
                        if index + 1 < len(messages):
                            following_pos = replace(pos, anchor=messages[index + 1].key, offset=0)
                        break
                pos = following_pos
        return {
            "project": root,
            "matches" if pattern is not None else "messages": result.rows,
            "next_cursor": self.cursors.save(scope, pos),
        }
