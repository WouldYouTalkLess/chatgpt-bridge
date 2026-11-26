"""Local gateway used by MCP tools."""

from __future__ import annotations

import asyncio
import os
import shutil
import stat
from contextlib import suppress
from pathlib import Path
from typing import Any

from .codex_sessions import default_session_store_path
from .config import (
    BridgeConfig,
    BridgeGrant,
    TrustMode,
    add_grant,
    default_config_path,
    load_config,
    save_config,
)
from .history import CodexHistory
from .history_tools import HISTORY_TOOLS
from .security import (
    PRIVATE_GLOBS,
    conda_runtime_paths,
    is_relative_to,
    is_sensitive_path,
    private_global_path,
    read_exclusions,
    resolve_user_path,
)
from .task_service import TaskService
from .task_store import TaskError
from .task_tools import task_names

JsonObject = dict[str, Any]
BridgeError = TaskError


class LocalGateway(TaskService):
    """Authorize local actions and execute them for the MCP layer."""

    def __init__(
        self,
        config: BridgeConfig,
        *,
        config_path: Path | None = None,
        session_store_path: Path | None = None,
    ) -> None:
        self._config = config
        self._config_path = config_path or default_config_path()
        self.history = CodexHistory(
            config.history_projects,
            (config.auth_token, config.connector_secret),
        )
        legacy = session_store_path or default_session_store_path(self._config_path)
        self._started_with_file = self._config_path.is_file()
        self.init_tasks(legacy.with_suffix(".sqlite3"), legacy, self._effective_task_config)

    def _effective_task_config(self):
        if self._config_path.is_file():
            return load_config(self._config_path)
        if self._started_with_file:
            raise BridgeError("Bridge configuration is no longer available")
        return self._config

    @property
    def config(self) -> BridgeConfig:
        """Return runtime config."""

        return self._config

    async def bridge_status(self) -> JsonObject:
        """Return basic bridge status without leaking file contents."""

        cfg = self.task_config()
        return {
            "status": "ok",
            "host": self._config.host,
            "port": self._config.port,
            "trust_mode": self._config.trust_mode,
            "tool_profile": self._config.tool_profile,
            "grant_count": len(self._config.grants),
            "global_read": self._config.global_read,
            "global_file_review": self._config.global_file_review,
            "conda_read_prefixes": [str(p) for p in self._config.conda_read_prefixes],
            "auth_required": True,
            "codex_tasks_enabled": self._config.enable_codex_tasks,
            "task_network_access": cfg.task_network_access,
            "task_private_network_access": cfg.task_network_access
            and cfg.task_private_network_access,
            "history_projects": self.history.projects,
            "tools": self._visible_tool_names()
            + (list(HISTORY_TOOLS) if self.history.projects else []),
        }

    def _visible_tool_names(self) -> list[str]:
        names = ["bridge_status"]
        if self._config.tool_profile == "full":
            names.extend(
                [
                    *(
                        []
                        if self._config.global_read
                        else ["set_bridge_mode", "grant_path", "revoke_grant"]
                    ),
                    "list_grants",
                    "search_files",
                    "read_file",
                    "write_file",
                ]
            )
        if self._config.enable_codex_tasks:
            names.extend(task_names(self._config.tool_profile))
        return names

    async def list_grants(self) -> JsonObject:
        """List configured grants."""

        return {
            "trust_mode": self._config.trust_mode,
            "full_delegate": self._config.trust_mode == "full_delegate",
            "global_read": self._config.global_read,
            "global_file_review": self._config.global_file_review,
            "conda_read_prefixes": [str(p) for p in self._config.conda_read_prefixes],
            "grants": [
                {
                    "name": grant.name,
                    "path": str(grant.resolved_path),
                    "read": grant.read,
                    "write": grant.write,
                    "execute": grant.execute,
                }
                for grant in self._config.grants
            ],
        }

    def _require_local_grant_admin(self):
        if self._config.global_read:
            raise BridgeError(
                "Project grants and trust mode are managed locally when global_read is enabled"
            )

    async def set_bridge_mode(self, *, mode: TrustMode) -> JsonObject:
        """Set and persist the bridge trust mode."""

        self._require_local_grant_admin()
        if mode not in {"restricted", "full_delegate"}:
            raise BridgeError("mode must be restricted or full_delegate")
        self._config = self._config.model_copy(update={"trust_mode": mode})
        self._save_runtime_config()
        return {
            "trust_mode": self._config.trust_mode,
            "full_delegate": self._config.trust_mode == "full_delegate",
        }

    async def grant_path(
        self,
        *,
        path: str,
        name: str | None = None,
        read: bool = True,
        write: bool = False,
        execute: bool = False,
    ) -> JsonObject:
        """Grant a local path at runtime and persist the config."""

        self._require_local_grant_admin()
        self._config = add_grant(
            self._config,
            path=Path(path),
            name=name,
            read=read,
            write=write,
            execute=execute,
        )
        self._save_runtime_config()
        grant = self._matching_grant(resolve_user_path(path))
        if grant is None:
            raise BridgeError(f"failed to persist grant: {path}")
        return {
            "grant": {
                "name": grant.name,
                "path": str(grant.resolved_path),
                "read": grant.read,
                "write": grant.write,
                "execute": grant.execute,
            }
        }

    async def revoke_grant(self, *, path: str) -> JsonObject:
        """Remove a local path grant at runtime and persist the config."""

        resolved = resolve_user_path(path)
        self._require_local_grant_admin()
        before = len(self._config.grants)
        grants = [grant for grant in self._config.grants if grant.resolved_path != resolved]
        self._config = self._config.model_copy(update={"grants": grants})
        self._save_runtime_config()
        return {"path": str(resolved), "removed": len(grants) < before}

    async def read_file(self, *, path: str, max_chars: int | None = None) -> JsonObject:
        """Read an approved UTF-8 file."""

        resolved = self._authorize(path, read=True)
        limit = max_chars or self._config.max_file_chars
        if limit <= 0 or limit > self._config.max_file_chars:
            raise BridgeError(f"max_chars must be between 1 and {self._config.max_file_chars}")
        if not resolved.exists() or not resolved.is_file():
            raise BridgeError(f"file does not exist: {resolved}")

        def read_limited():
            fd = os.open(resolved, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, encoding="utf-8", errors="replace") as stream:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise BridgeError("read_file requires a regular file")
                if Path("/proc/self/fd").is_dir():
                    actual = Path(os.readlink(f"/proc/self/fd/{fd}"))
                    if actual != resolved:
                        raise BridgeError("File path changed during read")
                return stream.read(limit + 1)

        text = await asyncio.to_thread(read_limited)
        truncated = len(text) > limit
        return {
            "path": str(resolved),
            "text": text[:limit],
            "truncated": truncated,
            "chars": min(len(text), limit),
        }

    async def write_file(
        self,
        *,
        path: str,
        content: str,
        create_parents: bool = False,
    ) -> JsonObject:
        """Write UTF-8 text to an approved path."""

        if len(content) > self._config.max_write_chars:
            raise BridgeError(f"content exceeds max_write_chars={self._config.max_write_chars}")
        resolved = self._authorize(path, write=True)
        if self._config.global_read:
            grant = self._matching_grant(resolved)
            if grant is None or not grant.write or grant.path.expanduser() != grant.resolved_path:
                raise BridgeError("A canonical project write grant is required")
            await asyncio.to_thread(
                self._write_in_grant, grant.resolved_path, resolved, content, create_parents
            )
        else:
            if create_parents:
                await asyncio.to_thread(resolved.parent.mkdir, parents=True, exist_ok=True)
            if not resolved.parent.exists():
                raise BridgeError(f"parent directory does not exist: {resolved.parent}")
            await asyncio.to_thread(resolved.write_text, content, encoding="utf-8")
        return {"path": str(resolved), "bytes": len(content.encode("utf-8"))}

    @staticmethod
    def _write_in_grant(root, path, content, create_parents):
        """Pin directories before creating entries and verify the opened file before truncation."""
        if path == root or not path.is_relative_to(root):
            raise BridgeError("A file beneath the project write grant is required")
        flags = os.O_DIRECTORY | os.O_NOFOLLOW
        parent = os.open(root, flags)
        try:
            for component in path.parent.relative_to(root).parts:
                if create_parents:
                    with suppress(FileExistsError):
                        os.mkdir(component, dir_fd=parent)
                child = os.open(component, flags, dir_fd=parent)
                os.close(parent)
                parent = child
            if Path(os.readlink(f"/proc/self/fd/{parent}")) != path.parent:
                raise BridgeError("Project directory changed during write")
            fd = os.open(
                path.name,
                os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                0o666,
                dir_fd=parent,
            )
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise BridgeError("Write requires a regular project file with a single link")
                if Path(os.readlink(f"/proc/self/fd/{fd}")) != path:
                    raise BridgeError("Project file changed during write")
                os.ftruncate(fd, 0)
                stream.write(content)
        except OSError as exc:
            raise BridgeError(f"Project file write failed: {exc.strerror}") from exc
        finally:
            os.close(parent)

    async def search_files(
        self,
        *,
        query: str,
        root: str | None = None,
        max_results: int = 50,
    ) -> JsonObject:
        """Search approved readable grants with ripgrep."""

        if not query.strip():
            raise BridgeError("query must not be empty")
        if max_results <= 0 or max_results > 200:
            raise BridgeError("max_results must be between 1 and 200")
        if shutil.which("rg") is None:
            raise BridgeError("ripgrep is required for search_files")
        if (
            not self._config.global_read
            and root
            and resolve_user_path(root) in self._config.conda_read_prefixes
        ):
            roots = [
                self._authorize(str(p), read=True)
                for p in conda_runtime_paths([resolve_user_path(root)])
            ]
        else:
            roots = [self._authorize(root, read=True)] if root else self._readable_roots()
        matches: list[JsonObject] = []
        for search_root in roots:
            if not search_root.exists():
                continue
            matches.extend(
                await self._run_rg(
                    query=query,
                    root=search_root,
                    remaining=max_results - len(matches),
                )
            )
            if len(matches) >= max_results:
                break
        return {"query": query, "matches": matches, "truncated": len(matches) >= max_results}

    def _readable_roots(self) -> list[Path]:
        return [grant.resolved_path for grant in self._config.grants if grant.read]

    def _authorize(
        self,
        raw_path: str,
        *,
        read: bool = False,
        write: bool = False,
        execute: bool = False,
    ) -> Path:
        resolved = resolve_user_path(raw_path)
        if self._config.trust_mode == "full_delegate":
            return resolved
        if self._config.global_read:
            excluded = read_exclusions(self._config) | set(self.private_state_paths())
            if private_global_path(resolved, excluded):
                raise BridgeError("Access to a protected host or Bridge path is denied")
            if write and any(p in {".git", ".codex", ".agents"} for p in resolved.parts):
                raise BridgeError("Direct writes to protected project metadata are denied")
        if is_sensitive_path(resolved):
            raise BridgeError(f"refusing sensitive-looking path: {resolved}")
        grant = self._matching_grant(resolved)
        if grant is None:
            if (
                read
                and not (write or execute)
                and (
                    self._config.global_read
                    or any(
                        resolved.is_relative_to(p)
                        for p in conda_runtime_paths(self._config.conda_read_prefixes)
                    )
                )
            ):
                return resolved
            raise BridgeError(f"path is not inside an approved grant: {resolved}")
        if read and not grant.read:
            raise BridgeError(f"read is not allowed for grant: {grant.resolved_path}")
        if write and not grant.write:
            raise BridgeError(f"write is not allowed for grant: {grant.resolved_path}")
        if execute and not grant.execute:
            raise BridgeError(f"execute is not allowed for grant: {grant.resolved_path}")
        return resolved

    def _matching_grant(self, path: Path) -> BridgeGrant | None:
        matches = [
            grant for grant in self._config.grants if is_relative_to(path, grant.resolved_path)
        ]
        if not matches:
            return None
        return max(matches, key=lambda grant: len(grant.resolved_path.parts))

    def _save_runtime_config(self) -> None:
        save_config(self._config, self._config_path)

    async def _run_rg(self, *, query: str, root: Path, remaining: int) -> list[JsonObject]:
        command = [
            "rg",
            "--no-config",
            "--no-follow",
            "--with-filename",
            "--null",
            "--line-number",
            "--column",
            "--no-heading",
            "--color",
            "never",
            "--max-columns",
            "600",
            "--max-columns-preview",
        ]
        for name in (".git", ".venv", "node_modules"):
            command.extend(["--glob", f"!{name}/**"])
        if self._config.global_read:
            private = read_exclusions(self._config) | set(self.private_state_paths())
            private.update(g.resolved_path for g in self._config.grants if not g.read)
            private.update(Path(pattern).expanduser() for pattern in PRIVATE_GLOBS)
            for path in private:
                if path.is_relative_to(root) and path != root:
                    rel = path.relative_to(root)
                    command.extend(["--glob", f"!/{rel}", "--glob", f"!/{rel}/**"])
        command.extend(["-e", query, "--", str(root)])
        process = await asyncio.create_subprocess_exec(
            *command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        matches = []
        try:
            while len(matches) < remaining:
                try:
                    filename = await process.stdout.readuntil(b"\0")
                except asyncio.IncompleteReadError:
                    break
                line = await process.stdout.readline()
                parts = line.rstrip(b"\n").split(b":", 2)
                if len(parts) != 3 or not parts[0].isdigit() or not parts[1].isdigit():
                    continue
                try:
                    path = self._authorize(os.fsdecode(filename[:-1]), read=True)
                except (BridgeError, OSError):
                    continue
                if is_sensitive_path(path):
                    continue
                matches.append(
                    {
                        "path": str(path),
                        "line": int(parts[0]),
                        "column": int(parts[1]),
                        "text": parts[2].decode(errors="replace")[:500],
                    }
                )
            if len(matches) < remaining and await process.wait() not in {0, 1} and not matches:
                raise BridgeError("ripgrep could not complete the search")
            return matches
        finally:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.communicate()
