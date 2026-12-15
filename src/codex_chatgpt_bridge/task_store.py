"""Transactional local task ledger. A claimed attempt is never replayed automatically."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import time
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

from .codex_sessions import CodexSessionStore
from .history_text import HistoryText

TERMINAL = ("succeeded", "failed", "cancelled", "interrupted", "abandoned")
DEFAULT_OWNER = "local-bridge"
LOG = logging.getLogger("codex_bridge.tasks")


class TaskError(RuntimeError):
    """Safe text for an authenticated caller."""


def now():
    return datetime.now(UTC).isoformat()


def canonical(data):
    return json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def digest(data):
    return hashlib.sha256(data.encode()).hexdigest()


def process_identity(pid):
    try:
        tail = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip() + ":" + tail[19]
    except (OSError, IndexError):
        return None


def reconcile_jobs(db, job_id=None, *, task_id=None):
    # Claim-before-exec and the conditional update fence off a late unit start.
    # Never replay an unknown outcome. PID identity includes the Linux boot ID.
    for row in db.execute(
        "SELECT id,state,created,pid,identity FROM project_jobs "
        "WHERE state IN ('queued','running') AND (? IS NULL OR id=?) AND (? IS NULL OR task=?)",
        (job_id, job_id, task_id, task_id),
    ):
        current = process_identity(row["pid"]) if row["pid"] else None
        lost = (row["state"] == "queued" and time.time() - row["created"] > 45) or (
            row["state"] == "running"
            and (
                (current and current != row["identity"]) or not Path(f"/proc/{row['pid']}").exists()
            )
        )
        if lost:
            db.execute(
                "UPDATE project_jobs SET state='interrupted',reason=?,finished=? WHERE id=?",
                (
                    "Local supervisor unavailable; outcome unconfirmed, command not replayed",
                    time.time(),
                    row["id"],
                ),
            )


def audit(kind, **fields):
    LOG.info(canonical({"event": kind, "time": now(), **fields}))


JOB_TABLE = """CREATE TABLE IF NOT EXISTS project_jobs (
 id TEXT PRIMARY KEY, task TEXT REFERENCES tasks(id),
 session TEXT REFERENCES sessions(id),
 key_hash TEXT NOT NULL, signature TEXT NOT NULL, argv TEXT NOT NULL, permissions TEXT NOT NULL,
 state TEXT NOT NULL, created REAL NOT NULL, deadline REAL NOT NULL, started REAL, finished REAL,
 pid INTEGER, identity TEXT, exit_code INTEGER, reason TEXT, cancel INTEGER NOT NULL DEFAULT 0,
 log TEXT NOT NULL DEFAULT '', log_offset INTEGER NOT NULL DEFAULT 0, log_updated REAL,
 summary TEXT, direct_scope TEXT,
 CHECK ((task IS NULL AND session IS NULL AND direct_scope IS NOT NULL)
     OR (task IS NOT NULL AND session IS NOT NULL AND direct_scope IS NULL)),
 UNIQUE(session,key_hash)
)"""
JOB_INDEX = "CREATE INDEX IF NOT EXISTS project_job_state ON project_jobs(state);"
DIRECT_INDEX = (
    "CREATE UNIQUE INDEX IF NOT EXISTS direct_job_key ON project_jobs(key_hash) WHERE task IS NULL;"
)
HELD_JOBS = """
    SELECT j.session, coalesce(t.scope, j.direct_scope) AS scope
    FROM project_jobs j LEFT JOIN tasks t ON j.task=t.id
    WHERE j.state IN ('queued','running')
"""

DDL = f"""
CREATE TABLE IF NOT EXISTS sessions (
 id TEXT PRIMARY KEY, owner TEXT NOT NULL, native TEXT UNIQUE, scope TEXT NOT NULL,
 created TEXT NOT NULL, updated TEXT NOT NULL, last_task TEXT, legacy INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS tasks (
 seq INTEGER PRIMARY KEY, id TEXT UNIQUE NOT NULL, session TEXT NOT NULL REFERENCES sessions(id),
 scope TEXT NOT NULL, prompt TEXT NOT NULL, state TEXT NOT NULL, created TEXT NOT NULL,
 updated TEXT NOT NULL, attempt TEXT, result TEXT, reason TEXT, deadline REAL NOT NULL,
 request TEXT NOT NULL, key_hash TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS queued_tasks ON tasks(state, seq);
CREATE INDEX IF NOT EXISTS session_queue ON tasks(session, state, seq);
CREATE TABLE IF NOT EXISTS task_model_settings (
 task TEXT PRIMARY KEY REFERENCES tasks(id), model TEXT, reasoning_effort TEXT
);
CREATE TABLE IF NOT EXISTS intents (
 owner TEXT NOT NULL, key_hash TEXT NOT NULL, signature TEXT NOT NULL,
 session TEXT NOT NULL REFERENCES sessions(id), task TEXT REFERENCES tasks(id),
 PRIMARY KEY(owner,key_hash)
);
CREATE TABLE IF NOT EXISTS attempts (
 id TEXT PRIMARY KEY, task TEXT UNIQUE NOT NULL REFERENCES tasks(id), started TEXT NOT NULL,
 pid INTEGER, identity TEXT, native_turn TEXT, first_output TEXT, finished TEXT, outcome TEXT
);
CREATE TABLE IF NOT EXISTS events (
 seq INTEGER PRIMARY KEY, task TEXT NOT NULL REFERENCES tasks(id), at TEXT NOT NULL,
 kind TEXT NOT NULL, data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS task_approvals (
 id TEXT PRIMARY KEY, task TEXT NOT NULL REFERENCES tasks(id),
 attempt TEXT NOT NULL REFERENCES attempts(id),
 method TEXT NOT NULL, details TEXT NOT NULL, decision TEXT, content TEXT, options TEXT
);
CREATE INDEX IF NOT EXISTS task_approval_task ON task_approvals(task);
CREATE INDEX IF NOT EXISTS task_events ON events(task,seq);
{JOB_TABLE};
{JOB_INDEX}
{DIRECT_INDEX}
CREATE TABLE IF NOT EXISTS experiments (
 id TEXT PRIMARY KEY, key_hash TEXT NOT NULL UNIQUE, signature TEXT NOT NULL, plan TEXT NOT NULL,
 max_reworks INTEGER NOT NULL, deadline REAL, executor TEXT NOT NULL UNIQUE REFERENCES sessions(id),
 reviewer TEXT NOT NULL UNIQUE REFERENCES sessions(id), state TEXT NOT NULL, reason TEXT,
 executor_model TEXT, reviewer_model TEXT
);
CREATE INDEX IF NOT EXISTS experiment_states ON experiments(state);
CREATE TABLE IF NOT EXISTS experiment_turns (
 seq INTEGER PRIMARY KEY, experiment TEXT NOT NULL REFERENCES experiments(id),
 stage INTEGER NOT NULL, round INTEGER NOT NULL, role TEXT NOT NULL,
 task TEXT NOT NULL UNIQUE REFERENCES tasks(id), review TEXT,
 resume_from TEXT UNIQUE REFERENCES tasks(id), operator_instruction TEXT,
 UNIQUE(experiment,stage,round,role)
);
CREATE TABLE IF NOT EXISTS chrome_experiments (
 experiment TEXT PRIMARY KEY REFERENCES experiments(id), conversation TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS chrome_conversations ON chrome_experiments(conversation);
CREATE TABLE IF NOT EXISTS chrome_handoffs (
 task TEXT PRIMARY KEY REFERENCES tasks(id), experiment TEXT NOT NULL REFERENCES chrome_experiments,
 kind TEXT NOT NULL, receipt TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending',
 lease TEXT, lease_until REAL, may_send INTEGER NOT NULL DEFAULT 0,
 next_poll REAL NOT NULL DEFAULT 0, detail TEXT, submission_hash TEXT, dispatch TEXT
);
CREATE INDEX IF NOT EXISTS chrome_rounds ON chrome_handoffs(experiment);
CREATE TABLE IF NOT EXISTS chrome_notices (
 task TEXT PRIMARY KEY REFERENCES chrome_handoffs(task), token TEXT NOT NULL, retry_at REAL
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS orca_tasks (
 task TEXT PRIMARY KEY REFERENCES tasks(id), receipt TEXT NOT NULL,
 attached INTEGER NOT NULL DEFAULT 0, completion TEXT, output TEXT, snapshot TEXT
);
CREATE TABLE IF NOT EXISTS orca_messages (
 task TEXT NOT NULL REFERENCES orca_tasks(task), message TEXT NOT NULL,
 PRIMARY KEY(task,message)
);
"""


class TaskStore:
    def __init__(self, path: Path, legacy: Path | None = None, redact=None):
        self.path = path
        self.legacy = legacy
        self.redact = redact or HistoryText(()).redact
        self.ready = False

    def setup(self):
        if self.ready:
            return
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        with self.transaction() as db:
            db.executescript(DDL)
        with self.transaction() as db:
            columns = db.execute("PRAGMA table_info(task_approvals)")
            if "options" not in {r["name"] for r in columns}:
                db.execute("ALTER TABLE task_approvals ADD COLUMN options TEXT")
            columns = [r["name"] for r in db.execute("PRAGMA table_info(project_jobs)")]
            if "direct_scope" not in columns:
                # Old jobs have NOT NULL parent references. Rebuild atomically, preserving
                # every existing receipt, including installations predating summary.
                db.execute("ALTER TABLE project_jobs RENAME TO previous_jobs")
                db.execute(JOB_TABLE)
                fields = ",".join(columns)
                db.execute(f"INSERT INTO project_jobs({fields}) SELECT {fields} FROM previous_jobs")
                db.execute("DROP TABLE previous_jobs")
                db.execute(JOB_INDEX)
                db.execute(DIRECT_INDEX)
            columns = {r["name"] for r in db.execute("PRAGMA table_info(experiments)")}
            for column in ("executor_model", "reviewer_model"):
                if column not in columns:
                    db.execute(f"ALTER TABLE experiments ADD COLUMN {column} TEXT")
            columns = {r["name"] for r in db.execute("PRAGMA table_info(chrome_handoffs)")}
            if "submission_hash" not in columns:
                db.execute("ALTER TABLE chrome_handoffs ADD COLUMN submission_hash TEXT")
            if "dispatch" not in columns:
                db.execute("ALTER TABLE chrome_handoffs ADD COLUMN dispatch TEXT")
                # Retire old browser work without replaying an executor or launching an
                # unconfirmed first task. Completed turns and their evidence stay in the ledger.
                db.execute(
                    "UPDATE experiments SET state='paused',reason=? WHERE state='active' AND id IN "
                    "(SELECT experiment FROM chrome_handoffs WHERE kind='bind' AND state!='done')",
                    ("原网页绑定尚未确认；可指定第一条任务后恢复",),
                )
                obsolete = db.execute(
                    "SELECT h.task FROM chrome_handoffs h JOIN tasks t ON t.id=h.task "
                    "WHERE t.state='queued' AND (h.kind='review' OR "
                    "(h.kind='bind' AND h.state!='done'))"
                ).fetchall()
                for row in obsolete:
                    self.finish(
                        db,
                        self.task(db, row["task"]),
                        "cancelled",
                        reason="Replaced by ChatGPT-directed dispatch",
                    )
                db.execute(
                    "DELETE FROM chrome_notices WHERE task IN "
                    "(SELECT task FROM chrome_handoffs WHERE kind IN ('bind','review'))"
                )
                db.execute("DELETE FROM chrome_handoffs WHERE kind IN ('bind','review')")
            if not db.execute("SELECT 1 FROM meta WHERE key='legacy-v1'").fetchone():
                if self.legacy and self.legacy.exists():
                    for r in CodexSessionStore(self.legacy).list():
                        scope = {
                            "cwd": r.cwd,
                            "permission_level": "read_only",
                            "sandbox_mode": "read_only",
                            "target_paths": [],
                        }
                        try:
                            native = str(UUID(r.codex_session_id)) if r.codex_session_id else None
                        except ValueError:
                            native = None
                        if (
                            native
                            and db.execute(
                                "SELECT 1 FROM sessions WHERE native=?", (native,)
                            ).fetchone()
                        ):
                            native = None
                        db.execute(
                            "INSERT INTO sessions(id,owner,native,scope,created,updated,legacy) "
                            "VALUES(?,?,?,?,?,?,1)",
                            (
                                r.bridge_session_id,
                                DEFAULT_OWNER,
                                native,
                                canonical(scope),
                                r.created_at,
                                r.updated_at,
                            ),
                        )
                        tid = str(uuid4())
                        outcome = "succeeded" if r.last_returncode == 0 else "failed"
                        db.execute(
                            """INSERT INTO tasks(id,session,scope,prompt,state,
                                      created,updated,deadline,request,key_hash,result,reason)
                            VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (
                                tid,
                                r.bridge_session_id,
                                canonical(scope),
                                r.last_prompt,
                                outcome,
                                r.created_at,
                                r.updated_at,
                                0,
                                "legacy",
                                "legacy",
                                self.redact(r.last_final_message),
                                None if outcome == "succeeded" else "Imported legacy return code",
                            ),
                        )
                        db.execute(
                            "UPDATE sessions SET last_task=? WHERE id=?", (tid, r.bridge_session_id)
                        )
                        self.event(db, self.task(db, tid), "legacy_imported")
                db.execute("INSERT INTO meta VALUES('legacy-v1')")
        self.ready = True

    @contextmanager
    def transaction(self, write=True):
        db = sqlite3.connect(self.path, isolation_level=None, timeout=3)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
        finally:
            db.close()

    def session(self, db, identifier, owner):
        if identifier == "latest":
            row = db.execute(
                "SELECT * FROM sessions WHERE owner=? "
                "AND coalesce(json_extract(scope,'$.backend'),'codex')='codex' "
                "AND NOT EXISTS (SELECT 1 FROM experiments WHERE executor=sessions.id "
                "OR reviewer=sessions.id) "
                "ORDER BY updated DESC,rowid DESC LIMIT 1",
                (owner,),
            ).fetchone()
        else:
            row = db.execute(
                "SELECT * FROM sessions WHERE owner=? AND (id=? OR native=?)",
                (owner, identifier, identifier),
            ).fetchone()
        if not row:
            raise TaskError("Session unavailable")
        return dict(row)

    def task(self, db, identifier, owner=DEFAULT_OWNER):
        row = db.execute(
            """SELECT t.id,t.seq,t.session,t.scope,t.state,t.created,t.updated,t.deadline,
                      t.attempt,t.reason,t.request,t.key_hash,s.native,s.owner,s.legacy,
                      m.model AS requested_model,m.reasoning_effort AS requested_reasoning_effort
                 FROM tasks t JOIN sessions s ON t.session=s.id
                 LEFT JOIN task_model_settings m ON m.task=t.id
                           WHERE t.id=? AND s.owner=?""",
            (identifier, owner),
        ).fetchone()
        if not row:
            raise TaskError("Task unavailable")
        return dict(row)

    def session_view(self, db, s):
        scope = json.loads(s["scope"])
        return {
            "bridge_session_id": s["id"],
            "codex_session_id": s["native"],
            **scope,
            "created_at": s["created"],
            "updated_at": s["updated"],
            "last_task_id": s["last_task"],
            "status": "open",
            "imported_legacy": s["legacy"] == 1,
            "imported_history": s["legacy"] == 2,
        }

    def view(self, db, t):
        a = db.execute("SELECT * FROM attempts WHERE id=?", (t["attempt"],)).fetchone()
        scope = json.loads(t["scope"])
        orca = {}
        if scope.get("backend") == "orca":
            row = db.execute(
                "SELECT receipt,completion,output IS NOT NULL AS has_output,"
                "snapshot IS NOT NULL AS has_snapshot FROM orca_tasks WHERE task=?",
                (t["id"],),
            ).fetchone()
            scope["sandbox_mode"] = None
            orca = {
                "permission_enforced_by": "orca",
                "orca": json.loads(row["receipt"]) if row else None,
                "worker_result": json.loads(row["completion"])
                if row and row["completion"]
                else None,
                "output_available": bool(row and row["has_output"]),
                "snapshot_available": bool(row and row["has_snapshot"]),
            }
            activity = db.execute(
                "SELECT at,data FROM events WHERE task=? AND kind='orca_liveness' "
                "ORDER BY seq DESC LIMIT 1",
                (t["id"],),
            ).fetchone()
            if activity:
                orca["worker_liveness"] = json.loads(activity["data"])["status"]
                orca["worker_liveness_at"] = activity["at"]
        return {
            "task_id": t["id"],
            "bridge_session_id": t["session"],
            "codex_session_id": t["native"],
            "pending_approvals": [
                {"approval_id": row["id"], "method": row["method"], "summary": row["summary"]}
                for row in db.execute(
                    "SELECT id,method,substr(details,1,2000) AS summary FROM task_approvals "
                    "WHERE task=? AND decision IS NULL",
                    (t["id"],),
                )
            ]
            if t["state"] == "running"
            else [],
            "project_job_ids": [
                r[0]
                for r in db.execute(
                    "SELECT id FROM project_jobs WHERE task=? ORDER BY created", (t["id"],)
                )
            ],
            "requested_model": t["requested_model"],
            "requested_reasoning_effort": t["requested_reasoning_effort"],
            "attempt_id": t["attempt"],
            "status": t["state"],
            "created_at": t["created"],
            "updated_at": t["updated"],
            "started_at": a["started"] if a else None,
            "first_output_at": a["first_output"] if a else None,
            "finished_at": a["finished"] if a else t["updated"] if t["state"] in TERMINAL else None,
            "codex_turn_id": a["native_turn"] if a else None,
            "error": t["reason"],
            **scope,
            **orca,
        }

    def event(self, db, t, kind, data=None):
        when = now()
        db.execute(
            "INSERT INTO events(task,at,kind,data) VALUES(?,?,?,?)",
            (t["id"], when, kind, canonical(data or {})),
        )
        if kind in {"message", "tool", "worker_output"}:
            db.execute(
                "UPDATE attempts SET first_output=coalesce(first_output,?) WHERE id=?",
                (when, t["attempt"]),
            )
        # Log correlation and event class only. Output, prompt and credentials stay out of logs.
        audit(
            kind,
            task_id=t["id"],
            bridge_session_id=t["session"],
            attempt_id=t["attempt"],
            request_id=t["request"],
            key_hash=t["key_hash"],
            codex_session_id=t.get("native"),
        )

    def register(
        self,
        *,
        owner,
        key,
        request_id,
        raw,
        existing,
        scope_for,
        check,
        check_record,
        prompt,
        deadline,
        native=None,
        db=None,
    ):
        self.setup()
        sig = digest(canonical(raw))
        # Keyless legacy requests alias one durable intent. A fresh explicit key can repeat it.
        kh = digest("key:" + key) if key else digest("legacy-intent:" + sig)
        with self.transaction() if db is None else nullcontext(db) as db:
            old = db.execute(
                "SELECT * FROM intents WHERE owner=? AND key_hash=?", (owner, kh)
            ).fetchone()
            if old:
                if old["signature"] != sig:
                    raise TaskError("Idempotency key conflicts with different parameters")
                s = self.session(db, old["session"], owner)
                check_record(s, inspect=True)
                if old["task"]:
                    t = self.task(db, old["task"], owner)
                    check_record(t, inspect=True)
                    result = self.view(db, t)
                else:
                    result = self.session_view(db, s)
                audit(
                    "submission_reused",
                    request_id=request_id,
                    key_hash=kh,
                    task_id=old["task"],
                    bridge_session_id=s["id"],
                )
                return result
            s = self.session(db, existing, owner) if existing else None
            if s:
                check_record(s, inspect=True)
            scope = scope_for(json.loads(s["scope"]) if s else None)
            check(scope)
            when = now()
            sid = s["id"] if s else str(uuid4())
            if not s:
                if native:
                    found = db.execute(
                        "SELECT id FROM sessions WHERE native=?", (native,)
                    ).fetchone()
                    if found:
                        raise TaskError(
                            "Native session already registered; query session status by native ID"
                        )
                db.execute(
                    """INSERT INTO sessions(id,owner,native,scope,created,updated,legacy)
                       VALUES(?,?,?,?,?,?,?)""",
                    (sid, owner, native, canonical(scope), when, when, 2 if native else 0),
                )
            tid = None
            if prompt is not None:
                tid = str(uuid4())
                db.execute(
                    """INSERT INTO tasks(id,session,scope,prompt,state,
                              created,updated,deadline,request,key_hash)
                              VALUES(?,?,?,?,'queued',?,?,?,?,?)""",
                    (tid, sid, canonical(scope), prompt, when, when, deadline, request_id, kh),
                )
                if "model" in raw or "reasoning_effort" in raw:
                    db.execute(
                        "INSERT INTO task_model_settings (task,model,reasoning_effort) "
                        "VALUES(?,?,?)",
                        (tid, raw.get("model"), raw.get("reasoning_effort")),
                    )
                db.execute("UPDATE sessions SET last_task=?,updated=? WHERE id=?", (tid, when, sid))
                t = self.task(db, tid, owner)
                self.event(db, t, "accepted")
                self.event(db, t, "queued")
            db.execute("INSERT INTO intents VALUES(?,?,?,?,?)", (owner, kh, sig, sid, tid))
            return self.view(db, t) if tid else self.session_view(db, self.session(db, sid, owner))

    def claim(self, cap=2):
        with self.transaction() as db:
            active = [
                dict(r)
                for r in db.execute(
                    "SELECT id,session,scope,state FROM tasks WHERE state IN "
                    "('starting','running','cancelling','interrupted')"
                )
            ]
            if sum(a["state"] != "interrupted" for a in active) >= cap:
                return None
            # The independently supervised command retains the original writer lock.
            reconcile_jobs(db)
            held = list(db.execute(HELD_JOBS))
            waiting = []
            for candidate in db.execute(
                """SELECT q.id,q.session,q.scope,q.state,x.role,e.deadline AS experiment_deadline
                   FROM tasks q LEFT JOIN experiment_turns x ON x.task=q.id
                   LEFT JOIN experiments e ON e.id=x.experiment WHERE q.state='queued'
                   AND NOT EXISTS (SELECT 1 FROM tasks earlier WHERE earlier.session=q.session
                   AND earlier.state='queued' AND earlier.seq<q.seq) ORDER BY q.seq"""
            ):
                row = dict(candidate)
                if row["experiment_deadline"] is not None:
                    remaining = row["experiment_deadline"] - time.time()
                    if remaining <= 0:
                        self.finish(
                            db,
                            self.task(db, row["id"]),
                            "cancelled",
                            reason="Experiment deadline reached",
                        )
                        continue
                if any(conflicts(row, other) for other in [*active, *held, *waiting]):
                    waiting.append(row)
                    continue
                if json.loads(row["scope"]).get("backend") == "orca" and any(
                    a["state"] != "interrupted" and json.loads(a["scope"]).get("backend") == "orca"
                    for a in active
                ):
                    continue
                aid = str(uuid4())
                when = now()
                db.execute(
                    "UPDATE tasks SET state='starting',attempt=?,updated=? WHERE id=?",
                    (aid, when, row["id"]),
                )
                db.execute(
                    "INSERT INTO attempts(id,task,started) VALUES(?,?,?)", (aid, row["id"], when)
                )
                t = self.task(db, row["id"])
                t["experiment_role"] = row["role"]
                if row["experiment_deadline"] is not None:
                    t["deadline"] = min(t["deadline"], remaining)
                t["prompt"] = db.execute(
                    "SELECT prompt FROM tasks WHERE id=?", (t["id"],)
                ).fetchone()[0]
                t["missing_context"] = (
                    not t["native"]
                    and db.execute(
                        "SELECT 1 FROM tasks WHERE session=? AND seq<? AND attempt IS NOT "
                        "NULL LIMIT 1",
                        (t["session"], t["seq"]),
                    ).fetchone()
                    is not None
                )
                if t["legacy"] == 1 and not t["native"]:
                    t["missing_context"] = True
                self.event(db, t, "starting")
                return t
        return None

    def finish(self, db, t, state, *, reason=None, result=None):
        if t["state"] in TERMINAL and t["state"] != "interrupted":
            return
        db.execute("DELETE FROM task_approvals WHERE task=?", (t["id"],))
        if t["attempt"]:
            pending = {}
            for event in db.execute(
                "SELECT kind,data FROM events WHERE task=? AND kind IN "
                "('review_started','review_completed') ORDER BY seq",
                (t["id"],),
            ):
                data = json.loads(event["data"])
                if event["kind"] == "review_started":
                    pending[data["review_id"]] = data
                else:
                    pending.pop(data["review_id"], None)
            for rid in pending:
                status = (
                    "timedOut"
                    if reason == "Task execution deadline exceeded"
                    else "aborted"
                    if state in {"cancelled", "interrupted"}
                    else "failed"
                )
                self.event(
                    db,
                    t,
                    "review_completed",
                    {
                        "review_id": rid,
                        "status": status,
                        "decision_source": "bridge",
                        "failure_stage": "review",
                        "task_status": state,
                    },
                )
        when = now()
        db.execute(
            "UPDATE tasks SET state=?,updated=?,reason=?,result=? WHERE id=?",
            (state, when, reason, result, t["id"]),
        )
        db.execute(
            "UPDATE attempts SET finished=?,outcome=? WHERE id=?", (when, state, t["attempt"])
        )
        db.execute("UPDATE sessions SET updated=? WHERE id=?", (when, t["session"]))
        self.event(db, t, state, {"reason": reason} if reason else {})

    def recover(self, *, resume_orca=False):
        resumed = []
        with self.transaction() as db:
            ids = [
                r[0]
                for r in db.execute(
                    "SELECT id FROM tasks WHERE state IN ('starting','running','cancelling')"
                )
            ]
            for tid in ids:
                t = self.task(db, tid)
                if (
                    resume_orca
                    and db.execute(
                        "SELECT 1 FROM orca_tasks WHERE task=? AND attached=1", (tid,)
                    ).fetchone()
                ):
                    self.event(db, t, "orca_monitor_resumed")
                    resumed.append(t)
                    continue
                self.finish(
                    db,
                    t,
                    "interrupted",
                    reason="Previous worker stopped without a durable outcome; review "
                    "attempt before releasing its lock",
                )
        return resumed if resume_orca else len(ids)


def conflicts(left, right):
    if left["session"] is not None and left["session"] == right["session"]:
        return True
    a, b = (json.loads(t["scope"]) for t in (left, right))
    if a["permission_level"] == b["permission_level"] == "read_only":
        return False
    x, y = Path(a["cwd"]), Path(b["cwd"])
    return x.is_relative_to(y) or y.is_relative_to(x)
