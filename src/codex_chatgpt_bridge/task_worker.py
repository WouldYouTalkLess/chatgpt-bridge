"""A single local Codex App Server and one model turn per claimed attempt."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import signal
import sqlite3
from contextlib import suppress
from uuid import UUID

from . import task_approvals
from .job_tools import ProjectTurn
from .project_command import workspace_defaults
from .task_mounts import PRIVATE_MOUNT_NAMES, MountTargets
from .task_store import TaskError
from .task_store import process_identity as process_identity
from .task_tools import Review

# Only these typed tool names are published. Arguments, output, and reasoning stay private.
TOOL_KINDS = {
    "commandExecution",
    "fileChange",
    "webSearch",
    "mcpToolCall",
    "dynamicToolCall",
    "imageView",
}
FRAME_LIMIT = 32 * 1024 * 1024


class Uncertain(TaskError):
    pass


def native_uuid(value):
    try:
        result = str(UUID(value))
    except (ValueError, TypeError, AttributeError):
        raise TaskError("Codex returned an invalid thread ID") from None
    return result


def rpc_rejection(method, error):
    reason = "Codex rejected " + method
    if not isinstance(error, dict):
        return TaskError(reason)
    if type(error.get("code")) is int:
        reason += f" (RPC {error['code']})"
    # Report only recognized mount names, never arbitrary stderr or server text.
    message = error.get("message")
    if isinstance(message, str):
        match = re.search(r"bwrap: Can't create file at [^\n]*/([^/\n]+): Is a directory", message)
        if match and match[1] in PRIVATE_MOUNT_NAMES:
            reason += f": sandbox mount type conflict at {match[1]}"
        elif re.search(
            r"bwrap: Can't mkdir parents for [^\n]*/\.config/gh: Not a directory", message
        ):
            reason += ": invalid sandbox mount parent for .config/gh"
    return TaskError(reason)


class AppWorker:
    def __init__(self, executable="codex"):
        self.mount_targets = MountTargets()
        self.approval_waiters = {}
        self.file_changes = {}
        self.executable = executable
        self.proc = None
        self.sequence = 0
        self.thread = None
        self.turn = None
        self.final = ""
        self.last_message = ""
        self.outcome = None
        self.turn_failure = None
        self.sent_turn = False
        self.profile = None
        self.project_tools = None

    async def send(self, frame):
        self.proc.stdin.write(json.dumps(frame).encode() + b"\n")
        await self.proc.stdin.drain()

    async def frame(self, sink):
        line = await self.proc.stdout.readline()
        if not line:
            raise Uncertain("Codex connection closed before a terminal turn event")
        obj = json.loads(line)
        if not isinstance(obj, dict):
            raise Uncertain("Invalid Codex protocol frame")
        if "method" in obj and "id" in obj:
            params = obj.get("params") or {}
            request_id = obj["id"]
            if (
                obj["method"] in task_approvals.METHODS
                and self.turn
                and params.get("threadId") == self.thread
                and params.get("turnId") == self.turn
            ):
                if request_id in self.approval_waiters:
                    raise Uncertain("Duplicate native approval request")
                self.approval_waiters[request_id] = asyncio.create_task(
                    self.relay_approval(request_id, obj["method"], params, sink)
                )
            else:
                await self.send(
                    {
                        "id": request_id,
                        "error": {"code": -32601, "message": "Client action unavailable"},
                    }
                )
        elif "method" in obj:
            await self.notification(obj["method"], obj.get("params") or {}, sink)
        return obj

    async def relay_approval(self, request_id, method, params, sink):
        try:
            try:
                result = await task_approvals.wait_for_human(
                    sink, method, params, self.file_changes.get(params.get("itemId"))
                )
                reply = {"result": result}
            except TaskError as exc:
                reply = {"error": {"code": -32602, "message": str(exc)}}
            except (sqlite3.Error, ValueError, KeyError, OSError):
                reply = {"error": {"code": -32603, "message": "Could not relay the native request"}}
            await self.send({"id": request_id, **reply})
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            self.approval_waiters.pop(request_id, None)

    async def rpc(self, method, params, sink):
        self.sequence += 1
        seq = self.sequence
        await self.send({"id": seq, "method": method, "params": params})
        while True:
            obj = await self.frame(sink)
            if obj.get("id") == seq and "method" not in obj:
                if "error" in obj:
                    raise rpc_rejection(method, obj["error"])
                if not isinstance(obj.get("result"), dict):
                    raise Uncertain("Invalid Codex response to " + method)
                return obj["result"]

    async def notification(self, method, params, sink):
        if not self.thread or params.get("threadId") != self.thread or not self.sent_turn:
            return
        if method == "serverRequest/resolved":
            waiter = self.approval_waiters.get(params.get("requestId"))
            if waiter:
                waiter.cancel()
            return
        turn = params.get("turn", {})
        turn_id = params.get("turnId") or turn.get("id")
        if not isinstance(turn_id, str) or self.turn is not None and turn_id != self.turn:
            return
        if self.turn is None and method == "turn/started":
            self.turn = turn_id
            sink.running(turn_id)
        if self.turn != turn_id:
            return
        if self.project_tools:
            self.project_tools.notice(method, params)
        if method in {"item/autoApprovalReview/started", "item/autoApprovalReview/completed"}:
            review = params.get("review") or {}
            review_id = params.get("reviewId")
            if isinstance(review_id, str) and review_id:
                data = {"review_id": review_id, "status": review.get("status")}
                if isinstance(review.get("rationale"), str):
                    data["reason"] = sink.redact(review["rationale"])[:900]
                if params.get("decisionSource") in {"agent", "user"}:
                    data["decision_source"] = params["decisionSource"]
                kind = "review_started" if method.endswith("/started") else "review_completed"
                sink.output(kind, data)
        elif method in {"item/started", "item/completed"}:
            item = params.get("item", {})
            kind = item.get("type")
            if kind == "fileChange" and isinstance(item.get("id"), str):
                if method == "item/started":
                    self.file_changes[item["id"]] = item.get("changes")
                else:
                    self.file_changes.pop(item["id"], None)
            if kind in TOOL_KINDS:
                data = {"type": kind, "phase": method.split("/")[1]}
                if kind == "commandExecution" and type(item.get("exitCode")) is int:
                    data["exit_code"] = item["exitCode"]
                sink.output("tool", data)
            if kind == "agentMessage" and method == "item/completed":
                txt = item.get("text")
                phase = item.get("phase")
                if phase in (None, "commentary", "final_answer") and isinstance(txt, str) and txt:
                    safe = await asyncio.to_thread(sink.public_message, txt, phase)
                    if phase is None:
                        self.last_message = safe
                    if phase == "final_answer":
                        self.final = safe
        elif method == "turn/completed":
            self.outcome = turn.get("status") or "unknown"
            error = turn.get("error") or {}
            if self.outcome == "failed" and isinstance(error, dict):
                kind = error.get("codexErrorInfo")
                if kind == "unauthorized":
                    self.turn_failure = "Codex turn failed: unauthorized"
                    if "refresh token was revoked" in str(error.get("message", "")).lower():
                        self.turn_failure += " (refresh token was revoked)"
                elif kind == "usageLimitExceeded":
                    self.turn_failure = "Codex turn failed: usage limit exceeded"

    async def turn_settings(self, task, config, sink):
        model = task.get("requested_model") or config.get("model")
        effort = task.get("requested_reasoning_effort") or config.get("model_reasoning_effort")
        if task["native"] and (model is None or effort is None):
            # A resumed thread can remember a previous override. Resolve implicit defaults
            # from the current local provider as well as explicit values from config/read.
            params = {"includeHidden": True}
            while True:
                page = await self.rpc("model/list", params, sink)
                for item in page["data"]:
                    if model in (item["model"], item["id"]) or (
                        model is None and item["isDefault"]
                    ):
                        return model or item["model"], effort or item["defaultReasoningEffort"]
                cursor = page.get("nextCursor")
                if not cursor:
                    raise TaskError(
                        "Could not resolve the local Codex defaults for this resumed turn; "
                        "specify model and reasoning_effort"
                    )
                params["cursor"] = cursor
        return model, effort

    async def run(self, task, sink):
        scope = json.loads(task["scope"])
        sink.filesystem()
        executable = shutil.which(self.executable)
        if not executable:
            raise TaskError("Codex executable not found")
        reviewing = task.get("experiment_role") == "reviewer"
        self.project_tools = ProjectTurn(scope, sink, executable, query_only=reviewing)
        self.mount_targets.prepare({scope["cwd"]: "write"})
        args = [executable, "app-server", "--listen", "stdio://"]
        self.proc = await asyncio.create_subprocess_exec(
            *args,
            cwd=scope["cwd"],
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
            limit=FRAME_LIMIT,
        )
        sink.process_started(self.proc.pid)
        await self.rpc(
            "initialize",
            {
                "clientInfo": {"name": "codex_bridge_worker", "version": "1"},
                "capabilities": {"experimentalApi": True},
            },
            sink,
        )
        await self.send({"method": "initialized", "params": {}})
        effective = await self.rpc(
            "config/read", {"includeLayers": False, "cwd": scope["cwd"]}, sink
        )
        model, effort = await self.turn_settings(task, effective["config"], sink)
        servers = effective["config"].get("mcp_servers") or {}
        while self.project_tools.server_name in servers:
            self.project_tools.server_name += "_jobs"
        overrides = {}
        opts = {"cwd": scope["cwd"], "config": overrides}
        # Prefer native Auto-review for unattended delegations. An explicit project
        # setting or managed restriction takes precedence over the Bridge default.
        reviewer = effective["config"].get("approvals_reviewer") or "auto_review"
        requirements = await self.rpc("configRequirements/read", None, sink)
        defaults = workspace_defaults(
            scope["cwd"], effective["config"], requirements.get("requirements")
        )
        if not reviewing and defaults is not None:
            overrides.update(sandbox_mode="workspace-write", sandbox_workspace_write=defaults)
        allowed = (requirements.get("requirements") or {}).get("allowedApprovalsReviewers")
        if allowed is None or reviewer in allowed:
            opts["approvalsReviewer"] = reviewer
        if model is not None:
            opts["model"] = model
        if effort is not None:
            overrides["model_reasoning_effort"] = effort
        overrides[
            "mcp_servers." + self.project_tools.server_name
        ] = await self.project_tools.start()
        existing = task["native"]
        if existing:
            saved = (
                await self.rpc("thread/read", {"threadId": existing, "includeTurns": False}, sink)
            ).get("thread", {})
            if saved.get("id") != existing or saved.get("cwd") != scope["cwd"]:
                raise TaskError("Native session is no longer in the authorized project")
            opts.update(threadId=existing, excludeTurns=True)
        else:
            opts.update(ephemeral=False, threadSource="exec")
        reply = await self.rpc("thread/resume" if existing else "thread/start", opts, sink)
        meta = reply.get("thread") or {}
        self.thread = native_uuid(meta.get("id"))
        active = reply.get("activePermissionProfile") or {}
        if (
            reply.get("cwd") != scope["cwd"]
            or meta.get("cwd") != scope["cwd"]
            or existing is not None
            and self.thread != existing
        ):
            raise TaskError("Codex did not confirm the original thread and working directory")
        self.profile = active.get("id")
        self.project_tools.permission_profile = self.profile
        sink.bind(self.thread)
        sink.output(
            "native_settings",
            {
                "permission_profile": self.profile,
                "approval_policy": reply.get("approvalPolicy"),
                "approvals_reviewer": reply.get("approvalsReviewer"),
            },
        )
        if (model is not None and reply["model"] != model) or (
            effort is not None and reply["reasoningEffort"] != effort
        ):
            raise TaskError("Local Codex did not confirm the selected model and reasoning effort")
        sink.output(
            "model_settings",
            {
                "model": reply["model"],
                "reasoning_effort": reply.get("reasoningEffort"),
            },
        )
        sink.before_turn()
        self.sent_turn = True
        prompt = task["prompt"]
        resp = await self.rpc(
            "turn/start",
            {
                "threadId": self.thread,
                "cwd": scope["cwd"],
                **({"model": model} if model is not None else {}),
                **({"effort": effort} if effort is not None else {}),
                "input": [{"type": "text", "text": prompt, "text_elements": []}],
                **({"outputSchema": Review.model_json_schema()} if reviewing else {}),
            },
            sink,
        )
        tid = resp["turn"]["id"]
        if self.turn is None:
            self.turn = tid
            sink.running(tid)
        elif self.turn != tid:
            raise Uncertain("Codex reported conflicting turn IDs")
        while self.outcome is None:
            await self.frame(sink)
        if self.outcome == "completed":
            return self.final or self.last_message
        if self.outcome in {"failed", "interrupted"}:
            raise TaskError(self.turn_failure or "Codex turn " + self.outcome)
        raise Uncertain("Unrecognized terminal Codex status")

    async def stop(self):
        """Reap this worker's group before reporting cancellation or releasing a write lock."""
        waiters = list(self.approval_waiters.values())
        for waiter in waiters:
            waiter.cancel()
        if waiters:
            await asyncio.gather(*waiters, return_exceptions=True)
        if self.project_tools:
            await self.project_tools.close()
        proc = self.proc
        if proc is None:
            self.mount_targets.close()
            return
        if proc.stdin:
            proc.stdin.close()
        # Finished turns and startup failures can exit on EOF, releasing any
        # temporary mounts first. In-flight turns still get immediate cancellation.
        if not self.sent_turn or self.outcome is not None:
            with suppress(TimeoutError):
                await asyncio.wait_for(proc.wait(), 2)
        with suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGTERM)
        with suppress(TimeoutError):
            await asyncio.wait_for(proc.wait(), 2)
        with suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        await asyncio.wait_for(proc.wait(), 3)
        self.mount_targets.close()
