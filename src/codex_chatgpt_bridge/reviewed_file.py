"""Apply one reviewed change to one named filesystem entry, without running user code."""

import hashlib
import os
import re
import stat
import sys
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from .security import (
    HOME_PRIVATE,
    HOST_CONTROL,
    is_sensitive_path,
    private_global_path,
    read_exclusions,
)
from .task_store import TaskError

MAX_BYTES = 256 * 1024
# Codex consumes instructions, login state and live IPC from these namespaces.
CODEX_CONTROL = frozenset(
    [
        "AGENTS.md",
        "AGENTS.override.md",
        "auth.json",
        "auth.lock",
        "config.toml",
        "hooks.json",
        "instructions.md",
        "models_cache.json",
        "version.json",
        "installation_id",
        "history.jsonl",
        "session_index.jsonl",
        "app-server-control",
        "app-server-daemon",
        "archived_sessions",
        "cache",
        "hooks",
        "ipc",
        "log",
        "memories",
        "packages",
        "plugins",
        "profiles",
        "prompts",
        "queue",
        "rollout-migrations",
        "rules",
        "secrets",
        "agents",
        "commands",
        "config",
        "environments",
        "policies",
        "sessions",
        "shell_snapshots",
        "skills",
        "skill-installer-tmp",
        "thread-writer-locks",
        "tmp",
        "tui-thread-reference-capabilities",
        "worktrees",
    ]
)
DOCUMENT_SUFFIXES = {".txt", ".md", ".csv", ".tsv", ".rst"}


@contextmanager
def parent_directory(path):
    """Pin each directory starting at / without following symbolic links."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as stack:
        fd = os.open("/", flags)
        stack.callback(os.close, fd)
        for part in path.parent.parts[1:]:
            fd = os.open(part, flags, dir_fd=fd)
            stack.callback(os.close, fd)
        yield fd


@dataclass(frozen=True)
class FileChange:
    operation: str
    path: Path
    data: bytes
    expected: str | None

    @classmethod
    def parse(cls, args):
        op = args.get("operation")
        if op not in ("create", "replace", "delete", "mkdir"):
            raise TaskError("Unsupported reviewed file operation")
        fields = {"operation", "path", "justification"}
        if op in ("create", "replace"):
            fields.add("content")
        if op in ("replace", "delete"):
            fields.add("expected_sha256")
        if set(args) != fields or not all(isinstance(v, str) for v in args.values()):
            raise TaskError("Incorrect arguments for reviewed file operation")
        raw = args["path"]
        path = Path(raw)
        if (
            not path.is_absolute()
            or not path.name
            or path.as_posix() != raw
            or "//" in raw
            or ".." in path.parts
            or any(ord(c) < 32 for c in raw)
            or not args["justification"].strip()
        ):
            raise TaskError("Reviewed changes require a canonical absolute path and justification")
        data = args.get("content", "").encode("utf-8")
        expected = args.get("expected_sha256")
        if len(data) > MAX_BYTES or (
            expected is not None and not re.fullmatch("[a-f0-9]{64}", expected)
        ):
            raise TaskError("Invalid expected SHA-256 or UTF-8 content exceeds 256 KiB")
        return cls(op, path, data, expected)

    def authorize(self, cfg, scope, state_paths):
        if not (
            cfg.global_file_review
            and cfg.global_read
            and cfg.trust_mode == "restricted"
            and scope.get("global_file_review")
            and scope.get("approval_mode") == "auto_review"
            and scope.get("permission_level") == "repo_edit"
            and scope.get("sandbox_mode") == "workspace_write"
        ):
            raise TaskError("Global file review is not enabled for this task")
        if len(self.data.decode("utf-8")) > cfg.max_write_chars:
            raise TaskError("Reviewed file content exceeds configured write limit")
        p = self.path
        if any(p.is_relative_to(g.resolved_path) for g in cfg.grants):
            raise TaskError("Project paths use their existing local grants and task targets")
        home = Path.home()
        protected = {
            *(Path(s) for s in HOST_CONTROL),
            *state_paths,
            *(s.expanduser().resolve() for s in cfg.global_read_exclude),
            Path(sys.prefix).resolve(),
            Path(__file__).resolve().parent,
            home / ".local/share/codex-chatgpt-bridge",
            home / ".local/share/codex",
            home / ".local/bin",
            home / ".codex-chatgpt-bridge",
            *(
                home / name
                for name in (
                    ".bash_login",
                    ".bash_profile",
                    ".zshenv",
                    ".zlogin",
                    ".zprofile",
                    ".gitconfig",
                    ".pam_environment",
                )
            ),
            home / ".local/lib",
        }
        exe = Path(cfg.codex_executable)
        if exe.is_absolute():
            protected.add(exe.resolve())
        if (
            p.resolve() != p
            or any(p.is_relative_to(q) for q in protected)
            or any(n in {".git", ".agents"} for n in p.parts)
        ):
            raise TaskError("Protected account, runtime, or noncanonical file path")
        if private_global_path(p, read_exclusions(cfg)):
            # Keep the read denial. An explicit review can still publish a document.
            roots = [home / s for s in HOME_PRIVATE if p.is_relative_to(home / s)]
            if not roots or not self._private_note(max(roots, key=lambda r: len(r.parts))):
                raise TaskError("Private account path is not eligible for a reviewed document")
        elif is_sensitive_path(p):
            raise TaskError("Protected credential path")

    def _private_note(self, base):
        rel = self.path.relative_to(base)
        if (
            not rel.parts
            or any(s.startswith(".") for s in rel.parts)
            or is_sensitive_path(Path("/") / rel)
        ):
            return False
        if base == Path.home() / ".codex":
            if rel.parts[0] in CODEX_CONTROL or rel.name.lower() in {
                "agents.md",
                "agents.override.md",
                "skill.md",
            }:
                return False
            if self.operation == "mkdir":
                return "." not in rel.parts[0]
            # User data trees can contain structured data as well as prose. The
            # top level also contains live state files, so only documents go there.
            return len(rel.parts) > 1 or self.path.suffix.lower() in DOCUMENT_SUFFIXES
        # Authentication and application stores can load arbitrary files inside their
        # own configuration trees. notes/ is available for reviewed documents there.
        if rel.parts[0] == "notes":
            return self.operation == "mkdir" or len(rel.parts) > 1
        return (
            self.operation != "mkdir"
            and len(rel.parts) == 1
            and self.path.suffix.lower() in DOCUMENT_SUFFIXES
        )

    def _check_entry(self, parent, original=None):
        if os.readlink(f"/proc/self/fd/{parent}") != str(self.path.parent):
            raise TaskError("Parent directory changed during reviewed operation")
        if original is not None:
            current = os.stat(self.path.name, dir_fd=parent, follow_symlinks=False)
            if (
                not os.path.samestat(original, current)
                or original.st_ctime_ns != current.st_ctime_ns
            ):
                raise TaskError("Target changed during reviewed write")

    def apply(self):
        with parent_directory(self.path) as parent:
            self._check_entry(parent)
            name = self.path.name
            if self.operation == "mkdir":
                os.mkdir(name, 0o700, dir_fd=parent)
                return
            with ExitStack() as stack:
                original = None
                if self.operation in ("replace", "delete"):
                    original = self._original(parent, stack)
                    if self.operation == "delete":
                        self._check_entry(parent, original[1])
                        os.unlink(name, dir_fd=parent)
                        return
                temp = ".bridge-write-" + uuid4().hex
                fd = os.open(
                    temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=parent
                )
                stack.callback(os.close, fd)
                try:
                    with os.fdopen(fd, "wb", closefd=False) as handle:
                        handle.write(self.data)
                        handle.flush()
                    if original is not None:
                        # Preserve the original owner, group, mode and ACL, or fail
                        # before exposing a replacement with different permissions.
                        old_fd, old = original
                        if os.fstat(fd).st_gid != old.st_gid:
                            os.fchown(fd, -1, old.st_gid)
                        for key in set(os.listxattr(fd)) - set(os.listxattr(old_fd)):
                            os.removexattr(fd, key)
                        for key in os.listxattr(old_fd):
                            os.setxattr(fd, key, os.getxattr(old_fd, key))
                        os.fchmod(fd, stat.S_IMODE(old.st_mode))
                    os.fsync(fd)
                    self._check_entry(parent, original[1] if original else None)
                    if original is None:
                        os.link(
                            temp, name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False
                        )
                    else:
                        os.replace(temp, name, src_dir_fd=parent, dst_dir_fd=parent)
                finally:
                    with suppress(FileNotFoundError):
                        os.unlink(temp, dir_fd=parent)

    def _original(self, parent, stack):
        name = self.path.name
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o7000
            or info.st_size > MAX_BYTES
        ):
            raise TaskError("Existing target must be a small, owned, singly linked regular file")
        fd = os.open(name, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        stack.callback(os.close, fd)
        current = os.fstat(fd)
        if not os.path.samestat(info, current) or info.st_ctime_ns != current.st_ctime_ns:
            raise TaskError("Target changed during reviewed write")
        if hashlib.sha256(os.read(fd, MAX_BYTES + 1)).hexdigest() != self.expected:
            raise TaskError("Target contents differ from the expected SHA-256")
        return fd, current
