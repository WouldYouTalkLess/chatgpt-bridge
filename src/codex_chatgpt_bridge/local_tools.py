"""Direct operations sharing the gateway's file policy and locking."""

import asyncio
import fnmatch
import os
import shutil
import stat
from pathlib import Path

from .local_git import inspect_git, run_bounded
from .project_jobs import iso
from .task_store import TaskError


def metadata(path):
    info = path.lstat()
    if stat.S_ISDIR(info.st_mode):
        kind = "directory"
    elif stat.S_ISREG(info.st_mode):
        kind = "file"
    else:
        raise TaskError("Expected a regular file or directory")
    return {
        "name": path.name,
        "path": str(path),
        "type": kind,
        "size_bytes": info.st_size,
        "modified_at": iso(info.st_mtime),
    }


def guarded(func, *args):
    try:
        return func(*args)
    except (OSError, UnicodeError, ValueError, OverflowError) as exc:
        raise TaskError("Local operation unavailable: " + type(exc).__name__) from None


class LocalTools:
    def _readable(self, path, config):
        resolved = self._authorize(str(path), config, read=True)
        if any(resolved.is_relative_to(p) for p in self.private_state_paths()):
            raise TaskError("Access to private Bridge state is denied")
        return resolved

    async def file_stat(self, *, path):
        return await asyncio.to_thread(
            guarded, lambda: metadata(self._readable(path, self._file_config()))
        )

    async def list_directory(self, *, path, offset=0, limit=100):
        return await asyncio.to_thread(guarded, self._list, path, offset, limit, None)

    async def artifact_list(self, *, path, pattern="*", offset=0, limit=100):
        return await asyncio.to_thread(guarded, self._list, path, offset, limit, pattern)

    def _list(self, path, offset, limit, pattern):
        cfg = self._file_config()
        root = self._readable(path, cfg)
        if not root.is_dir():
            raise TaskError("Expected a readable directory")
        pending = [root]
        entries = []
        skipped = scanned = 0
        while pending:
            directory = pending.pop()
            if directory.resolve() != directory:
                continue
            children = []
            with os.scandir(directory) as files:
                for item in files:
                    scanned += 1
                    if scanned > 50000:
                        raise TaskError("Too many entries. Choose a smaller directory")
                    if item.is_symlink():
                        continue
                    if (
                        pattern is not None
                        and not item.is_dir(follow_symlinks=False)
                        and not fnmatch.fnmatchcase(item.name, pattern)
                    ):
                        continue
                    children.append(Path(item.path))
            folders = []
            for child in sorted(children):
                try:
                    # Linux can store byte names that cannot be represented in MCP JSON.
                    child.name.encode("utf-8")
                    if self._readable(child, cfg) != child:
                        continue
                    info = metadata(child)
                except (TaskError, OSError, ValueError):
                    continue
                if pattern is not None and info["type"] == "directory":
                    if child.name not in {".git", ".venv", "node_modules", "__pycache__"}:
                        folders.append(child)
                    continue
                if skipped < offset:
                    skipped += 1
                elif len(entries) == limit:
                    return {"entries": entries, "next_offset": offset + limit}
                else:
                    entries.append(info)
            pending.extend(reversed(folders))
        return {"entries": entries, "next_offset": None}

    async def apply_patch(self, *, path, old_text, new_text):
        return await asyncio.to_thread(guarded, self._patch, path, old_text, new_text)

    def _patch(self, path, old_text, new_text):
        cfg = self._file_config()
        target = self._readable(path, cfg)
        self._authorize(str(target), cfg, read=True, write=True)
        grant = cfg.grant_for(target)
        if cfg.global_read and (not grant or grant.path.expanduser() != grant.resolved_path):
            raise TaskError("A canonical project write grant is required")

        def replace(stream):
            text = stream.read(cfg.max_file_chars + 1)
            if len(text) > cfg.max_file_chars or "\0" in text or "\0" in new_text:
                raise TaskError("Patch requires a UTF-8 text file within max_file_chars")
            start = text.find(old_text)
            if not old_text or start < 0 or text.find(old_text, start + 1) >= 0:
                raise TaskError("old_text must match exactly once")
            result = text[:start] + new_text + text[start + len(old_text) :]
            if len(result) > cfg.max_write_chars:
                raise TaskError("Patch result exceeds max_write_chars")
            return result

        size = self._write_in_grant(
            grant.resolved_path if cfg.global_read else target.parent,
            target,
            None,
            False,
            single_link=True,
            edit=replace,
        )
        return {"path": str(target), "bytes": size}

    async def git_status(self, *, cwd):
        return await asyncio.to_thread(guarded, inspect_git, self, cwd, None)

    async def git_diff(self, *, cwd, path=None, staged=False, cursor=0, limit=8000):
        return await asyncio.to_thread(
            guarded, inspect_git, self, cwd, (path, staged, cursor, limit)
        )

    async def system_status(self):
        def inspect():
            usage = shutil.disk_usage("/")
            memory = {}
            if Path("/proc/meminfo").exists():
                for line in Path("/proc/meminfo").read_text().splitlines():
                    key, _, value = line.partition(":")
                    if key in {"MemTotal", "MemAvailable"}:
                        memory[key] = int(value.split()[0]) * 1024
            return {
                "cpu_count": os.cpu_count(),
                "load_average": list(os.getloadavg()),
                "memory_total_bytes": memory.get("MemTotal"),
                "memory_available_bytes": memory.get("MemAvailable"),
                "disk_total_bytes": usage.total,
                "disk_free_bytes": usage.free,
            }

        return await asyncio.to_thread(guarded, inspect)

    async def gpu_status(self):
        fields = [
            "index",
            "name",
            "utilization.gpu",
            "memory.used",
            "memory.total",
            "temperature.gpu",
        ]
        try:
            data = await asyncio.to_thread(
                run_bounded,
                ["nvidia-smi", "--query-gpu=" + ",".join(fields), "--format=csv,noheader,nounits"],
                None,
                5,
            )
            devices = []
            for line in data.decode().splitlines():
                values = [item.strip() for item in line.split(",")]
                if len(values) == len(fields):
                    devices.append(dict(zip(fields, values, strict=True)))
            return {"available": bool(devices), "gpus": devices, "memory_unit": "MiB"}
        except (OSError, TaskError, UnicodeError):
            return {"available": False, "gpus": [], "reason": "nvidia-smi unavailable"}
