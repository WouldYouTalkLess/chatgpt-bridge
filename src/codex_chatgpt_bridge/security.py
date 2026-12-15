"""Path authorization helpers."""

from __future__ import annotations

from pathlib import Path

SENSITIVE_SEGMENTS = {
    ".aws",
    ".azure",
    ".config/gh",
    ".docker",
    ".gnupg",
    ".kube",
    ".ssh",
    ".1password",
    "keychains",
    "login.keychain-db",
}

SENSITIVE_SUFFIXES = {
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".crt",
    ".cer",
}

SENSITIVE_NAMES = {
    ".env",
    ".envrc",
    ".env.local",
    ".env.production",
    ".pypirc",
    ".netrc",
    ".npmrc",
    "credentials.json",
    "pip.conf",
    "id_rsa",
    "id_ed25519",
    "known_hosts",
}

SENSITIVE_KEYWORDS = {
    "api_key",
    "apikey",
    "auth_token",
    "credential",
    "credentials",
    "oauth",
    "password",
    "private_key",
    "secret",
    "token",
}


def resolve_user_path(raw_path: str) -> Path:
    """Resolve a user-provided path without requiring it to exist."""

    path = Path(raw_path).expanduser()
    if not path.is_absolute():
        path = Path.home() / path
    return path.resolve(strict=False)


def is_relative_to(child: Path, parent: Path) -> bool:
    """Return whether child is inside parent after resolution."""

    try:
        child.resolve(strict=False).relative_to(parent.resolve(strict=False))
    except ValueError:
        return False
    return True


def is_sensitive_path(path: Path) -> bool:
    """Return whether a path looks like a secret-bearing path."""

    resolved = path.resolve(strict=False)
    lowered_parts = [part.lower() for part in resolved.parts]
    joined = "/".join(lowered_parts)
    name = resolved.name.lower()
    suffix = resolved.suffix.lower()
    if name in SENSITIVE_NAMES or name.startswith(".env.") or suffix in SENSITIVE_SUFFIXES:
        return True
    if any(segment in lowered_parts or segment in joined for segment in SENSITIVE_SEGMENTS):
        return True
    return any(keyword in name for keyword in SENSITIVE_KEYWORDS)


def conda_runtime_paths(prefixes):
    """Expose only installed runtime trees. Prefix roots may hold account or environment state."""
    paths = []
    for prefix in prefixes:
        if (
            not prefix.is_absolute()
            or prefix != prefix.resolve()
            or prefix == Path("/")
            or any(c in str(prefix) for c in "*?[]{}")
            or is_sensitive_path(prefix)
        ):
            raise ValueError("Conda read prefixes must be canonical absolute environment paths")
        marker = prefix / "conda-meta/history"
        if marker != marker.resolve() or not marker.is_file():
            continue  # A removed environment must not prevent unrelated project tasks.
        for name in ("bin", "lib", "include", "share", "libexec", "compiler_compat"):
            path = prefix / name
            if path == path.resolve() and path.is_dir():
                paths.append(path)
    return paths


# Host control and credential stores do not become project inputs when global reads are enabled.
# Runtime commands get Codex's private /proc and /dev. Direct MCP reads never open devices
# or process descriptors on the host.
HOST_CONTROL = ("/proc", "/sys", "/dev", "/run", "/var/lib/systemd/coredump", "/var/log")
HOME_PRIVATE = (
    ".codex",
    ".codex-chatgpt-bridge",
    ".local/share/codex",
    ".agents",
    ".ssh",
    ".aws",
    ".azure",
    ".config",
    ".gnupg",
    ".docker",
    ".kube",
    ".pki",
    ".mozilla",
    ".claude",
    ".claude.json",
    ".copilot",
    ".warp",
    ".vscode-server/data",
    ".vscode-server/extensions",
    ".local/share/keyrings",
    ".cache",
    ".anaconda",
    ".condarc",
    ".conda/tokens",
    ".conda/aau_token",
    ".conda/aau_token_host",
    ".local/share/warp-terminal",
    ".local/share/zed",
    ".git-credentials",
    ".bash_history",
    ".python_history",
    ".zsh_history",
    ".npmrc",
    ".netrc",
    ".pypirc",
    ".viminfo",
)
# Stable, shallow globs cover ephemeral host-side IPC and Bridge installer credentials.
PRIVATE_GLOBS = (
    "/tmp/bridge-job-tools-*",
    "/tmp/bridge-git-txn-*",
    "/tmp/codex-bridge-*",
    "/tmp/codex-daemon-*",
    "/tmp/ssh-*",
    "/tmp/gpg-*",
    "/tmp/dbus-*",
    "/tmp/.X11-unix",
    "~/.env.*",
    "~/.bashrc*",
    "~/.profile*",
    "~/.zshrc*",
)


def read_exclusions(cfg):
    home = Path.home()
    paths = [Path(s) for s in HOST_CONTROL]
    paths.extend(home / s for s in set(HOME_PRIVATE) | SENSITIVE_NAMES | SENSITIVE_SEGMENTS)
    for p in cfg.global_read_exclude:
        p = p.expanduser()
        if not p.is_absolute() or any(c in str(p) for c in "*?[]{}"):
            raise ValueError("global_read_exclude requires absolute literal paths")
        paths.append(p)
    for prefix in cfg.conda_read_prefixes:
        paths.extend(prefix / name for name in ("etc/aau_token", "conda-meta/state", ".condarc"))
    return {p.resolve() for p in paths}


def private_global_path(path, excluded):
    import fnmatch

    if any(path.is_relative_to(base) for base in excluded):
        return True
    # Match each complete path component, including a directory's descendants.
    return any(
        fnmatch.fnmatchcase(str(p), str(Path(pattern).expanduser()))
        for p in (path, *path.parents)
        for pattern in PRIVATE_GLOBS
    )
