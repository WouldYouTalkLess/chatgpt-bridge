"""Optional, ordered experiments over two durable Codex sessions."""

import hmac
import json
import time
from datetime import datetime
from uuid import uuid4

from pydantic import ValidationError

from . import chrome_events, chrome_handoffs, task_approvals
from .project_jobs import ACTIVE, iso, receipt
from .task_policy import native_scope
from .task_store import DEFAULT_OWNER, TERMINAL, TaskError, canonical, digest, reconcile_jobs
from .task_tools import Review


def latest_turn(db, eid, *, executor_only=False):
    return db.execute(
        "SELECT x.*,t.state,t.reason FROM experiment_turns x JOIN tasks t ON t.id=x.task "
        "WHERE experiment=? AND (NOT ? OR x.role='executor') ORDER BY x.seq DESC LIMIT 1",
        (eid, executor_only),
    ).fetchone()


def job_rows(db, task):
    return db.execute(
        "SELECT id,task,session,state,cancel,created,started,deadline,finished,"
        "log_updated,exit_code,reason,summary,permissions "
        "FROM project_jobs WHERE task=? ORDER BY created,id",
        (task,),
    ).fetchall()


def execution_evidence(db, task, jobs):
    report = db.execute("SELECT result FROM tasks WHERE id=?", (task,)).fetchone()[0] or ""
    return {
        "executor_report": report[:12000],
        "executor_report_truncated": len(report) > 12000,
        "jobs": [
            {
                "id": j["id"],
                "status": j["state"],
                "exit_code": j["exit_code"],
                "summary": j["summary"],
                "error": j["reason"],
            }
            for j in jobs
        ],
    }


class Experiments:
    def __init__(self, gateway):
        self.gateway = gateway
        self.store = gateway.task_store

    def get(self, db, eid):
        row = db.execute("SELECT * FROM experiments WHERE id=?", (eid,)).fetchone()
        if row is None:
            raise TaskError("Experiment unavailable")
        session = self.store.session(db, row["executor"], DEFAULT_OWNER)
        self.gateway.check_execution(session, inspect=True)
        return row

    def register(
        self,
        db,
        eid,
        key,
        *,
        scope,
        session=None,
        prompt=None,
        model=None,
        reasoning_effort=None,
        timeout=7200,
    ):
        intent = {"experiment": eid, "key": key, "session": session, "prompt": prompt}
        if model is not None:
            intent["model"] = model
        if reasoning_effort is not None:
            intent["reasoning_effort"] = reasoning_effort
        return self.store.register(
            db=db,
            owner=DEFAULT_OWNER,
            key=f"experiment/{eid}/{key}",
            request_id=eid,
            raw=intent,
            existing=session,
            scope_for=lambda parent: parent or scope,
            check=self.gateway.check_scope,
            check_record=self.gateway.check_execution,
            prompt=prompt,
            deadline=timeout,
        )

    def start(
        self,
        cwd,
        stages,
        max_reworks,
        idempotency_key,
        deadline_at,
        *,
        executor_model=None,
        reviewer_model=None,
        review_backend="codex",
        conversation_url=None,
        first_task=None,
        model=None,
        reasoning_effort=None,
    ):
        scope = native_scope(cwd)
        self.gateway.check_scope(scope)
        deadline = None
        if deadline_at is not None:
            try:
                dt = datetime.fromisoformat(deadline_at)
                if dt.utcoffset() is None:
                    raise ValueError
                deadline = dt.timestamp()
            except (ValueError, OSError, OverflowError) as exc:
                raise TaskError("deadline_at requires a timestamp with timezone") from exc
        key = digest(idempotency_key)
        intent = [scope, stages, max_reworks, deadline]
        # Preserve retry signatures for experiments created before role models were supported.
        if executor_model is not None or reviewer_model is not None:
            intent.append({"executor_model": executor_model, "reviewer_model": reviewer_model})
        legacy_request = False
        if review_backend == "chatgpt_chrome":
            conversation_url = chrome_handoffs.conversation(conversation_url)
            if reviewer_model is not None:
                raise TaskError("Select the web model in the bound ChatGPT conversation")
            legacy_request = bool(stages) and first_task is None
            if legacy_request:
                # An old start retry may retrieve its original experiment, never create one.
                intent.append({"chatgpt_chrome": conversation_url})
            elif not first_task or not first_task.strip() or stages is not None:
                raise TaskError("chatgpt_chrome requires first_task instead of stages")
            else:
                intent = [
                    scope,
                    "web_dispatch",
                    conversation_url,
                    first_task,
                    executor_model,
                    deadline,
                ]
        elif review_backend != "codex" or conversation_url is not None:
            raise TaskError("conversation_url requires review_backend=chatgpt_chrome")
        elif not stages or first_task is not None:
            raise TaskError("The two-Codex mode requires stages; first_task is for chatgpt_chrome")
        if model is not None or reasoning_effort is not None:
            if review_backend != "chatgpt_chrome" or not first_task:
                raise TaskError("Per-turn model and reasoning_effort require a Chrome first_task")
            intent.append({"model": model, "reasoning_effort": reasoning_effort})
        sig = digest(canonical(intent))
        self.store.setup()
        with self.store.transaction() as db:
            old = db.execute("SELECT * FROM experiments WHERE key_hash=?", (key,)).fetchone()
            if old:
                if old["signature"] != sig:
                    raise TaskError("Experiment key already used for a different plan")
                return self.view(db, self.get(db, old["id"]))
            if legacy_request:
                raise TaskError("chatgpt_chrome requires first_task instead of stages")
            if deadline is not None and deadline <= time.time():
                raise TaskError("Experiment deadline has passed")
            eid = str(uuid4())
            executor = self.register(db, eid, "executor", scope=scope)["bridge_session_id"]
            reviewer = (
                executor
                if conversation_url
                else self.register(db, eid, "reviewer", scope=scope)["bridge_session_id"]
            )
            db.execute(
                "INSERT INTO experiments(id,key_hash,signature,plan,max_reworks,deadline,"
                "executor,reviewer,executor_model,reviewer_model,state) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,'active')",
                (
                    eid,
                    key,
                    sig,
                    canonical(stages or []),
                    max_reworks,
                    deadline,
                    executor,
                    reviewer,
                    executor_model,
                    reviewer_model,
                ),
            )
            if conversation_url:
                db.execute("INSERT INTO chrome_experiments VALUES(?,?)", (eid, conversation_url))
            exp = self.get(db, eid)
            if conversation_url:
                self.queue_web_task(
                    db, exp, 1, first_task, model=model, reasoning_effort=reasoning_effort
                )
            else:
                self.enqueue(db, exp, 1, 1, "executor")
            return self.view(db, exp)

    def queue_web_task(self, db, exp, number, instruction, *, model=None, reasoning_effort=None):
        task = self.register(
            db,
            exp["id"],
            f"web/{number}",
            scope=None,
            session=exp["executor"],
            prompt=instruction,
            model=model or exp["executor_model"],
            reasoning_effort=reasoning_effort,
            timeout=86400,
        )
        db.execute(
            "INSERT INTO experiment_turns(experiment,stage,round,role,task,operator_instruction) "
            "VALUES(?,?,1,'executor',?,?)",
            (exp["id"], number, task["task_id"], self.store.redact(instruction)),
        )
        return task["task_id"]

    def enqueue(self, db, exp, stage, round_no, role, handoff=""):
        criteria = json.loads(exp["plan"])[stage - 1]
        phase = f"Stage {stage}, round {round_no}.\nTask: {criteria['task']}\nAcceptance: "
        phase += criteria["acceptance"]
        if role == "executor":
            prompt = (
                "You are the experiment executor. Work only on the current agreed stage. "
                "Use project_job_start for work that outlives this turn. Use a new job key "
                "for each intentional rerun. Report parameters, artifact paths and any job IDs. "
                "Keep outputs identifiable by stage and round.\n"
            )
        else:
            prompt = (
                "Independently review this stage. Inspect actual artifacts and use the project "
                "job log/result tools with the supplied IDs. A negative scientific finding may "
                "satisfy acceptance. Report evidence and reason in the user's language. Use rework "
                "for a correctable issue, blocked when a human decision is necessary, and pass "
                "only when acceptance is met. Give a concrete next_action for rework or blocked. "
                "Keep the evidence intact.\n"
            )
        prompt += phase + ("\nHandoff:\n" + handoff if handoff else "")
        # A single transaction both queues the native turn and records its workflow membership.
        task = self.register(
            db,
            exp["id"],
            f"{stage}/{round_no}/{role}",
            scope=None,
            session=exp[role],
            model=exp[f"{role}_model"],
            prompt=prompt,
            timeout=86400,
        )
        db.execute(
            "INSERT INTO experiment_turns(experiment,stage,round,role,task) VALUES(?,?,?,?,?)",
            (exp["id"], stage, round_no, role, task["task_id"]),
        )
        return task["task_id"]

    def set_state(self, db, exp, state, reason=None):
        db.execute("UPDATE experiments SET state=?,reason=? WHERE id=?", (state, reason, exp["id"]))
        if chrome_handoffs.binding(db, exp["id"]):
            chrome_events.signal_change(db)

    def advance(self):
        self.store.setup()
        # The dispatcher owns the worker lock. HTTP stop and startup/recovery share the DB fence.
        with self.store.transaction(False) as db:
            ids = [r[0] for r in db.execute("SELECT id FROM experiments WHERE state='active'")]
        for eid in ids:
            with self.store.transaction() as db:
                exp = db.execute("SELECT * FROM experiments WHERE id=?", (eid,)).fetchone()
                if exp["state"] == "active":
                    try:
                        self.step(db, exp)
                    except TaskError as exc:
                        self.set_state(db, exp, "paused", str(exc))

    def step(self, db, exp):
        web = chrome_handoffs.binding(db, exp["id"])
        turn = latest_turn(db, exp["id"], executor_only=bool(web))
        if exp["deadline"] is not None and time.time() >= exp["deadline"]:
            self.stop_turn(db, turn, cancel_running=True)
            self.set_state(db, exp, "paused", "实验已到截止时间")
            return
        if turn["state"] not in TERMINAL:
            return
        reconcile_jobs(db, task_id=turn["task"])
        jobs = job_rows(db, turn["task"])
        if any(j["state"] in ACTIVE for j in jobs):
            return
        if (
            web
            and turn["state"] != "interrupted"
            and not any(j["state"] == "interrupted" for j in jobs)
        ):
            chrome_handoffs.completed(db, exp["id"], turn["task"])
            return
        if turn["state"] != "succeeded" or any(j["state"] == "interrupted" for j in jobs):
            reason = turn["reason"] or next(
                (j["reason"] for j in jobs if j["state"] == "interrupted"), None
            )
            self.set_state(db, exp, "paused", reason or f"任务状态为 {turn['state']}")
            return

        stage, round_no = turn["stage"], turn["round"]
        if turn["role"] == "executor":
            evidence = execution_evidence(db, turn["task"], jobs)
            self.enqueue(db, exp, stage, round_no, "reviewer", canonical(evidence))
            return

        result = db.execute("SELECT result FROM tasks WHERE id=?", (turn["task"],)).fetchone()[0]
        try:
            review = Review.model_validate_json(result or "")
        except ValidationError:
            self.set_state(db, exp, "paused", "审查答复缺少有效的结论、依据或后续操作")
            return
        db.execute(
            "UPDATE experiment_turns SET review=? WHERE seq=?",
            (review.model_dump_json(), turn["seq"]),
        )
        if review.verdict == "blocked":
            self.set_state(db, exp, "paused", review.next_action)
        elif review.verdict == "rework":
            if round_no > exp["max_reworks"]:
                self.set_state(db, exp, "paused", "本阶段已用完自动返工次数")
            else:
                self.enqueue(db, exp, stage, round_no + 1, "executor", review.model_dump_json())
        elif stage < len(json.loads(exp["plan"])):
            self.enqueue(db, exp, stage + 1, 1, "executor", review.model_dump_json())
        else:
            self.set_state(db, exp, "completed")

    def stop_turn(self, db, turn, *, cancel_running):
        task = self.store.task(db, turn["task"])
        if task["state"] == "queued":
            self.store.finish(db, task, "cancelled", reason="Experiment stopped before launch")
        if cancel_running:
            db.execute(
                "UPDATE tasks SET state='cancelling' WHERE id=? "
                "AND state IN ('starting','running')",
                (task["id"],),
            )
            db.execute(
                "UPDATE project_jobs SET cancel=1 WHERE task=? AND state IN ('queued','running')",
                (task["id"],),
            )

    def stop(self, db, exp):
        if exp["state"] in {"active", "paused"}:
            turn = latest_turn(
                db, exp["id"], executor_only=bool(chrome_handoffs.binding(db, exp["id"]))
            )
            self.stop_turn(db, turn, cancel_running=False)
            self.set_state(db, exp, "stopped", "已停止后续轮次")

    def status(self, eid, *, stop=False):
        self.store.setup()
        with self.store.transaction(write=stop) as db:
            exp = self.get(db, eid)
            if stop:
                self.stop(db, exp)
                exp = self.get(db, eid)
            return self.view(db, exp, include_evidence=not stop)

    def dispatch(
        self,
        experiment_id,
        after_task_id,
        receipt,
        action,
        conclusion,
        next_task=None,
        *,
        model=None,
        reasoning_effort=None,
    ):
        self.store.setup()
        with self.store.transaction() as db:
            exp = self.get(db, experiment_id)
            row = db.execute(
                "SELECT * FROM chrome_handoffs WHERE experiment=? AND task=? AND kind='completion'",
                (experiment_id, after_task_id),
            ).fetchone()
            if not row or not hmac.compare_digest(row["receipt"], receipt):
                raise TaskError("Invalid completion notification or receipt")
            intent = [action, conclusion, next_task]
            if model is not None or reasoning_effort is not None:
                if action != "continue":
                    raise TaskError("Only continue accepts model and reasoning_effort")
                intent.append({"model": model, "reasoning_effort": reasoning_effort})
            signature = digest(canonical(intent))
            if row["state"] == "done":
                if signature == row["submission_hash"]:
                    return json.loads(row["dispatch"])
                raise TaskError("This completed task already has a different dispatch")
            turn = latest_turn(db, experiment_id, executor_only=True)
            if (
                exp["state"] != "active"
                or turn["task"] != after_task_id
                or row["state"] not in {"uncertain", "sent"}
                or (exp["deadline"] is not None and exp["deadline"] <= time.time())
            ):
                raise TaskError("This task is not awaiting a dispatch")
            conclusion = self.store.redact(conclusion)
            result = {
                "experiment_id": experiment_id,
                "after_task_id": after_task_id,
                "action": action,
                "conclusion": conclusion,
            }
            if action == "continue":
                result["task_id"] = self.queue_web_task(
                    db,
                    exp,
                    turn["stage"] + 1,
                    next_task,
                    model=model,
                    reasoning_effort=reasoning_effort,
                )
                result["status"] = "queued"
            else:
                result["status"] = "paused" if action == "pause" else "completed"
                self.set_state(db, exp, result["status"], conclusion if action == "pause" else None)
            db.execute(
                "UPDATE chrome_handoffs SET state='done',submission_hash=?,dispatch=?,lease=NULL,"
                "lease_until=NULL,next_poll=0,detail=NULL WHERE task=?",
                (signature, canonical(result), after_task_id),
            )
            db.execute("DELETE FROM chrome_notices WHERE task=?", (after_task_id,))
            self.store.event(db, self.store.task(db, after_task_id), "chrome_dispatched")
            chrome_events.signal_change(db)
            return result

    def resume(self, eid, after_task_id, instruction, *, model=None, reasoning_effort=None):
        self.store.setup()
        with self.store.transaction() as db:
            exp = self.get(db, eid)
            web = chrome_handoffs.binding(db, eid)
            if not web and (model is not None or reasoning_effort is not None):
                raise TaskError("Per-turn model and reasoning_effort require a Chrome task")
            previous = db.execute(
                "SELECT x.operator_instruction,t.prompt,m.model,m.reasoning_effort "
                "FROM experiment_turns x "
                "JOIN tasks t ON t.id=x.task "
                "LEFT JOIN task_model_settings m ON m.task=t.id "
                "WHERE x.experiment=? AND x.resume_from=?",
                (eid, after_task_id),
            ).fetchone()
            if previous and instruction in (previous["operator_instruction"], previous["prompt"]):
                if web and (previous["model"], previous["reasoning_effort"]) != (
                    model or exp["executor_model"],
                    reasoning_effort,
                ):
                    raise TaskError("This resume already has different model settings")
                return self.view(db, exp)
            turn = latest_turn(db, eid, executor_only=bool(web))
            if exp["state"] != "paused" or turn["task"] != after_task_id:
                raise TaskError("Select the current paused turn and read its decision request")
            if exp["deadline"] is not None and exp["deadline"] <= time.time():
                raise TaskError("Experiment deadline has passed")
            jobs = job_rows(db, turn["task"])
            if (
                turn["state"] not in TERMINAL
                or turn["state"] == "interrupted"
                or any(j["state"] in (*ACTIVE, "interrupted") for j in jobs)
            ):
                raise TaskError("Resolve the unconfirmed task or job before another round")
            if web:
                tid = self.queue_web_task(
                    db,
                    exp,
                    turn["stage"] + 1,
                    instruction,
                    model=model,
                    reasoning_effort=reasoning_effort,
                )
                db.execute(
                    "UPDATE experiment_turns SET resume_from=? WHERE task=?", (after_task_id, tid)
                )
                self.set_state(db, exp, "active")
                return self.view(db, self.get(db, eid))
            if turn["role"] == "executor" and turn["state"] == "succeeded":
                # An operator reconciled the previously unknown execution. Review its actual output.
                handoff = execution_evidence(db, turn["task"], jobs)
                role, round_no = "reviewer", turn["round"]
            else:
                handoff = {
                    "review": json.loads(turn["review"]) if turn["review"] else None,
                    "pause_reason": exp["reason"],
                }
                role, round_no = "executor", turn["round"] + 1
            handoff["user_instruction"] = instruction
            task_id = self.enqueue(db, exp, turn["stage"], round_no, role, canonical(handoff))
            db.execute(
                "UPDATE experiment_turns SET resume_from=?,operator_instruction=? WHERE task=?",
                (after_task_id, instruction, task_id),
            )
            self.set_state(db, exp, "active")
            return self.view(db, self.get(db, eid))

    def view(self, db, exp, *, card=False, include_evidence=False):
        turns = [
            dict(row)
            for row in db.execute(
                "SELECT x.stage,x.round,x.role,x.task AS task_id,x.review,x.operator_instruction,"
                "t.state AS status "
                "FROM experiment_turns x JOIN tasks t ON t.id=x.task "
                "WHERE experiment=? ORDER BY x.seq",
                (exp["id"],),
            )
        ]
        for turn in turns:
            if turn["review"]:
                turn["review"] = json.loads(turn["review"])
        binding = chrome_handoffs.binding(db, exp["id"])
        executor = next(t for t in reversed(turns) if t["role"] == "executor")
        current = executor if binding else turns[-1]
        jobs = [receipt(j) for j in job_rows(db, executor["task_id"])]
        task = self.store.task(db, current["task_id"])
        approvals = (
            [
                task_approvals.displayed_request(row)
                for row in db.execute(
                    "SELECT id,method,details,options FROM task_approvals WHERE task=? "
                    "AND attempt=? "
                    "AND decision IS NULL",
                    (task["id"], task["attempt"]),
                )
            ]
            if task["state"] == "running"
            else []
        )
        phase = exp["state"]
        if phase == "active":
            phase = current["role"]
            if approvals:
                phase = "awaiting_approval"
            elif current["status"] in TERMINAL and any(j["status"] in ACTIVE for j in jobs):
                phase = "waiting_jobs"
        plan = json.loads(exp["plan"])
        current_plan = plan[current["stage"] - 1] if current["stage"] <= len(plan) else {}
        if binding and current["operator_instruction"]:
            current_plan = {"task": current["operator_instruction"], "acceptance": ""}
        view = {
            "experiment_id": exp["id"],
            "status": exp["state"],
            "phase": phase,
            "stage": current["stage"],
            "stage_count": None if binding else len(plan),
            "round": current["round"],
            "stage_plan": current_plan,
            "current_task_id": current["task_id"],
            "current_task_status": current["status"],
            "executor_session_id": exp["executor"],
            "reviewer_session_id": None if binding else exp["reviewer"],
            "executor_model": exp["executor_model"],
            "reviewer_model": exp["reviewer_model"],
            "deadline_at": iso(exp["deadline"]),
            "max_reworks": None if binding else exp["max_reworks"],
            "latest_review": next(
                (
                    dict(t["review"], stage=t["stage"], round=t["round"])
                    for t in reversed(turns)
                    if t["review"]
                ),
                None,
            ),
            "error": exp["reason"],
            "jobs": jobs,
            "watch": exp["state"] in {"active", "paused"}
            or task["state"] not in TERMINAL
            or any(j["status"] in ACTIVE for j in jobs),
        }
        view["review_backend"] = "chatgpt_chrome" if binding else "codex"
        if binding:
            chrome_handoffs.describe(db, view, current["task_id"])
            records = db.execute(
                "SELECT h.dispatch FROM chrome_handoffs h JOIN experiment_turns x ON h.task=x.task "
                "WHERE h.experiment=? AND h.dispatch IS NOT NULL ORDER BY x.seq",
                (exp["id"],),
            )
            view["dispatches"] = [json.loads(r[0]) for r in records]
            if include_evidence and current["status"] in TERMINAL:
                view["execution_evidence"] = {
                    "executor_task_id": executor["task_id"],
                    **execution_evidence(
                        db, executor["task_id"], job_rows(db, executor["task_id"])
                    ),
                }
        if card:
            return {**view, "approvals": approvals}
        return {
            **view,
            **({} if binding else {"plan": plan}),
            "turns": turns,
            "pending_approvals": [{"approval_id": a["id"], "type": a["type"]} for a in approvals],
        }
