"""Durable handoffs between one ChatGPT conversation and the experiment ledger."""

import json
import re
import time
from uuid import uuid4

from .chrome_events import signal_change
from .task_store import TaskError

UUID = r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
CONVERSATION = re.compile(rf"https://chatgpt\.com/(?:g/[a-zA-Z0-9_-]+/)?c/({UUID})/?")
LEASE_SECONDS = 240
NOTICE_RETRY_SECONDS = 60


def conversation(url):
    match = CONVERSATION.fullmatch(url or "")
    if not match:
        raise TaskError("Supply an https://chatgpt.com conversation URL ending in /c/<UUID>")
    return url.rstrip("/")


def binding(db, eid):
    return db.execute(
        "SELECT conversation FROM chrome_experiments WHERE experiment=?", (eid,)
    ).fetchone()


def create(db, eid, task, kind):
    db.execute(
        "INSERT INTO chrome_handoffs(experiment,task,kind,receipt) VALUES(?,?,?,?)",
        (eid, task, kind, str(uuid4())),
    )
    signal_change(db)


def describe(db, view, task, include_receipt):
    row = db.execute("SELECT * FROM chrome_handoffs WHERE task=?", (task,)).fetchone()
    if not row or row["state"] == "done" or view["status"] != "active":
        return
    view["phase"] = {
        "pending": "chrome_send",
        "uncertain": "chrome_uncertain",
        "sent": "chrome_reply",
    }[row["state"]]
    if row["kind"] == "bind" and row["state"] == "pending":
        view["phase"] = "chrome_binding"
    view["chrome_detail"] = row["detail"]
    view["handoff_id"] = task
    if include_receipt:
        # Only experiment_status returns this value. The browser transport never supplies it.
        view["web_receipt"] = row["receipt"]


def exchange(
    flows,
    url,
    operation="poll",
    *,
    experiment_id=None,
    task=None,
    lease=None,
    outcome=None,
    token=None,
):
    """Local/SSH operator channel. Browser I/O always runs outside the transaction."""
    url = conversation(url)
    store = flows.store
    store.setup()
    with store.transaction() as db:
        now = time.time()
        if experiment_id:
            exp = flows.get(db, experiment_id)
            target = binding(db, experiment_id)
            if not target or target["conversation"] != url:
                raise TaskError("Experiment belongs to a different conversation or review backend")
            if exp["state"] != "active" and operation in {"poll", "notify", "take-notice"}:
                return {"action": "finished", "status": exp["state"]}
        row = db.execute(
            """SELECT h.*,x.stage,x.round,e.deadline,n.token,n.retry_at FROM chrome_handoffs h
               LEFT JOIN chrome_notices n ON n.task=h.task
               JOIN chrome_experiments b ON b.experiment=h.experiment
               JOIN experiments e ON e.id=b.experiment
               JOIN experiment_turns x ON x.task=h.task JOIN tasks t ON t.id=h.task
               WHERE b.conversation=? AND e.state='active' AND h.state!='done'
               AND t.state='queued'
               AND (e.deadline IS NULL OR e.deadline>?)
               ORDER BY x.seq LIMIT 1""",
            (url, now),
        ).fetchone()
        # A conversation can only receive one question at a time, including scoped relays.
        if row is None or (experiment_id and row["experiment"] != experiment_id):
            if operation == "notify" and row is not None and row["deadline"]:
                return {"action": "idle", "wake_at": row["deadline"]}
            return {"action": "idle"}
        eid, tid = row["experiment"], row["task"]
        flows.get(db, eid)
        if operation == "ack-notice":
            if task != tid or not token or token != row["token"]:
                return {"action": "stale"}
            db.execute("UPDATE chrome_notices SET retry_at=NULL WHERE task=?", (tid,))
            return {"action": "queued"}
        if operation == "notify":
            due = max(row["lease_until"] or 0, row["next_poll"], row["retry_at"] or 0)
            queued = row["token"] and row["retry_at"] is None
            if queued or due > now:
                timers = [v for v in (row["deadline"], None if queued else due) if v is not None]
                return {"action": "idle", "wake_at": min(timers, default=None)}
            token = str(uuid4())
            db.execute(
                "INSERT OR REPLACE INTO chrome_notices(task,token,retry_at) VALUES(?,?,?)",
                (tid, token, now + NOTICE_RETRY_SECONDS),
            )
            return {"action": "notice", "task": tid, "token": token, "experiment_id": eid}
        if operation in {"poll", "take-notice"}:
            if operation == "take-notice" and (task != tid or not token or token != row["token"]):
                return {"action": "stale"}
            if max(row["lease_until"] or 0, row["next_poll"]) > now:
                return {"action": "idle"}
            db.execute("DELETE FROM chrome_notices WHERE task=?", (tid,))
            token = str(uuid4())
            send = row["state"] == "pending"
            db.execute(
                "UPDATE chrome_handoffs SET lease=?,lease_until=?,may_send=?,"
                "state=CASE WHEN state='pending' THEN 'uncertain' ELSE state END WHERE task=?",
                (token, now + LEASE_SECONDS, int(send), tid),
            )
            signal_change(db)
            packet = {
                "experiment_id": eid,
                "handoff_id": tid,
                "kind": row["kind"],
                "stage": row["stage"],
                "round": row["round"],
            }
            if row["kind"] == "review":
                executor = db.execute(
                    "SELECT task FROM experiment_turns WHERE experiment=? AND stage=? "
                    "AND round=? AND role='executor'",
                    (eid, row["stage"], row["round"]),
                ).fetchone()[0]
                packet["executor_task_id"] = executor
                packet["job_ids"] = [
                    j[0]
                    for j in db.execute(
                        "SELECT id FROM project_jobs WHERE task=? ORDER BY created,id", (executor,)
                    )
                ]
            return {"action": "send" if send else "observe", "lease": token, "packet": packet}

        if task != tid:
            return {"action": "stale"}
        if operation == "retry-unsent":
            if row["state"] != "uncertain" or (row["lease_until"] or 0) > now:
                raise TaskError("Only an unconfirmed handoff without a live sender can be retried")
            db.execute(
                "UPDATE chrome_handoffs SET state='pending',next_poll=0,detail=NULL,"
                "lease=NULL,lease_until=NULL WHERE task=?",
                (tid,),
            )
            db.execute("DELETE FROM chrome_notices WHERE task=?", (tid,))
            signal_change(db)
            return {"action": "retry"}
        if operation != "report" or not lease or lease != row["lease"] or row["lease_until"] <= now:
            return {"action": "stale"}
        state = row["state"]
        status = outcome["status"]
        delay = 30
        detail = None
        if status == "reply":
            from .experiments import Review

            reply = outcome.get("reply")
            if (
                isinstance(reply, dict)
                and reply.get("handoff_id") == tid
                and (reply.get("receipt") == row["receipt"])
            ):
                if row["kind"] == "review":
                    try:
                        review = Review.model_validate(reply.get("review"))
                    except ValueError:
                        raise TaskError("Web reply has an invalid review") from None
                    text = {k: store.redact(v) for k, v in review.model_dump().items()}
                    store.finish(db, store.task(db, tid), "succeeded", result=json.dumps(text))
                elif reply.get("review") is not None:
                    raise TaskError("Binding reply must contain a null review")
                state = "done"
                store.event(db, store.task(db, tid), "chrome_handoff_completed")
            else:
                state = "sent"
                detail = "网页答复与本轮回执不符，等待原对话给出匹配答复"
        elif status == "sent":
            state = "sent"
        elif status == "unavailable_before_send" and state == "uncertain" and row["may_send"]:
            # The driver explicitly observed that it did not attempt submission.
            state, delay = "pending", 90
            detail = "Chrome 或指定对话暂不可用，将自动重试"
        elif status in {"unavailable_before_send", "unavailable", "missing"}:
            delay = 90
            detail = (
                "发送结果待核对，恢复后只读取原对话；确认未送达后可手动重试"
                if state == "uncertain"
                else "等待 Chrome 重新连接原对话"
            )
        else:
            raise TaskError("Unknown Chrome handoff outcome")
        db.execute(
            "UPDATE chrome_handoffs SET state=?,lease=NULL,lease_until=NULL,"
            "next_poll=?,detail=? WHERE task=?",
            (state, now + delay, detail, tid),
        )
        signal_change(db)
        return {"action": state, "experiment_id": eid}
