"""Project public message text and redact it before searching or pagination."""

from __future__ import annotations

import re
from typing import Any

REDACTED = "[REDACTED]"
PRIVATE_KEY = re.compile(
    r"-----BEGIN ([A-Z0-9 ]*PRIVATE KEY)-----.*?(?:-----END \1-----|\Z)",
    re.S,
)
TOKEN = re.compile(
    r"sk-(?:proj-|svcacct-|admin-)[A-Za-z0-9_-]{8,}|"
    r"(?<![A-Za-z0-9_-])(?:sk-[A-Za-z0-9_-]{8,}|(?:gh[pousr]_|github_pat_)[A-Za-z0-9_]{12,}"
    r"|xox[baprs]-[A-Za-z0-9-]{10,}|(?:AKIA|ASIA)[A-Z0-9]{16}"
    r"|AIza[A-Za-z0-9_-]{30,}|eyJ[\w-]+\.[\w-]+\.[\w-]+)"
)
BEARER = re.compile(r"(?i)(\b(?:bearer|basic)[ \t]+)[A-Za-z0-9._~+/=-]{5,}")
MCP_SECRET = re.compile(r"(/mcp/)[A-Za-z0-9_-]{12,}")
URL_AUTH = re.compile(r"(?i)(\bhttps?://)[^/:\s@]+:[^/\s@]+@")
ASSIGNMENT = re.compile(
    r"""(?ix)(?<![\w.-])(?P<label>["']?(?:[\w.-]*[_-])?(?:api[ _-]?key|access[ _-]?key"""
    r"""|auth[ _-]?token|access[ _-]?token|refresh[ _-]?token|token|password|passwd"""
    r"""|secret(?:[ _-]?key)?|client[ _-]?secret|connector[ _-]?secret)["']?"""
    r"""[ \t]*[:=][ \t]*)(?:\[REDACTED\]|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,;}\]]+)"""
)
GENERATED_CONTEXT = ("<environment_context>", "<permissions instructions>", "<system-reminder>")


class HistoryText:
    def __init__(self, secrets: tuple[str, ...]) -> None:
        self.secrets = tuple(value for value in secrets if value)

    def redact(self, text: str) -> str:
        for value in self.secrets:
            text = text.replace(value, REDACTED)
        text = PRIVATE_KEY.sub(REDACTED, text)
        text = TOKEN.sub(REDACTED, text)
        text = BEARER.sub(lambda m: m[1] + REDACTED, text)
        text = MCP_SECRET.sub(lambda m: m[1] + REDACTED, text)
        text = URL_AUTH.sub(lambda m: m[1] + REDACTED + "@", text)
        return ASSIGNMENT.sub(lambda m: m["label"] + REDACTED, text)

    def message(self, item: dict[str, Any]) -> tuple[str, str] | None:
        kind = item.get("type")
        if kind == "agentMessage":
            text = item.get("text")
            if isinstance(text, str) and text.strip():
                return "assistant", self.redact(text)
        if kind == "userMessage":
            parts = item.get("content")
            if not isinstance(parts, list):
                return None
            texts = [
                part["text"]
                for part in parts
                if isinstance(part, dict)
                and part.get("type") == "text"
                and isinstance(part.get("text"), str)
                and not self.generated_context(part["text"])
            ]
            text = "\n".join(texts)
            if text.strip():
                return "user", self.redact(text)
        return None

    @staticmethod
    def generated_context(text: str) -> bool:
        start = text.lstrip()
        return start.startswith(GENERATED_CONTEXT) or (
            start.startswith("# AGENTS.md instructions") and "<INSTRUCTIONS>" in start
        )

    def title(self, thread: dict[str, Any]) -> str | None:
        for key in ("name", "preview"):
            value = thread.get(key)
            if isinstance(value, str) and value.strip() and not self.generated_context(value):
                return " ".join(self.redact(value).split())[:160]
        return None
