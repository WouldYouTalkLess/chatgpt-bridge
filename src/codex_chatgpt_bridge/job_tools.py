"""Per-turn stdio tools for submitting and observing durable project jobs."""

import asyncio
import json
import sys
import tempfile
from pathlib import Path

from . import job_mcp
from .task_policy import can_start_project_job
from .task_store import TaskError, canonical


class ProjectTurn:
    def __init__(
        self,
        scope,
        sink,
        executable,
        *,
        query_only=False,
    ):
        self.server_name = job_mcp.SERVER
        self.permission_profile = None
        self.query_only = query_only or not can_start_project_job(scope)
        self.tools = job_mcp.tool_names(query_only=self.query_only)
        self.sink = sink
        self.executable = str(Path(executable).resolve())
        self.calls = {}
        self.changed = asyncio.Event()
        self.handlers = set()
        self.temp = None
        self.server = None

    async def start(self):
        self.temp = tempfile.TemporaryDirectory(prefix="bridge-job-tools-", dir="/tmp")
        address = str(Path(self.temp.name) / "rpc")
        self.server = await asyncio.start_unix_server(self.handle, address, limit=65000)
        return {
            "command": sys.executable,
            "args": [
                "-I",
                str(Path(job_mcp.__file__).resolve()),
                address,
                *(["--query-only"] if self.query_only else []),
            ],
            "required": True,
            "enabled": True,
            "enabled_tools": list(self.tools),
        }

    def notice(self, method, p):
        item = p.get("item", {})
        if item.get("server") != self.server_name or item.get("tool") not in self.tools:
            return
        if item.get("type") != "mcpToolCall":
            return
        if method == "item/started":
            if item["id"] in self.calls:
                raise TaskError("Duplicate project job call")
            self.calls[item["id"]] = (item["tool"], canonical(item["arguments"]))
        elif method == "item/completed":
            self.calls.pop(item["id"], None)
        self.changed.set()

    async def claim(self, name, args):
        # Native stdio notifications and MCP requests use independent channels.
        # Match one pending item in this thread/turn, once, including the arguments.
        if name not in self.tools:
            raise TaskError("Unknown project operation")
        signature = canonical(args)
        async with asyncio.timeout(8):
            while True:
                self.changed.clear()
                for key, call in self.calls.items():
                    if call == (name, signature):
                        self.calls[key] = None
                        return
                await self.changed.wait()

    async def handle(self, reader, writer):
        job = asyncio.current_task()
        self.handlers.add(job)
        success = False
        output = "Project job call interrupted"
        try:
            async with asyncio.timeout(4):
                payload = json.loads(await reader.readline())
            name, args = payload["name"], payload["arguments"]
            if name not in self.tools or not isinstance(args, dict):
                raise TaskError("Unknown project operation")
            await self.claim(name, args)
            if name == job_mcp.JOB:
                receipt = await self.sink.start_project_job(
                    args,
                    {
                        "executable": self.executable,
                        "permission_profile": self.permission_profile,
                    },
                )
                success, output = (
                    receipt["status"] not in {"failed", "interrupted"},
                    canonical(receipt),
                )
            else:
                view = await self.sink.query_project_job(job_mcp.JOB_QUERIES[name], args)
                success, output = True, canonical(view)
        except (TaskError, OSError, ValueError, KeyError, TimeoutError) as exc:
            output = (
                str(exc)
                if isinstance(exc, TaskError)
                else "Project command unavailable: " + type(exc).__name__
            )
        finally:
            try:
                if not job.cancelling():
                    writer.write(
                        json.dumps(
                            {"content": [{"type": "text", "text": output}], "isError": not success}
                        ).encode()
                        + b"\n"
                    )
                    await writer.drain()
            finally:
                writer.close()
                self.handlers.discard(job)

    async def close(self):
        if self.server:
            self.server.close()
            await self.server.wait_closed()
        jobs = list(self.handlers)
        for job in jobs:
            job.cancel()
        if jobs:
            await asyncio.gather(*jobs, return_exceptions=True)
        if self.temp:
            self.temp.cleanup()
