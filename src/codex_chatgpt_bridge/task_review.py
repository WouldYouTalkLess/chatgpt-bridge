"""Per-turn project tools, with optional official approval receipts for reviewed sessions."""

import asyncio
import json
import os
import re
import signal
import sys
import tempfile
from contextlib import suppress
from hashlib import sha256
from pathlib import Path

from . import review_mcp
from .git_operation import direct_git
from .project_command import spawn_project_command
from .task_mounts import MountTargets
from .task_policy import can_start_project_job
from .task_store import TaskError, canonical
from .task_worktree import CommandFailure, WorktreeAdd

OUTCOMES = {"approved", "denied", "timedOut", "aborted"}
SAFE_ID = re.compile(r"[a-zA-Z0-9_:.\-]{1,180}")


class ProjectTurn:
    def __init__(
        self,
        scope,
        sink,
        executable,
        *,
        network_access=False,
        private_network_access=False,
        reviewed=False,
    ):
        self.network_access = network_access
        self.private_network_access = private_network_access
        self.scope = scope
        self.reviewed = reviewed
        self.global_files = reviewed and bool(scope.get("global_file_review"))
        self.query_only = not reviewed and not can_start_project_job(scope)
        self.tools = review_mcp.tool_names(
            self.global_files, job_only=not reviewed, query_only=self.query_only
        )
        if "git_init_branch" in scope:
            self.tools = (review_mcp.GIT,) if reviewed else ()
        self.initialized = False
        self.sink = sink
        self.executable = str(Path(executable).resolve())
        self.calls = {}
        self.reviews = {}
        self.changed = asyncio.Event()
        self.handlers = set()
        self.temp = None
        self.server = None
        self.error = None

    async def start(self):
        # Keep both broker modes under the existing protected /tmp/bridge-review-* glob.
        self.temp = tempfile.TemporaryDirectory(prefix="bridge-review-", dir="/tmp")
        address = str(Path(self.temp.name) / "rpc")
        self.server = await asyncio.start_unix_server(
            self.handle, address, limit=2_000_000 if self.global_files else 65000
        )
        return {
            "command": sys.executable,
            "args": [
                "-I",
                str(Path(review_mcp.__file__).resolve()),
                address,
                *(["--global-files"] if self.global_files else []),
                *(["--job-only"] if not self.reviewed else []),
                *(["--query-only"] if self.query_only else []),
            ],
            "required": True,
            "enabled": True,
            "enabled_tools": list(self.tools),
            "default_tools_approval_mode": "prompt",
            "tool_timeout_sec": 135,
            "tools": {
                name: {"approval_mode": "prompt" if name in review_mcp.REVIEWED else "approve"}
                for name in self.tools
            },
        }

    def notice(self, method, p):
        item = p.get("item", {})
        if item.get("type") == "mcpToolCall" and item.get("server") == review_mcp.SERVER:
            if item.get("tool") not in self.tools:
                return
            key = item["id"]
            if method == "item/started":
                if key in self.calls:
                    raise TaskError("Duplicate project tool call")
                args = item["arguments"]
                registration = None
                root = Path(self.scope["cwd"])
                if (
                    item["tool"] == review_mcp.REVIEW
                    and isinstance(args, dict)
                    and args.get("write_path") == str(root / ".git/worktrees")
                ):
                    try:
                        self._validate_argv(args.get("argv"))
                        policy = self.sink.reviewed_filesystem(args["write_path"])
                        registration = WorktreeAdd.parse(root, args["argv"], policy)
                    except (TaskError, OSError, ValueError) as exc:
                        reason = self.sink.redact(str(exc))[:1200]
                        self.sink.output(
                            "project_command",
                            {
                                "review_id": None,
                                "reviewed": False,
                                "succeeded": False,
                                "operation": "git_worktree",
                                "failure_stage": "preflight",
                                "error": reason,
                            },
                        )
                        raise CommandFailure("preflight", reason) from exc
                git_plan = None
                if item["tool"] == review_mcp.GIT:
                    try:
                        git_plan = self.sink.reviewed_git(args)
                        if git_plan.command[:3] == ("git", "worktree", "add"):
                            if git_plan.worktree != root:
                                raise TaskError(
                                    "Worktree registration requires the primary task cwd"
                                )
                            rules = self.sink.reviewed_filesystem(str(root / ".git/worktrees"))
                            WorktreeAdd.parse(root, args["argv"], rules)
                    except (TaskError, ValueError, OSError) as exc:
                        reason = self.sink.redact(str(exc))[:1200]
                        self.sink.output(
                            "project_command",
                            {
                                "reviewed": False,
                                "review_id": None,
                                "operation": "git_change",
                                "succeeded": False,
                                "failure_stage": "preflight",
                                "error": reason,
                            },
                        )
                        raise CommandFailure("preflight", reason) from exc
                self.calls[key] = {
                    "git_plan": git_plan,
                    "registration": registration,
                    "name": item["tool"],
                    "args": canonical(item["arguments"]),
                    "used": False,
                    "approved": False,
                }
            elif method == "item/completed":
                call = self.calls.pop(key, None)
                if call and call["name"] in review_mcp.REVIEWED and not call["used"]:
                    self.error = (
                        self.error
                        or "Reviewed command did not receive a matching execution receipt"
                    )
            self.changed.set()
        if not self.reviewed or method not in {
            "item/autoApprovalReview/started",
            "item/autoApprovalReview/completed",
        }:
            return
        rid, target = p.get("reviewId"), p.get("targetItemId")
        if not isinstance(rid, str) or not SAFE_ID.fullmatch(rid):
            raise TaskError("Invalid official review ID")
        action = p.get("action") or {}
        record = self.calls.get(target)
        matches = (
            record is not None
            and record["name"] in review_mcp.REVIEWED
            and action.get("type") == "mcpToolCall"
            and action.get("server") == review_mcp.SERVER
            and action.get("toolName") == record["name"]
        )
        status = p["review"].get("status")
        data = {
            "review_id": rid,
            "status": status if status in OUTCOMES | {"inProgress"} else "failed",
        }
        for field, allowed in (
            ("riskLevel", {"low", "medium", "high", "critical"}),
            ("userAuthorization", {"low", "medium", "high", "unknown"}),
        ):
            v = p["review"].get(field)
            if isinstance(v, str) and v in allowed:
                data[field] = v
        if matches:
            data["action_sha256"] = sha256(record["args"].encode()).hexdigest()
            args = json.loads(record["args"])
            if record["name"] == review_mcp.GIT:
                data["operation"] = record["git_plan"].operation
            if record["name"] == review_mcp.FILE:
                data["operation"] = "global_file"
                data["change"] = args.get("operation")
                data["path_sha256"] = sha256(str(args.get("path", "")).encode()).hexdigest()
            if args.get("write_path") == str(Path(self.scope["cwd"]) / ".git/worktrees"):
                data["operation"] = "git_worktree"
        if method.endswith("/started"):
            if not matches or rid in self.reviews or status != "inProgress":
                raise TaskError("Unexpected official review request")
            self.reviews[rid] = target
            self.sink.output("review_started", data)
        else:
            valid = matches and self.reviews.pop(rid, None) == target and status in OUTCOMES
            if status == "approved":
                valid = valid and p.get("decisionSource") == "agent"
            if not valid:
                data["status"] = "failed"
            elif p.get("decisionSource") == "agent":
                data["decision_source"] = "agent"
            if not valid or status != "approved":
                data["failure_stage"] = "review"
                rationale = p["review"].get("rationale")
                if valid and isinstance(rationale, str) and rationale:
                    data["reason"] = self.sink.redact(rationale)[:900]
            self.sink.output("review_completed", data)
            if not valid or status != "approved":
                reason = ": " + data["reason"] if "reason" in data else ""
                raise CommandFailure("review", "Official Auto-review: " + data["status"] + reason)
            record["approved"] = True
            record["review_id"] = rid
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
                for call in self.calls.values():
                    if (
                        not call["used"]
                        and call["name"] == name
                        and call["args"] == signature
                        and (name not in review_mcp.REVIEWED or call["approved"])
                    ):
                        call["used"] = True
                        return call.get("review_id")
                await self.changed.wait()

    async def handle(self, reader, writer):
        job = asyncio.current_task()
        self.handlers.add(job)
        success = False
        matched = False
        failure = None
        rid = None
        details = {}
        output = "Project command interrupted"
        try:
            async with asyncio.timeout(4):
                payload = json.loads(await reader.readline())
            name, args = payload["name"], payload["arguments"]
            if name not in self.tools or not isinstance(args, dict):
                raise TaskError("Unknown project operation")
            rid = await self.claim(name, args)
            matched = True
            if name == review_mcp.JOB:
                self._validate_argv(args.get("argv"))
                receipt = await self.sink.start_project_job(
                    args,
                    {
                        "executable": self.executable,
                        "network_access": self.network_access,
                        "private_network_access": self.private_network_access,
                    },
                )
                details = {"operation": name, "job_id": receipt["job_id"]}
                success, output = (
                    receipt["status"] not in {"failed", "interrupted"},
                    canonical(receipt),
                )
            elif name in review_mcp.JOB_QUERIES:
                view = await self.sink.query_project_job(review_mcp.JOB_QUERIES[name], args)
                details = {"operation": name, "job_id": view["job_id"]}
                success, output = True, canonical(view)
            elif name == review_mcp.GIT_INSPECT:
                result = self.sink.inspect_git_transaction(args)
                details = {
                    "operation": name,
                    "transaction_id": result["transaction_id"],
                    "transaction_state": result["state"],
                    "transaction_revision": result["revision"],
                }
                success, output = True, self.sink.redact(canonical(result))
            elif name == review_mcp.GIT:
                if not rid:
                    raise TaskError("Missing official Git review")
                call = next(c for c in self.calls.values() if c.get("review_id") == rid)
                operation = call["git_plan"]
                details = {"operation": operation.operation}
                if "transaction_id" in args:
                    details["transaction_id"] = args["transaction_id"]

                def refresh(*, locked=False):
                    return self.sink.reviewed_git(args, locked=locked)

                if refresh() != operation:
                    raise CommandFailure("preflight", "Git state changed during Auto-review")
                async with asyncio.timeout(115):
                    if operation.command[:3] == ("git", "worktree", "add"):
                        success, output = await self.execute(
                            review_mcp.REVIEW,
                            {
                                "argv": args["argv"],
                                "justification": args["justification"],
                                "write_path": str(operation.worktree / ".git/worktrees"),
                            },
                            git_authorized=lambda: refresh() == operation,
                            affected_paths=operation.affected,
                        )
                        if not success:
                            raise CommandFailure("execution", output)
                    else:
                        output = await operation.execute(
                            self.sink.filesystem(), self.executable, self.sink.redact, refresh
                        )
                if "transaction_id" in args:
                    receipt = json.loads(output)
                    details.update(
                        transaction_state=receipt["state"],
                        transaction_revision=receipt["revision"],
                        candidate_head=receipt["candidate_head"],
                        native_exit_code=receipt["native_exit_code"],
                    )
                success = True
                if operation.operation == "git_init":
                    self.initialized = True
            elif name == review_mcp.FILE:
                if not rid:
                    raise TaskError("Missing official file review")
                details = {"operation": "global_file", "change": args.get("operation")}
                change = self.sink.reviewed_file(args)
                try:
                    change.apply()
                except OSError as exc:
                    raise CommandFailure(
                        "execution", f"Reviewed file change: {exc.strerror}"
                    ) from exc
                success, output = True, "Applied reviewed file change"
            else:
                registration = None
                if rid and name == review_mcp.REVIEW:
                    registration = next(
                        c["registration"] for c in self.calls.values() if c.get("review_id") == rid
                    )
                success, output = await self.execute(name, args, registration=registration)
                if name == review_mcp.BASE and Path(args["argv"][0]).name == "git":
                    details = {"operation": "git_read"}
            if name in review_mcp.REVIEWED and not success:
                failure = "Reviewed command returned a failure"
                details = {"failure_stage": "execution"}
                self.error = self.error or failure
        except (TaskError, OSError, ValueError, KeyError, TimeoutError) as exc:
            output = (
                str(exc)
                if isinstance(exc, TaskError)
                else "Project command unavailable: " + type(exc).__name__
            )
            if matched and name in review_mcp.REVIEWED:
                details.update(
                    exc.details
                    if isinstance(exc, CommandFailure)
                    else {
                        "failure_stage": "preflight"
                        if isinstance(exc, (TaskError, ValueError, KeyError))
                        else "execution"
                    }
                )
                failure = self.sink.redact(output)[:1200]
                self.error = self.error or failure
        finally:
            try:
                if matched:
                    self.sink.output(
                        "project_command",
                        {
                            "review_id": rid,
                            "reviewed": name in review_mcp.REVIEWED,
                            **(
                                {"operation": "apply_patch"}
                                if isinstance(args.get("argv"), list)
                                and args["argv"][:1] == ["apply_patch"]
                                else {}
                            ),
                            "succeeded": success,
                            **({"error": failure} if failure else {}),
                            **details,
                        },
                    )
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

    @staticmethod
    def _validate_argv(argv):
        if (
            not isinstance(argv, list)
            or not 1 <= len(argv) <= 128
            or any(not isinstance(a, str) or "\x00" in a for a in argv)
            or not argv[0]
        ):
            raise TaskError("Invalid project command arguments")

    async def execute(
        self, name, args, *, git_authorized=None, affected_paths=None, registration=None
    ):
        if name not in self.tools or name not in (review_mcp.BASE, review_mcp.REVIEW):
            raise TaskError("Unknown project operation")
        argv = args.get("argv")
        self._validate_argv(argv)
        root = Path(self.scope["cwd"])
        if name == review_mcp.REVIEW:
            if (
                set(args) != {"argv", "justification", "write_path"}
                or not isinstance(args["justification"], str)
                or not args["justification"].strip()
                or not isinstance(args["write_path"], str)
            ):
                raise TaskError("A reviewed command requires a write path and justification")
            path = args["write_path"]
            policy = self.sink.reviewed_filesystem(path)
            if path == str(root / ".git/worktrees"):
                operation = WorktreeAdd.parse(root, argv, policy, affected_paths=affected_paths)
                if registration is not None and registration != operation:
                    raise CommandFailure("preflight", "Worktree start changed during Auto-review")

                def refresh_worktree():
                    if git_authorized is not None and not git_authorized():
                        raise TaskError(
                            "Git authorization or state changed during worktree creation"
                        )
                    return self.sink.reviewed_filesystem(path)

                try:
                    async with asyncio.timeout(115):
                        return await operation.execute(
                            root,
                            policy,
                            self._git_phase,
                            refresh_worktree,
                        )
                except TimeoutError as exc:
                    raise CommandFailure(
                        "execution", "Reviewed worktree command exceeded 115 seconds"
                    ) from exc
                except OSError as exc:
                    raise CommandFailure(
                        "execution", f"Worktree filesystem error: {exc.strerror} ({exc.filename})"
                    ) from exc
        else:
            if set(args) != {"argv"}:
                raise TaskError("Unexpected project command arguments")
            policy = self.sink.filesystem()
        direct = direct_git(argv, policy)
        if direct:
            command, readonly = direct
            code, output = await self._run(readonly, command, network=False)
            return code == 0, output
        code, output = await self._run(policy, argv)
        return code == 0, output

    async def _git_phase(self, policy, argv, phase, *, cwd=None):
        code, output = await self._run(policy, argv, network=False, cwd=cwd)
        if code:
            lines = output.splitlines()
            reason = next((s for s in lines if s.startswith(("fatal:", "error:"))), output.strip())
            raise CommandFailure(
                "execution",
                f"Git {phase} exited {code}: {reason[:900]}",
                exit_code=code,
                phase=phase,
            )
        return output

    async def _run(self, policy, argv, *, network=True, cwd=None):
        root = cwd or Path(self.scope["cwd"])
        mounts = MountTargets()
        try:
            # A reviewed command may temporarily make a new ordinary subdirectory
            # writable; its mount targets must outlive this command, not the turn.
            mounts.prepare(policy)
            proc = await spawn_project_command(
                root,
                policy,
                argv,
                self.executable,
                network and self.network_access,
                network and self.private_network_access,
            )
            data = bytearray()
            try:
                async with asyncio.timeout(115):
                    while block := await proc.stdout.read(8192):
                        data.extend(block[: max(0, 16000 - len(data))])
                    await proc.wait()
            finally:
                with suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                await proc.wait()
        finally:
            mounts.close()
        return proc.returncode, self.sink.redact(
            data.decode(errors="replace")
        ) or f"exit {proc.returncode}"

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


class ReviewedTurn(ProjectTurn):
    def __init__(self, scope, sink, executable, **kwargs):
        super().__init__(scope, sink, executable, reviewed=True, **kwargs)
