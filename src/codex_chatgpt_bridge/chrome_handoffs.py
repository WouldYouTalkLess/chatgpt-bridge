"""Durable handoffs between one ChatGPT conversation and the experiment ledger."""

import re
import time
from uuid import uuid4

from .chrome_events import signal_change
from .task_store import TaskError

UUID = r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
CONVERSATION = re.compile(rf"https://chatgpt\.com/(?:g/[a-zA-Z0-9_-]+/)?c/({UUID})/?")
LEASE_SECONDS = 240
NOTICE_RETRY_SECONDS = 60


def notification_message(packet):
    marker = "BRIDGE-TASK " + packet["handoff_id"]
    return (
        f"{marker}\n实验 {packet['experiment_id']} 的任务 {packet['handoff_id']} 已结束。"
        "调用 experiment_status 核对 current_task_id；若已切换任务，请勿重复派单。"
        "用 codex_task_result 读取本轮结果，按需用 project_job_result、project_job_logs "
        "和授权的文件读取工具核查产物。根据用户的目标和证据直接决定下一步。"
        f"调用 experiment_dispatch，传 experiment_id={packet['experiment_id']}、"
        f"after_task_id={packet['handoff_id']}、receipt={packet['receipt']} 和 conclusion。"
        "继续时传 action=continue 和具体 next_task，按下一轮任务难度选择服务器 Codex 的 "
        "model 和 reasoning_effort，仅对该轮生效。省略时使用配置的默认值。需要用户决定时传 pause；"
        "目标已达成时传 complete。重试请使用相同参数。"
    )


def conversation(url):
    match = CONVERSATION.fullmatch(url or "")
    if not match:
        raise TaskError("Supply an https://chatgpt.com conversation URL ending in /c/<UUID>")
    return url.rstrip("/")


def binding(db, eid):
    return db.execute(
        "SELECT conversation FROM chrome_experiments WHERE experiment=?", (eid,)
    ).fetchone()


def completed(db, eid, task):
    if not db.execute("SELECT 1 FROM chrome_handoffs WHERE task=?", (task,)).fetchone():
        db.execute(
            "INSERT INTO chrome_handoffs(experiment,task,kind,receipt) VALUES(?,?,'completion',?)",
            (eid, task, uuid4().hex),
        )
        signal_change(db)


def describe(db, view, task):
    row = db.execute("SELECT * FROM chrome_handoffs WHERE task=?", (task,)).fetchone()
    if not row or row["state"] == "done" or view["status"] != "active":
        return
    view["phase"] = {
        "pending": "chrome_send",
        "uncertain": "chrome_uncertain",
        "sent": "chrome_dispatch",
    }[row["state"]]
    view["chrome_detail"] = row["detail"]
    view["handoff_id"] = task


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
               JOIN experiment_turns x ON x.task=h.task
               WHERE b.conversation=? AND e.state='active' AND h.state!='done'
               AND h.kind='completion'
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
        if row["state"] == "sent" and operation in {"notify", "poll", "take-notice"}:
            # Keep the conversation reserved while the web tool call is outstanding.
            if operation == "notify" and row["deadline"] is not None:
                return {"action": "idle", "wake_at": row["deadline"]}
            return {"action": "idle"}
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
                "receipt": row["receipt"],
                "kind": row["kind"],
                "stage": row["stage"],
                "round": row["round"],
            }
            return {
                "action": "send" if send else "observe",
                "lease": token,
                "packet": packet,
                "message": notification_message(packet),
            }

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
        delay = 0
        detail = None
        if status == "sent":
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
            (state, now + delay if delay else 0, detail, tid),
        )
        signal_change(db)
        return {"action": state, "experiment_id": eid}
