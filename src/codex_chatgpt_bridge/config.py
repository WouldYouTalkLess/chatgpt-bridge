"""Configuration loading and writing for Codex ChatGPT Bridge."""

from __future__ import annotations

import fcntl
import json
import os
import tomllib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from secrets import token_urlsafe
from tempfile import NamedTemporaryFile
from typing import Literal

from pydantic import AliasChoices, BaseModel, Field, field_validator, model_validator

ApprovalMode = Literal["never", "auto_review"]
TrustMode = Literal["restricted", "full_delegate"]
ToolProfile = Literal["full", "delegate"]


class BridgeGrant(BaseModel):
    """One user-approved local path grant."""

    path: Path
    name: str | None = None
    read: bool = True
    write: bool = False
    execute: bool = False
    review_git_changes: bool = False
    review_write_paths: list[str] = Field(default_factory=list)
    default_approval_mode: ApprovalMode = "never"

    @property
    def resolved_path(self) -> Path:
        """Return the expanded, absolute path without requiring it to exist."""

        return self.path.expanduser().resolve(strict=False)


class BridgeConfig(BaseModel):
    """Runtime configuration for the local bridge."""

    host: str = "127.0.0.1"
    port: int = 8766
    auth_token: str = Field(default_factory=lambda: token_urlsafe(32))
    connector_secret: str = Field(default_factory=lambda: token_urlsafe(32))
    trust_mode: TrustMode = "restricted"
    tool_profile: ToolProfile = "full"
    codex_executable: str = "codex"
    orca_mcp_command: list[str] = Field(default_factory=list)
    orca_cli_command: str | None = Field(None, min_length=1)
    orca_accept_tasks: bool = True
    task_network_access: bool = False
    task_private_network_access: bool = False
    global_read: bool = False
    global_file_review: bool = False
    global_read_exclude: list[Path] = Field(default_factory=list)
    directory_grant_roots: list[Path] = Field(
        default_factory=list,
        validation_alias=AliasChoices("directory_grant_roots", "git_repo_grant_roots"),
    )
    enable_codex_tasks: bool = False
    conda_read_prefixes: list[Path] = Field(default_factory=list)
    history_projects: list[Path] = Field(default_factory=list)
    max_file_chars: int = 200_000
    max_write_chars: int = 400_000
    grants: list[BridgeGrant] = Field(default_factory=list)

    @property
    def orca_configured(self) -> bool:
        return bool(self.orca_cli_command or self.orca_mcp_command)

    @field_validator("directory_grant_roots")
    @classmethod
    def validate_directory_grant_roots(cls, roots: list[Path]) -> list[Path]:
        paths = []
        for raw in roots:
            try:
                path = raw.expanduser()
                canonical = path.resolve()
            except (OSError, RuntimeError, ValueError) as error:
                raise ValueError("directory_grant_roots contains an unavailable path") from error
            if not path.is_absolute() or path == Path("/") or path != canonical:
                raise ValueError("directory_grant_roots requires canonical absolute directories")
            paths.append(path)
        return paths

    @model_validator(mode="after")
    def validate_global_access(self):
        if any(not argument or "\x00" in argument for argument in self.orca_mcp_command):
            raise ValueError("orca_mcp_command requires nonempty argv elements")
        if self.orca_cli_command is not None and "\x00" in self.orca_cli_command:
            raise ValueError("orca_cli_command must be an executable path")
        if self.global_file_review and not self.global_read:
            raise ValueError("global_file_review requires restricted global_read")
        if self.global_read:
            if self.trust_mode != "restricted":
                raise ValueError("global_read requires restricted mode")
            for grant in self.grants:
                if grant.write and (
                    grant.path.expanduser() != grant.resolved_path
                    or grant.resolved_path == Path("/")
                ):
                    raise ValueError("Global reads require explicit canonical project write grants")
        return self


def default_config_path() -> Path:
    """Return the per-user config path."""

    return Path.home() / ".codex-chatgpt-bridge" / "config.toml"


def default_config() -> BridgeConfig:
    """Return a secure empty config."""

    return BridgeConfig()


def load_config(path: Path | None = None, *, required: bool = False) -> BridgeConfig:
    """Load bridge config from TOML, returning the secure default if missing."""

    config_path = path or default_config_path()
    try:
        handle = config_path.open("rb")
    except FileNotFoundError:
        if required:
            raise
        return default_config()
    with handle:
        data = tomllib.load(handle)
    return BridgeConfig.model_validate(data)


def save_config(config: BridgeConfig, path: Path | None = None) -> Path:
    """Write bridge config as TOML and return the path."""

    config_path = path or default_config_path()
    with _config_write_lock(config_path) as destination:
        _replace_config(config, destination)
    return config_path


def update_config(
    path: Path,
    change: Callable[[BridgeConfig], BridgeConfig],
    *,
    read: Callable[[], BridgeConfig] | None = None,
) -> tuple[BridgeConfig, BridgeConfig]:
    """Apply a change to the latest config while holding the writer lock."""

    with _config_write_lock(path) as destination:
        before = load_config(destination) if read is None else read()
        after = change(before)
        _replace_config(after, destination)
    return before, after


def config_write_directory(path: Path) -> Path:
    """Return the private directory used to stage and serialize config writes."""

    return path.resolve().parent / ".codex-chatgpt-bridge-config"


@contextmanager
def _config_write_lock(path: Path) -> Iterator[Path]:
    destination = path.resolve()
    directory = config_write_directory(destination)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink():
        raise OSError("Bridge configuration staging directory must not be a symlink")
    fd = os.open(directory / "write.lock", os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield destination
    finally:
        os.close(fd)


def _replace_config(config: BridgeConfig, destination: Path) -> None:
    validated = BridgeConfig.model_validate(config.model_dump())
    directory = config_write_directory(destination)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False) as handle:
        staged = Path(handle.name)
        try:
            handle.write(_to_toml(validated))
            handle.flush()
            os.fsync(handle.fileno())
            handle.close()
            os.replace(staged, destination)
        finally:
            staged.unlink(missing_ok=True)


def add_grant(
    config: BridgeConfig,
    *,
    path: Path,
    name: str | None,
    read: bool,
    write: bool,
    execute: bool,
    review_write_paths: list[str] | None = None,
    review_git_changes: bool = False,
    default_approval_mode: ApprovalMode = "never",
) -> BridgeConfig:
    """Return a config with a grant added or replaced by resolved path."""

    grant = BridgeGrant(
        path=path,
        name=name,
        read=read,
        write=write,
        execute=execute,
        review_write_paths=review_write_paths or [],
        review_git_changes=review_git_changes,
        default_approval_mode=default_approval_mode,
    )
    grant_path = grant.resolved_path
    grants = [item for item in config.grants if item.resolved_path != grant_path]
    grants.append(grant)
    return config.model_copy(update={"grants": grants})


def _quote(value: str) -> str:
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def _to_toml(config: BridgeConfig) -> str:
    lines = [
        f"host = {_quote(config.host)}",
        f"port = {config.port}",
        f"auth_token = {_quote(config.auth_token)}",
        f"connector_secret = {_quote(config.connector_secret)}",
        f"trust_mode = {_quote(config.trust_mode)}",
        f"tool_profile = {_quote(config.tool_profile)}",
        f"codex_executable = {_quote(config.codex_executable)}",
        f"task_network_access = {str(config.task_network_access).lower()}",
        f"task_private_network_access = {str(config.task_private_network_access).lower()}",
        f"global_read = {str(config.global_read).lower()}",
        f"global_file_review = {str(config.global_file_review).lower()}",
        "global_read_exclude = ["
        + ", ".join(_quote(str(p)) for p in config.global_read_exclude)
        + "]",
        f"enable_codex_tasks = {str(config.enable_codex_tasks).lower()}",
        "history_projects = [" + ", ".join(_quote(str(p)) for p in config.history_projects) + "]",
        f"max_file_chars = {config.max_file_chars}",
        f"max_write_chars = {config.max_write_chars}",
        "",
    ]
    if config.conda_read_prefixes:
        lines.append(
            "conda_read_prefixes = ["
            + ", ".join(_quote(str(p)) for p in config.conda_read_prefixes)
            + "]"
        )
    if config.orca_mcp_command:
        lines.append(
            "orca_mcp_command = [" + ", ".join(_quote(arg) for arg in config.orca_mcp_command) + "]"
        )
    if config.orca_cli_command:
        lines.append(f"orca_cli_command = {_quote(config.orca_cli_command)}")
    if not config.orca_accept_tasks:
        lines.append("orca_accept_tasks = false")
    if config.directory_grant_roots:
        lines.append(
            "directory_grant_roots = ["
            + ", ".join(_quote(str(path)) for path in config.directory_grant_roots)
            + "]"
        )
    for grant in config.grants:
        lines.append("[[grants]]")
        lines.append(f"path = {_quote(str(grant.resolved_path))}")
        if grant.name:
            lines.append(f"name = {_quote(grant.name)}")
        lines.append(f"read = {str(grant.read).lower()}")
        lines.append(f"write = {str(grant.write).lower()}")
        lines.append(f"execute = {str(grant.execute).lower()}")
        if grant.default_approval_mode != "never":
            lines.append(f"default_approval_mode = {_quote(grant.default_approval_mode)}")
        if grant.review_git_changes:
            lines.append("review_git_changes = true")
        if grant.review_write_paths:
            lines.append(
                "review_write_paths = ["
                + ", ".join(_quote(p) for p in grant.review_write_paths)
                + "]"
            )
        lines.append("")
    return "\n".join(lines)
