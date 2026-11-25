"""Build the same project scope at registration, dispatch, resume, and data access."""

from pathlib import Path

from .security import SENSITIVE_NAMES, SENSITIVE_SEGMENTS, is_sensitive_path, resolve_user_path
from .task_store import TaskError

LEVELS = {"read_only": 0, "local_file_write": 1, "repo_edit": 2, "shell_command": 3}
SANDBOXES = {"read_only", "workspace_write"}


def scope_for(parent, *, cwd=None, permission_level=None, sandbox_mode=None, target_paths=None):
    previous = parent or {}
    root = resolve_user_path(cwd or previous.get("cwd") or str(Path.home()))
    level = (
        permission_level
        or previous.get("permission_level")
        or ("repo_edit" if sandbox_mode == "workspace_write" else "read_only")
    )
    if level not in LEVELS or sandbox_mode not in SANDBOXES | {None}:
        raise TaskError(
            "Managed tasks support project read-only and workspace-write permissions; "
            "select a project scope"
        )
    mode = sandbox_mode or (
        "read_only"
        if level == "read_only" or previous.get("sandbox_mode") == "read_only"
        else "workspace_write"
    )
    if mode == "workspace_write" and level == "read_only":
        raise TaskError("sandbox_mode exceeds permission_level")
    raw = previous.get("target_paths", []) if target_paths is None else target_paths
    if not isinstance(raw, list) or len(raw) > 32:
        raise TaskError("Select at most 32 target paths")
    paths = []
    for value in raw:
        if not isinstance(value, str) or not value.strip():
            raise TaskError("Invalid target path")
        p = Path(value).expanduser()
        p = (root / p).resolve()
        if not p.is_relative_to(root):
            raise TaskError("Target path falls outside the approved project")
        paths.append(str(p))
    paths = sorted(set(paths))
    if parent:
        if (
            str(root) != parent["cwd"]
            or LEVELS[level] > LEVELS[parent["permission_level"]]
            or mode == "workspace_write"
            and parent.get("sandbox_mode", "read_only") == "read_only"
        ):
            raise TaskError("Continuation exceeds the session's recorded permission scope")
        parents = [Path(p) for p in parent["target_paths"] or [parent["cwd"]]]
        if any(not any(Path(p).is_relative_to(base) for base in parents) for p in paths or [root]):
            raise TaskError("Continuation exceeds the session's target paths")
    return {
        "cwd": str(root),
        "permission_level": level,
        "sandbox_mode": mode,
        "target_paths": paths,
    }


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
    writable = not inspect and scope.get("sandbox_mode") == "workspace_write"

    def check(path, write=False, execute=False):
        p = Path(path)
        if p.resolve() != p or not p.is_relative_to(root) or is_sensitive_path(p):
            raise TaskError("Path is no longer in the approved scope")
        if any(p.is_relative_to(private) for private in private_dirs):
            raise TaskError("Target is a private configuration directory")
        if write and p.is_relative_to(root / ".git"):
            raise TaskError("Git metadata is read-only for project tasks")
        if cfg.trust_mode == "full_delegate":
            return
        grants = [g for g in cfg.grants if p.is_relative_to(g.resolved_path)]
        if not grants:
            raise TaskError("Project is outside an approved grant")
        g = max(grants, key=lambda grant: len(grant.resolved_path.parts))
        if not g.read or execute and not g.execute or write and not g.write:
            raise TaskError("Current grant denies the requested read, write, or execute permission")

    check(root, execute=not inspect)
    paths = scope["target_paths"] or [str(root)]
    filesystem = {":minimal": "read"}
    for path in paths:
        check(path, write=writable, execute=not inspect)
        filesystem[path] = "write" if writable else "read"
    if cfg.trust_mode != "full_delegate":
        for g in cfg.grants:
            p = g.resolved_path
            if any(p.is_relative_to(Path(base)) for base in paths):
                if not g.read or not g.execute:
                    filesystem[str(p)] = "deny"
                elif writable and not g.write:
                    filesystem[str(p)] = "read"
    # Only add private path rules inside a granted tree; other paths are denied by default.
    for base in paths:
        if Path(base).is_dir():
            for name in SENSITIVE_NAMES | SENSITIVE_SEGMENTS:
                filesystem[str(Path(base) / name)] = "deny"
    for p in private_dirs:
        if any(p.is_relative_to(Path(base)) for base in paths):
            filesystem[str(p)] = "deny"
    git_meta = root / ".git"
    if writable and any(git_meta.is_relative_to(Path(base)) for base in paths):
        filesystem[str(git_meta)] = "read"
    return filesystem
