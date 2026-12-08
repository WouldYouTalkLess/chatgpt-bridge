"""A single local Codex App Server and one model turn per claimed attempt."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import signal
from contextlib import suppress
from pathlib import Path
from uuid import UUID

from . import review_mcp
from .task_mounts import PRIVATE_MOUNT_NAMES, MountTargets
from .task_policy import can_start_project_job, network_args
from .task_review import ProjectTurn, ReviewedTurn
from .task_store import TaskError
from .task_store import process_identity as process_identity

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
JOB_START_INSTRUCTIONS = (
    "For a long foreground command, use bridge_project.project_job_start with a stable "
    "idempotency_key and authorized timeout_s. Preserve per-seat budgets and any shared "
    "absolute deadline_at. Save and report its job_id as submitted. The job uses the ordinary "
    "task permissions. "
)
JOB_QUERY_INSTRUCTIONS = (
    "Use bridge_project.project_job_status, project_job_logs and project_job_result to inspect "
    "jobs in this Bridge session. Use next_cursor for incremental logs and wait for ready=true "
    "before treating an experiment as finished or starting the next serial job. Check exit_code "
    "and status; avoid rapid polling. The caller can also query these job IDs. "
)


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
    def __init__(self, executable="codex", *, network_access=False, private_network_access=False):
        self.network_access = network_access
        self.private_network_access = private_network_access
        self.mount_targets = MountTargets()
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
        self.review = None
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
            await self.send(
                {"id": obj["id"], "error": {"code": -32601, "message": "Client action unavailable"}}
            )
        elif "method" in obj:
            await self.notification(obj["method"], obj.get("params") or {}, sink)
        return obj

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
        if method in {"item/started", "item/completed"}:
            item = params.get("item", {})
            kind = item.get("type")
            if kind in TOOL_KINDS:
                sink.output("tool", {"type": kind, "phase": method.split("/")[1]})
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
        self.profile = "bridge_" + task["attempt"].replace("-", "")
        filesystem = sink.filesystem()
        executable = shutil.which(self.executable)
        if not executable:
            raise TaskError("Codex executable not found")
        # Standalone Codex re-execs this binary inside its command sandbox.
        filesystem[str(Path(executable).resolve())] = "read"
        # Use one profile for thread creation, resume and every turn.
        conf = (
            "permissions."
            + self.profile
            + ".filesystem={"
            + ", ".join(json.dumps(k) + " = " + json.dumps(v) for k, v in filesystem.items())
            + "}"
        )
        args = [
            self.executable,
            "app-server",
            "--listen",
            "stdio://",
            "-c",
            conf,
            *network_args(
                self.profile,
                self.network_access,
                private_network_access=self.private_network_access,
            ),
            "-c",
            "default_permissions=" + json.dumps(self.profile),
            "-c",
            "features.apps=false",
            "-c",
            "features.multi_agent=false",
        ]
        auto = scope.get("approval_mode") == "auto_review"
        approval = "on-request" if auto else "never"
        if auto:
            self.review = ReviewedTurn(
                scope,
                sink,
                executable,
                network_access=self.network_access,
                private_network_access=self.private_network_access,
            )
            self.project_tools = self.review
            for feature in (
                "hooks",
                "plugin_hooks",
                "plugins",
                "shell_tool",
                "unified_exec",
                "js_repl",
                "code_mode",
                "request_permissions_tool",
            ):
                args.extend(["-c", "features." + feature + "=false"])
        elif scope.get("backend", "codex") == "codex":
            self.project_tools = ProjectTurn(
                scope,
                sink,
                executable,
                network_access=self.network_access,
                private_network_access=self.private_network_access,
            )
        self.mount_targets.prepare(filesystem)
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
        # Disable inherited MCP servers in project workers.
        effective = await self.rpc(
            "config/read", {"includeLayers": False, "cwd": scope["cwd"]}, sink
        )
        model, effort = await self.turn_settings(task, effective["config"], sink)
        servers = effective["config"].get("mcp_servers") or {}
        if any(
            not name.replace("-", "_").isascii() or not name.replace("-", "_").isidentifier()
            for name in servers
        ):
            raise TaskError("Could not isolate a configured MCP server name")
        if self.project_tools and review_mcp.SERVER in servers:
            raise TaskError("Reserved project server name already configured")
        overrides = {f"mcp_servers.{name}.enabled": False for name in servers}
        for feature in (
            "apps",
            "plugins",
            "computer_use",
            "browser_use",
            "browser_use_external",
            "multi_agent",
            "multi_agent_v2",
            "skill_mcp_dependency_install",
        ):
            overrides["features." + feature] = False
        overrides["shell_environment_policy.inherit"] = "core"
        overrides["web_search"] = "disabled"
        opts = {
            "cwd": scope["cwd"],
            "permissions": self.profile,
            "approvalPolicy": approval,
            "runtimeWorkspaceRoots": [scope["cwd"]],
            "config": overrides,
            "selectedCapabilityRoots": [],
        }
        if model is not None:
            opts["model"] = model
        if effort is not None:
            overrides["model_reasoning_effort"] = effort
        review_turn = {}
        if self.project_tools:
            overrides["mcp_servers." + review_mcp.SERVER] = await self.project_tools.start()
            opts["developerInstructions"] = (
                JOB_START_INSTRUCTIONS if can_start_project_job(scope) else ""
            ) + JOB_QUERY_INSTRUCTIONS
        if self.review:
            # The reviewer has no local execution environment. Every project command
            # uses the broker's independent named permission profile.
            review_turn = {"approvalsReviewer": "auto_review", "environments": []}
            local = [
                k
                for k, v in filesystem.items()
                if v == "read" and k.startswith(scope["cwd"] + "/") and not k.endswith("/.git")
            ]
            opts.update(
                approvalsReviewer="auto_review",
                developerInstructions=(
                    "Run read-only Git inspection via project_exec. For each Git mutation or "
                    "remote operation use bridge_project.reviewed_git with argv, worktree, "
                    "branch, full expected_head and justification. For add, first commit or local "
                    "identity on an unborn primary branch set expected_head to explicit null. "
                    "For merge --ff-only specify "
                    "the full target SHA and include affected_paths from git diff --name-only "
                    "when practical. For switch NAME also supply its full target_head. "
                    "Use reviewed_git for git worktree add under its additional local grant. "
                    "Compatible Git syntax is default. For git add prefer -- and exact files; "
                    "broader add selections (-A, -u, directory or .) require exact affected_paths. "
                    "For commit include all staged_paths; repeated -m/--message is supported. "
                    "New local branches and lightweight tags can be created at a pinned commit "
                    "in the primary worktree; local user.name/user.email changes use reviewed_git. "
                    "For native repository config operations declare config_keys, e.g. "
                    "remote.origin.url and remote.origin.fetch for git remote add origin URL. "
                    "Use create_ref with a full name and target for an additive ref effect. "
                    "Pull takes --ff-only, --no-rebase or --rebase, HTTPS URL and refs/heads/NAME. "
                    "Supply explicit HTTPS destinations for remote "
                    "requests. Report the review and execution outcomes. "
                    "For a multi-stage merge, rebase or cherry-pick, use reviewed_git with "
                    "transaction_action=start, a new transaction_id and full commit IDs. "
                    "Inspect the private state with git_transaction_inspect, then use "
                    "reviewed_git transaction_action=step with the observed revision and native "
                    "Git argv or [apply_patch, patch] with exact affected_paths. Reuse the "
                    "original worktree, branch and expected_head across steps. When ready, "
                    "request transaction_action=publish with exact affected_paths, omitting argv. "
                    "No ordinary project file writes target the private candidate. "
                    + JOB_START_INSTRUCTIONS
                    + JOB_QUERY_INSTRUCTIONS
                    + "Use bridge_project.project_exec for short project commands, including "
                    'reads and file patches. Use project_exec argv ["apply_patch", "<patch>"] '
                    "for ordinary edits, including nested worktrees, using paths relative to the "
                    "task cwd or absolute paths. The built-in apply_patch tool has no execution "
                    "environment in this mode. Only for extra locally reviewed write paths use "
                    "bridge_project.reviewed_project_exec "
                    "with exact argv, absolute write_path and justification. For Git worktrees "
                    "use git worktree add (--detach | -b NEW_BRANCH) [--no-checkout] DEST "
                    "(HEAD | FULL_COMMIT_SHA), with in-project paths and write_path "
                    "cwd/.git/worktrees. Report the tool outcome. Project read-only paths: "
                )
                + json.dumps(local)
                + (
                    " For one explicitly requested file change outside the project, use "
                    "bridge_project.reviewed_file_change with the exact path, operation and "
                    "justification. Every change requires a fresh official review. The project "
                    "target list bounds normal commands; never request a parent mount."
                    if scope.get("global_file_review")
                    else ""
                ),
            )
        if "git_init_branch" in scope:
            opts["developerInstructions"] = (
                "Use only bridge_project.reviewed_git with the exact arguments in the prompt. "
                "Report the result of the official review and tool execution."
            )
        existing = task["native"]
        if existing:
            saved = (
                await self.rpc("thread/read", {"threadId": existing, "includeTurns": False}, sink)
            ).get("thread", {})
            if saved.get("id") != existing or saved.get("cwd") != scope["cwd"]:
                raise TaskError("Native session is no longer in the authorized project")
            opts.pop("selectedCapabilityRoots", None)
            opts.update(threadId=existing, excludeTurns=True)
        else:
            opts.update(ephemeral=False, threadSource="exec", **review_turn)
        reply = await self.rpc("thread/resume" if existing else "thread/start", opts, sink)
        meta = reply.get("thread") or {}
        self.thread = native_uuid(meta.get("id"))
        active = reply.get("activePermissionProfile") or {}
        if (
            reply.get("cwd") != scope["cwd"]
            or meta.get("cwd") != scope["cwd"]
            or active.get("id") != self.profile
            or reply.get("approvalPolicy") != approval
            or auto
            and reply.get("approvalsReviewer") != "auto_review"
            or existing is not None
            and self.thread != existing
        ):
            raise TaskError("Codex did not confirm the authorized thread and permission profile")
        sink.bind(self.thread)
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
        if scope["target_paths"]:
            label = (
                "Ordinary project write targets (external file changes require separate review)"
                if scope.get("global_file_review")
                else "Approved target paths for this task"
            )
            prompt += "\n\n" + label + ": " + json.dumps(scope["target_paths"], ensure_ascii=False)
        resp = await self.rpc(
            "turn/start",
            {
                "threadId": self.thread,
                "cwd": scope["cwd"],
                "permissions": self.profile,
                "runtimeWorkspaceRoots": [scope["cwd"]],
                "approvalPolicy": approval,
                **review_turn,
                **({"model": model} if model is not None else {}),
                **({"effort": effort} if effort is not None else {}),
                "input": [{"type": "text", "text": prompt, "text_elements": []}],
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
        if self.review and (self.review.error or self.review.reviews):
            raise TaskError(self.review.error or "Official review did not finish")
        if "git_init_branch" in scope and not self.review.initialized:
            raise TaskError("No successful reviewed initialization receipt")
        if self.outcome == "completed":
            return self.final or self.last_message
        if self.outcome in {"failed", "interrupted"}:
            raise TaskError(self.turn_failure or "Codex turn " + self.outcome)
        raise Uncertain("Unrecognized terminal Codex status")

    async def stop(self):
        """Reap this worker's group before reporting cancellation or releasing a write lock."""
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
