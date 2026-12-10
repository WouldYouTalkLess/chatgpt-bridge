import asyncio
import json
import subprocess
import sys
import time

import pytest
from fastapi.testclient import TestClient
from test_durable_tasks import calls, running
from test_experiments import phase, plan, tool

from codex_chatgpt_bridge.chrome_handoffs import conversation, exchange
from codex_chatgpt_bridge.chrome_relay import browser_prompt, observe
from codex_chatgpt_bridge.config import save_config
from codex_chatgpt_bridge.mcp import create_app
from codex_chatgpt_bridge.task_store import TaskError

URL = "https://chatgpt.com/c/10000000-0000-0000-0000-000000000001"
OTHER = URL[:-1] + "2"


async def start(g, project, *tasks, **opts):
    submission = plan(
        project, *tasks, review_backend="chatgpt_chrome", conversation_url=URL, **opts
    )
    result = (await tool(g, "experiment_start", **submission))["structuredContent"]
    assert "web_receipt" not in result and result["phase"] == "chrome_binding"
    return result["experiment_id"]


def poll(g):
    return exchange(g.experiments, URL)


def report(g, work, **outcome):
    return exchange(
        g.experiments,
        URL,
        "report",
        task=work["packet"]["handoff_id"],
        lease=work["lease"],
        outcome=outcome,
    )["action"]


def immediately(g):
    with g.task_store.transaction() as db:
        db.execute("UPDATE chrome_handoffs SET next_poll=0,lease_until=0")


async def answer(g, work, verdict=None, evidence="confirmed"):
    p = work["packet"]
    status = (await tool(g, "experiment_status", experiment_id=p["experiment_id"]))[
        "structuredContent"
    ]
    assert p["handoff_id"] == status["current_task_id"]
    assert p["receipt"] not in json.dumps(status) and "experiment_submit_review" in browser_prompt(
        URL, work
    )
    review = None
    if verdict:
        assert status["execution_evidence"]["executor_report"]
        review = dict(
            verdict=verdict,
            evidence=evidence,
            reason="checked",
            next_action="" if verdict == "pass" else "inspect metric",
        )
    submission = dict(
        experiment_id=p["experiment_id"],
        handoff_id=p["handoff_id"],
        receipt=p["receipt"],
        review=review,
    )
    ack = (await tool(g, "experiment_submit_review", **submission))["structuredContent"]
    assert ack == {
        "status": "accepted",
        "experiment_id": p["experiment_id"],
        "handoff_id": p["handoff_id"],
    }
    return submission


async def test_direct_submission_is_bound_atomic_and_idempotent(site):
    project, _, _, _, build = site
    g = build()
    eid = await start(g, project, "stage")
    bind = poll(g)
    submission = dict(
        experiment_id=eid,
        handoff_id=bind["packet"]["handoff_id"],
        receipt=bind["packet"]["receipt"],
        review=None,
    )
    verdict = dict(verdict="pass", reason="checked", evidence="metric", next_action="")
    with pytest.raises(TaskError, match="binding"):
        await tool(g, "experiment_submit_review", **(submission | {"review": verdict}))
    # A fast web callback can arrive before the Mac records the send.
    first, retry = await asyncio.gather(
        *(tool(g, "experiment_submit_review", **submission) for _ in range(2))
    )
    assert first == retry and first["structuredContent"]["status"] == "accepted"
    assert report(g, bind, status="sent") == "idle"
    async with running(g):
        await phase(g, eid, "chrome_send")
        stage = poll(g)
        args = dict(
            experiment_id=eid,
            handoff_id=stage["packet"]["handoff_id"],
            receipt=stage["packet"]["receipt"],
            review=verdict,
        )
        with pytest.raises(TaskError, match="receipt"):
            await tool(g, "experiment_submit_review", **(args | {"receipt": submission["receipt"]}))
        with pytest.raises(ValueError, match="Invalid arguments"):
            await tool(
                g, "experiment_submit_review", **(args | {"review": verdict | {"evidence": " "}})
            )
        with pytest.raises(TaskError, match="Unknown Chrome handoff outcome"):
            report(g, stage, status="reply", reply=args)
        assert report(g, stage, status="sent") == "sent"
        await tool(g, "experiment_submit_review", **args)
        done = await phase(g, eid, "completed")
    assert len(done["turns"]) == 2 and done["latest_review"]["verdict"] == "pass"
    restored = build()
    assert (await tool(restored, "experiment_submit_review", **args))["structuredContent"][
        "status"
    ] == "accepted"
    with pytest.raises(TaskError, match="different submission"):
        await tool(
            restored,
            "experiment_submit_review",
            **(args | {"review": verdict | {"reason": "changed"}}),
        )


async def test_legacy_delivered_message_gets_new_direct_notification(site):
    project, _, _, _, build = site
    g = build()
    eid = await start(g, project, "stage")
    old = poll(g)
    assert report(g, old, status="sent") == "sent"
    # Reproduce a pre-upgrade table without the new column and with an already sent message.
    with g.task_store.transaction() as db:
        db.execute("ALTER TABLE chrome_handoffs RENAME COLUMN submission_hash TO legacy_fixture")
    g = build()
    new = poll(g)
    assert new["action"] == "send" and new["packet"]["handoff_id"] == old["packet"]["handoff_id"]
    assert new["packet"]["receipt"] != old["packet"]["receipt"]
    assert report(g, old, status="sent") == "stale"
    with pytest.raises(TaskError, match="receipt"):
        await answer(g, old)
    await answer(g, new)
    assert g.task_store.claim()["id"] == new["packet"]["handoff_id"]
    assert (await g.experiment_status(experiment_id=eid))["round"] == 1


async def test_chatgpt_connector_discovers_and_calls_direct_review(site):
    project, _, cfg, _, build = site
    g = build()
    client = TestClient(create_app(g))

    def rpc(method, **params):
        return client.post(
            f"/mcp/{cfg.connector_secret}", json={"id": 1, "method": method, "params": params}
        ).json()

    spec = next(
        t for t in rpc("tools/list")["result"]["tools"] if t["name"] == "experiment_submit_review"
    )
    assert spec["annotations"]["idempotentHint"] and not spec["annotations"]["readOnlyHint"]
    eid = await start(g, project, "stage")
    work = poll(g)
    packet = work["packet"]
    assert report(g, work, status="sent") == "sent"
    args = dict(
        experiment_id=eid, handoff_id=packet["handoff_id"], receipt=packet["receipt"], review=None
    )
    wrong = rpc("tools/call", name=spec["name"], arguments=args | {"receipt": "0" * 32})
    assert "error" in wrong and not g.task_store.claim()
    ack = rpc("tools/call", name=spec["name"], arguments=args)["result"]["structuredContent"]
    assert ack == {"status": "accepted", "handoff_id": args["handoff_id"], "experiment_id": eid}
    assert g.task_store.claim()["id"] == args["handoff_id"]


async def test_two_stage_web_experiment_rework_and_recovery(site, monkeypatch):
    project, trace, cfg, config_path, build = site
    cfg.codex_executable = str(project.parent / "codex")
    save_config(cfg, config_path)
    g = build()
    launched = []
    monkeypatch.setattr(g.project_jobs, "launch", lambda jid, budget: launched.append(jid))
    eid = await start(g, project, "dual-artifact-fixture project-job-fixture", "check result")
    assert not g.task_store.claim()
    assert exchange(g.experiments, OTHER)["action"] == "idle"
    with pytest.raises(TaskError, match="different conversation"):
        exchange(g.experiments, OTHER, experiment_id=eid)
    await answer(g, poll(g))
    async with running(g):
        await phase(g, eid, "waiting_jobs")
        assert len(launched) == 1 and poll(g)["action"] == "idle"
    with g.task_store.transaction() as db:
        db.execute("UPDATE project_jobs SET state='succeeded',exit_code=0 WHERE id=?", launched)
    g = build()
    g.experiments.advance()
    work = poll(g)
    assert work["action"] == "send" and "job_ids" not in work["packet"]
    view = (await tool(g, "experiment_status", experiment_id=eid))["structuredContent"]
    evidence = view["execution_evidence"]
    assert [job["id"] for job in evidence["jobs"]] == launched
    executor = await tool(g, "codex_task_result", task_id=evidence["executor_task_id"])
    assert executor["structuredContent"]["status"] == "succeeded"
    assert "project_job_result" in browser_prompt(URL, work)
    assert poll(g)["action"] == "idle"
    # Crash after the click but before recording delivery. Never issue a second send permit.
    immediately(g)
    older = work
    g = build()
    work = poll(g)
    assert work["action"] == "observe" and work["packet"] == older["packet"]
    assert "NEVER send" in browser_prompt(URL, work)
    assert report(g, older, status="sent") == "stale"
    assert report(g, work, status="sent") == "sent"
    assert (await phase(g, eid, "chrome_reply"))["round"] == 1
    immediately(g)
    assert not (project / "metric.json").exists()
    assert poll(g)["action"] == "idle"
    submission = await answer(g, work, "rework", "metric.json missing")
    again = await tool(g, "experiment_submit_review", **submission)
    assert again["structuredContent"]["status"] == "accepted"
    async with running(g):
        await phase(g, eid, "chrome_send")
        work = poll(g)
        assert work["packet"]["round"] == 2
        actual = (await tool(g, "read_file", path=str(project / "metric.json")))[
            "structuredContent"
        ]
        assert "0.42" in str(actual)
        await answer(g, work, "pass", "metric.json accuracy 0.42")
        await phase(g, eid, "chrome_send")
        work = poll(g)
        assert work["packet"]["stage"] == 2
        await answer(g, work, "pass")
        done = await phase(g, eid, "completed")
    assert exchange(g.experiments, URL, experiment_id=eid) == {
        "action": "finished",
        "status": "completed",
    }
    assert done["review_backend"] == "chatgpt_chrome" and len(done["turns"]) == 6
    assert len(calls(trace, "turn")) == 3  # Only the three native executor turns ran.
    assert poll(g)["action"] == "idle"


async def test_uncertain_delivery_retry_stop_and_wrong_receipt(site):
    project, _, _, _, build = site
    g = build()
    eid = await start(g, project, "check")
    work = poll(g)
    assert report(g, work, status="unavailable_before_send") == "pending"
    immediately(g)
    work = poll(g)
    assert work["action"] == "send"
    assert report(g, work, status="unavailable") == "uncertain"
    immediately(g)
    probe = poll(g)
    assert probe["action"] == "observe"
    assert report(g, probe, status="unavailable_before_send") == "uncertain"
    tid = probe["packet"]["handoff_id"]
    assert exchange(g.experiments, URL, "retry-unsent", task=tid)["action"] == "retry"
    work = poll(g)
    assert work["action"] == "send"
    submission = dict(
        experiment_id=eid, handoff_id=tid, receipt=work["packet"]["receipt"], review=None
    )
    with pytest.raises(TaskError, match="receipt"):
        await tool(g, "experiment_submit_review", **(submission | {"receipt": "0" * 32}))
    assert not g.task_store.claim()
    immediately(g)
    work = poll(g)
    await tool(g, "experiment_stop", experiment_id=eid)
    assert report(g, work, status="sent") == "idle"
    with pytest.raises(TaskError, match="not awaiting"):
        await tool(g, "experiment_submit_review", **submission)
    assert (await phase(g, eid, "stopped"))["current_task_status"] == "cancelled"


async def test_deadline_and_backend_options(site):
    project, _, _, _, build = site
    g = build()
    with pytest.raises(TaskError, match="requires"):
        await tool(g, "experiment_start", **plan(project, "x", conversation_url=URL))
    with pytest.raises(TaskError, match="model"):
        await start(g, project, "x", reviewer_model="local-model")
    eid = await start(g, project, "x")
    with pytest.raises(TaskError, match="different plan"):
        await tool(g, "experiment_start", **plan(project, "x"))
    work = poll(g)
    with g.task_store.transaction() as db:
        db.execute("UPDATE experiments SET deadline=? WHERE id=?", (time.time() - 1, eid))
    assert report(g, work, status="sent") == "idle"
    with pytest.raises(TaskError, match="not awaiting"):
        await answer(g, work)
    g.experiments.advance()
    assert (await phase(g, eid, "paused"))["error"]


@pytest.mark.parametrize(
    "url",
    [
        URL + "?x=1",
        URL + "#other",
        "https://chatgpt.com.evil/c/1",
        "https://chatgpt.com/share/example",
        "",
        None,
    ],
)
def test_only_conversation_urls(url):
    with pytest.raises(TaskError):
        conversation(url)


async def test_relay_cli_desktop_transport(site):
    project, _, _, path, build = site
    g = build()
    await start(g, project, "check")
    cmd = [
        sys.executable,
        "-m",
        "codex_chatgpt_bridge.cli",
        "--config",
        str(path),
        "chrome-relay",
        "--conversation",
        URL,
    ]
    work = json.loads(subprocess.check_output([*cmd, "--take"]))
    assert work["packet"]["kind"] == "bind" and URL in work["instructions"]
    assert poll(g)["action"] == "idle"
    tid = work["packet"]["handoff_id"]
    result = subprocess.check_output(
        [*cmd, "--report", tid, work["lease"]],
        input=b'{"status":"sent"}',
    )
    assert result.strip() == b"sent"
    assert not g.task_store.claim()
    await answer(g, work)
    assert g.task_store.claim()["id"] == tid
    assert observe(URL, work, "nonexistent-fixture-codex")["status"] == "unavailable_before_send"


async def test_cli_driver_confirms_delivery_via_ssh(site, monkeypatch):
    project, _, _, path, build = site
    g = build()
    eid = await start(g, project, "check")
    status = await g.experiment_status(experiment_id=eid)
    tid = status["current_task_id"]
    config = str(path)
    bindir = project.parent / "bin"
    bindir.mkdir()
    ssh = bindir / "ssh"
    # Model the SSH login boundary using a separate process and the real stdio CLI.
    ssh.write_text(
        f"#!{sys.executable}\nimport os,sys\n"
        "assert sys.argv[1:6] == ['-T','-oBatchMode=yes','-oConnectTimeout=10','--','fixture']\n"
        "os.execv(sys.executable,[sys.executable,'-m','codex_chatgpt_bridge.cli',"
        f"'--config',{config!r},'chrome-exchange'])\n"
    )
    ssh.chmod(0o700)
    browser = bindir / "fixture-browser-codex"
    response = json.dumps({"status": "sent"})
    browser.write_text(
        f"#!{sys.executable}\nimport sys\nfrom pathlib import Path\n"
        "assert sys.argv[1] == 'exec' and '--output-schema' in sys.argv\n"
        f"assert {URL!r} in sys.stdin.read()\n"
        "out = Path(sys.argv[sys.argv.index('--output-last-message')+1])\n"
        f"out.write_text({response!r})\n"
    )
    browser.chmod(0o700)
    monkeypatch.setenv("PATH", str(bindir), prepend=":")
    result = subprocess.check_output(
        [
            sys.executable,
            "-m",
            "codex_chatgpt_bridge.cli",
            "chrome-relay",
            "--conversation",
            URL,
            "--experiment",
            eid,
            "--ssh",
            "fixture",
            "--codex",
            str(browser),
            "--once",
        ]
    )
    assert result.decode().strip() == tid + " sent"
    assert not g.task_store.claim() and poll(g)["action"] == "idle"


async def test_blocked_web_review_pauses_and_resumes(site):
    project, _, _, _, build = site
    g = build()
    eid = await start(g, project, "stage")
    await answer(g, poll(g))
    async with running(g):
        await phase(g, eid, "chrome_send")
        await answer(g, poll(g), "blocked", "requires operator input")
        paused = await phase(g, eid, "paused")
        assert exchange(g.experiments, URL, experiment_id=eid)["status"] == "paused"
        await tool(
            g,
            "experiment_resume",
            experiment_id=eid,
            after_task_id=paused["current_task_id"],
            instruction="try a revised metric",
        )
        await phase(g, eid, "chrome_send")
        work = poll(g)
        assert work["packet"]["round"] == 2
        await answer(g, work, "pass")
        await phase(g, eid, "completed")
