"""Relay a native Codex request to the human who controls the Bridge installation."""

import asyncio
import json
from uuid import uuid4

from .task_store import TaskError, canonical

METHODS = {
    "item/commandExecution/requestApproval": "command",
    "item/fileChange/requestApproval": "file_change",
    "item/permissions/requestApproval": "permissions",
    "mcpServer/elicitation/request": "mcp",
}


def decision_options(method, params):
    choices = params.get("availableDecisions")
    return {
        "allow": choices is None or "accept" in choices,
        "deny": choices is None or "decline" in choices or "cancel" in choices,
        "form": method == "mcpServer/elicitation/request" and params.get("mode") == "form",
    }


def displayed_request(row):
    if row["options"]:
        options = json.loads(row["options"])
    else:
        try:
            params = json.loads(row["details"])
        except ValueError:
            params = {}
        options = decision_options(row["method"], params)
    return {"id": row["id"], "type": METHODS[row["method"]], "details": row["details"], **options}


def response(method, params, accepted, content=None):
    if method == "item/permissions/requestApproval":
        return {"permissions": params["permissions"] if accepted else {}, "scope": "turn"}
    if method == "mcpServer/elicitation/request":
        return {"action": "accept" if accepted else "decline", "content": content}
    choices = params.get("availableDecisions")
    decision = "accept" if accepted else "decline"
    if choices is not None and decision not in choices:
        if not accepted and "cancel" in choices:
            return {"decision": "cancel"}
        raise TaskError("Codex did not offer this one-time decision")
    return {"decision": decision}


async def wait_for_human(sink, method, params, changes=None):
    store, task = sink.store, sink.task
    request = str(uuid4())
    details = {k: v for k, v in params.items() if k not in {"threadId", "turnId", "startedAtMs"}}
    if changes is not None:
        details["changes"] = changes
    # Only render redacted text in the CLI and public events. Use the original
    # in-memory request to construct the exact native response.
    detail_text = sink.redact(json.dumps(details, ensure_ascii=False, indent=2))
    with store.transaction() as db:
        current = store.task(db, task["id"])
        if current["state"] != "running" or current["attempt"] != task["attempt"]:
            raise TaskError("Approval attempt is no longer running")
        db.execute(
            "INSERT INTO task_approvals(id,task,attempt,method,details,options) "
            "VALUES(?,?,?,?,?,?)",
            (
                request,
                task["id"],
                task["attempt"],
                method,
                detail_text,
                canonical(decision_options(method, params)),
            ),
        )
        store.event(
            db,
            task,
            "human_approval_required",
            {
                "approval_id": request,
                "type": METHODS[method],
                "summary": detail_text[:2000],
            },
        )
    try:
        while True:
            with store.transaction(False) as db:
                row = db.execute(
                    "SELECT decision,content FROM task_approvals WHERE id=?", (request,)
                ).fetchone()
            if row is None:
                raise TaskError("Approval expired")
            if row["decision"]:
                return response(
                    method,
                    params,
                    row["decision"] == "allow",
                    json.loads(row["content"]) if row["content"] else None,
                )
            await asyncio.sleep(0.25)
    finally:
        with store.transaction() as db:
            db.execute("DELETE FROM task_approvals WHERE id=?", (request,))


def pending(store, request):
    with store.transaction(False) as db:
        row = db.execute(
            "SELECT a.* FROM task_approvals a JOIN tasks t ON a.task=t.id AND a.attempt=t.attempt "
            "WHERE a.id=? AND a.decision IS NULL AND t.state='running'",
            (request,),
        ).fetchone()
        if row is None:
            raise TaskError("Approval expired or already answered")
        return dict(row)


def decide(store, request, decision, *, content=None):
    with store.transaction() as db:
        row = db.execute("SELECT task FROM task_approvals WHERE id=?", (request,)).fetchone()
        if row is None:
            raise TaskError("Approval expired or already answered")
        record_decision(store, db, store.task(db, row["task"]), request, decision, content=content)


def record_decision(store, db, task, request, decision, *, content=None):
    """The CLI and card serialize answers against the same running attempt."""
    if decision not in {"allow", "deny"}:
        raise TaskError("Choose allow or deny")
    if task["state"] != "running":
        raise TaskError("Approval is no longer attached to a running task")
    row = db.execute(
        "SELECT id,method,details,options FROM task_approvals WHERE id=? AND task=? AND attempt=? "
        "AND decision IS NULL",
        (request, task["id"], task["attempt"]),
    ).fetchone()
    if row is None:
        raise TaskError("Approval expired or already answered")
    if not displayed_request(row)[decision]:
        raise TaskError("Codex did not offer this one-time decision")
    updated = db.execute(
        "UPDATE task_approvals SET decision=?,content=? WHERE id=? AND task=? AND attempt=? "
        "AND decision IS NULL",
        (
            decision,
            canonical(content) if content is not None else None,
            request,
            task["id"],
            task["attempt"],
        ),
    )
    if updated.rowcount != 1:
        raise TaskError("Approval expired or already answered")
    store.event(db, task, "human_approval_decided", {"approval_id": request, "decision": decision})
