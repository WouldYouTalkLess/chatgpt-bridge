"""Build the same project scope at registration, dispatch, resume, and data access."""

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
    resolve_user_path,
)
from .task_store import TaskError

LEVELS = {"read_only": 0, "local_file_write": 1, "repo_edit": 2, "shell_command": 3}
SANDBOXES = {"read_only", "workspace_write"}


def network_args(profile, enabled, *, private_network_access=False):
    """Apply the same command network policy to the app server and reviewed subprocesses."""
    key = f"permissions.{profile}.network"
    if not enabled:
        return ["-c", f"{key}.enabled=false"]
    allow_local = "true" if private_network_access else "false"
    return [
        "-c",
        "features.network_proxy=true",
        "-c",
        key + '={enabled=true,domains={"*"="allow"},'
        f"allow_local_binding={allow_local},allow_upstream_proxy=false}}",
    ]


def scope_for(
    parent,
    *,
    cwd=None,
    permission_level=None,
    sandbox_mode=None,
    target_paths=None,
    approval_mode=None,
):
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
    reviewer = approval_mode or previous.get("approval_mode", "never")
    if (
        reviewer not in {"auto_review", "never"}
        or parent
        and reviewer != parent.get("approval_mode", "never")
    ):
        raise TaskError("Approval mode is fixed when opening a session")
    if reviewer == "auto_review" and (level != "repo_edit" or mode != "workspace_write"):
        raise TaskError("Auto-review requires repo_edit and workspace_write")
    return {
        **({"approval_mode": reviewer} if reviewer != "never" else {}),
        **({"global_file_review": True} if previous.get("global_file_review") else {}),
        "cwd": str(root),
        "permission_level": level,
        "sandbox_mode": mode,
        "target_paths": paths,
    }


def review_project(cfg, root):
    return max(
        (g for g in cfg.grants if root.is_relative_to(g.resolved_path)),
        key=lambda g: len(g.resolved_path.parts),
        default=None,
    )


def project_approval_default(cfg, scope):
    """Resolve only new, local sessions whose targets overlap a review grant."""
    if (
        cfg.trust_mode != "restricted"
        or scope["permission_level"] != "repo_edit"
        or scope["sandbox_mode"] != "workspace_write"
    ):
        return "never"
    root = Path(scope["cwd"])
    grant = review_project(cfg, root)
    if not grant or grant.default_approval_mode != "auto_review":
        return "never"
    if (
        (cfg.global_file_review or grant.review_git_changes)
        and grant.read
        and grant.write
        and grant.execute
    ):
        return "auto_review"
    if grant.resolved_path != root:
        return "never"
    targets = [Path(t) for t in scope["target_paths"]] or [root]
    for raw in grant.review_write_paths:
        path = root / raw
        if any(path.is_relative_to(t) or t.is_relative_to(path) for t in targets):
            return "auto_review"
    return "never"


def can_start_project_job(scope):
    """Durable jobs use the ordinary permissions of a managed local workspace-write turn."""
    return (
        scope.get("backend", "codex") == "codex"
        and scope.get("sandbox_mode") == "workspace_write"
        and scope.get("permission_level") in {"local_file_write", "repo_edit", "shell_command"}
    )


def authorize(cfg, scope, *, inspect=False, review_path=None):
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
        grants = [g for g in cfg.grants if p.is_relative_to(g.resolved_path)]
        if not grants:
            raise TaskError("Project is outside an approved grant")
        g = max(grants, key=lambda grant: len(grant.resolved_path.parts))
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
            for name in SENSITIVE_NAMES | SENSITIVE_SEGMENTS:
                filesystem[str(Path(base) / name)] = "deny"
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
    if review_path is not None and scope.get("approval_mode") != "auto_review":
        raise TaskError("This task does not accept reviewed permissions")
    if scope.get("approval_mode") == "auto_review" and not inspect:
        grant = review_project(cfg, root)
        external = scope.get("global_file_review") and cfg.global_file_review
        local_paths = grant.review_write_paths if grant and grant.resolved_path == root else []
        if (
            cfg.trust_mode != "restricted"
            or not grant
            or not (
                grant.read
                and grant.write
                and grant.execute
                and (local_paths or external or grant.review_git_changes)
            )
        ):
            raise TaskError("Project grant does not authorize Auto-review")
        allowed = []
        for raw in local_paths:
            rel = Path(raw)
            p = root / rel
            if (
                rel.is_absolute()
                or not rel.parts
                or ".." in rel.parts
                or p.resolve() != p
                or any(
                    is_sensitive_path(q) or q.name in {".agents", ".codex"}
                    for q in [p, *p.parents]
                    if q.is_relative_to(root)
                )
                or ".git" in rel.parts
                and rel.parts != (".git", "worktrees")
            ):
                raise TaskError("Invalid reviewed-write path in local grant")
            if broad and (
                private_global_path(p, excluded) or any(q.is_relative_to(p) for q in excluded)
            ):
                raise TaskError("Protected path overlaps a reviewed-write path")
            if not any(p.is_relative_to(Path(t)) for t in paths):
                continue
            if any(
                (p.is_relative_to(g.resolved_path) or g.resolved_path.is_relative_to(p))
                and not (g.read and g.write and g.execute)
                for g in cfg.grants
            ):
                raise TaskError("A restricted grant overlaps a reviewed-write path")
            if any(c in str(p) for c in "*?[]{}") or any(
                any(c in t for c in "*?[]{}") for t in paths
            ):
                raise TaskError("Reviewed projects require literal target paths")
            if any(Path(t) != p and Path(t).is_relative_to(p) for t in paths):
                raise TaskError("Task target cannot subdivide a reviewed-write directory")
            git_worktrees = rel.parts == (".git", "worktrees")
            if git_worktrees and (
                not (root / ".git/HEAD").is_file() or (root / ".git/commondir").exists()
            ):
                raise TaskError("Worktree creation requires the primary Git checkout")
            if not p.is_dir() and not (git_worktrees and not p.exists()):
                raise TaskError("Reviewed-write directory must already exist")
            if not git_worktrees:
                filesystem[str(p)] = "read"
            allowed.append(str(p))
        if review_path is not None:
            if review_path not in allowed:
                raise TaskError(
                    "Requested write path is outside the local review grant or task targets"
                )
            filesystem[review_path] = "write"
        if not allowed and not external and not grant.review_git_changes:
            raise TaskError("No reviewed-write directory is inside the task target paths")
    # Codex protects metadata at every writable mount root, not only the task cwd.
    # Materialize the same explicit rules so MountTargets owns those placeholders.
    # Typed Git metadata operations keep their existing, separately reviewed effects.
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
            for name in SENSITIVE_NAMES | SENSITIVE_SEGMENTS | {".agents", ".codex"}:
                filesystem[str(base / name)] = "deny"
            metadata = str(base / ".git")
            if filesystem.get(metadata) != "deny":
                filesystem[metadata] = "read"
    return filesystem
