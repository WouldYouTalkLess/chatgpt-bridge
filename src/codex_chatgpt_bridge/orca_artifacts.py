"""Capture bounded, immutable source evidence from an Orca-managed Git worktree."""

from __future__ import annotations

import difflib
import hashlib
import os
import stat
import subprocess
from contextlib import ExitStack
from pathlib import Path
from uuid import uuid4

from .security import is_sensitive_path
from .task_store import TaskError, digest

MAX_FILE = 256 * 1024
MAX_SNAPSHOT = 8 * 1024 * 1024
MAX_FILES = 5000


def git(root, *args):
    try:
        result = subprocess.run(
            ["git", "-C", str(root), *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={
                **{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
                "GIT_OPTIONAL_LOCKS": "0",
            },
            timeout=15,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        raise TaskError("Unable to inspect the task's Git repository") from None
    return result.stdout


def repository(root):
    root = Path(root)
    top = Path(os.fsdecode(git(root, "rev-parse", "--show-toplevel").rstrip(b"\n")))
    if top.resolve() != root or root.resolve() != root:
        raise TaskError("Use the canonical root of the authorized Git checkout")
    common = git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return Path(os.fsdecode(common.rstrip(b"\n"))).resolve()


def reviewable(path):
    p = Path(path)
    return bool(
        p.parts
        and not p.is_absolute()
        and not {"..", ".git", ".codex", ".agents"}.intersection(p.parts)
        and "\x00" not in path
        and not any(0xD800 <= ord(ch) <= 0xDFFF for ch in path)
        and not is_sensitive_path(Path("/") / p)
    )


def denied_paths(policy, cwd):
    root = Path(cwd)
    return {
        Path(path).relative_to(root)
        for path, mode in policy.items()
        if mode == "deny" and Path(path).is_absolute() and Path(path).is_relative_to(root)
    }


def read_worktree_file(root, path):
    """Use descriptor-relative reads so symlinks cannot redirect collection."""
    with ExitStack() as stack:
        directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        fd = os.open(root, directory_flags)
        stack.callback(os.close, fd)
        for part in Path(path).parts[:-1]:
            fd = os.open(part, directory_flags, dir_fd=fd)
            stack.callback(os.close, fd)
        fd = os.open(
            Path(path).name,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
            dir_fd=fd,
        )
        stack.callback(os.close, fd)
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            raise ValueError("non_regular_file")
        if before.st_size > MAX_FILE:
            raise ValueError("file_too_large")
        with os.fdopen(fd, "rb", closefd=False) as source:
            data = source.read(MAX_FILE + 1)
        after = os.fstat(fd)
        if len(data) > MAX_FILE or (before.st_size, before.st_mtime_ns) != (
            after.st_size,
            after.st_mtime_ns,
        ):
            raise ValueError("file_changed_during_capture")
        return data, "100755" if before.st_mode & stat.S_IXUSR else "100644"


def decode(data):
    if b"\0" in data:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def patch_text(path, left, right, old_mode, new_mode):
    prefix = ""
    if old_mode != new_mode:
        prefix = f"old mode {old_mode or '-'}\nnew mode {new_mode or '-'}\n"
    lines = difflib.unified_diff(
        left.splitlines(keepends=True),
        right.splitlines(keepends=True),
        fromfile=f"a/{path}" if old_mode else "/dev/null",
        tofile=f"b/{path}" if new_mode else "/dev/null",
    )
    return prefix + "".join(
        line if line.endswith("\n") else line + "\n\\ No newline at end of file\n" for line in lines
    )


def capture_snapshot(root, common, base, redact, denied):
    if repository(root) != Path(common):
        raise TaskError("The Orca worktree no longer belongs to the authorized repository")
    git(root, "merge-base", "--is-ancestor", base, "HEAD")
    head = git(root, "rev-parse", "HEAD").decode().strip()
    algorithm = git(root, "rev-parse", "--show-object-format").decode().strip()
    tracked = {}
    for entry in git(root, "ls-tree", "-r", "-z", base).split(b"\0"):
        if entry:
            meta, path = entry.split(b"\t", 1)
            mode, _, oid = meta.decode().split()
            tracked[os.fsdecode(path)] = (mode, oid)
    current = git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    paths = sorted(set(tracked) | {os.fsdecode(p) for p in current.split(b"\0") if p})
    changes, omitted, files = {}, {}, {}
    used = 0
    suppressed = 0
    for path in paths[:MAX_FILES]:
        if (
            not reviewable(path)
            or redact(path) != path
            or any(Path(path).is_relative_to(p) for p in denied)
        ):
            suppressed += 1
            continue
        old_mode, old_oid = tracked.get(path, (None, None))
        try:
            data, mode = read_worktree_file(root, path)
        except FileNotFoundError:
            data, mode = b"", None
        except (OSError, ValueError) as exc:
            omitted[path] = str(exc) if isinstance(exc, ValueError) else "unreadable_or_symlink"
            continue
        if mode is None and old_mode is None:
            continue
        oid = hashlib.new(algorithm, f"blob {len(data)}\0".encode() + data).hexdigest()
        new = decode(data)
        if (mode, oid if mode else None) != (old_mode, old_oid):
            change = {
                "change": "added" if not old_mode else "deleted" if not mode else "modified",
                "before_mode": old_mode,
                "after_mode": mode,
            }
            changes[path] = change
            if old_mode and old_mode not in {"100644", "100755"}:
                omitted[path] = "non_regular_baseline"
                continue
            old = b""
            if old_oid:
                if int(git(root, "cat-file", "-s", old_oid)) > MAX_FILE:
                    omitted[path] = "baseline_too_large"
                    continue
                old = git(root, "cat-file", "blob", old_oid)
            old_text = decode(old)
            if new is None or old_text is None:
                change["binary"] = True
            else:
                patch = patch_text(path, redact(old_text), redact(new), old_mode, mode)
                size = len(patch.encode())
                if used + size <= MAX_SNAPSHOT:
                    change["diff"] = patch
                    used += size
                else:
                    omitted[path] = "snapshot_size_limit"
        if mode and new is not None:
            text = redact(new)
            size = len(text.encode())
            if used + size <= MAX_SNAPSHOT:
                files[path] = text
                used += size
            else:
                omitted[path] = "snapshot_size_limit"
    if git(root, "rev-parse", "HEAD").decode().strip() != head:
        raise TaskError("The worktree HEAD changed during evidence capture")
    return {
        "snapshot_id": str(uuid4()),
        "base_commit": base,
        "head_commit": head,
        "changes": changes,
        "files": files,
        "omitted": omitted,
        "suppressed": suppressed,
        "path_limit_reached": len(paths) > MAX_FILES,
    }


def read_snapshot(task_id, snapshot, kind, path, snapshot_id, cursor, limit, bookmark, denied=()):
    ident = snapshot["snapshot_id"]
    if snapshot_id is not None and snapshot_id != ident:
        raise TaskError("Snapshot does not match this task")
    all_paths = snapshot["changes"] | {
        path: {"change": "unknown"}
        for path in snapshot["omitted"]
        if path not in snapshot["changes"]
    }
    visible = {
        key: value
        for key, value in all_paths.items()
        if not any(Path(key).is_relative_to(p) for p in denied)
    }
    result = {
        "task_id": task_id,
        "available": True,
        "snapshot_id": ident,
        "base_commit": snapshot["base_commit"],
        "head_commit": snapshot["head_commit"],
    }
    if path is None:
        key = f"orca-manifest-{ident}"
        start = bookmark(cursor, task_id, key)
        paths = sorted(visible)[start : start + 100]
        return {
            **result,
            "changes": [
                {
                    "path": p,
                    "omitted_reason": snapshot["omitted"].get(p),
                    **{k: v for k, v in visible[p].items() if k != "diff"},
                }
                for p in paths
            ],
            "omitted_count": len(snapshot["omitted"]) + snapshot["suppressed"],
            "path_limit_reached": snapshot["path_limit_reached"],
            "next_cursor": f"{key}.{task_id}.{start + len(paths)}"
            if start + len(paths) < len(visible)
            else None,
        }
    if not reviewable(path) or any(Path(path).is_relative_to(p) for p in denied):
        raise TaskError("Source path is outside the task's readable scope")
    text = snapshot["files"].get(path) if kind == "file" else visible.get(path, {}).get("diff")
    key = f"orca-{kind}-{digest(ident + path)[:24]}"
    start = bookmark(cursor, task_id, key)
    return {
        **result,
        "path": path,
        "available": text is not None,
        "reason": snapshot["omitted"].get(path) or (None if text is not None else "no_text"),
        "text": text[start : start + limit] if text is not None else None,
        "next_cursor": f"{key}.{task_id}.{start + limit}"
        if text is not None and start + limit < len(text)
        else None,
    }
