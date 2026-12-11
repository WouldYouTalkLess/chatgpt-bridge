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


async def start(g, project, first_task="check", **opts):
    args = (
        dict(
            cwd=str(project),
            first_task=first_task,
            review_backend="chatgpt_chrome",
            conversation_url=URL,
            idempotency_key="web-test",
        )
        | opts
    )
    result = (await tool(g, "experiment_start", **args))["structuredContent"]
    assert result["phase"] == "executor" and "plan" not in result
    return result["experiment_id"]


async def ready(g, eid):
    async with running(g):
        return await phase(g, eid, "chrome_send")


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


def decision(work, action="complete", conclusion="results checked", **kwargs):
    p = work["packet"]
    return dict(
        experiment_id=p["experiment_id"],
        after_task_id=p["handoff_id"],
        receipt=p["receipt"],
        action=action,
        conclusion=conclusion,
        **kwargs,
    )


async def dispatch(g, args):
    return (await tool(g, "experiment_dispatch", **args))["structuredContent"]


@pytest.mark.parametrize("fallback", [None, "fixture-run"])
async def test_web_turn_settings_follow_the_task(site, fallback):
    project, trace, _, _, build = site
    g = build()
    settings = dict(model="fixture-fast", reasoning_effort="low")
    eid = await start(g, project, executor_model=fallback, **settings)
    with pytest.raises(TaskError, match="different plan"):
        await start(
            g, project, executor_model=fallback, **(settings | {"reasoning_effort": "high"})
        )
    await ready(g, eid)
    work = poll(g)
    prompt = browser_prompt(URL, work)
    assert "model" in prompt and "reasoning_effort" in prompt
    for action in ("pause", "complete"):
        with pytest.raises(ValueError, match="Invalid arguments"):
            await dispatch(g, decision(work, action, reasoning_effort="high"))
    next_round = decision(
        work, "continue", next_task="Analyze", model="fixture-other", reasoning_effort="high"
    )
    ack = await dispatch(g, next_round)
    g = build()
    assert await dispatch(g, next_round) == ack
    for changes in ({"model": "fixture-fast"}, {"reasoning_effort": "low"}):
        with pytest.raises(TaskError, match="different dispatch"):
            await dispatch(g, next_round | changes)
    await ready(g, eid)
    await dispatch(g, decision(poll(g), "continue", next_task="Summarize"))
    await ready(g, eid)
    await dispatch(g, decision(poll(g)))
    turns = calls(trace, "turn")
    assert len({turn["native"] for turn in turns}) == 1
    assert [(turn["model"], turn["effort"]) for turn in turns] == [
        ("fixture-fast", "low"),
        ("fixture-other", "high"),
        (fallback or "fixture-default", "xhigh"),
    ]


async def test_chatgpt_chooses_next_task_after_jobs_and_finishes(site, monkeypatch):
    project, trace, cfg, config_path, build = site
    cfg.codex_executable = str(project.parent / "codex")
    save_config(cfg, config_path)
    g = build()
    launched = []
    monkeypatch.setattr(g.project_jobs, "launch", lambda jid, budget: launched.append(jid))
    eid = await start(g, project, "dual-artifact-fixture project-job-fixture")
    assert poll(g)["action"] == "idle"
    async with running(g):
        waiting = await phase(g, eid, "waiting_jobs")
        assert launched and poll(g)["action"] == "idle"
    with g.task_store.transaction() as db:
        db.execute("UPDATE project_jobs SET state='succeeded',exit_code=0 WHERE id=?", launched)
    g = build()
    g.experiments.advance()
    view = await g.experiment_status(experiment_id=eid)
    work = poll(g)
    assert work["packet"]["handoff_id"] == waiting["current_task_id"] == view["current_task_id"]
    assert [j["id"] for j in view["execution_evidence"]["jobs"]] == launched
    result = await tool(g, "codex_task_result", task_id=view["current_task_id"])
    assert result["structuredContent"]["status"] == "succeeded"
    assert work["packet"]["receipt"] not in json.dumps(view)
    assert "experiment_dispatch" in browser_prompt(URL, work)
    assert exchange(g.experiments, OTHER)["action"] == "idle"
    with pytest.raises(TaskError, match="different conversation"):
        exchange(g.experiments, OTHER, experiment_id=eid)

    next_task = "Now compare only the outlier against the baseline"
    args = decision(work, "continue", "One outlier needs a second run", next_task=next_task)
    first, retry = await asyncio.gather(dispatch(g, args), dispatch(g, args))
    assert (
        first == retry and first["status"] == "queued" and first["task_id"] != args["after_task_id"]
    )
    assert report(g, work, status="sent") == "idle"
    with pytest.raises(TaskError, match="different dispatch"):
        await dispatch(g, args | {"next_task": "wrong duplicate"})
    g = build()
    assert await dispatch(g, args) == first
    with g.task_store.transaction(write=False) as db:
        assert (
            db.execute("SELECT prompt FROM tasks WHERE id=?", (first["task_id"],)).fetchone()[0]
            == next_task
        )
    await ready(g, eid)
    second = poll(g)
    assert second["packet"]["handoff_id"] == first["task_id"]
    assert report(g, second, status="sent") == "sent" and poll(g)["action"] == "idle"
    final = decision(second)
    assert (await dispatch(g, final))["status"] == "completed"
    done = await phase(g, eid, "completed")
    assert len(done["turns"]) == 2 and all(t["role"] == "executor" for t in done["turns"])
    assert [d["action"] for d in done["dispatches"]] == ["continue", "complete"]
    assert len(calls(trace, "turn")) == 2 and not g.task_store.claim()
    assert await dispatch(build(), args) == first
    assert exchange(g.experiments, URL, experiment_id=eid) == {
        "action": "finished",
        "status": "completed",
    }


async def test_uncertain_delivery_retry_stop_and_wrong_receipt(site):
    project, _, _, _, build = site
    g = build()
    eid = await start(g, project)
    await ready(g, eid)
    work = poll(g)
    assert report(g, work, status="unavailable_before_send") == "pending"
    immediately(g)
    old = poll(g)
    immediately(g)
    probe = poll(g)
    assert probe["action"] == "observe" and "NEVER send" in browser_prompt(URL, probe)
    assert report(g, old, status="sent") == "stale"
    assert report(g, probe, status="unavailable") == "uncertain"
    tid = probe["packet"]["handoff_id"]
    assert exchange(g.experiments, URL, "retry-unsent", task=tid)["action"] == "retry"
    work = poll(g)
    assert work["action"] == "send"
    with pytest.raises(TaskError, match="receipt"):
        await dispatch(g, decision(work) | {"receipt": "0" * 32})
    with pytest.raises(ValueError, match="Invalid arguments"):
        await dispatch(g, decision(work, "continue"))
    with pytest.raises(ValueError, match="Invalid arguments"):
        await dispatch(g, decision(work, "pause", next_task="unexpected"))
    await tool(g, "experiment_stop", experiment_id=eid)
    with pytest.raises(TaskError, match="not awaiting"):
        await dispatch(g, decision(work))
    assert report(g, work, status="sent") == "idle"
    assert not g.task_store.claim()


async def test_no_chrome_plan_and_deadline(site):
    project, _, _, _, build = site
    g = build()
    with pytest.raises(TaskError, match="requires"):
        await tool(g, "experiment_start", **plan(project, "x", conversation_url=URL))
    with pytest.raises(TaskError, match="first_task"):
        await tool(
            g,
            "experiment_start",
            **plan(project, "x", review_backend="chatgpt_chrome", conversation_url=URL),
        )
    with pytest.raises(TaskError, match="model"):
        await start(g, project, reviewer_model="local-model")
    eid = await start(g, project)
    assert await start(g, project) == eid
    with pytest.raises(TaskError, match="different"):
        await start(g, project, "conflicting first instruction")
    await ready(g, eid)
    work = poll(g)
    with g.task_store.transaction() as db:
        db.execute("UPDATE experiments SET deadline=? WHERE id=?", (time.time() - 1, eid))
    with pytest.raises(TaskError, match="not awaiting"):
        await dispatch(g, decision(work))
    g.experiments.advance()
    assert (await phase(g, eid, "paused"))["error"]


async def test_pause_and_authorized_resume_dispatch_exact_instruction(site):
    project, trace, _, _, build = site
    g = build()
    eid = await start(g, project)
    await ready(g, eid)
    work = poll(g)
    args = decision(work, "pause", "Which baseline should I use?")
    paused = await dispatch(g, args)
    assert paused["status"] == "paused" and not g.task_store.claim()
    resume = dict(
        experiment_id=eid,
        after_task_id=args["after_task_id"],
        instruction="Compare baseline B",
        reasoning_effort="medium",
    )
    status = (await tool(g, "experiment_resume", **resume))["structuredContent"]
    retry = (await tool(g, "experiment_resume", **resume))["structuredContent"]
    assert status["current_task_id"] == retry["current_task_id"]
    with pytest.raises(TaskError, match="different model settings"):
        await tool(g, "experiment_resume", **(resume | {"model": "fixture-other"}))
    assert status["stage_plan"]["task"] == resume["instruction"]
    assert await dispatch(g, args) == paused
    await ready(g, eid)
    assert calls(trace, "turn")[-1]["effort"] == "medium"
    assert (await dispatch(g, decision(poll(g))))["status"] == "completed"


async def test_connector_dispatches_without_review_tool(site):
    project, _, cfg, _, build = site
    g = build()
    client = TestClient(create_app(g))

    def rpc(method, **params):
        return client.post(
            f"/mcp/{cfg.connector_secret}", json={"id": 1, "method": method, "params": params}
        ).json()

    tools = {t["name"]: t for t in rpc("tools/list")["result"]["tools"]}
    assert (
        "experiment_submit_review" not in tools
        and tools["experiment_dispatch"]["annotations"]["idempotentHint"]
    )
    eid = await start(g, project)
    await ready(g, eid)
    args = decision(poll(g), "continue", next_task="Inspect a new metric")
    ack = rpc("tools/call", name="experiment_dispatch", arguments=args)["result"][
        "structuredContent"
    ]
    assert ack["status"] == "queued" and g.task_store.claim()["id"] == ack["task_id"]


@pytest.mark.parametrize("kind", ["bind", "review"])
async def test_upgrade_preserves_old_work_without_executing_future_plan(site, kind):
    project, _, _, _, build = site
    g = build()
    args = plan(project, "first task", "not authorized as a dynamic follow-up")
    original = (await tool(g, "experiment_start", **args))["structuredContent"]
    eid, first = original["experiment_id"], original["current_task_id"]
    if kind == "review":
        t = g.task_store.claim()
        with g.task_store.transaction() as db:
            g.task_store.finish(db, t, "succeeded", result="original result")
        g.experiments.advance()
    current = (await g.experiment_status(experiment_id=eid))["current_task_id"]
    with g.task_store.transaction() as db:
        db.execute("INSERT INTO chrome_experiments VALUES (?,?)", (eid, URL))
        db.execute(
            "INSERT INTO chrome_handoffs(task,experiment,kind,receipt,state) "
            "VALUES(?,?,?,'old-receipt','sent')",
            (current, eid, kind),
        )
        db.execute("ALTER TABLE chrome_handoffs RENAME COLUMN dispatch TO old_fixture")
    g = build()
    g.experiments.advance()
    assert not g.task_store.claim()
    status = await g.experiment_status(experiment_id=eid)
    assert "plan" not in status and status["current_task_id"] == first
    if kind == "bind":
        assert status["status"] == "paused" and poll(g)["action"] == "idle"
        await tool(
            g,
            "experiment_resume",
            experiment_id=eid,
            after_task_id=first,
            instruction="Explicitly authorized first task",
        )
        assert g.task_store.claim()["prompt"] == "Explicitly authorized first task"
    else:
        assert status["execution_evidence"]["executor_report"] == "original result"
        work = poll(g)
        assert work["packet"]["handoff_id"] == first and work["packet"]["receipt"] != "old-receipt"
        await dispatch(g, decision(work))
        assert not g.task_store.claim()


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
    eid = await start(g, project, "check")
    await ready(g, eid)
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
    assert work["packet"]["kind"] == "completion" and URL in work["instructions"]
    assert work["instructions"].split("\nMessage to locate or deliver:\n")[-1] == work["message"]
    assert poll(g)["action"] == "idle"
    tid = work["packet"]["handoff_id"]
    result = subprocess.check_output(
        [*cmd, "--report", tid, work["lease"]],
        input=b'{"status":"sent"}',
    )
    assert result.strip() == b"sent"
    assert not g.task_store.claim()
    await dispatch(g, decision(work))
    assert not g.task_store.claim()
    assert observe(URL, work, "nonexistent-fixture-codex")["status"] == "unavailable_before_send"


async def test_cli_driver_confirms_delivery_via_ssh(site, monkeypatch):
    project, _, _, path, build = site
    g = build()
    eid = await start(g, project, "check")
    await ready(g, eid)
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
