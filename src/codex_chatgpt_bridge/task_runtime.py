"""One database dispatcher per installation, with independent task supervision."""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import sqlite3
from contextlib import suppress
from datetime import UTC, datetime

from .task_store import TaskError, audit, canonical, now
from .task_worker import AppWorker, Uncertain, process_identity


class StopRequested(TaskError):
    pass


class AttemptSink:
    def __init__(self, runtime, task):
        self.runtime = runtime
        self.store = runtime.store
        self.task = task
        self.redact = runtime.redact
        self.profile_snapshot = None

    def filesystem(self):
        policy = self.runtime.authorize(self.task)
        if self.profile_snapshot is not None and policy != self.profile_snapshot:
            raise TaskError("Permissions changed during worker startup")
        self.profile_snapshot = dict(policy)
        return policy

    async def start_project_job(self, args, runner):
        permissions = {"policy": self.filesystem(), **runner}
        if self.runtime.start_job is None:
            raise TaskError("Durable project jobs are unavailable")
        return await asyncio.to_thread(self.runtime.start_job, self.task, args, permissions)

    async def query_project_job(self, operation, args):
        policy = self.filesystem()
        if self.runtime.query_job is None:
            raise TaskError("Durable project job queries are unavailable")
        return await asyncio.to_thread(self.runtime.query_job, self.task, operation, args, policy)

    def reviewed_filesystem(self, path):
        self.filesystem()
        return self.runtime.authorize(self.task, review_path=path)

    def reviewed_git(self, args, *, locked=False):
        self.filesystem()
        with self.store.transaction(False) as db:
            t = self.store.task(db, self.task["id"])
            if t["state"] != "running" or t["attempt"] != self.task["attempt"]:
                raise StopRequested("Reviewed Git action requires its owning running task")
        return self.runtime.authorize(self.task, git_change=args, locked=locked)

    def inspect_git_transaction(self, args):
        self.filesystem()
        with self.store.transaction(False) as db:
            t = self.store.task(db, self.task["id"])
            if t["state"] != "running" or t["attempt"] != self.task["attempt"]:
                raise StopRequested("Git inspection requires its owning running task")
        return self.runtime.authorize(self.task, git_inspection=args)

    def reviewed_file(self, args):
        self.filesystem()
        with self.store.transaction() as db:
            t = self.store.task(db, self.task["id"])
            if t["state"] != "running" or t["attempt"] != self.task["attempt"]:
                raise StopRequested("Reviewed file operation no longer owns a running task")
        return self.runtime.authorize(self.task, file_change=args)

    def process_started(self, pid):
        with self.store.transaction() as db:
            db.execute(
                "UPDATE attempts SET pid=?,identity=? WHERE id=?",
                (pid, process_identity(pid), self.task["attempt"]),
            )
            self.store.event(db, self.task, "process_started")

    def bind(self, native):
        with self.store.transaction() as db:
            current = self.store.task(db, self.task["id"])
            if current["native"] and current["native"] != native:
                raise Uncertain("Attempt returned a different native session")
            db.execute(
                "UPDATE sessions SET native=?,updated=? WHERE id=?",
                (native, now(), self.task["session"]),
            )
            self.task["native"] = native
            self.store.event(db, self.task, "session_bound")

    def before_turn(self):
        self.filesystem()
        with self.store.transaction() as db:
            t = self.store.task(db, self.task["id"])
            if t["state"] == "cancelling":
                raise StopRequested("Cancellation requested")
            if t["state"] != "starting":
                raise Uncertain("Attempt no longer owns the task")
            self.store.event(db, t, "turn_requested")

    def running(self, turn):
        with self.store.transaction() as db:
            db.execute("UPDATE attempts SET native_turn=? WHERE id=?", (turn, self.task["attempt"]))
            db.execute(
                "UPDATE tasks SET state='running',updated=? WHERE id=? AND state='starting'",
                (now(), self.task["id"]),
            )
            self.store.event(db, self.task, "running")

    def public_message(self, text, phase):
        safe = self.redact(text)
        when = now()
        t = self.task
        with self.store.transaction() as db:
            current = self.store.task(db, t["id"])
            if current["state"] not in {"starting", "running", "cancelling"}:
                return safe
            db.executemany(
                "INSERT INTO events(task,at,kind,data) VALUES(?,?,'message',?)",
                (
                    (
                        t["id"],
                        when,
                        canonical({"phase": phase, "offset": off, "text": safe[off : off + 4000]}),
                    )
                    for off in range(0, len(safe), 4000)
                ),
            )
            db.execute(
                "UPDATE attempts SET first_output=coalesce(first_output,?) WHERE id=?",
                (when, t["attempt"]),
            )
        audit(
            "message",
            task_id=t["id"],
            attempt_id=t["attempt"],
            bridge_session_id=t["session"],
            request_id=t["request"],
            key_hash=t["key_hash"],
            codex_session_id=t["native"],
        )
        return safe

    def output(self, kind, data):
        with self.store.transaction() as db:
            self.store.event(db, self.task, kind, data)


class TaskRuntime:
    def __init__(
        self,
        store,
        authorize,
        redact,
        *,
        worker_factory=AppWorker,
        orca_worker_factory=None,
        start_job=None,
        query_job=None,
    ):
        self.store = store
        self.authorize = authorize
        self.redact = redact
        self.start_job = start_job
        self.query_job = query_job
        self.worker_factory = worker_factory
        self.orca_worker_factory = orca_worker_factory
        self.dispatcher = None
        self.jobs = set()
        self.wake = asyncio.Event()

    async def start(self):
        if self.dispatcher is None:
            self.store.setup()
            self.wake = asyncio.Event()
            self.dispatcher = asyncio.create_task(self.dispatch(), name="bridge-task-dispatch")

    async def close(self):
        if self.dispatcher:
            self.dispatcher.cancel()
            with suppress(asyncio.CancelledError):
                await self.dispatcher
            self.dispatcher = None

    async def dispatch(self):
        lockpath = self.store.path.with_suffix(".worker.lock")
        fd = os.open(lockpath, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    await asyncio.sleep(0.5)
            if self.orca_worker_factory:
                for task in self.store.recover(resume_orca=True):
                    self.start_attempt(task)
            else:
                self.store.recover()
            while True:
                self.wake.clear()
                while len(self.jobs) < 2:
                    try:
                        task = self.store.claim()
                    except sqlite3.OperationalError as exc:
                        audit("queue_unavailable", error_code=exc.sqlite_errorcode)
                        break
                    if not task:
                        break
                    self.start_attempt(task)
                with suppress(TimeoutError):
                    await asyncio.wait_for(self.wake.wait(), 0.25)
        finally:
            for job in self.jobs:
                job.cancel()
            if self.jobs:
                await asyncio.gather(*self.jobs, return_exceptions=True)
            os.close(fd)

    def start_attempt(self, task):
        job = asyncio.create_task(self.execute(task), name="bridge-attempt-" + task["attempt"])
        self.jobs.add(job)
        job.add_done_callback(self.retired)

    def retired(self, job):
        self.jobs.discard(job)
        if not job.cancelled() and job.exception() is not None:
            audit("attempt_supervision_error", error_type=type(job.exception()).__name__)
        self.wake.set()

    async def execute(self, t):
        if json.loads(t["scope"]).get("backend") == "orca":
            await self.execute_orca(t)
            return
        sink = AttemptSink(self, t)
        worker = self.worker_factory()
        runner = None
        state = "interrupted"
        reason = "Worker stopped without a durable outcome"
        result = None
        try:
            sink.filesystem()
            if t.get("missing_context"):
                raise TaskError(
                    "Previous attempt has no mapped Codex thread; explicitly import its "
                    "thread or start a new session"
                )
            runner = asyncio.create_task(worker.run(t, sink))
            deadline = asyncio.get_running_loop().time() + t["deadline"]
            next_check = asyncio.get_running_loop().time() + 1
            while True:
                await asyncio.wait({runner}, timeout=0.1)
                if runner.done():
                    result = runner.result()
                    state, reason = "succeeded", None
                    break
                with self.store.transaction(False) as db:
                    current = db.execute(
                        "SELECT state FROM tasks WHERE id=?", (t["id"],)
                    ).fetchone()[0]
                if current == "cancelling":
                    raise StopRequested("Cancelled by caller")
                clock = asyncio.get_running_loop().time()
                if clock >= next_check:
                    sink.filesystem()
                    next_check = clock + 1
                if clock >= deadline:
                    raise TaskError("Task execution deadline exceeded")
        except StopRequested as exc:
            state, reason = "cancelled", str(exc)
        except asyncio.CancelledError:
            state, reason = (
                "interrupted",
                "Service stopped during an attempt; execution was not replayed",
            )
        except Uncertain as exc:
            state, reason = "interrupted", str(exc)
        except TaskError as exc:
            state, reason = "failed", str(exc)
        except Exception as exc:
            state = "interrupted" if worker.sent_turn else "failed"
            reason = "Worker error: " + type(exc).__name__
        finally:
            if runner is not None and not runner.done():
                runner.cancel()
                await asyncio.gather(runner, return_exceptions=True)
            try:
                await worker.stop()
            except Exception:
                state, reason, result = "interrupted", "Could not confirm worker termination", None
            with self.store.transaction() as db:
                current = self.store.task(db, t["id"])
                self.store.finish(db, current, state, reason=reason, result=result)

    async def execute_orca(self, task):
        sink = AttemptSink(self, task)
        worker = None
        runner = None
        state, reason, result = "interrupted", "Orca outcome is unconfirmed", None
        keep_attached = False
        stop_reason = None
        try:
            if self.orca_worker_factory is None:
                raise TaskError("Orca dispatch is not configured")
            worker = self.orca_worker_factory()
            sink.filesystem()
            with self.store.transaction(False) as db:
                started = db.execute(
                    "SELECT started FROM attempts WHERE id=?", (task["attempt"],)
                ).fetchone()[0]
            elapsed = (datetime.now(UTC) - datetime.fromisoformat(started)).total_seconds()
            clock = asyncio.get_running_loop().time
            deadline = clock() + max(0, task["deadline"] - elapsed)
            runner = asyncio.create_task(worker.run(task, sink))
            next_check = clock() + 1
            while not runner.done():
                await asyncio.wait({runner}, timeout=0.2)
                if runner.done() or worker.completed:
                    continue
                with self.store.transaction(False) as db:
                    current = self.store.task(db, task["id"])
                if current["state"] == "cancelling":
                    stop_reason = "Cancelled by caller"
                    break
                if clock() >= deadline:
                    stop_reason = "Task execution deadline exceeded"
                    break
                if clock() >= next_check:
                    next_check = clock() + 1
                    try:
                        sink.filesystem()
                    except TaskError:
                        stop_reason = "Project authorization changed"
                        break
            if stop_reason is None:
                state, reason, result = runner.result()
        except asyncio.CancelledError:
            row = worker.recorded(task["id"]) if worker else None
            keep_attached = bool(row and row["attached"])
        except Uncertain as exc:
            reason = str(exc)
        except TaskError as exc:
            state, reason = "failed", str(exc)
        except Exception as exc:
            state = "interrupted" if worker and worker.dispatch_requested else "failed"
            reason = "Orca worker error: " + type(exc).__name__
        finally:
            if runner is not None and not runner.done():
                runner.cancel()
                await asyncio.gather(runner, return_exceptions=True)

        try:
            if stop_reason is not None and worker:
                outcome = await worker.stop(task, sink)
                if outcome is not None:
                    state, reason, result = outcome
                elif worker.stopped:
                    state = "cancelled" if stop_reason == "Cancelled by caller" else "failed"
                    reason = stop_reason
                else:
                    reason = "Orca worker stop is unconfirmed: " + stop_reason
            if not keep_attached:
                with self.store.transaction() as db:
                    current = self.store.task(db, task["id"])
                    self.store.finish(db, current, state, reason=reason, result=result)
                if worker and worker.completed and not await worker.release():
                    sink.output("orca_release_unconfirmed", {})
        finally:
            if worker:
                await worker.close()
