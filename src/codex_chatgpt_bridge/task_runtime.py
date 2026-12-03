"""One database dispatcher per installation, with independent task supervision."""

from __future__ import annotations

import asyncio
import fcntl
import os
import sqlite3
from contextlib import suppress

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

    def plan_update(self, plan):
        if not isinstance(plan, list):
            return
        steps = []
        for item in plan:
            if not isinstance(item, dict) or not isinstance(item.get("step"), str):
                return
            status = item.get("status")
            if status not in ("pending", "inProgress", "completed"):
                return
            label = " ".join(self.redact(item["step"]).split())[:160]
            steps.append({"step": label, "status": status})
        self.output("task.plan", {"steps": steps})


class TaskRuntime:
    def __init__(self, store, authorize, redact, *, worker_factory=AppWorker, start_job=None):
        self.store = store
        self.authorize = authorize
        self.redact = redact
        self.start_job = start_job
        self.worker_factory = worker_factory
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
                    job = asyncio.create_task(
                        self.execute(task), name="bridge-attempt-" + task["attempt"]
                    )
                    self.jobs.add(job)
                    job.add_done_callback(self.retired)
                with suppress(TimeoutError):
                    await asyncio.wait_for(self.wake.wait(), 0.25)
        finally:
            for job in self.jobs:
                job.cancel()
            if self.jobs:
                await asyncio.gather(*self.jobs, return_exceptions=True)
            os.close(fd)

    def retired(self, job):
        self.jobs.discard(job)
        if not job.cancelled() and job.exception() is not None:
            audit("attempt_supervision_error", error_type=type(job.exception()).__name__)
        self.wake.set()

    async def execute(self, t):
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
