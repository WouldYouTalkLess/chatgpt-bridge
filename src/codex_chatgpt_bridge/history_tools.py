"""MCP schemas and strict argument models for local conversation history."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

Order = Literal["asc", "desc"]


class HistoryPage(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    project: str | None = Field(None, max_length=4096, description="Exact approved session cwd")
    cursor: str | None = Field(None, min_length=1, max_length=128)
    limit: int = Field(10, ge=1, le=20)
    order: Order = Field("desc", description="Newest first (desc) or oldest first (asc)")


class ListHistory(HistoryPage):
    archived: bool = Field(False, description="Select archived sessions instead of active ones")


class ReadHistory(HistoryPage):
    session_id: str = Field(min_length=1, max_length=64)
    turn_id: str | None = Field(
        None, min_length=1, max_length=128, description="Read only the turn returned by a match"
    )


class SearchHistory(ListHistory):
    query: str = Field(min_length=1, max_length=200, description="Literal text, case insensitive")
    session_id: str | None = Field(None, min_length=1, max_length=64)


HISTORY_TOOLS = {
    "codex_history_list": (
        ListHistory,
        "List project conversations",
        "List local Codex sessions for an approved project. Set archived=true for archives.",
    ),
    "codex_history_search": (
        SearchHistory,
        "Search project conversations",
        "Search redacted user and assistant message text. Follow next_cursor even on an empty "
        "page; an empty page with a cursor means that more history remains to be searched.",
    ),
    "codex_history_read": (
        ReadHistory,
        "Read a project conversation",
        "Read redacted messages by session ID, optionally for a single turn_id. Long messages are "
        "split into parts with character offsets. Reuse the same parameters with next_cursor.",
    ),
}


def history_tool_definitions() -> list[dict[str, Any]]:
    return [
        {
            "name": name,
            "title": title,
            "description": description,
            "inputSchema": model.model_json_schema(),
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
        }
        for name, (model, title, description) in HISTORY_TOOLS.items()
    ]
