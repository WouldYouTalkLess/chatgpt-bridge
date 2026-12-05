"""Run the modern Orca CLI's supervised worker protocol on the Bridge host."""

from __future__ import annotations

import asyncio
import json
from contextlib import suppress

from .task_store import TaskError


def summarize_completion(messages, dispatch_id):
    for message in messages:
        payload = message.get("payload") or {}
        if isinstance(payload, str):
            with suppress(ValueError):
                payload = json.loads(payload)
        if (
            not isinstance(payload, dict)
            or message.get("type") != "worker_done"
            or payload.get("dispatchId") != dispatch_id
        ):
            continue
        return {
            "status": "rejected_worker_done"
            if message.get("_orcaLifecycleRejection") or payload.get("_orcaLifecycleRejection")
            else "worker_done",
            "worker_done": {**message, **payload},
        }
    return {"status": "empty"}


class OrcaNative:
    def __init__(self, executable):
        self.executable = executable
        self.coordinator = None
        self.dispatch_id = None

    async def command(self, *argv, timeout=25, stdin=None):
        try:
            proc = await asyncio.create_subprocess_exec(
                self.executable,
                *argv,
                "--json",
                stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
        except OSError:
            raise TaskError("Could not start the configured Orca CLI") from None
        try:
            stdout, _ = await asyncio.wait_for(proc.communicate(stdin), timeout)
        except (TimeoutError, asyncio.CancelledError):
            with suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
            raise
        try:
            result = json.loads(stdout)
        except (ValueError, UnicodeError):
            raise TaskError("Orca CLI returned an unreadable response") from None
        if not isinstance(result, dict):
            raise TaskError("Orca CLI returned an invalid response")
        return result

    async def connect(self):
        status = await self.command("status")
        if not status.get("ok") or not (status.get("result", {}).get("runtime") or {}).get(
            "reachable"
        ):
            raise TaskError("Orca runtime is not reachable")

    async def dispatch(self, *, name, repo, spec, base_branch, timeout):
        created = await self.command(
            "terminal", "create", "--worktree", repo, "--title", "GPT Bridge " + name
        )
        result = created.get("result") or {}
        self.coordinator = result.get("handle") or (result.get("terminal") or {}).get("handle")
        if not created.get("ok") or not self.coordinator:
            return {"ok": False, "stage": "run-create", "error": created.get("error")}
        sender = ("--from", self.coordinator)
        created = await self.command("orchestration", "run-create", "--objective", name, *sender)
        result = created.get("result") or {}
        run = result.get("runId") or result.get("id") or (result.get("run") or {}).get("id")
        if not created.get("ok") or not run:
            return {
                "ok": False,
                "stage": "run-create",
                "error": created.get("error") or "Orca returned no run ID",
            }
        reply = await self.command(
            "orchestration",
            "worker-start",
            "--full",
            "--run",
            run,
            *sender,
            "--spec-file",
            "-",
            "--agent",
            "codex",
            "--worktree",
            "new-top-level",
            "--name",
            name,
            "--repo",
            repo,
            "--base-branch",
            base_branch,
            "--setup",
            "skip",
            "--keep-open",
            timeout=timeout,
            stdin=spec.encode(),
        )
        result = reply.get("result") or {}
        self.dispatch_id = result.get("dispatchId")
        effects = result.get("effects") or []
        worktree = next(
            (item.get("id") for item in effects if item.get("kind") == "worktree"), None
        )
        handle = next(
            (item.get("id") for item in effects if item.get("kind") == "dispatch_input"),
            None,
        )
        return {
            "ok": reply.get("ok") is True and result.get("state") == "ready",
            "stage": result.get("stage"),
            "error": reply.get("error"),
            "run_id": run,
            "task_id": result.get("taskId"),
            "dispatch_id": self.dispatch_id,
            "terminal_handle": handle,
            "coordinator_handle": self.coordinator,
            # Orca worktree identities are repoId::absolute-path.
            "worktree": worktree.partition("::")[2] if isinstance(worktree, str) else None,
        }

    async def mailbox(self, run, types, timeout):
        reply = await self.command(
            "orchestration",
            "check",
            "--run",
            run,
            "--terminal",
            self.coordinator,
            "--types",
            types,
            "--peek",
            timeout=timeout,
        )
        result = reply.get("result") or {}
        messages = result.get("messages") or []
        summary = summarize_completion(messages, self.dispatch_id)
        liveness = None
        if reply.get("ok") and types == "worker_done" and summary["status"] == "empty":
            show = await self.command(
                "orchestration", "worker-show", "--dispatch", self.dispatch_id, "--full"
            )
            observation = (show.get("result") or {}).get("observation") or {}
            liveness = "active" if observation.get("status") == "live" else "unknown"
        return {
            "ok": reply.get("ok"),
            "run_id": run,
            "summary": summary,
            "messages": messages,
            "liveness": liveness,
        }

    async def call(self, action, *, timeout=45, **args):
        if action == "dispatch":
            return await self.dispatch(
                name=args["name"],
                repo=args["repo"],
                spec=args["spec"],
                base_branch=args["baseBranch"],
                timeout=timeout,
            )
        if action == "await":
            return await self.mailbox(args["runId"], args["types"], timeout)
        if action == "cli":
            argv = args["args"]
            return {"envelope": await self.command(*argv[:-1], timeout=timeout)}
        if action in {"release", "stop"}:
            result = await self.command(
                "orchestration",
                "worker-" + action,
                "--dispatch",
                args["dispatchId"],
                timeout=timeout,
            )
            if result.get("ok") and self.coordinator:
                with suppress(TaskError, TimeoutError):
                    await self.command("terminal", "close", "--terminal", self.coordinator)
            return result
        raise TaskError("Unsupported native Orca operation")

    async def close(self):
        # Individual commands are reaped after each request; the Orca daemon owns the worker.
        pass
