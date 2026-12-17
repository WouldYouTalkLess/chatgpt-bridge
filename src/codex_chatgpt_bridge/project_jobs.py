"""Durable receipts for ordinary scoped project commands. Includes turn-owned and direct jobs."""

import json
import math
import os
import shutil
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from pydantic import ValidationError

from .gpu_jobs import gpu_policy
from .job_mcp import SUMMARY_LIMIT
from .task_policy import can_start_project_job
from .task_store import HELD_JOBS, TaskError, canonical, conflicts, digest, reconcile_jobs
from .task_tools import ExecutionMode, JobId, JobLogs

ACTIVE = ("queued", "running")
LOG_LIMIT = 64 * 1024


def input_directory(job_id):
    return Path("/tmp") / ("bridge-job-tools-" + job_id)


def iso(seconds):
    return datetime.fromtimestamp(seconds, UTC).isoformat() if seconds is not None else None


def codex_settings(cfg, profile=None):
    executable = shutil.which(cfg.codex_executable)
    if not executable:
        raise TaskError("Codex executable is unavailable")
    return {"executable": str(Path(executable).resolve()), "permission_profile": profile}


def validate_command(store, argv, key, timeout, summary):
    if (
        not isinstance(argv, list)
        or not 1 <= len(argv) <= 128
        or any(not isinstance(arg, str) or "\x00" in arg for arg in argv)
        or not argv[0]
        or len(canonical(argv).encode()) > 48000
    ):
        raise TaskError("Invalid command arguments")
    if not isinstance(key, str) or not key.strip() or len(key) > 160:
        raise TaskError("Provide a stable idempotency key of 1 to 160 characters")
    if type(timeout) is not int or not 1 <= timeout <= 86400:
        raise TaskError("timeout_s must be an integer between 1 and 86400")
    if summary is None:
        return None
    if not isinstance(summary, str) or not summary.strip() or len(summary) > SUMMARY_LIMIT:
        raise TaskError(f"Provide a job summary of 1 to {SUMMARY_LIMIT} characters")
    return " ".join(store.redact(summary).split())[:SUMMARY_LIMIT]


def check_capacity(db, owner, *, direct=False, gpu_ids=()):
    held = list(db.execute(HELD_JOBS))
    if len(held) >= 2:
        raise TaskError("Two local project jobs are already active")
    if gpu_ids:
        for row in db.execute(
            "SELECT permissions FROM project_jobs WHERE state IN ('queued','running')"
        ):
            used = json.loads(row["permissions"]).get("gpu", {}).get("gpu_ids", [])
            if set(gpu_ids).intersection(used):
                raise TaskError("Another Bridge job already holds a requested GPU")
    if direct:
        held.extend(
            db.execute(
                "SELECT session,scope FROM tasks WHERE state IN "
                "('queued','starting','running','cancelling','interrupted')"
            )
        )
    if any(conflicts(owner, other) for other in held):
        raise TaskError("A local job or task already owns this project scope")


def receipt(row):
    extra = {}
    if row["task"] is None:
        scope = json.loads(row["direct_scope"])
        extra = {"cwd": scope["cwd"], "interactive": scope["interactive"]}
    if gpu := json.loads(row["permissions"]).get("gpu"):
        extra.update(execution_mode="gpu", gpu_ids=gpu["gpu_ids"])
    return {
        **extra,
        "job_id": row["id"],
        "task_id": row["task"],
        "bridge_session_id": row["session"],
        "status": row["state"],
        "summary": row["summary"],
        "cancel_requested": bool(row["cancel"]),
        "created_at": iso(row["created"]),
        "started_at": iso(row["started"]),
        "deadline_at": iso(row["deadline"]),
        "finished_at": iso(row["finished"]),
        "last_output_at": iso(row["log_updated"]),
        "exit_code": row["exit_code"],
        "error": row["reason"],
    }


def lookup(db, job_id):
    row = db.execute("SELECT * FROM project_jobs WHERE id=?", (job_id,)).fetchone()
    if row is None:
        raise TaskError("Project job unavailable")
    return row


class ProjectJobs:
    def __init__(self, gateway):
        self.gateway = gateway
        self.store = gateway.task_store

    def direct_permissions(self, scope, *, inspect=False):
        cfg = self.gateway.task_config()
        options = self.gateway.tool_options(cfg)
        if options["tool_profile"] != "full" or not options["enable_codex_tasks"]:
            raise TaskError("Direct commands are unavailable")
        if inspect:
            return
        self.gateway.check_scope(scope, config=cfg)
        return codex_settings(cfg)

    def permissions(self, task):
        cfg = self.gateway.task_config()
        self.gateway.check_execution(task)
        with self.store.transaction(False) as db:
            row = db.execute(
                "SELECT data FROM events WHERE task=? AND kind='native_settings' "
                "ORDER BY seq DESC LIMIT 1",
                (task["id"],),
            ).fetchone()
        profile = json.loads(row["data"]).get("permission_profile") if row else None
        if not row or (profile is not None and not isinstance(profile, str)):
            raise TaskError("Codex did not confirm settings for this experiment")
        return codex_settings(cfg, profile)

    def with_gpu(self, permissions, scope, ids):
        if not ids:
            return permissions
        cfg = self.gateway.task_config()
        profile = permissions.get("permission_profile")
        if (
            profile not in (None, ":workspace", ":read-only")
            or self.gateway.tool_options(cfg)["tool_profile"] != "full"
        ):
            raise TaskError("GPU mode unavailable with this permission profile")
        policy = gpu_policy(cfg, scope["cwd"], ids, read_only=profile == ":read-only")
        return {**permissions, "gpu": policy}

    def launch(self, job_id, budget):
        unit = "codex-bridge-job-" + job_id
        # The user service manager can have a different PATH and Codex installation
        # from the Bridge service. Keep configuration discovery consistent with the turn.
        locations = ("CODEX_HOME", "HOME", "PATH", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "TMPDIR")
        try:
            result = subprocess.run(
                [
                    "/usr/bin/systemd-run",
                    "--user",
                    "--quiet",
                    "--collect",
                    "--unit=" + unit,
                    "--property=Type=exec",
                    *(
                        f"--setenv={name}={os.environ[name]}"
                        for name in locations
                        if name in os.environ
                    ),
                    "--property=UMask=0077",
                    "--property=KillMode=control-group",
                    "--property=TimeoutStopSec=5",
                    "--property=RuntimeMaxSec=" + str(math.ceil(budget) + 15),
                    "--",
                    sys.executable,
                    "-I",
                    "-m",
                    "codex_chatgpt_bridge.project_job_worker",
                    str(self.gateway._config_path.absolute()),
                    str(self.store.legacy.absolute()),
                    job_id,
                ],
                timeout=12,
                capture_output=True,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise TaskError("Could not confirm local systemd job registration") from exc
        if result.returncode:
            reason = self.store.redact(result.stderr.decode(errors="replace").strip())[:350]
            raise TaskError("Local systemd job registration failed: " + reason)

    def start(self, bound_task, args, expected_permissions):
        if not isinstance(args, dict) or set(args) - {
            "argv",
            "summary",
            "idempotency_key",
            "timeout_s",
            "deadline_at",
            "gpu_ids",
            "execution_mode",
        }:
            raise TaskError("Unexpected project job arguments")
        argv, key, timeout = (args.get(k) for k in ("argv", "idempotency_key", "timeout_s"))
        try:
            mode = ExecutionMode.model_validate(
                {k: args[k] for k in ("execution_mode", "gpu_ids") if k in args}
            )
        except ValidationError as exc:
            raise TaskError("Invalid GPU execution mode or device IDs") from exc
        summary = validate_command(self.store, argv, key, timeout, args.get("summary"))
        cap = None
        if "deadline_at" in args:
            try:
                dt = datetime.fromisoformat(args["deadline_at"])
                if dt.utcoffset() is None:
                    raise ValueError
                cap = dt.timestamp()
            except (TypeError, ValueError, OverflowError) as exc:
                raise TaskError("deadline_at requires an ISO timestamp with a time zone") from exc
        stamp = time.time()
        with self.store.transaction() as db:
            reconcile_jobs(db)
            task = self.store.task(db, bound_task["id"])
            if task["state"] != "running" or task["attempt"] != bound_task["attempt"]:
                raise TaskError("Job submission requires the owning running project turn")
            if not can_start_project_job(json.loads(task["scope"])):
                raise TaskError("Job submission requires a native Codex project turn")
            permissions = self.permissions(task)
            if permissions != expected_permissions:
                raise TaskError("Project command permissions changed during the turn")
            permissions = self.with_gpu(permissions, json.loads(task["scope"]), mode.gpu_ids)
            signature = digest(canonical([argv, timeout, cap, task["scope"], permissions]))
            hashed = digest(key)
            experiment = db.execute(
                "SELECT x.role,e.deadline FROM experiment_turns x JOIN experiments e "
                "ON e.id=x.experiment WHERE x.task=?",
                (task["id"],),
            ).fetchone()
            if experiment and experiment["role"] == "reviewer":
                raise TaskError("The experiment reviewer only inspects registered jobs")
            prev = db.execute(
                "SELECT * FROM project_jobs WHERE session=? AND key_hash=?",
                (task["session"], hashed),
            ).fetchone()
            if prev:
                if experiment and prev["task"] != task["id"]:
                    raise TaskError("Use a new job key for a new experiment round")
                if prev["signature"] != signature:
                    raise TaskError("Job key already used for a different command, budget or scope")
                return receipt(prev)
            if not self.gateway._config_path.is_file():
                raise TaskError("Background execution requires a saved Bridge configuration")
            started = db.execute(
                "SELECT started FROM attempts WHERE id=?", (task["attempt"],)
            ).fetchone()[0]
            deadline = min(
                stamp + timeout, datetime.fromisoformat(started).timestamp() + task["deadline"]
            )
            if cap is not None:
                deadline = min(deadline, cap)
            if experiment and experiment["deadline"] is not None:
                deadline = min(deadline, experiment["deadline"])
            if deadline <= stamp:
                raise TaskError("Original execution deadline has expired")
            check_capacity(db, task, gpu_ids=mode.gpu_ids)
            job_id = str(uuid4())
            db.execute(
                """INSERT INTO project_jobs(id,task,session,key_hash,signature,argv,
                       permissions,state,created,deadline,summary)
                       VALUES(?,?,?,?,?,?,?,'queued',?,?,?)""",
                (
                    job_id,
                    task["id"],
                    task["session"],
                    hashed,
                    signature,
                    canonical(argv),
                    canonical(permissions),
                    stamp,
                    deadline,
                    summary,
                ),
            )
            self.store.event(
                db, task, "project_job_registered", {"job_id": job_id, "deadline_at": iso(deadline)}
            )
        return self.dispatch(job_id, deadline - stamp)

    def dispatch(self, job_id, budget):
        try:
            self.launch(job_id, budget)
        except TaskError as exc:
            with self.store.transaction() as db:
                db.execute(
                    "UPDATE project_jobs SET state='failed',reason=?,finished=? "
                    "WHERE id=? AND state='queued'",
                    (str(exc), time.time(), job_id),
                )
        with self.store.transaction(False) as db:
            return receipt(lookup(db, job_id))

    def inspect(self, db, row):
        if row["task"] is None:
            scope = json.loads(row["direct_scope"])
            self.direct_permissions(scope, inspect=True)
        else:
            task = self.store.task(db, row["task"])
            self.gateway.check_execution(task, inspect=True)
            scope = json.loads(task["scope"])
        return scope["cwd"]

    def list_jobs(self, cwd, active_only, offset, limit):
        self.store.setup()
        root = str(Path(cwd).expanduser().resolve()) if cwd else None
        jobs = []
        with self.store.transaction() as db:
            reconcile_jobs(db)
        with self.store.transaction(False) as db:
            rows = db.execute(
                "SELECT id,task,session,state,summary,cancel,created,started,deadline,"
                "finished,log_updated,exit_code,reason,direct_scope,permissions FROM project_jobs "
                "WHERE (?=0 OR state IN ('queued','running')) ORDER BY created DESC,id DESC",
                (active_only,),
            )
            seen = 0
            for row in rows:
                try:
                    project = self.inspect(db, row)
                except TaskError:
                    continue
                if root and project != root:
                    continue
                if seen < offset:
                    seen += 1
                elif len(jobs) == limit:
                    return {"jobs": jobs, "next_offset": offset + limit}
                else:
                    jobs.append({**receipt(row), "cwd": project})
        return {"jobs": jobs, "next_offset": None}

    def query_for_turn(self, bound_task, operation, args, expected_policy):
        """Read a job through the running worker's own server-side session binding."""
        if operation not in {"status", "result", "logs"}:
            raise TaskError("Project workers can only query jobs")
        try:
            model = JobLogs if operation == "logs" else JobId
            params = model.model_validate(args).model_dump()
        except ValidationError:
            raise TaskError("Invalid project job query arguments") from None
        return self.query(
            operation=operation,
            bound_task=bound_task,
            expected_policy=expected_policy,
            **params,
        )

    def query(
        self, job_id, operation, cursor=0, limit=4000, *, bound_task=None, expected_policy=None
    ):
        self.store.setup()
        with self.store.transaction() as db:
            if bound_task is not None:
                if operation not in {"status", "result", "logs"}:
                    raise TaskError("Project workers can only query jobs")
                current = self.store.task(db, bound_task["id"])
                if (
                    current["state"] != "running"
                    or current["attempt"] != bound_task["attempt"]
                    or current["session"] != bound_task["session"]
                    or json.loads(current["scope"]).get("backend", "codex") != "codex"
                ):
                    raise TaskError("Job query requires the owning running project turn")
                if self.gateway.check_execution(current) != expected_policy:
                    raise TaskError("Project command permissions changed during the turn")
                # Do not look up an arbitrary job before enforcing the session boundary.
                row = db.execute(
                    "SELECT * FROM project_jobs WHERE id=? AND session=?",
                    (job_id, current["session"]),
                ).fetchone()
                if row is None:
                    # The reviewer can inspect exactly the executor turn paired to this review.
                    row = db.execute(
                        "SELECT j.* FROM experiment_turns r JOIN experiment_turns x "
                        "ON x.experiment=r.experiment AND x.stage=r.stage AND x.round=r.round "
                        "JOIN project_jobs j ON j.task=x.task WHERE r.task=? AND r.role='reviewer' "
                        "AND x.role='executor' AND j.id=?",
                        (current["id"], job_id),
                    ).fetchone()
                if row is None:
                    raise TaskError("Project job unavailable")
            else:
                row = lookup(db, job_id)
            self.inspect(db, row)
            reconcile_jobs(db, job_id if bound_task is not None else None)
            row = lookup(db, job_id)
            if operation == "cancel" and row["state"] in ACTIVE:
                db.execute("UPDATE project_jobs SET cancel=1 WHERE id=?", (job_id,))
                row = lookup(db, job_id)
            view = receipt(row)
            if view.get("interactive"):
                view["stdin_ready"] = (
                    row["state"] == "running"
                    and not row["cancel"]
                    and (input_directory(job_id) / "input").is_socket()
                )
            if operation == "output":
                return {
                    **view,
                    "ready": row["state"] not in ACTIVE,
                    "output": row["log"],
                    "truncated": bool(row["log_offset"]),
                }
            if operation == "result":
                return {
                    **view,
                    "ready": row["state"] not in ACTIVE,
                    "output_tail": row["log"][-4000:],
                }
            if operation == "logs":
                base, log = row["log_offset"], row["log"]
                if not 0 <= cursor <= base + len(log) or not 1 <= limit <= 16000:
                    raise TaskError("Invalid log cursor or page size")
                start = max(cursor, base)
                page = log[start - base : start - base + limit]
                end = start + len(page)
                return {
                    **view,
                    "text": page,
                    "truncated": cursor < base,
                    "next_cursor": end,
                    "has_more": end < base + len(log),
                }
            return view
