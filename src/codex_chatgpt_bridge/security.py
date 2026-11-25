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
