"""Bounded read-only Git views. Never run worktree-configured filters or hooks."""

import os
import re
import selectors
import subprocess
import tempfile
import time
from pathlib import Path

from .task_store import TaskError


def run_bounded(argv, env=None, timeout=15, *, allow_empty_head=False):
    deadline = time.monotonic() + timeout
    output = bytearray()
    with (
        subprocess.Popen(
            argv,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        ) as proc,
        selectors.DefaultSelector() as selector,
    ):
        try:
            selector.register(proc.stdout, selectors.EVENT_READ)
            while selector.select(max(0, deadline - time.monotonic())):
                block = os.read(proc.stdout.fileno(), 65536)
                if not block:
                    break
                output.extend(block)
                if len(output) > 4 * 1024 * 1024:
                    raise TaskError("Output too large. Narrow the request")
            else:
                raise TaskError("Local query timed out")
            code = proc.wait(timeout=max(0, deadline - time.monotonic()))
            if code and not (allow_empty_head and code == 1):
                raise TaskError("Local query failed")
        except subprocess.TimeoutExpired:
            raise TaskError("Local query timed out") from None
        finally:
            if proc.poll() is None:
                proc.kill()
    return bytes(output)


def inspect_git(gateway, cwd, diff):
    cfg = gateway._file_config()
    root = gateway._readable(cwd, cfg)
    path = None
    if diff is not None:
        path, staged, cursor, limit = diff
        if path is not None:
            if Path(path).is_absolute() or ".." in Path(path).parts or not path:
                raise TaskError("Expected one relative file path")
            if gateway._readable(root / path, cfg) != root / path:
                raise TaskError("Redirected Git path")
    gitdir = root / ".git"
    if gitdir.resolve() != gitdir or not gitdir.is_dir():
        raise TaskError("Select a checkout root with a local .git directory")
    for item in (gitdir, gitdir / "index", gitdir / "objects", gitdir / "HEAD"):
        if gateway._readable(item, cfg) != item:
            raise TaskError("Redirected Git metadata is unavailable")
    env = {
        "PATH": os.defpath,
        "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_LITERAL_PATHSPECS": "1",
        "GIT_NO_LAZY_FETCH": "1",
    }
    head = run_bounded(
        ["git", "--git-dir=" + str(gitdir), "rev-parse", "--verify", "--quiet", "HEAD"],
        env,
        allow_empty_head=True,
    ).strip()
    if head and not re.fullmatch(rb"[a-f0-9]{40}|[a-f0-9]{64}", head):
        raise TaskError("Invalid Git HEAD")

    # Use the real index and objects but a private config, HEAD and hooks directory.
    with tempfile.TemporaryDirectory(prefix="bridge-git-txn-") as tmp:
        private = Path(tmp)
        (private / "refs").mkdir()
        (private / "HEAD").write_bytes((head or b"ref: refs/heads/empty") + b"\n")
        if len(head) == 64:
            (private / "config").write_text(
                "[core]\nrepositoryformatversion=1\n[extensions]\nobjectformat=sha256\n"
            )
        env.update(
            GIT_DIR=tmp,
            GIT_WORK_TREE=str(root),
            GIT_INDEX_FILE=str(gitdir / "index"),
            GIT_OBJECT_DIRECTORY=str(gitdir / "objects"),
        )
        git = ["git", "-C", str(root)]
        raw = run_bounded(
            git
            + [
                "status",
                "--porcelain=v1",
                "-z",
                "--no-renames",
                "--ignore-submodules=all",
                "--untracked-files=all" if diff is None else "--untracked-files=no",
            ],
            env,
        )
        changes = []
        for entry in raw.split(b"\0"):
            if not entry:
                continue
            try:
                name = entry[3:].decode()
                if path is not None and name != path:
                    continue
                target = root / name
                if (
                    target.is_absolute()
                    and target.is_relative_to(root)
                    and ".." not in Path(name).parts
                    and gateway._readable(target, cfg) == target
                    and gateway.task_store.redact(name) == name
                ):
                    changes.append({"path": name, "status": entry[:2].decode()})
                    if diff is None and len(changes) > 500:
                        break
            except (TaskError, UnicodeError, OSError):
                continue
        if diff is None:
            return {"changes": changes[:500], "truncated": len(changes) > 500}

        files = [c["path"] for c in changes if c["status"][0 if staged else 1] != " "]
        if len(files) > 500 or sum(len(f.encode()) for f in files) > 64000:
            raise TaskError("Too many changed files. Supply one relative path")
        text = ""
        if files:
            args = [
                "diff",
                "--raw",
                "-z",
                "--patch",
                "--no-ext-diff",
                "--no-textconv",
                "--no-renames",
                "--no-color",
                "--ignore-submodules=all",
            ]
            if staged:
                args.append("--cached")
            data = run_bounded(git + args + ["--", *files], env)
            # A literal Git pathspec also matches descendants after a file/directory
            # replacement. Verify the raw names from the same invocation as the patch.
            if data:
                raw, separator, patch = data.partition(b"\0\0")
                fields = raw.split(b"\0")
                allowed = {name.encode() for name in files}
                if not separator or len(fields) % 2 or not set(fields[1::2]) <= allowed:
                    raise TaskError("Git diff spans additional paths. Select a specific file")
                text = gateway.task_store.redact(patch.decode(errors="replace"))
        end = cursor + min(limit, cfg.max_file_chars)
        return {"diff": text[cursor:end], "next_cursor": end if end < len(text) else None}
