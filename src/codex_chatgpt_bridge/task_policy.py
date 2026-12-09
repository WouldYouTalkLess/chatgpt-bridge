"""Build the same project scope at registration, dispatch, resume, and data access."""

import os
import sys
from pathlib import Path

from .security import (
    PRIVATE_GLOBS,
    SENSITIVE_NAMES,
    SENSITIVE_SEGMENTS,
    conda_runtime_paths,
    is_sensitive_path,
    private_global_path,
    read_exclusions,
)
from .task_store import TaskError

PRIVATE_PROJECT_FILES = SENSITIVE_NAMES | {"login.keychain-db"}


def protect_project_entries(filesystem, root):
    for name in SENSITIVE_SEGMENTS - {"login.keychain-db"}:
        filesystem[str(root / name)] = "deny"
    # Only mount credential files that exist. Creating empty mount targets for
    # absent filenames would add unrelated files to a native git add -A.
    for name in PRIVATE_PROJECT_FILES:
        path = root / name
        if os.path.lexists(path):
            filesystem[str(path)] = "deny"


def native_scope(cwd):
    if not cwd or not Path(cwd).expanduser().is_absolute():
        raise TaskError("Select an absolute project directory")
    try:
        root = Path(cwd).expanduser().resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise TaskError("Project directory is unavailable") from exc
    if not root.is_dir():
        raise TaskError("Select an existing project directory")
    return {"cwd": str(root), "permission_level": "native"}


def orca_scope(cwd):
    return {
        "cwd": native_scope(cwd)["cwd"],
        "backend": "orca",
        "permission_level": "repo_edit",
        "sandbox_mode": "workspace_write",
        "target_paths": [],
    }


def can_start_project_job(scope):
    return scope.get("backend", "codex") == "codex" and scope.get("permission_level") == "native"


def authorize(cfg, scope, *, inspect=False):
    if not cfg.enable_codex_tasks:
        raise TaskError("Local Codex tasks are disabled")
    root = Path(scope["cwd"])
    if not root.is_dir() or root.resolve() != root:
        raise TaskError("Approved project is no longer available")
    private_dirs = [
        Path.home() / ".codex",
        Path.home() / ".codex-chatgpt-bridge",
        Path.home() / ".ssh",
        Path.home() / ".aws",
        root / ".codex",
        root / ".agents",
    ]
    broad = cfg.global_read and cfg.trust_mode == "restricted"
    excluded = read_exclusions(cfg) if broad else set()
    writable = not inspect and scope.get("sandbox_mode") == "workspace_write"

    def check(path, write=False, execute=False):
        p = Path(path)
        if p.resolve() != p or not p.is_relative_to(root) or is_sensitive_path(p):
            raise TaskError("Path is no longer in the approved scope")
        if (broad and private_global_path(p, excluded)) or any(
            p.is_relative_to(private) for private in private_dirs
        ):
            raise TaskError("Target is a private configuration directory")
        if write and any(part.lower() == ".git" for part in p.relative_to(root).parts):
            raise TaskError("Git metadata is read-only for project tasks")
        if cfg.trust_mode == "full_delegate":
            return
        g = cfg.grant_for(p)
        if g is None:
            raise TaskError("Project is outside an approved grant")
        if not g.read or execute and not g.execute or write and not g.write:
            raise TaskError("Current grant denies the requested read, write, or execute permission")

    check(root, execute=not inspect)
    paths = scope["target_paths"] or [str(root)]
    filesystem = {":root" if broad else ":minimal": "read"}
    dependencies = (
        conda_runtime_paths(cfg.conda_read_prefixes)
        if cfg.trust_mode == "restricted" and not broad
        else []
    )
    for dep in dependencies:
        # A local denial wins. Never install a read rule beneath an unreadable grant.
        if not any(dep.is_relative_to(g.resolved_path) and not g.read for g in cfg.grants):
            filesystem[str(dep)] = "read"
    for path in paths:
        check(path, write=writable, execute=not inspect)
        if writable and sys.platform == "linux" and Path(path).is_file():
            raise TaskError(
                "The Linux Codex sandbox does not support a regular file as a writable mount root. "
                "Explicitly authorize its parent directory."
            )
        filesystem[path] = "write" if writable else "read"
    if cfg.trust_mode != "full_delegate":
        for g in cfg.grants:
            p = g.resolved_path
            if not g.read and (broad or any(p.is_relative_to(dep) for dep in dependencies)):
                filesystem[str(p)] = "deny"
            if any(p.is_relative_to(Path(base)) for base in paths):
                if not g.read or not g.execute:
                    filesystem[str(p)] = "deny"
                elif writable and not g.write:
                    filesystem[str(p)] = "read"
    # Only add private path rules inside a granted tree; other paths are denied by default.
    for base in paths:
        if Path(base).is_dir():
            protect_project_entries(filesystem, Path(base))
    for p in private_dirs:
        if any(p.is_relative_to(Path(base)) for base in paths):
            filesystem[str(p)] = "deny"
    if broad:
        # The native runtime supplies its own isolated procfs and /dev.
        for p in excluded - {Path("/proc"), Path("/dev")}:
            filesystem[str(p)] = "deny"
        filesystem["glob_scan_max_depth"] = 1
        for pattern in PRIVATE_GLOBS:
            filesystem[str(Path(pattern).expanduser())] = "deny"
        for p in private_dirs:
            filesystem[str(p)] = "deny"
    # Codex protects metadata at every writable mount root, not only the task cwd.
    # Materialize the same explicit rules so MountTargets owns those placeholders.
    if writable:
        for raw, access in list(filesystem.items()):
            base = Path(raw)
            if (
                access != "write"
                or not base.is_relative_to(root)
                or ".git" in base.relative_to(root).parts
                or not base.is_dir()
            ):
                continue
            protect_project_entries(filesystem, base)
            for name in (".agents", ".codex"):
                filesystem[str(base / name)] = "deny"
            metadata = str(base / ".git")
            if filesystem.get(metadata) != "deny":
                filesystem[metadata] = "read"
    return filesystem
