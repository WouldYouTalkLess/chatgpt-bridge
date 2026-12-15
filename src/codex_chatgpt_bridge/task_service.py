"""Short authenticated MCP operations on the durable task ledger."""

from __future__ import annotations

import asyncio
import json
import os
from contextvars import ContextVar
from pathlib import Path
from uuid import uuid4

from .chrome_events import channel_dir
from .config import config_write_directory
from .direct_commands import send_input, submit
from .experiments import Experiments
from .orca_artifacts import denied_paths, read_snapshot
from .orca_task import OrcaWorker
from .project_jobs import ProjectJobs
from .task_policy import authorize, native_scope, orca_scope
from .task_runtime import TaskRuntime
from .task_store import DEFAULT_OWNER, TERMINAL, TaskError, TaskStore, audit, now
from .task_tools import BackgroundCommand, Command
from .task_worker import AppWorker, native_uuid, process_identity

REQUEST_ID = ContextVar("bridge_request_id", default=None)


def bookmark(cursor, task, kind):
    if cursor is None:
        return 0
    prefix = f"{kind}.{task}."
    if not isinstance(cursor, str) or not cursor.startswith(prefix):
        raise TaskError("Cursor belongs to a different task or operation")
    tail = cursor[len(prefix) :]
    if not tail.isascii() or not tail.isdigit() or len(tail) > 15:
        raise TaskError("Invalid cursor")
    return int(tail)


class TaskService:
    def init_tasks(self, path, legacy, config_reader):
        self.task_store = TaskStore(path, legacy, self.history.text.redact)
        self.git_workflow_root = self.task_store.path.absolute().parent / "git-transactions"
        self.task_config = config_reader

        def worker_from_config():
            cfg = self.task_config()
            return AppWorker(cfg.codex_executable)

        def orca_from_config():
            cfg = self.task_config()
            return OrcaWorker(cfg.orca_mcp_command, self.task_store, cli=cfg.orca_cli_command)

        self.project_jobs = ProjectJobs(self)
        self.experiments = Experiments(self)
        self.runtime = TaskRuntime(
            self.task_store,
            self.check_execution,
            self.history.text.redact,
            worker_factory=worker_from_config,
            orca_worker_factory=orca_from_config,
            start_job=self.project_jobs.start,
            query_job=self.project_jobs.query_for_turn,
            advance_experiments=self.experiments.advance,
        )

    async def experiment_start(self, **args):
        view = await asyncio.to_thread(self.experiments.start, **args)
        self.runtime.wake.set()
        return view

    async def experiment_status(self, *, experiment_id):
        return await asyncio.to_thread(self.experiments.status, experiment_id)

    async def experiment_dispatch(self, **args):
        accepted = await asyncio.to_thread(self.experiments.dispatch, **args)
        self.runtime.wake.set()
        return accepted

    async def experiment_stop(self, *, experiment_id):
        return await asyncio.to_thread(self.experiments.status, experiment_id, stop=True)

    async def experiment_resume(self, *, experiment_id, after_task_id, instruction, **settings):
        view = await asyncio.to_thread(
            self.experiments.resume, experiment_id, after_task_id, instruction, **settings
        )
        self.runtime.wake.set()
        return view

    def private_state_paths(self):
        state = self.task_store.path
        private = [
            self._config_path,
            config_write_directory(self._config_path),
            self.task_store.legacy,
            state,
            channel_dir(state),
            state.with_suffix(".worker.lock"),
            self.git_workflow_root,
        ]
        private += [Path(str(state) + suffix) for suffix in ("-journal", "-wal", "-shm")]
        return [p.resolve() for p in private if p is not None]

    def check_scope(self, scope, *, inspect=False, config=None):
        cfg = self.task_config() if config is None else config
        if scope.get("permission_level") == "native":
            if not cfg.enable_codex_tasks:
                raise TaskError("Local Codex tasks are disabled")
            if not inspect and native_scope(scope["cwd"])["cwd"] != scope["cwd"]:
                raise TaskError("Project directory changed since submission")
            return {}
        if not inspect and scope.get("backend") != "orca":
            raise TaskError(
                "This session used a retired Bridge permission profile. Start a new delegation."
            )
        policy = authorize(cfg, scope, inspect=inspect)
        targets = [Path(p) for p in scope["target_paths"] or [scope["cwd"]]]
        for path in self.private_state_paths():
            if path in targets:
                raise TaskError("Task scope includes a private bridge state file")
            if ":root" in policy or any(path.is_relative_to(t) for t in targets):
                policy[str(path)] = "deny"
        if ":root" in policy:
            # A denied parent is mounted as an inaccessible placeholder. Mounting another
            # denial inside it can fail on Linux when the original entry is a file.
            denied = {Path(k) for k, v in policy.items() if v == "deny" and k.startswith("/")}
            for key in list(policy):
                if key.startswith("/") and any(parent in denied for parent in Path(key).parents):
                    if policy[key] == "write":
                        raise TaskError("A task write target overlaps a protected path")
                    del policy[key]
        return policy

    def check_history_grant(self, cwd, *, config=None):
        cfg = self.task_config() if config is None else config
        if cwd not in {str(p.resolve()) for p in cfg.history_projects}:
            raise TaskError("Project history access is not authorized")

    def check_execution(self, task, *, inspect=False):
        scope = json.loads(task["scope"])
        cfg = self.task_config()
        if task["legacy"] == 2:
            self.check_history_grant(scope["cwd"], config=cfg)
        return self.check_scope(scope, inspect=inspect, config=cfg)

    async def _submit(
        self,
        *,
        operation,
        existing=None,
        raw_prompt=None,
        idempotency_key=None,
        cwd=None,
        permission_level=None,
        approval_mode=None,
        sandbox_mode=None,
        target_paths=None,
        model=None,
        reasoning_effort=None,
        expected_result=None,
        execution_timeout_s=7200,
        wait_timeout_s=None,
        native=None,
    ):
        if raw_prompt is not None and (
            not isinstance(raw_prompt, str) or not raw_prompt.strip() or len(raw_prompt) > 20000
        ):
            raise TaskError("Supply a nonblank prompt of at most 20000 characters")
        if idempotency_key is not None and (
            not isinstance(idempotency_key, str)
            or not idempotency_key.strip()
            or len(idempotency_key) > 160
        ):
            raise TaskError("Invalid idempotency key")
        if not 0 < execution_timeout_s <= 86400:
            raise TaskError("Execution timeout must be between zero and 86400 seconds")
        if wait_timeout_s is not None and wait_timeout_s <= 0:
            raise TaskError("wait_timeout_s must be positive")
        intent = {
            "operation": operation,
            "session": existing,
            "native": native,
            "prompt": raw_prompt,
            "permission_level": permission_level,
            "cwd": cwd,
            "sandbox_mode": sandbox_mode,
            "target_paths": sorted(set(target_paths)) if target_paths is not None else None,
            "expected_result": expected_result,
            "execution_timeout_s": execution_timeout_s,
        }
        if raw_prompt is None and (model is not None or reasoning_effort is not None):
            raise TaskError("Model and reasoning effort apply to a task; supply a prompt")
        # Keep pre-upgrade intent signatures stable when both options are omitted.
        if model is not None:
            intent["model"] = model
        if reasoning_effort is not None:
            intent["reasoning_effort"] = reasoning_effort
        if approval_mode is not None:
            intent["approval_mode"] = approval_mode
        prompt = raw_prompt
        if expected_result and prompt:
            prompt += "\n\nExpected result:\n" + expected_result

        def make_scope(parent):
            if parent and parent.get("backend") == "orca":
                raise TaskError("Start a fresh Orca task with orca_task_submit")
            if operation == "orca":
                config = self.task_config()
                if not config.orca_configured or not config.orca_accept_tasks:
                    raise TaskError("Orca is not accepting new tasks")
                return orca_scope(cwd)
            if parent and parent.get("permission_level") != "native":
                raise TaskError(
                    "This session used a retired Bridge permission profile. Start a new delegation."
                )
            if any(
                v is not None for v in (permission_level, sandbox_mode, target_paths, approval_mode)
            ):
                raise TaskError(
                    "Codex uses the local project settings. Omit the retired permission arguments."
                )
            scope = native_scope(cwd or (parent and parent["cwd"]))
            if parent and parent["cwd"] != scope["cwd"]:
                raise TaskError("Continue the session in its original project directory")
            return scope

        receipt = await asyncio.to_thread(
            self.task_store.register,
            owner=DEFAULT_OWNER,
            key=idempotency_key,
            request_id=REQUEST_ID.get() or str(uuid4()),
            raw=intent,
            existing=existing,
            scope_for=make_scope,
            check=self.check_scope,
            check_record=self.check_execution,
            prompt=prompt,
            deadline=execution_timeout_s,
            native=native,
        )
        self.runtime.wake.set()
        return receipt

    async def codex_session_start(self, *, cwd, prompt=None, **opts):
        return await self._submit(operation="start", cwd=cwd, raw_prompt=prompt, **opts)

    async def codex_task_submit(self, *, bridge_session_id, prompt, idempotency_key, **opts):
        if not idempotency_key or bridge_session_id == "latest":
            raise TaskError("Supply a stable idempotency key and an explicit session ID")
        return await self._submit(
            operation="continue",
            existing=bridge_session_id,
            raw_prompt=prompt,
            idempotency_key=idempotency_key,
            **opts,
        )

    async def codex_session_continue(self, *, prompt, bridge_session_id="latest", **opts):
        return await self._submit(
            operation="continue", existing=bridge_session_id, raw_prompt=prompt, **opts
        )

    async def codex_delegate(self, *, task=None, prompt=None, bridge_session_id=None, **opts):
        text = task if task is not None else prompt
        if not text or not text.strip():
            raise TaskError("task must not be empty")
        if not bridge_session_id and opts.get("cwd") is None:
            raise TaskError("Select an explicit project cwd for this delegation")
        result = await self._submit(
            operation="delegate", existing=bridge_session_id, raw_prompt=text, **opts
        )
        return {**result, "delegation_mode": "continue" if bridge_session_id else "start"}

    async def codex_task_run(self, *, prompt, cwd, **opts):
        return await self._submit(operation="run", cwd=cwd, raw_prompt=prompt, **opts)

    async def orca_task_submit(self, *, cwd, prompt, idempotency_key, execution_timeout_s=7200):
        if not idempotency_key:
            raise TaskError("Supply a stable idempotency key")
        return await self._submit(
            operation="orca",
            cwd=cwd,
            raw_prompt=prompt,
            permission_level="repo_edit",
            idempotency_key=idempotency_key,
            execution_timeout_s=execution_timeout_s,
        )

    async def orca_task_output(self, *, task_id, cursor=None, limit=8000):
        return await asyncio.to_thread(self._orca_evidence, task_id, "output", cursor, limit)

    async def codex_task_diff(
        self, *, task_id, path=None, snapshot_id=None, cursor=None, limit=8000
    ):
        return await asyncio.to_thread(
            self._orca_evidence, task_id, "diff", cursor, limit, path, snapshot_id
        )

    async def codex_task_read_file(self, *, task_id, path, snapshot_id, cursor=None, limit=8000):
        return await asyncio.to_thread(
            self._orca_evidence, task_id, "file", cursor, limit, path, snapshot_id
        )

    def _orca_evidence(self, task_id, kind, cursor, limit, path=None, snapshot_id=None):
        store = self.task_store
        store.setup()
        with store.transaction(False) as db:
            task = store.task(db, task_id)
            scope = json.loads(task["scope"])
            policy = self.check_scope(scope, inspect=True)
            if scope.get("backend") != "orca":
                raise TaskError("This tool requires an Orca task")
            row = db.execute(
                "SELECT output,snapshot FROM orca_tasks WHERE task=?", (task_id,)
            ).fetchone()
        if kind == "output":
            if not row or not row["output"]:
                return {"task_id": task_id, "status": task["state"], "available": False}
            capture = json.loads(row["output"])
            text = capture.pop("text")
            key = f"orca-output-{capture['capture_id']}"
            start = bookmark(cursor, task_id, key)
            return {
                "task_id": task_id,
                "status": task["state"],
                "available": True,
                **capture,
                "text": text[start : start + limit],
                "next_cursor": f"{key}.{task_id}.{start + limit}"
                if start + limit < len(text)
                else None,
            }
        if not row or not row["snapshot"]:
            return {"task_id": task_id, "status": task["state"], "available": False}
        snapshot = json.loads(row["snapshot"])
        return read_snapshot(
            task_id,
            snapshot,
            kind,
            path,
            snapshot_id,
            cursor,
            limit,
            bookmark,
            denied_paths(policy, scope["cwd"]),
        )

    async def codex_session_import(self, *, cwd, codex_session_id, idempotency_key, **opts):
        native = native_uuid(codex_session_id)
        scope = native_scope(cwd)
        self.check_scope(scope)
        self.check_history_grant(scope["cwd"])
        await self.history.approve_import(scope["cwd"], native)
        return await self._submit(
            operation="import",
            cwd=scope["cwd"],
            native=native,
            idempotency_key=idempotency_key,
            **opts,
        )

    async def codex_session_list(self, *, limit=50, offset=0):
        store = self.task_store

        def query():
            store.setup()
            with store.transaction(False) as db:
                rows = db.execute(
                    "SELECT * FROM sessions WHERE owner=? ORDER BY updated DESC,rowid DESC "
                    "LIMIT ? OFFSET ?",
                    (DEFAULT_OWNER, limit + 1, offset),
                ).fetchall()
                result = []
                for s in rows[:limit]:
                    try:
                        self.check_execution(s, inspect=True)
                    except TaskError:
                        continue
                    result.append(store.session_view(db, s))
                return {
                    "sessions": result,
                    "next_offset": offset + limit if len(rows) > limit else None,
                }

        return await asyncio.to_thread(query)

    async def codex_session_status(self, *, bridge_session_id="latest"):
        store = self.task_store

        def query():
            store.setup()
            with store.transaction(False) as db:
                s = store.session(db, bridge_session_id, DEFAULT_OWNER)
                self.check_execution(s, inspect=True)
                recent = [
                    dict(r)
                    for r in db.execute(
                        "SELECT id AS task_id,state AS status FROM tasks WHERE session=? "
                        "ORDER BY seq DESC LIMIT 50",
                        (s["id"],),
                    )
                ]
                return {"session": store.session_view(db, s), "recent_tasks": recent}

        return await asyncio.to_thread(query)

    def _query(self, task_id, operation, *, cursor=None, limit=20):
        store = self.task_store
        store.setup()
        with store.transaction(write=operation == "cancel") as db:
            t = store.task(db, task_id)
            self.check_execution(t, inspect=True)
            status = store.view(db, t)
            if operation == "status":
                return status
            if operation == "cancel":
                if t["state"] == "queued":
                    store.finish(db, t, "cancelled", reason="Cancelled before launch")
                elif t["state"] in ("starting", "running"):
                    db.execute(
                        "UPDATE tasks SET state='cancelling',updated=? WHERE id=?", (now(), task_id)
                    )
                    db.execute(
                        "UPDATE project_jobs SET cancel=1 WHERE task=? "
                        "AND state IN ('queued','running')",
                        (task_id,),
                    )
                    store.event(db, t, "cancel_requested")
                return store.view(db, store.task(db, task_id))
            start = bookmark(cursor, task_id, operation)
            if operation == "events":
                rows = db.execute(
                    "SELECT * FROM events WHERE task=? AND seq>? ORDER BY seq LIMIT ?",
                    (task_id, start, limit + 1),
                ).fetchall()
                events = [
                    {"at": r["at"], "kind": r["kind"], **json.loads(r["data"])}
                    for r in rows[:limit]
                ]
                end = rows[len(events) - 1]["seq"] if events else start
                return {
                    **status,
                    "events": events,
                    "has_more": len(rows) > limit,
                    "next_cursor": f"events.{task_id}.{end}",
                }
            has_orca_failure = status.get("worker_result") and t["state"] == "failed"
            if t["state"] != "succeeded" and not has_orca_failure:
                return {
                    **status,
                    "ready": t["state"] in TERMINAL and t["state"] != "interrupted",
                    "text": None,
                    "next_cursor": None,
                }
            page = (
                db.execute(
                    "SELECT substr(result,?,?) FROM tasks WHERE id=?",
                    (start + 1, limit + 1, task_id),
                ).fetchone()[0]
                or ""
            )
            return {
                **status,
                "ready": True,
                "text": page[:limit],
                "next_cursor": f"result.{task_id}.{start + limit}" if len(page) > limit else None,
            }

    async def codex_task_reconcile(self, *, task_id):
        store = self.task_store
        store.setup()
        with store.transaction(False) as db:
            task = store.task(db, task_id)
            self.check_execution(task, inspect=True)
            status = store.view(db, task)
            if task["state"] != "interrupted":
                return status
            if status.get("backend") == "orca":
                return {
                    **status,
                    "recovery_note": "Inspect the recorded Orca dispatch before retrying or "
                    "releasing the task",
                }
            if status.get("approval_mode") == "auto_review":
                return {
                    **status,
                    "recovery_note": "Inspect command receipts before releasing the task",
                }
            attempt = db.execute("SELECT * FROM attempts WHERE id=?", (task["attempt"],)).fetchone()
            if (
                not attempt
                or worker_may_be_alive(attempt)
                or not task["native"]
                or not attempt["native_turn"]
            ):
                return {**status, "recovery_note": "Insufficient evidence to release the attempt"}
        outcome = await self.history.recover_turn(
            status["cwd"],
            task["native"],
            attempt["native_turn"],
        )
        if outcome is None:
            return {**status, "recovery_note": "No matching terminal turn with a proven outcome"}
        with store.transaction() as db:
            current = store.task(db, task_id)
            self.check_execution(current, inspect=True)
            if current["state"] == "interrupted" and current["attempt"] == task["attempt"]:
                state, result = outcome
                store.event(db, current, "native_turn_reconciled")
                store.finish(
                    db,
                    current,
                    state,
                    result=result,
                    reason="Native Codex turn failed" if state == "failed" else None,
                )
            return store.view(db, store.task(db, task_id))

    async def command_run(self, **args):
        return await submit(self, Command(**args))

    async def command_start(self, **args):
        return await submit(self, BackgroundCommand(**args))

    async def command_stdin(self, *, job_id, text="", close=False):
        return await send_input(self, job_id, text, close)

    async def project_job_list(self, *, cwd=None, active_only=False, offset=0, limit=50):
        return await asyncio.to_thread(self.project_jobs.list_jobs, cwd, active_only, offset, limit)

    async def project_job_status(self, *, job_id):
        return await asyncio.to_thread(self.project_jobs.query, job_id, "status")

    async def project_job_logs(self, *, job_id, cursor=0, limit=4000):
        return await asyncio.to_thread(self.project_jobs.query, job_id, "logs", cursor, limit)

    async def project_job_cancel(self, *, job_id):
        return await asyncio.to_thread(self.project_jobs.query, job_id, "cancel")

    async def project_job_result(self, *, job_id):
        return await asyncio.to_thread(self.project_jobs.query, job_id, "result")

    async def codex_task_status(self, *, task_id):
        return await asyncio.to_thread(self._query, task_id, "status")

    async def codex_task_cancel(self, *, task_id):
        result = await asyncio.to_thread(self._query, task_id, "cancel")
        self.runtime.wake.set()
        return result

    async def codex_task_events(self, *, task_id, cursor=None, limit=20):
        if not 1 <= limit <= 50:
            raise TaskError("Event page limit must be 1 to 50")
        return await asyncio.to_thread(self._query, task_id, "events", cursor=cursor, limit=limit)

    async def codex_task_result(self, *, task_id, cursor=None, limit=8000):
        if not 1 <= limit <= 16000:
            raise TaskError("Result page size must be 1 to 16000 characters")
        return await asyncio.to_thread(self._query, task_id, "result", cursor=cursor, limit=limit)


def worker_may_be_alive(attempt):
    pid = attempt["pid"]
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    identity = process_identity(pid)
    return not identity or not attempt["identity"] or identity == attempt["identity"]


def resolve_interrupted(store, identifier, confirmed):
    """Explicit local operator adjudication. Never runs the old task again."""
    store.setup()
    with store.transaction() as db:
        t = store.task(db, identifier)
        if t["state"] != "interrupted" or not confirmed:
            raise TaskError("Only a reviewed interrupted attempt can be released")
        a = db.execute("SELECT * FROM attempts WHERE id=?", (t["attempt"],)).fetchone()
        if a and worker_may_be_alive(a):
            raise TaskError("The recorded worker may still be alive; inspect it locally")
        store.event(db, t, "operator_resolved")
        store.finish(
            db,
            t,
            "abandoned",
            reason="Operator released this reviewed attempt; outcome unconfirmed",
        )
        audit("lock_released", task_id=identifier, attempt_id=t["attempt"])
