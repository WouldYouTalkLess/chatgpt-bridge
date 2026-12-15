"""Supervise an Orca MCP dispatch using the Bridge task ledger."""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
from contextlib import suppress
from pathlib import Path

from . import __version__
from .orca_artifacts import capture_snapshot, denied_paths, git, repository
from .orca_native import OrcaNative
from .task_store import TaskError, canonical, digest, now
from .task_worker import Uncertain

SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")
WORKER_CAPABILITY = re.compile(r"\bdcap_[A-Za-z0-9_.-]+")
POLL_SECONDS = 2


class OrcaClient:
    """One local newline-delimited MCP connection, owned by an Orca attempt."""

    def __init__(self, command):
        self.command = command
        self.process = None
        self.sequence = 0

    async def connect(self):
        if self.process and self.process.returncode is None:
            return
        if not self.command:
            raise TaskError("Orca dispatch is not configured")
        env = dict(os.environ)
        env.setdefault("ORCA_BRIDGE_TOKEN", secrets.token_hex(32))
        env.setdefault("ORCA_BRIDGE_TOOLSETS", "status,dispatch")
        try:
            self.process = await asyncio.create_subprocess_exec(
                *self.command,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                env=env,
                limit=2 * 1024 * 1024,
            )
        except OSError:
            raise TaskError("Could not start the configured Orca MCP command") from None
        try:
            await self.rpc(
                "initialize",
                {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "codex-chatgpt-bridge", "version": __version__},
                },
                timeout=15,
            )
            await self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        except (TaskError, OSError, asyncio.CancelledError):
            await self.close()
            raise

    async def send(self, frame):
        self.process.stdin.write(json.dumps(frame, ensure_ascii=True).encode() + b"\n")
        await self.process.stdin.drain()

    async def rpc(self, method, params, *, timeout):
        self.sequence += 1
        request = self.sequence
        try:
            async with asyncio.timeout(timeout):
                await self.send(
                    {"jsonrpc": "2.0", "id": request, "method": method, "params": params}
                )
                while line := await self.process.stdout.readline():
                    reply = json.loads(line)
                    if isinstance(reply, dict) and reply.get("id") == request:
                        if not isinstance(reply.get("result"), dict):
                            raise TaskError("Orca MCP rejected the request")
                        return reply["result"]
        except asyncio.CancelledError:
            raise
        except (OSError, ValueError, TimeoutError):
            await self.close()
            raise TaskError("Orca MCP connection failed or timed out") from None
        await self.close()
        raise TaskError("Orca MCP closed before replying")

    async def call(self, action, *, timeout=45, **args):
        await self.connect()
        result = await self.rpc(
            "tools/call", {"name": "orca", "arguments": {"action": action, **args}}, timeout=timeout
        )
        if result.get("isError"):
            raise TaskError("Orca MCP action failed")
        payload = result.get("structuredContent")
        if not isinstance(payload, dict):
            try:
                payload = json.loads(result["content"][0]["text"])
            except (KeyError, IndexError, TypeError, ValueError):
                raise TaskError("Orca MCP returned an unreadable result") from None
        if not isinstance(payload, dict):
            raise TaskError("Orca MCP returned an invalid result")
        return payload

    async def close(self):
        process, self.process = self.process, None
        if process and process.returncode is None:
            with suppress(ProcessLookupError):
                process.terminate()
            try:
                await asyncio.wait_for(process.wait(), 2)
            except TimeoutError:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.wait()


def output_text(value):
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(filter(None, map(output_text, value)))
    if isinstance(value, dict):
        if value.get("role") in {"system", "developer", "user"} or value.get("type") in {
            "reasoning",
            "thinking",
            "analysis",
            "tool-call",
        }:
            return ""
        for key in (
            "text",
            "lines",
            "tail",
            "messages",
            "blocks",
            "output",
            "content",
            "body",
            "transcript",
            "terminal",
            "stdout",
            "stderr",
        ):
            if text := output_text(value.get(key)):
                return text
    return ""


class OrcaWorker:
    def __init__(self, command, store, *, cli=None):
        self.legacy = OrcaClient(command)
        self.native = OrcaNative(cli) if cli else None
        self.client = self.native or self.legacy
        self.store = store
        self.receipt = {}
        self.attached = False
        self.dispatch_requested = False
        self.completed = False
        self.stopped = False

    def recorded(self, task_id):
        with self.store.transaction(False) as db:
            return db.execute(
                "SELECT receipt,attached,completion FROM orca_tasks WHERE task=?", (task_id,)
            ).fetchone()

    async def dispatch(self, task, sink):
        scope = json.loads(task["scope"])
        cwd = scope["cwd"]
        common = await asyncio.to_thread(repository, cwd)
        base = (await asyncio.to_thread(git, cwd, "rev-parse", "HEAD^{commit}")).decode().strip()
        if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", base):
            raise TaskError("Git did not return an exact base commit")
        await self.client.connect()
        sink.before_turn()
        name = "bridge-" + task["id"]
        self.receipt = {
            "name": name,
            "base_commit": base,
            "repository": str(common),
            "transport": "cli" if self.client is self.native else "mcp",
        }
        with self.store.transaction() as db:
            db.execute(
                "INSERT INTO orca_tasks(task,receipt) VALUES(?,?)",
                (task["id"], canonical(self.receipt)),
            )
            self.store.event(db, task, "orca_dispatch_requested")
        self.dispatch_requested = True
        try:
            response = await self.client.call(
                "dispatch",
                timeout=480,
                spec=task["prompt"],
                objective=name,
                agent="codex",
                repo="path:" + cwd,
                worktree="new-top-level",
                name=name,
                setup="skip",
                baseBranch=base,
            )
        except (TaskError, TimeoutError):
            raise Uncertain(
                "Orca may have accepted the dispatch; inspect it before retrying"
            ) from None
        for key in ("run_id", "task_id", "dispatch_id", "terminal_handle", "coordinator_handle"):
            value = response.get(key)
            if isinstance(value, str) and SAFE_ID.fullmatch(value):
                self.receipt[key] = value
        path = response.get("worktree")
        if isinstance(path, str) and Path(path).is_absolute():
            self.receipt["worktree"] = str(Path(path).resolve())
        with self.store.transaction() as db:
            db.execute(
                "UPDATE orca_tasks SET receipt=? WHERE task=?",
                (canonical(self.receipt), task["id"]),
            )
        if response.get("ok") is not True:
            if response.get("stage") in {"run-create", "task-create"}:
                raise TaskError("Orca could not create the run or task")
            raise Uncertain("Orca dispatch returned no confirmed worker outcome")
        keys = {"run_id", "task_id", "dispatch_id", "terminal_handle", "worktree"}
        if not keys.issubset(self.receipt) or self.receipt["worktree"] == cwd:
            raise Uncertain("Orca did not return a distinct, identifiable worker worktree")
        if await asyncio.to_thread(repository, self.receipt["worktree"]) != common:
            raise Uncertain("Orca returned a worktree outside the authorized repository")
        self.attached = True
        with self.store.transaction() as db:
            db.execute("UPDATE orca_tasks SET attached=1 WHERE task=?", (task["id"],))
            db.execute(
                "UPDATE tasks SET state='running',updated=? WHERE id=? AND state='starting'",
                (now(), task["id"]),
            )
            self.store.event(db, task, "running", {"backend": "orca"})

    async def mailbox(self, *, types):
        response = await self.client.call(
            "await", runId=self.receipt["run_id"], peek=True, waitMs=0, types=types, timeout=90
        )
        if response.get("ok") is not True or response.get("run_id") != self.receipt["run_id"]:
            raise TaskError("Orca could not read the recorded run")
        return response

    def record_messages(self, task, sink, response):
        for message in response.get("messages") or []:
            if not isinstance(message, dict):
                continue
            payload = message.get("payload") or {}
            if isinstance(payload, str):
                with suppress(ValueError):
                    payload = json.loads(payload)
            payload = payload if isinstance(payload, dict) else {}
            kind = message.get("type") or message.get("kind")
            if kind not in {"status", "question", "escalation"}:
                continue
            dispatch = (
                message.get("dispatchId")
                or message.get("dispatch_id")
                or payload.get("dispatchId")
                or payload.get("dispatch_id")
            )
            if dispatch != self.receipt["dispatch_id"]:
                continue
            text = sink.redact(str(message.get("body") or payload.get("body") or ""))[:4000]
            key = digest(str(message.get("id") or canonical(message)))
            with self.store.transaction() as db:
                new = db.execute(
                    "INSERT OR IGNORE INTO orca_messages VALUES(?,?)", (task["id"], key)
                ).rowcount
                if new:
                    self.store.event(db, task, "orca_" + kind, {"text": text})

    def record_liveness(self, task, status):
        if status not in {"active", "idle", "stalled", "unknown", "unavailable"}:
            return
        with self.store.transaction() as db:
            prior = db.execute(
                "SELECT data FROM events WHERE task=? AND kind='orca_liveness' "
                "ORDER BY seq DESC LIMIT 1",
                (task["id"],),
            ).fetchone()
            if not prior or json.loads(prior["data"])["status"] != status:
                self.store.event(db, task, "orca_liveness", {"status": status})

    def completion(self, task, sink, response):
        summary = response.get("summary") or {}
        done = summary.get("worker_done") or {}
        if summary.get("status") in {"fake_worker_done", "rejected_worker_done"}:
            key = digest("rejected:" + str(done.get("id") or canonical(done)))
            with self.store.transaction() as db:
                new = db.execute(
                    "INSERT OR IGNORE INTO orca_messages VALUES(?,?)", (task["id"], key)
                ).rowcount
                if new:
                    self.store.event(db, task, "orca_completion_rejected")
        if (
            summary.get("status") != "worker_done"
            or done.get("dispatchId") != self.receipt["dispatch_id"]
            or done.get("taskId") != self.receipt["task_id"]
            or done.get("outcome") not in ("succeeded", "failed")
        ):
            return None
        result = {
            "outcome": done["outcome"],
            "summary": sink.redact(str(done.get("body") or done.get("subject") or ""))[:32000],
        }
        for src, dst in (("filesModified", "reported_files"), ("reportPath", "report_path")):
            value = done.get(src)
            if isinstance(value, (str, list)):
                result[dst] = sink.redact(value if isinstance(value, str) else canonical(value))[
                    :4000
                ]
        with self.store.transaction() as db:
            db.execute(
                "UPDATE orca_tasks SET completion=? WHERE task=?",
                (canonical(result), task["id"]),
            )
            self.store.event(db, task, "orca_worker_done", {"outcome": result["outcome"]})
        return result

    async def read_output(self):
        selectors = (
            (
                ["orchestration", "worker-read", "--dispatch", self.receipt["dispatch_id"]],
                "orca",
            ),
            (["terminal", "read", "--terminal", self.receipt["terminal_handle"]], "terminal"),
        )
        for args, default_source in selectors:
            try:
                answer = await self.client.call(
                    "cli",
                    args=[*args, "--limit", "50", "--json"],
                    timeoutMs=15000,
                    timeout=20,
                )
            except (TaskError, TimeoutError):
                continue
            envelope = answer.get("envelope") or {}
            if envelope.get("ok") is True:
                data = envelope.get("result") or {}
                if text := output_text(data):
                    source = data.get("source")
                    if source not in {"terminal", "transcript", "archive"}:
                        source = default_source
                    clipped = bool(
                        data.get("truncated")
                        or data.get("limited")
                        or data.get("contentComplete") is False
                    )
                    return text, source, clipped
        return None

    async def capture_output(self, task, sink):
        if output := await self.read_output():
            text, source, truncated = output
            text = sink.redact(WORKER_CAPABILITY.sub("[REDACTED]", text))
            bounded = text[-32000:]
            capture = {
                "source": source,
                "text": bounded,
                "truncated": truncated or len(text) > len(bounded),
                "bounded": True,
            }
            capture["capture_id"] = digest(canonical(capture))[:24]
            capture["captured_at"] = now()
            with self.store.transaction() as db:
                row = db.execute(
                    "SELECT output FROM orca_tasks WHERE task=?", (task["id"],)
                ).fetchone()
                if (
                    row["output"]
                    and json.loads(row["output"])["capture_id"] == capture["capture_id"]
                ):
                    return
                db.execute(
                    "UPDATE orca_tasks SET output=? WHERE task=?", (canonical(capture), task["id"])
                )
                self.store.event(
                    db, task, "worker_output", {"backend": "orca", "source": capture["source"]}
                )

    async def collect(self, task, sink, result):
        self.completed = True
        await self.capture_output(task, sink)
        try:
            policy = sink.filesystem()
            scope = json.loads(task["scope"])
            async with asyncio.timeout(60):
                snapshot = await asyncio.to_thread(
                    capture_snapshot,
                    self.receipt["worktree"],
                    self.receipt["repository"],
                    self.receipt["base_commit"],
                    sink.redact,
                    denied_paths(policy, scope["cwd"]),
                )
            with self.store.transaction() as db:
                db.execute(
                    "UPDATE orca_tasks SET snapshot=? WHERE task=? AND snapshot IS NULL",
                    (canonical(snapshot), task["id"]),
                )
                self.store.event(db, task, "orca_snapshot_ready")
        except (TaskError, OSError, TimeoutError, ValueError):
            sink.output("orca_snapshot_unavailable", {})
        return (
            result["outcome"],
            "Orca worker reported failure" if result["outcome"] == "failed" else None,
            result["summary"],
        )

    async def run(self, task, sink):
        row = self.recorded(task["id"])
        if row is not None:
            self.receipt = json.loads(row["receipt"])
            if self.receipt.get("transport") == "cli":
                if self.native is None:
                    raise Uncertain("The original Orca CLI transport must be configured")
                self.client = self.native
                self.native.coordinator = self.receipt["coordinator_handle"]
                self.native.dispatch_id = self.receipt["dispatch_id"]
            else:
                self.client = self.legacy
            self.dispatch_requested = True
            self.attached = bool(row["attached"])
            if not self.attached:
                raise Uncertain("The original Orca dispatch has no confirmed attachment")
            if row["completion"]:
                return await self.collect(task, sink, json.loads(row["completion"]))
        else:
            await self.dispatch(task, sink)
        failures = 0
        while True:
            try:
                lifecycle = await self.mailbox(types="worker_done")
                finished = self.completion(task, sink, lifecycle)
                if finished:
                    return await self.collect(task, sink, finished)
                self.record_messages(
                    task, sink, await self.mailbox(types="status,question,escalation")
                )
                self.record_liveness(task, lifecycle.get("liveness"))
            except (TaskError, TimeoutError):
                failures += 1
                if failures == 3:
                    self.record_liveness(task, "unavailable")
            else:
                if failures >= 3:
                    sink.output("orca_connection_restored", {})
                failures = 0
                await self.capture_output(task, sink)
            await asyncio.sleep(POLL_SECONDS)

    async def release(self, *, stop=False):
        try:
            reply = await self.client.call(
                "stop" if stop and self.client is self.native else "release",
                dispatchId=self.receipt["dispatch_id"],
                terminalHandle=self.receipt["terminal_handle"],
                taskId=self.receipt["task_id"],
                timeout=100,
            )
            return reply.get("ok") is True
        except (TaskError, TimeoutError):
            return False

    async def stop(self, task, sink):
        # An interrupted RPC may still have a response queued. Reconnect before inspecting.
        await self.close()
        if not self.attached:
            self.stopped = not self.dispatch_requested
            return None
        finished = None
        with suppress(TaskError, TimeoutError):
            finished = self.completion(task, sink, await self.mailbox(types="worker_done"))
        if finished:
            return await self.collect(task, sink, finished)
        self.stopped = await self.release(stop=True)
        return None

    async def close(self):
        await self.client.close()
