import asyncio
import os
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest
from test_durable_tasks import calls, eventually, running, state

from codex_chatgpt_bridge.config import save_config
from codex_chatgpt_bridge.gateway import LocalGateway
from codex_chatgpt_bridge.mcp import call_tool
from codex_chatgpt_bridge.task_store import TaskError, canonical, digest


async def tool(g, name, **args):
    return await call_tool(g, {"name": name, "arguments": args})


def plan(project, *tasks, **options):
    return dict(
        cwd=str(project),
        stages=[{"task": t, "acceptance": "Inspect metric.json"} for t in tasks],
        idempotency_key="night",
        **options,
    )


async def phase(g, eid, wanted):
    async def ready():
        v = await g.experiment_status(experiment_id=eid)
        return v if v["phase"] == wanted else None

    return await eventually(ready)


async def test_overnight_handoff_across_two_restarts(site, monkeypatch):
    project, trace, cfg, path, build = site
    cfg.codex_executable = str(project.parent / "codex")
    save_config(cfg, path)
    g = build()
    launched = []
    monkeypatch.setattr(g.project_jobs, "launch", lambda jid, budget: launched.append(jid))
    ordinary = await g.codex_session_start(cwd=str(project))
    submission = plan(
        project,
        "dual-artifact-fixture project-job-fixture",
        "check metric again",
        executor_model="fixture-run",
        reviewer_model="fixture-review",
    )
    async with running(g):
        result = await tool(g, "experiment_start", **submission)
        eid = result["structuredContent"]["experiment_id"]
        bindings = {"experiment_id": eid, "card_key": result["_meta"]["experimentCardKey"]}
        replay = await tool(g, "experiment_start", **submission)
        assert replay["structuredContent"]["experiment_id"] == eid
        with pytest.raises(TaskError, match="different plan"):
            await tool(g, "experiment_start", **{**submission, "max_reworks": 0})
        for field in ("executor_model", "reviewer_model"):
            with pytest.raises(TaskError, match="different plan"):
                await tool(g, "experiment_start", **{**submission, field: None})
        waiting = await phase(g, eid, "waiting_jobs")
        assert len(waiting["turns"]) == len(launched) == 1
        assert not (project / "metric.json").exists()
        card = (await tool(g, "workflow_card_refresh", **bindings))["structuredContent"]
        assert card["jobs"][0]["job_id"] == launched[0] and card["watch"]
        latest = await g.codex_session_status()
        assert latest["session"]["bridge_session_id"] == ordinary["bridge_session_id"]
    # The independent job finishes while Bridge is offline, with code 0 but a missing artifact.
    g = build()
    g.task_store.setup()
    with g.task_store.transaction() as db:
        db.execute(
            "UPDATE project_jobs SET state='succeeded',exit_code=0,log='run finished' WHERE id=?",
            launched,
        )
    g.experiments.advance()
    after = await g.experiment_status(experiment_id=eid)
    assert [t["role"] for t in after["turns"]] == ["executor", "reviewer"]
    queued_review = after["current_task_id"]
    # Restart after the handoff transaction and before the reviewer was claimed.
    g = build()
    async with running(g):
        completed = await phase(g, eid, "completed")
        turns = completed["turns"]
        assert [(t["stage"], t["round"], t["role"]) for t in turns] == [
            (1, 1, "executor"),
            (1, 1, "reviewer"),
            (1, 2, "executor"),
            (1, 2, "reviewer"),
            (2, 1, "executor"),
            (2, 1, "reviewer"),
        ]
        assert turns[1]["task_id"] == queued_review
        assert completed["executor_model"] == "fixture-run"
        assert completed["reviewer_model"] == "fixture-review"
        assert [c["model"] for c in calls(trace, "turn")] == ["fixture-run", "fixture-review"] * 3
        assert turns[1]["review"]["evidence"] == "missing metric.json"
        assert turns[1]["review"]["verdict"] == "rework"
        assert completed["latest_review"]["verdict"] == "pass" and not completed["watch"]
        assert "0.42" in completed["latest_review"]["evidence"]
        card = (await tool(g, "workflow_card_refresh", **bindings))["structuredContent"]
        assert card["stage"] == 2 and card["status"] == "completed" and not card["watch"]
        reviewer_reads = calls(trace, "project_job_query")
        assert len(reviewer_reads) == 1
        assert reviewer_reads[0]["views"]["project_job_logs"]["text"] == "run finished"
        assert "project_job_start" not in reviewer_reads[0]["tools"]
        native = [c["native"] for c in calls(trace, "turn")]
        assert len(native) == 6 and len(set(native)) == 2
        assert native[::2] == [native[0]] * 3 and native[1::2] == [native[1]] * 3


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"reviewer_model": "fixture-review"},
        {"executor_model": "fixture-run"},
    ],
)
async def test_role_models_fall_back_independently(site, options):
    project, trace, _, _, build = site
    (project / "metric.json").write_text("42")
    g = build()
    async with running(g):
        result = await tool(g, "experiment_start", **plan(project, "verify metric", **options))
        receipt = result["structuredContent"]
        await phase(g, receipt["experiment_id"], "completed")
        for role, turn in zip(("executor", "reviewer"), calls(trace, "turn"), strict=True):
            field = f"{role}_model"
            assert receipt[field] == options.get(field)
            assert turn["model"] == options.get(field, "fixture-default")
            assert turn["effort"] == "xhigh"


async def test_role_model_upgrade_and_legacy_submission_retry(site):
    project, trace, _, _, build = site
    g = build()
    submission = plan(project, "verify metric")
    v = (await tool(g, "experiment_start", **submission))["structuredContent"]
    # Recreate the previous on-disk experiment layout with a real queued turn linked to it.
    with sqlite3.connect(g.task_store.path) as db:
        db.execute(
            "CREATE TABLE old_experiments (id TEXT PRIMARY KEY, key_hash TEXT NOT NULL UNIQUE,"
            "signature TEXT NOT NULL, plan TEXT NOT NULL, max_reworks INTEGER NOT NULL, "
            "deadline REAL, executor TEXT NOT NULL UNIQUE REFERENCES sessions(id), "
            "reviewer TEXT NOT NULL UNIQUE REFERENCES sessions(id), state TEXT NOT NULL, "
            "reason TEXT)"
        )
        db.execute(
            "INSERT INTO old_experiments SELECT id,key_hash,signature,plan,max_reworks,"
            "deadline,executor,reviewer,state,reason FROM experiments"
        )
        db.execute("DROP TABLE experiments")
        db.execute("ALTER TABLE old_experiments RENAME TO experiments")
        scope = {"cwd": str(project), "permission_level": "native"}
        db.execute(
            "UPDATE experiments SET signature=?",
            (digest(canonical([scope, submission["stages"], 1, None])),),
        )
    g = build()
    replay = await tool(
        g, "experiment_start", **submission, executor_model=None, reviewer_model=None
    )
    upgraded = replay["structuredContent"]
    assert upgraded["experiment_id"] == v["experiment_id"]
    assert upgraded["current_task_id"] == v["current_task_id"]
    assert upgraded["executor_model"] is upgraded["reviewer_model"] is None
    (project / "metric.json").write_text("42")
    async with running(g):
        await phase(g, upgraded["experiment_id"], "completed")
    assert [t["model"] for t in calls(trace, "turn")] == ["fixture-default"] * 2


@pytest.mark.parametrize(
    "task,reason",
    [
        ("invalid-review-fixture", "依据"),
        ("needs-decision-fixture", "metric.json"),
        ("dual-artifact-fixture", "返工次数"),
    ],
)
async def test_pause_and_explicit_decision(site, task, reason):
    project, trace, _, _, build = site
    g = build()
    async with running(g):
        v = (
            await tool(
                g,
                "experiment_start",
                **plan(
                    project,
                    task,
                    max_reworks=0,
                    executor_model="fixture-run",
                    reviewer_model="fixture-review",
                ),
            )
        )["structuredContent"]
        eid = v["experiment_id"]
        paused = await phase(g, eid, "paused")
        assert reason in paused["error"] and len(paused["turns"]) == 2
        decision = dict(
            experiment_id=eid,
            after_task_id=paused["current_task_id"],
            instruction="Authorized one round to produce metric.json",
        )
        new = await tool(g, "experiment_resume", **decision)
        retry = await tool(g, "experiment_resume", **decision)
        assert (
            retry["structuredContent"]["turns"][2]["task_id"]
            == new["structuredContent"]["turns"][2]["task_id"]
        )
        if task == "dual-artifact-fixture":
            assert (await phase(g, eid, "completed"))["latest_review"]["verdict"] == "pass"
        else:
            await phase(g, eid, "paused")
        assert [t["model"] for t in calls(trace, "turn")] == ["fixture-run", "fixture-review"] * 2
        await tool(g, "experiment_stop", experiment_id=eid)
        expected = "completed" if task == "dual-artifact-fixture" else "stopped"
        assert (await g.experiment_status(experiment_id=eid))["status"] == expected


async def test_deadline_stop_and_private_approval_card(site):
    project, trace, _, _, build = site
    g = build()

    def future():
        return (datetime.now(UTC) + timedelta(hours=1)).isoformat()

    start = await tool(g, "experiment_start", **plan(project, "queued", deadline_at=future()))
    exp = start["structuredContent"]
    eid = exp["experiment_id"]
    with g.task_store.transaction() as db:
        db.execute("UPDATE experiments SET deadline=1 WHERE id=?", (eid,))
    g.experiments.advance()
    assert (await g.experiment_status(experiment_id=eid))["phase"] == "paused"
    assert (await g.codex_task_status(task_id=exp["current_task_id"]))["status"] == "cancelled"
    with pytest.raises(TaskError, match="deadline"):
        await g.experiment_resume(
            experiment_id=eid, after_task_id=exp["current_task_id"], instruction="retry"
        )

    submission = {**plan(project, "dual-approval-fixture"), "idempotency_key": "approval"}
    async with running(g):
        v = await tool(g, "experiment_start", **submission)
        eid = v["structuredContent"]["experiment_id"]
        bindings = {"experiment_id": eid, "card_key": v["_meta"]["experimentCardKey"]}
        await phase(g, eid, "awaiting_approval")
        with pytest.raises(TaskError, match="authorized"):
            await tool(
                g,
                "workflow_card_refresh",
                **{**bindings, "card_key": start["_meta"]["experimentCardKey"]},
            )
        card = (await tool(g, "workflow_card_refresh", **bindings))["structuredContent"]
        (req,) = card["approvals"]
        await tool(g, "workflow_card_stop", **bindings)
        await tool(g, "workflow_card_decide", **bindings, approval_id=req["id"], decision="allow")
        with pytest.raises(TaskError):
            await tool(
                g, "workflow_card_decide", **bindings, approval_id=req["id"], decision="allow"
            )
        await state(g, card["current_task_id"], "succeeded")
        await asyncio.sleep(0.3)
        assert len((await g.experiment_status(experiment_id=eid))["turns"]) == 2
        assert calls(trace, "human_response")[0]["decision"] == "accept"


async def test_interrupted_job_pauses_instead_of_replaying(site, monkeypatch):
    project, trace, cfg, path, build = site
    cfg.codex_executable = str(project.parent / "codex")
    save_config(cfg, path)
    g = build()
    monkeypatch.setattr(g.project_jobs, "launch", lambda *_: None)
    async with running(g):
        v = await tool(g, "experiment_start", **plan(project, "project-job-fixture"))
        eid = v["structuredContent"]["experiment_id"]
        waiting = await phase(g, eid, "waiting_jobs")
        with g.task_store.transaction() as db:
            db.execute(
                "UPDATE project_jobs SET created=1 WHERE id=?", (waiting["jobs"][0]["job_id"],)
            )
        paused = await phase(g, eid, "paused")
        assert "unconfirmed" in paused["error"]
        assert len(calls(trace, "turn")) == len(paused["turns"]) == 1
        with pytest.raises(TaskError, match="unconfirmed"):
            await g.experiment_resume(
                experiment_id=eid, after_task_id=paused["current_task_id"], instruction="retry"
            )


@pytest.mark.skipif(os.getenv("BRIDGE_TEST_LIVE_CODEX") != "1", reason="needs local Codex model")
async def test_native_dual_agent_reads_independent_evidence(site):
    project, _, cfg, path, _ = site
    g = LocalGateway(cfg, config_path=path)
    role_models = {
        "executor_model": os.getenv("BRIDGE_TEST_EXECUTOR_MODEL"),
        "reviewer_model": os.getenv("BRIDGE_TEST_REVIEWER_MODEL"),
    }
    (project / "values.txt").write_text("12\n-2\n35\n")
    async with running(g):
        result = await tool(
            g,
            "experiment_start",
            cwd=str(project),
            idempotency_key="live-dual",
            stages=[
                {
                    "task": "读取 values.txt，把三个整数相加，将总和写入 sum.txt。",
                    "acceptance": "独立读取 values.txt 和 sum.txt，核对总和，给出数值依据。",
                }
            ],
            max_reworks=1,
            **role_models,
            deadline_at=(datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
        )
        async with asyncio.timeout(315):
            while True:
                v = await g.experiment_status(
                    experiment_id=result["structuredContent"]["experiment_id"]
                )
                if v["status"] != "active":
                    break
                await asyncio.sleep(0.4)
        assert v["status"] == "completed", (v["error"], v["latest_review"])
        assert (project / "sum.txt").read_text().strip() == "45"
        assert "45" in v["latest_review"]["evidence"]
        for turn in v["turns"]:
            expected = role_models[f"{turn['role']}_model"]
            if expected is not None:
                events = await g.codex_task_events(task_id=turn["task_id"], limit=50)
                assert any(
                    e["kind"] == "model_settings" and e["model"] == expected
                    for e in events["events"]
                )


async def test_failed_job_evidence_is_scoped_to_paired_reviewer(site, monkeypatch):
    project, trace, cfg, path, build = site
    cfg.codex_executable = str(project.parent / "codex")
    save_config(cfg, path)
    g = build()
    monkeypatch.setattr(g.project_jobs, "launch", lambda *_: None)
    async with running(g):
        other = await g.codex_delegate(cwd=str(project), task="project-job-fixture")
        (unrelated,) = (await state(g, other["task_id"], "succeeded"))["project_job_ids"]
        with g.task_store.transaction() as db:
            db.execute(
                "UPDATE project_jobs SET state='succeeded', exit_code=0 WHERE id=?", (unrelated,)
            )
        started = await tool(
            g,
            "experiment_start",
            **plan(project, "project-job-fixture dual-approval-fixture", max_reworks=0),
        )
        eid = started["structuredContent"]["experiment_id"]
        binding = {"experiment_id": eid, "card_key": started["_meta"]["experimentCardKey"]}
        waiting = await phase(g, eid, "waiting_jobs")
        job = waiting["jobs"][0]["job_id"]
        with g.task_store.transaction() as db:
            db.execute(
                "UPDATE project_jobs SET state='failed',exit_code=7,log='missing input' WHERE id=?",
                (job,),
            )
        review = await phase(g, eid, "awaiting_approval")
        with g.task_store.transaction(False) as db:
            bound = g.task_store.task(db, review["current_task_id"])
        with pytest.raises(TaskError, match="unavailable"):
            g.project_jobs.query_for_turn(bound, "logs", {"job_id": unrelated}, {})
        await tool(
            g,
            "workflow_card_decide",
            **binding,
            approval_id=review["pending_approvals"][0]["approval_id"],
            decision="allow",
        )
        paused = await phase(g, eid, "paused")
        assert paused["latest_review"]["verdict"] == "rework"
        views = calls(trace, "project_job_query")[0]["views"]
        assert views["project_job_result"]["exit_code"] == 7
        assert views["project_job_logs"]["text"] == "missing input"


async def test_resume_reconciled_executor_reviews_existing_output(site):
    project, _, _, _, build = site
    g = build()
    v = (await tool(g, "experiment_start", **plan(project, "check metric")))["structuredContent"]
    eid, tid = v["experiment_id"], v["current_task_id"]
    g.task_store.claim()
    g.task_store.recover()
    g.experiments.advance()
    assert (await g.experiment_status(experiment_id=eid))["status"] == "paused"
    with pytest.raises(TaskError, match="unconfirmed"):
        await g.experiment_resume(experiment_id=eid, after_task_id=tid, instruction="review")
    # The native reconciliation path supplied a confirmed result.
    with g.task_store.transaction() as db:
        g.task_store.finish(db, g.task_store.task(db, tid), "succeeded", result="metric.json")
    v = await g.experiment_resume(experiment_id=eid, after_task_id=tid, instruction="review")
    assert [(t["role"], t["round"]) for t in v["turns"]] == [("executor", 1), ("reviewer", 1)]
