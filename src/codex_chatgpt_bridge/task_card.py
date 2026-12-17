"""ChatGPT component for viewing one delegation and answering its native requests."""

import hmac
from importlib.resources import files
from typing import Literal

from pydantic import Field, ValidationError

from . import task_approvals
from .project_jobs import ACTIVE, receipt
from .task_store import TERMINAL, TaskError, reconcile_jobs
from .task_tools import ID, Inputs

PREVIOUS_URI = "ui://bridge/experiment-status-v6.html"
URI = "ui://bridge/experiment-status-v7.html"
MIME = "text/html;profile=mcp-app"
RESOURCE = {"uri": URI, "name": "实验状态", "mimeType": MIME}
ATTACHED_TO = {
    "experiment_start",
    "experiment_resume",
    "experiment_status",
    "experiment_stop",
    "codex_delegate",
    "codex_task_run",
    "codex_task_submit",
    "codex_session_start",
    "codex_session_continue",
    "codex_task_status",
}


class Refresh(Inputs):
    task_id: ID
    card_key: str = Field(pattern="^[a-f0-9]{64}$")


class Decide(Refresh):
    approval_id: ID
    decision: Literal["allow", "deny"]
    content: dict | None = None


class WorkflowCard(Inputs):
    experiment_id: ID
    card_key: str = Field(pattern="^[a-f0-9]{64}$")


class WorkflowDecision(WorkflowCard):
    approval_id: ID
    decision: Literal["allow", "deny"]
    content: dict | None = None


TOOLS = {
    "experiment_card_refresh": (Refresh, "Refresh this experiment card"),
    "experiment_card_decide": (Decide, "Answer the displayed one-time Codex request"),
    "workflow_card_refresh": (WorkflowCard, "Refresh this staged experiment"),
    "workflow_card_decide": (WorkflowDecision, "Answer this experiment's displayed Codex request"),
    "workflow_card_stop": (WorkflowCard, "Stop subsequent rounds of this experiment"),
}


def resource(uri=URI):
    html = files(__package__).joinpath("experiment_status.html").read_text(encoding="utf-8")
    return {**RESOURCE, "uri": uri, "text": html, "_meta": {"ui": {"prefersBorder": True}}}


def key(gateway, task_id):
    # Only the component receives this task-scoped capability, through result _meta.
    return hmac.digest(
        gateway.config.auth_token.encode(), ("experiment-card-v1/" + task_id).encode(), "sha256"
    ).hex()


def definitions():
    return [
        {
            "name": name,
            "title": title,
            "description": title,
            "inputSchema": schema.model_json_schema(),
            "annotations": {
                "readOnlyHint": name.endswith("_refresh"),
                "destructiveHint": not name.endswith("_refresh"),
                "openWorldHint": name.endswith("_decide"),
            },
            "_meta": {
                "ui": {"visibility": ["app"]},
                "openai/visibility": "private",
                "openai/widgetAccessible": True,
            },
        }
        for name, (schema, title) in TOOLS.items()
    ]


def call(gateway, name, arguments):
    try:
        args = TOOLS[name][0].model_validate(arguments)
    except ValidationError:
        raise ValueError("Invalid experiment card arguments") from None
    bound = "workflow/" + args.experiment_id if isinstance(args, WorkflowCard) else args.task_id
    if not hmac.compare_digest(key(gateway, bound), args.card_key):
        raise TaskError("This card is not authorized for the task")
    store = gateway.task_store
    store.setup()
    with store.transaction() as db:
        if isinstance(args, WorkflowCard):
            flows = gateway.experiments
            exp = flows.get(db, args.experiment_id)
            if name == "workflow_card_stop":
                flows.stop(db, exp)
                exp = flows.get(db, args.experiment_id)
            view = flows.view(db, exp, card=True)
            if isinstance(args, WorkflowDecision):
                task = store.task(db, view["current_task_id"])
                task_approvals.record_decision(
                    store, db, task, args.approval_id, args.decision, content=args.content
                )
                return flows.view(db, exp, card=True)
            return view
        task = store.task(db, args.task_id)
        gateway.check_execution(task, inspect=True)
        if isinstance(args, Decide):
            task_approvals.record_decision(
                store, db, task, args.approval_id, args.decision, content=args.content
            )

        reconcile_jobs(db, task_id=task["id"])
        jobs = []
        for row in db.execute(
            "SELECT id,task,session,state,cancel,created,started,deadline,finished,"
            "log_updated,exit_code,reason,summary,permissions,"
            "CASE WHEN summary IS NULL THEN substr(log,-600) "
            "END AS output_tail FROM project_jobs WHERE task=? ORDER BY created",
            (task["id"],),
        ):
            job = receipt(row)
            if row["output_tail"]:
                lines = store.redact(row["output_tail"]).strip().splitlines()
                job["output_excerpt"] = "\n".join(lines[-2:])[:240]
            jobs.append(job)

        requests = []
        if task["state"] == "running":
            requests = [
                task_approvals.displayed_request(row)
                for row in db.execute(
                    "SELECT id,method,details,options FROM task_approvals "
                    "WHERE task=? AND attempt=? AND decision IS NULL ORDER BY rowid",
                    (task["id"], task["attempt"]),
                )
            ]
        return {
            "task_id": task["id"],
            "status": task["state"],
            "error": task["reason"],
            "approvals": requests,
            "jobs": jobs,
            "watch": task["state"] not in TERMINAL or any(job["status"] in ACTIVE for job in jobs),
        }
