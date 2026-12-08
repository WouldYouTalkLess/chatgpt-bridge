"""Local gateway used by MCP tools."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import stat
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Any

from .codex_sessions import default_session_store_path
from .config import (
    BridgeConfig,
    BridgeGrant,
    TrustMode,
    add_grant,
    config_write_directory,
    default_config_path,
    load_config,
    update_config,
)
from .git_init import GitInit
from .history import CodexHistory
from .history_tools import HISTORY_TOOLS
from .orca_artifacts import repository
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
        self._read_config_from_disk = config_path is not None
        self.history = CodexHistory(
            config.history_projects,
            (config.auth_token, config.connector_secret),
        )
        legacy = session_store_path or default_session_store_path(self._config_path)
        self._has_config_file = self._read_config_from_disk and self._config_path.is_file()
        self.init_tasks(legacy.with_suffix(".sqlite3"), legacy, self._effective_task_config)

    def _effective_task_config(self) -> BridgeConfig:
        if not self._read_config_from_disk:
            return self._config
        try:
            config = load_config(self._config_path, required=True)
        except FileNotFoundError:
            if not self._has_config_file:
                return self._config
            raise BridgeError("Bridge configuration is no longer available") from None
        except (OSError, ValueError):
            raise BridgeError("Bridge configuration could not be loaded") from None
        self._has_config_file = True
        return config

    def _file_config(self) -> BridgeConfig:
        """Use current grants with the active settings for file tools."""

        grants = self.task_config().grants
        config = self._config.model_copy(update={"grants": grants})
        try:
            return config.validate_global_access()
        except ValueError:
            raise BridgeError("Project grants are incompatible with the active mode") from None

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
            "grant_count": len(cfg.grants),
            "global_read": self._config.global_read,
            "global_file_review": self._config.global_file_review,
            "conda_read_prefixes": [str(p) for p in self._config.conda_read_prefixes],
            "auth_required": True,
            "codex_tasks_enabled": self._config.enable_codex_tasks,
            "orca_tasks_enabled": self._config.enable_codex_tasks and cfg.orca_configured,
            "task_network_access": cfg.task_network_access,
            "task_private_network_access": cfg.task_network_access
            and cfg.task_private_network_access,
            "history_projects": self.history.projects,
            "tools": self._visible_tool_names(cfg)
            + (list(HISTORY_TOOLS) if self.history.projects else []),
        }

    def directory_grants_enabled(self, config: BridgeConfig) -> bool:
        return (
            self._config.trust_mode == config.trust_mode == "restricted"
            and self._config.tool_profile == config.tool_profile == "full"
            and bool(config.directory_grant_roots)
        )

    def _visible_tool_names(self, config: BridgeConfig) -> list[str]:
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
            if self.directory_grants_enabled(config):
                names.append("grant_directory")
                if self.config.enable_codex_tasks and config.enable_codex_tasks:
                    names.append("git_init")
        if self._config.enable_codex_tasks:
            names.extend(task_names(self._config.tool_profile, config.orca_configured))
        return names

    async def list_grants(self) -> JsonObject:
        """List configured grants."""

        config = self._file_config()
        return {
            "trust_mode": config.trust_mode,
            "full_delegate": config.trust_mode == "full_delegate",
            "global_read": config.global_read,
            "global_file_review": config.global_file_review,
            "conda_read_prefixes": [str(p) for p in config.conda_read_prefixes],
            "grants": [
                {
                    "name": grant.name,
                    "path": str(grant.resolved_path),
                    "read": grant.read,
                    "write": grant.write,
                    "execute": grant.execute,
                    "review_git_changes": grant.review_git_changes,
                    "default_approval_mode": grant.default_approval_mode,
                }
                for grant in config.grants
            ],
        }

    def _require_local_grant_admin(self, config: BridgeConfig) -> None:
        if self._config.global_read or config.global_read:
            raise BridgeError(
                "Project grants and trust mode are managed locally when global_read is enabled"
            )

    async def set_bridge_mode(self, *, mode: TrustMode) -> JsonObject:
        """Set and persist the bridge trust mode."""

        if mode not in {"restricted", "full_delegate"}:
            raise BridgeError("mode must be restricted or full_delegate")
        self._update_runtime_config(lambda config: config.model_copy(update={"trust_mode": mode}))
        self._config = self._config.model_copy(update={"trust_mode": mode})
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

        def change(config: BridgeConfig) -> BridgeConfig:
            return add_grant(
                config,
                path=Path(path),
                name=name,
                read=read,
                write=write,
                execute=execute,
            )

        _, config = self._update_runtime_config(change)
        grant = config.grants[-1]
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

        def change(config: BridgeConfig) -> BridgeConfig:
            grants = [grant for grant in config.grants if grant.resolved_path != resolved]
            return config.model_copy(update={"grants": grants})

        before, after = self._update_runtime_config(change)
        return {"path": str(resolved), "removed": len(after.grants) < len(before.grants)}

    async def grant_directory(
        self,
        *,
        path: str,
        write: bool = False,
        execute: bool = False,
        review_git_changes: bool = False,
    ) -> JsonObject:
        """Apply an additive grant to an existing directory within the approved roots."""
        return await asyncio.to_thread(
            self._grant_directory, path, write, execute, review_git_changes
        )

    async def git_init(
        self, *, path: str, initial_branch: str = "main", idempotency_key: str | None = None
    ) -> JsonObject:
        """Submit the exact init intent for official review; return its execution receipt."""
        if not self.config.enable_codex_tasks or not self.task_config().enable_codex_tasks:
            raise BridgeError("Git initialization requires the official task reviewer")
        plan = self.git_init_plan(path, initial_branch, self.task_config())
        receipt = await self._submit(
            operation="git_init",
            cwd=path,
            permission_level="repo_edit",
            approval_mode="auto_review",
            init_identity=(plan.device, plan.inode),
            idempotency_key=idempotency_key,
            init_branch=initial_branch,
            execution_timeout_s=180,
            raw_prompt="Call bridge_project.reviewed_git once with these exact arguments: "
            + json.dumps(plan.arguments),
        )
        # Short calls retain the original success response. Longer reviews are durable
        # and expose their task ID so an HTTP timeout cannot be mistaken for a failure.
        task_id = receipt["task_id"]
        until = asyncio.get_running_loop().time() + 3
        while True:
            status = await self.codex_task_status(task_id=task_id)
            if status.get("initialized"):
                return {"path": path, "initial_branch": initial_branch, "initialized": True}
            if status["status"] in {"failed", "cancelled", "abandoned", "succeeded"}:
                raise BridgeError(
                    status.get("error") or "No successful reviewed initialization receipt"
                )
            if asyncio.get_running_loop().time() >= until or status["status"] == "interrupted":
                return {
                    "path": path,
                    "initial_branch": initial_branch,
                    "initialized": None,
                    "task_id": task_id,
                    "status": status["status"],
                }
            await asyncio.sleep(0.1)

    def git_init_plan(self, path: str, initial_branch: str, config: BridgeConfig) -> GitInit:
        if not self.directory_grants_enabled(config):
            raise BridgeError("Git initialization is managed locally")
        try:
            root = Path(path)
            if not root.is_absolute() or root.resolve(strict=True) != root or not root.is_dir():
                raise BridgeError("Git initialization requires an existing canonical directory")
        except (OSError, RuntimeError, ValueError):
            raise BridgeError(
                "Git initialization requires an existing canonical directory"
            ) from None
        if not any(root.is_relative_to(base) for base in config.directory_grant_roots):
            raise BridgeError("Directory is outside the approved grant roots")
        state_paths = set(self.private_state_paths())
        excluded = read_exclusions(config) | state_paths
        metadata = root / ".git"
        if (
            is_sensitive_path(root)
            or any(part.lower() in {".git", ".codex", ".agents"} for part in root.parts)
            or private_global_path(root, excluded)
            or any(p.is_relative_to(root) for p in state_paths)
            or any(p.is_relative_to(metadata) for p in excluded)
        ):
            raise BridgeError("This path cannot receive Git metadata")
        grant = self._matching_grant(root, config.grants)
        if (
            not grant
            or grant.resolved_path != root
            or grant.path.expanduser() != root
            or not (grant.read and grant.write and grant.execute)
        ):
            raise BridgeError(
                "Git initialization requires an explicit read, write and execute grant"
            )
        if any(
            g.resolved_path.is_relative_to(metadata) and not (g.read and g.write and g.execute)
            for g in config.grants
        ):
            raise BridgeError("A restricted grant overlaps Git metadata")
        return GitInit.plan(root, initial_branch)

    def _grant_directory(
        self, path: str, write: bool, execute: bool, review_git_changes: bool
    ) -> JsonObject:
        try:
            raw = Path(path).expanduser()
        except RuntimeError:
            raise BridgeError("Directory path is unavailable") from None
        if not raw.is_absolute():
            raise BridgeError("Supply an absolute directory path")
        granted = None

        def change(config: BridgeConfig) -> BridgeConfig:
            nonlocal granted
            if not self.directory_grants_enabled(config):
                raise BridgeError("Directory grants are managed locally")
            try:
                root = raw.resolve(strict=True)
            except (OSError, RuntimeError, ValueError):
                raise BridgeError("Directory path is unavailable") from None
            if not any(root.is_relative_to(base) for base in config.directory_grant_roots):
                raise BridgeError("Directory is outside the approved grant roots")
            state_paths = set(self.private_state_paths())
            excluded = read_exclusions(config) | state_paths
            if (
                not root.is_dir()
                or is_sensitive_path(root)
                or any(part in {".git", ".codex", ".agents"} for part in root.parts)
                or private_global_path(root, excluded)
                or any(p.is_relative_to(root) for p in state_paths)
            ):
                raise BridgeError("This path cannot receive a directory grant")

            # Ordinary folders do not need Git. When granting an actual checkout,
            # retain the existing protection for linked Git metadata.
            marker = root / ".git"
            if review_git_changes and raw != root:
                raise BridgeError("Git review grants require a canonical directory path")
            if marker.exists() or marker.is_symlink():
                try:
                    common = repository(root)
                except TaskError:
                    raise BridgeError("Unable to validate the Git checkout metadata") from None
                if private_global_path(common, excluded) or not any(
                    common.is_relative_to(base) for base in config.directory_grant_roots
                ):
                    raise BridgeError("Git metadata is outside the approved grant roots")
                if review_git_changes and (common != marker or not marker.is_dir()):
                    raise BridgeError("Git review grants require the primary repository root")

            existing = self._matching_grant(root, config.grants)
            if existing and not existing.read:
                raise BridgeError("The local policy denies access to this directory")
            effective_write = write or bool(existing and existing.write)
            effective_execute = execute or bool(existing and existing.execute)
            effective_git_review = review_git_changes or bool(
                existing and existing.review_git_changes
            )
            if review_git_changes:
                if not (effective_write and effective_execute):
                    raise BridgeError("Git review requires read, write and execute permissions")
                if (
                    private_global_path(marker, excluded)
                    or any(p.is_relative_to(marker) for p in excluded)
                    or any(
                        g.resolved_path.is_relative_to(marker)
                        and not (g.read and g.write and g.execute)
                        for g in config.grants
                    )
                ):
                    raise BridgeError("Git metadata overlaps a protected path or restricted grant")
            if existing and existing.resolved_path == root:
                granted = existing.model_copy(
                    update={
                        "path": root,
                        "write": effective_write,
                        "execute": effective_execute,
                        "review_git_changes": effective_git_review,
                    }
                )
                grants = [granted if item is existing else item for item in config.grants]
                return config.model_copy(update={"grants": grants})
            updated = add_grant(
                config,
                path=root,
                name=root.name,
                read=True,
                write=effective_write,
                execute=effective_execute,
                review_git_changes=effective_git_review,
                default_approval_mode=existing.default_approval_mode if existing else "never",
            )
            granted = updated.grants[-1]
            return updated

        before, after = self._persist_runtime_config(change)
        assert granted is not None
        return {
            "grant": {
                "name": granted.name,
                "path": str(granted.path),
                "read": granted.read,
                "write": granted.write,
                "execute": granted.execute,
                "default_approval_mode": granted.default_approval_mode,
                "review_git_changes": granted.review_git_changes,
                "review_write_paths": granted.review_write_paths,
            },
            "changed": before.grants != after.grants,
        }

    async def read_file(self, *, path: str, max_chars: int | None = None) -> JsonObject:
        """Read an approved UTF-8 file."""

        resolved = self._authorize(path, self._file_config(), read=True)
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
        config = self._file_config()
        resolved = self._authorize(path, config, write=True)
        if config.global_read:
            grant = self._matching_grant(resolved, config.grants)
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
        config = self._file_config()
        if (
            not config.global_read
            and root
            and resolve_user_path(root) in config.conda_read_prefixes
        ):
            roots = [
                self._authorize(str(p), config, read=True)
                for p in conda_runtime_paths([resolve_user_path(root)])
            ]
        elif root:
            roots = [self._authorize(root, config, read=True)]
        else:
            roots = [grant.resolved_path for grant in config.grants if grant.read]
        matches: list[JsonObject] = []
        for search_root in roots:
            if not search_root.exists():
                continue
            matches.extend(
                await self._run_rg(
                    config=config,
                    query=query,
                    root=search_root,
                    remaining=max_results - len(matches),
                )
            )
            if len(matches) >= max_results:
                break
        return {"query": query, "matches": matches, "truncated": len(matches) >= max_results}

    def _authorize(
        self,
        raw_path: str,
        config: BridgeConfig,
        *,
        read: bool = False,
        write: bool = False,
        execute: bool = False,
    ) -> Path:
        resolved = resolve_user_path(raw_path)
        if config.trust_mode == "full_delegate":
            return resolved
        if resolved.is_relative_to(
            config_write_directory(self._config_path)
        ) or resolved.is_relative_to(self.git_workflows.root):
            raise BridgeError("Access to a protected Bridge path is denied")
        if config.global_read:
            excluded = read_exclusions(config) | set(self.private_state_paths())
            if private_global_path(resolved, excluded):
                raise BridgeError("Access to a protected host or Bridge path is denied")
            if write and any(p in {".git", ".codex", ".agents"} for p in resolved.parts):
                raise BridgeError("Direct writes to protected project metadata are denied")
        if is_sensitive_path(resolved):
            raise BridgeError(f"refusing sensitive-looking path: {resolved}")
        grant = self._matching_grant(resolved, config.grants)
        if grant is None:
            if (
                read
                and not (write or execute)
                and (
                    config.global_read
                    or any(
                        resolved.is_relative_to(p)
                        for p in conda_runtime_paths(config.conda_read_prefixes)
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

    @staticmethod
    def _matching_grant(path: Path, grants: list[BridgeGrant]) -> BridgeGrant | None:
        matches = [grant for grant in grants if is_relative_to(path, grant.resolved_path)]
        if not matches:
            return None
        return max(matches, key=lambda grant: len(grant.resolved_path.parts))

    def _update_runtime_config(
        self, change: Callable[[BridgeConfig], BridgeConfig]
    ) -> tuple[BridgeConfig, BridgeConfig]:
        def checked_change(config: BridgeConfig) -> BridgeConfig:
            self._require_local_grant_admin(config)
            return change(config)

        return self._persist_runtime_config(checked_change)

    def _persist_runtime_config(
        self, change: Callable[[BridgeConfig], BridgeConfig]
    ) -> tuple[BridgeConfig, BridgeConfig]:
        try:
            before, after = update_config(
                self._config_path, change, read=self._effective_task_config
            )
        except (OSError, ValueError):
            raise BridgeError("Bridge configuration could not be updated") from None
        self._has_config_file = True
        self._config = self._config.model_copy(update={"grants": after.grants})
        return before, after

    async def _run_rg(
        self, *, config: BridgeConfig, query: str, root: Path, remaining: int
    ) -> list[JsonObject]:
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
        if config.global_read:
            private = read_exclusions(config) | set(self.private_state_paths())
            private.update(g.resolved_path for g in config.grants if not g.read)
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
                    path = self._authorize(os.fsdecode(filename[:-1]), config, read=True)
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
