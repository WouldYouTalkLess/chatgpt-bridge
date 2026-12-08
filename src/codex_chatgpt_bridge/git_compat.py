"""Normalize supported native Git syntax into bounded, reviewed effects.

Existing calls can infer their effect declaration from native syntax. The
official reviewer receives the original arguments.
"""

import re
from dataclasses import dataclass
from pathlib import Path

from .task_worktree import invalid, safe_path


@dataclass(frozen=True)
class StageSelection:
    """A native selection whose exact file effects must match affected_paths."""

    tracked_only: bool
    operands: tuple[str, ...]


@dataclass(frozen=True)
class RefCreation:
    namespace: str
    name: str
    target: str

    @property
    def ref(self):
        return f"refs/{self.namespace}/{self.name}"


def local_identity_key(argv, mode):
    """Infer the effect scope for existing callers that set local commit identity."""
    if mode != "compatible" or argv[1] != "config":
        return None
    parts = list(argv[2:])
    if parts[:1] == ["--local"]:
        parts.pop(0)
    if parts[:1] == ["--replace-all"]:
        parts.pop(0)
    if len(parts) != 2 or parts[0] not in {"user.name", "user.email"}:
        return None
    key, value = parts
    if (
        not value.strip()
        or len(value) > 320
        or any(not c.isprintable() or c in "<>" for c in value)
    ):
        invalid("Specify a nonempty literal Git commit identity")
    return key


def local_ref_creation(argv, head, mode):
    """A native additive branch/lightweight-tag request has one exact ref effect."""
    if mode != "compatible" or argv[1] not in {"branch", "tag"}:
        return None
    operands = argv[3:] if argv[2:3] == ["--"] else argv[2:]
    if not operands or any(p.startswith("-") for p in operands):
        return None
    if len(operands) not in {1, 2}:
        invalid("Create one local branch or lightweight tag at a pinned commit")
    target = head if len(operands) == 1 or operands[1] == "HEAD" else operands[1]
    if not isinstance(target, str) or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", target):
        invalid("Pin a new local ref to HEAD or a full commit ID")
    return RefCreation("heads" if argv[1] == "branch" else "tags", operands[0], target)


def commit_message(argv, mode):
    if mode == "strict":
        pieces = [argv[3]] if len(argv) == 4 and argv[2] == "-m" else []
    else:
        pieces = []
        options = iter(argv[2:])
        for option in options:
            if option in {"-m", "--message"}:
                message = next(options, None)
                if message is None:
                    invalid("Missing Git commit message")
            elif option.startswith("--message="):
                message = option.removeprefix("--message=")
            elif option.startswith("-m") and len(option) > 2:
                message = option[2:]
            else:
                invalid("Commit option is outside the supported message-only transaction")
            pieces.append(message)
    message = "\n\n".join(pieces)
    if not message.strip() or len(message) > 8192:
        invalid("Use commit message arguments with a nonempty message of at most 8192 characters")
    return message


def add_selection(argv, root, mode, affected):
    if mode == "strict":
        paths = argv[3:] if argv[2:3] == ["--"] else argv[2:]
        if argv[2:3] != ["--"] and any(p.startswith("-") for p in paths):
            invalid("Use git add -- FILE ... for literal file names")
        return paths, None

    operands = []
    kind = None
    literal = False
    for token in argv[2:]:
        if not literal and token == "--":
            literal = True
        elif not literal and token in {"-A", "--all", "-u", "--update"}:
            selected = "tracked" if token in {"-u", "--update"} else "all"
            if kind is not None and kind != selected:
                invalid("Specify one Git add selection mode")
            kind = selected
        elif not literal and token.startswith("-"):
            invalid("Git add option is outside the supported staging transaction")
        else:
            path = Path(token)
            if not token or path.is_absolute() or ".." in path.parts:
                invalid("Git add selection must stay within the worktree")
            if path != Path("."):
                safe_path(root, root / path)
                if any(part.lower() == ".git" for part in path.parts):
                    invalid("Protected Git metadata path")
            operands.append(path.as_posix())

    broad = kind is not None or any((root / p).is_dir() or p == "." for p in operands)
    if not broad:
        return operands, None
    if not isinstance(affected, list) or not affected:
        invalid("Broad Git add selection requires explicit affected_paths for every staged effect")
    return affected, StageSelection(kind == "tracked", tuple(operands or ["."]))
