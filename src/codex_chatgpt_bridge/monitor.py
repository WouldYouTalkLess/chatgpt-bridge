"""Read-only task overview for the local terminal client."""

import http.client
import json
import re
import sqlite3
import time
import unicodedata
from contextlib import closing
from pathlib import Path

from . import __version__
from .config import load_config
from .history_text import HistoryText
from .project_jobs import iso
from .task_store import DEFAULT_OWNER, TERMINAL, TaskError, canonical, now

MONITOR_PATH = "/monitor/overview"
MONITOR_TOOL = "bridge_monitor_overview"
MAX_RESPONSE = 128 * 1024
VISIBLE_PER_STATE = 32
TASK_ACTIVE = ("queued", "starting", "running", "cancelling")
JOB_ACTIVE = ("queued", "running")
TITLE_PREFIX = re.compile(
    r"^(?:#{1,6}\s+|[-*+]\s+|\d+[.)、]\s*)+|^(?:任务名称|任务名|标题|task title|title)\s*[:：]\s*",
    re.IGNORECASE,
)
GENERIC_TITLE = {"任务", "任务目标", "任务说明", "背景", "要求", "task", "objective", "context"}
PRIVATE_LINE = re.compile(
    r"(?:private_key|connector_secret|model_providers?\b|api_base\b|base_url\b|"
    r"\b[A-Z_][A-Z_0-9]+[ \t]*=|-----BEGIN .*?KEY-----)",
)
TASK_FIELDS = """
    t.id, t.scope, s.scope AS session_scope, s.legacy, t.prompt, NULL AS summary
"""
TASK_FINISHED = f"""coalesce(a.finished,
    CASE WHEN t.state IN ({",".join("?" for _ in TERMINAL)}) THEN t.updated END)"""
TASKS = f"""
    SELECT {TASK_FIELDS}, t.state, t.updated AS activity, {TASK_FINISHED} AS finished
    FROM tasks t JOIN sessions s ON s.id=t.session
    LEFT JOIN attempts a ON a.id=t.attempt
    WHERE s.owner=? ORDER BY t.updated DESC, t.seq DESC
"""
JOB_ACTIVITY = """max(j.created, coalesce(j.started,j.created), coalesce(j.finished,j.created),
                      coalesce(j.log_updated,j.created))"""
JOBS = f"""
    SELECT {TASK_FIELDS}, j.id AS job_id, j.state, j.finished,
           t.state AS task_state, t.updated AS task_activity, {TASK_FINISHED} AS task_finished,
           {JOB_ACTIVITY} AS activity
    FROM project_jobs j JOIN tasks t ON t.id=j.task AND t.session=j.session
    JOIN sessions s ON s.id=j.session
    LEFT JOIN attempts a ON a.id=t.attempt
    WHERE s.owner=?
"""
DIRECT_JOBS = f"""
    UNION ALL
    SELECT NULL AS id, direct_scope, direct_scope AS session_scope, 0, NULL, summary,
           j.id AS job_id, j.state, j.finished, NULL, NULL, NULL, {JOB_ACTIVITY} AS activity
    FROM project_jobs j WHERE j.task IS NULL
"""


def short_title(value, redact):
    if not isinstance(value, str) or len(value) > 512 * 1024:
        return None
    fence = None
    private_key = False
    for raw in value.splitlines()[:64]:
        if "-----BEGIN " in raw and "KEY-----" in raw:
            private_key = True
        if private_key:
            if "-----END " in raw and "KEY-----" in raw:
                private_key = False
            continue
        line = raw.strip()
        if line.startswith(("```", "~~~")):
            marker = line[:3]
            fence = None if fence == marker else (fence or marker)
            continue
        if fence or line.startswith(("<", ">")) or len(line) > 16_384:
            continue
        line = redact(line)
        if "[REDACTED]" in line or PRIVATE_LINE.search(line):
            continue
        line = TITLE_PREFIX.sub("", line).strip(" #*`_\t")
        line = TITLE_PREFIX.sub("", line).strip()
        line = "".join(c for c in line if unicodedata.category(c) not in {"Cc", "Cf", "Cs"})
        line = " ".join(line.split())
        if any(c.isalnum() for c in line) and line.rstrip(" :：").lower() not in GENERIC_TITLE:
            return line if len(line) <= 80 else line[:79].rstrip() + "…"
    return None


def add_task_activity(db, snapshot, redact):
    remaining = MAX_RESPONSE - len(canonical(snapshot).encode())
    for task in snapshot["tasks"]:
        if remaining <= 0:
            break
        tool = db.execute(
            "SELECT at, json_extract(data, '$.type') AS type, "
            "json_extract(data, '$.phase') AS phase FROM events "
            "WHERE task=? AND kind='tool' AND json_valid(data) ORDER BY seq DESC LIMIT 1",
            (task["task_id"],),
        ).fetchone()
        # Keep the beginning of the newest public update when a message spans multiple events.
        message = db.execute(
            "SELECT at, json_extract(data, '$.text') AS text FROM events "
            "WHERE task=? AND kind='message' AND json_valid(data) "
            "AND coalesce(json_extract(data, '$.phase'), 'commentary')='commentary' "
            "AND coalesce(json_extract(data, '$.offset'), 0)=0 "
            "ORDER BY seq DESC LIMIT 1",
            (task["task_id"],),
        ).fetchone()
        activity = {}
        if tool and isinstance(tool["type"], str) and tool["phase"] in ("started", "completed"):
            activity["tool"] = dict(tool)
        if message and isinstance(message["text"], str):
            text = " ".join(redact(message["text"]).split())
            text = "".join(c for c in text if unicodedata.category(c) not in {"Cc", "Cf", "Cs"})
            if text:
                activity["message"] = {
                    "at": message["at"],
                    "text": text if len(text) <= 280 else text[:279].rstrip() + "…",
                }
        if not activity:
            continue

        update = {
            "activity": activity,
            "last_activity_at": max(
                task["last_activity_at"], *(item["at"] for item in activity.values())
            ),
        }
        size = len(canonical(update).encode())
        if size <= remaining:
            task.update(update)
            remaining -= size


def monitor_overview(gateway, cfg):
    """Open a read-only SQLite snapshot and reapply the current task grants."""
    redact = HistoryText(
        (
            cfg.auth_token,
            cfg.connector_secret,
            gateway.config.auth_token,
            gateway.config.connector_secret,
        )
    ).redact
    eligibility = {}
    task_labels = {}
    job_parents = {}
    allowed_history = {str(p.resolve()) for p in cfg.history_projects}

    def allowed(raw):
        if raw not in eligibility:
            try:
                scope = json.loads(raw)
                gateway.check_scope(scope, inspect=True, config=cfg)
            except (TaskError, OSError, ValueError, TypeError, KeyError):
                scope = None
            eligibility[raw] = scope
        return eligibility[raw]

    def labels(db, row, scope):
        key = row["id"] or row["job_id"]
        if key not in task_labels:
            root = Path(scope["cwd"])
            grant = cfg.grant_for(root)
            project = short_title(grant.name if grant and grant.name else root.name, redact)
            # Look up metadata once per visible task, even when it has many jobs.
            title = row["summary"]
            if row["id"]:
                metadata = db.execute(
                    "SELECT json_extract(data, '$.title') FROM events "
                    "WHERE task=? AND kind='task.metadata' AND json_valid(data) "
                    "ORDER BY seq DESC LIMIT 1",
                    (row["id"],),
                ).fetchone()
                title = metadata[0] if metadata else None
            title = short_title(title, redact) or short_title(row["prompt"], redact)
            kind = "Task" if row["id"] else "Job"
            task_labels[key] = (title or f"{kind} {key[:8]}", project)
        return task_labels[key]

    def select(db, sql, params, states, *, jobs=False):
        active, recent, count, omitted = [], [], 0, False
        for row in db.execute(sql, params):
            running = row["state"] in states
            # Once truncation is confirmed, older finished rows cannot change the
            # snapshot. Still authorize every active row for the exact count.
            if not running and omitted and len(recent) >= VISIBLE_PER_STATE:
                continue
            scope, session = allowed(row["scope"]), allowed(row["session_scope"])
            if scope is None or session is None:
                continue
            if row["legacy"] == 2 and scope["cwd"] not in allowed_history:
                continue
            dest = active if running else recent
            count += running
            if len(dest) >= VISIBLE_PER_STATE:
                omitted = True
                continue
            title, project = labels(db, row, scope)
            common = {"task_title": title, "project_name": project, "status": row["state"]}
            if jobs:
                if row["id"] is not None:
                    job_parents[row["id"]] = {
                        **common,
                        "task_id": row["id"],
                        "status": row["task_state"],
                        "last_activity_at": row["task_activity"],
                        "finished_at": row["task_finished"],
                        "jobs": [],
                    }
                dest.append(
                    {
                        **common,
                        "job_id": row["job_id"],
                        "parent_task_id": row["id"],
                        "updated_at": iso(row["activity"]),
                        "finished_at": iso(row["finished"]),
                    }
                )
            else:
                dest.append(
                    {
                        **common,
                        "task_id": row["id"],
                        "last_activity_at": row["activity"],
                        "finished_at": row["finished"],
                        "jobs": [],
                    }
                )
        return active, recent, count, omitted

    path = gateway.task_store.path.resolve()
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.1)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        deadline = time.monotonic() + 1.5
        db.set_progress_handler(lambda: time.monotonic() >= deadline, 1000)
        db.execute("BEGIN")
        db.execute("SELECT 1 FROM sessions LIMIT 1").fetchone()
        timestamp = now()
        active, recent, task_count, tasks_omitted = select(
            db, TASKS, (*TERMINAL, DEFAULT_OWNER), TASK_ACTIVE
        )
        job_sql = JOBS
        # The SSH fallback can read a ledger from before direct jobs existed.
        if gateway.tool_options(cfg)["tool_profile"] == "full" and any(
            r["name"] == "direct_scope" for r in db.execute("PRAGMA table_info(project_jobs)")
        ):
            job_sql += DIRECT_JOBS
        jobs, finished, job_count, jobs_omitted = select(
            db,
            job_sql + " ORDER BY activity DESC, job_id DESC",
            (*TERMINAL, DEFAULT_OWNER),
            JOB_ACTIVE,
            jobs=True,
        )
        known = {row["task_id"] for row in active + recent}
        parents = [row for key, row in job_parents.items() if key not in known]
        snapshot = {
            "snapshot_at": timestamp,
            "tasks": active + recent + parents,
            "active_jobs": jobs,
            "recent_jobs": finished,
            "active_tasks_count": task_count,
            "active_jobs_count": job_count,
            "truncated": tasks_omitted or jobs_omitted,
        }
        add_task_activity(db, snapshot, redact)
    return snapshot


def local_snapshot(config):
    if not config.is_file():
        raise OSError
    cfg = load_config(config)
    if not cfg.enable_codex_tasks:
        raise ValueError
    with closing(http.client.HTTPConnection("127.0.0.1", cfg.port, timeout=3)) as conn:
        conn.request("GET", MONITOR_PATH, headers={"Authorization": f"Bearer {cfg.auth_token}"})
        reply = conn.getresponse()
        payload = reply.read(MAX_RESPONSE + 1)
        if reply.status == 200 and len(payload) <= MAX_RESPONSE:
            snapshot = json.loads(payload)
            if isinstance(snapshot, dict) and "snapshot_at" in snapshot:
                return snapshot
        # A 0.7.0 service may still be finishing tasks during a rolling upgrade.
        # The SSH user's own Bridge CLI can query its ledger through the same
        # read-only projection until the existing service is restarted.
        elif reply.status == 404 and payload == b'{"detail":"Not Found"}':
            from .gateway import LocalGateway

            snapshot = monitor_overview(LocalGateway(cfg, config_path=config), cfg)
            if len(canonical(snapshot).encode()) <= MAX_RESPONSE:
                return snapshot
    raise ValueError


def serve_monitor_stdio(config, source, destination):
    """Use the existing loopback service. The bearer token stays on this host."""
    while raw := source.readline(16_385):
        if len(raw) > 16_384:
            break
        try:
            frame = json.loads(raw)
        except (ValueError, UnicodeError):
            continue
        if not isinstance(frame, dict) or "id" not in frame:
            continue
        ident = frame["id"]
        if type(ident) not in {int, str} or frame.get("jsonrpc") != "2.0":
            continue
        method, params = frame.get("method"), frame.get("params", {})
        response = {"jsonrpc": "2.0", "id": ident}
        if method == "initialize":
            response["result"] = {
                "protocolVersion": "2025-11-25",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "codex-chatgpt-bridge", "version": __version__},
            }
        elif method == "tools/call" and params == {"name": MONITOR_TOOL, "arguments": {}}:
            try:
                snapshot = local_snapshot(config)
            except (OSError, sqlite3.Error, TaskError, ValueError, http.client.HTTPException):
                response["result"] = {"isError": True}
            else:
                response["result"] = {"structuredContent": snapshot}
        else:
            response["error"] = {"code": -32601, "message": "Only the task overview is available"}
        destination.write(canonical(response) + "\n")
        destination.flush()
