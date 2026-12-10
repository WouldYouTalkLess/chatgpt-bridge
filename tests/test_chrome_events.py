import asyncio
import json
import shlex
import subprocess
import sys
import time

import pytest
from test_chrome_handoffs import URL, report, start
from test_durable_tasks import running
from test_experiments import phase, tool

from codex_chatgpt_bridge.chrome_handoffs import exchange

THREAD = "10000000-0000-0000-0000-000000000007"


async def test_notice_replay_queue_ack_and_late_browser(site):
    project, _, _, _, build = site
    g = build()
    eid = await start(g, project, "check")

    def call(op, notice=None):
        args = {k: notice[k] for k in ("task", "token")} if notice else {}
        return exchange(g.experiments, URL, op, experiment_id=eid, **args)

    first = call("notify")
    assert first["action"] == "notice"
    assert call("notify")["wake_at"] > time.time()
    # Lost SSH after the write and before the queue acknowledgement.
    with g.task_store.transaction() as db:
        db.execute("UPDATE chrome_notices SET retry_at=0")
    g = build()
    second = call("notify")
    assert first["task"] == second["task"] and first["token"] != second["token"]
    assert call("ack-notice", first)["action"] == "stale"
    assert call("take-notice", first)["action"] == "stale"
    assert call("ack-notice", second)["action"] == "queued"
    assert call("notify") == {"action": "idle", "wake_at": None}
    g = build()
    assert call("notify")["action"] == "idle"
    work = call("take-notice", second)
    assert work["action"] == "send"
    assert call("take-notice", second)["action"] == "stale"
    assert call("notify")["wake_at"] > time.time()
    with g.task_store.transaction() as db:
        db.execute("UPDATE chrome_handoffs SET lease_until=0")
    retry = call("notify")
    work = call("take-notice", retry)
    assert work["action"] == "observe"
    assert report(g, work, status="sent") == "sent"
    assert call("notify") == {"action": "idle"}


@pytest.mark.parametrize("disconnect", [False, True])
async def test_ssh_stream_drives_desktop_claim_and_web_review(site, monkeypatch, disconnect):
    project, trace, _, config, build = site
    g = build()
    eid = await start(g, project, "check")
    command = [sys.executable, "-m", "codex_chatgpt_bridge.cli"]
    bin_dir = project.parent / "bin"
    bin_dir.mkdir()
    ssh = bin_dir / "ssh"
    ssh.write_text(
        f"#!{sys.executable}\nimport os, subprocess, sys\nfrom pathlib import Path\n"
        "assert sys.argv[-2] == 'fixture'\n"
        "cmd = 'chrome-events' if 'chrome-events' in sys.argv[-1] else 'chrome-exchange'\n"
        f"with open({str(trace / 'ssh')!r}, 'a') as f: print(cmd, file=f)\n"
        f"args = {[*command, '--config', str(config)]!r} + [cmd]\n"
        f"flag = Path({str(trace / 'disconnect')!r})\n"
        f"if {disconnect} and cmd == 'chrome-events' and not flag.exists():\n"
        "    flag.touch()\n"
        "    with subprocess.Popen(args, stdin=-1, stdout=-1) as child:\n"
        "        child.stdin.write(sys.stdin.buffer.readline()); child.stdin.flush()\n"
        "        for i in range(2):\n"
        "            sys.stdout.buffer.write(child.stdout.readline()); sys.stdout.buffer.flush()\n"
        "        child.stdin.write(sys.stdin.buffer.readline()); child.stdin.close()\n"
        "    sys.exit(255)\n"
        "os.execv(sys.executable, args)\n"
    )
    ssh.chmod(0o700)
    queue = bin_dir / "test-queue"
    queue.write_text(
        f"#!{sys.executable}\nimport json,sys\n"
        f"assert sys.argv[1:5] == ['queue','--thread',{THREAD!r},'--message']\n"
        "print(json.dumps(sys.argv[5]), flush=True)\n"
    )
    queue.chmod(0o700)
    monkeypatch.setenv("PATH", str(bin_dir), prepend=":")
    proc = await asyncio.create_subprocess_exec(
        *command,
        "chrome-relay",
        "--ssh",
        "fixture",
        "--conversation",
        URL,
        "--experiment",
        eid,
        "--desktop-thread",
        THREAD,
        "--codex",
        str(queue),
        stdout=subprocess.PIPE,
    )

    async def deliver(kind):
        line = await asyncio.wait_for(proc.stdout.readline(), timeout=12)
        message = json.loads(line)
        claim, send_report = [shlex.split(s) for s in message.splitlines() if s.startswith("/")]
        work = json.loads(subprocess.check_output(claim))
        assert work["action"] == "send" and work["packet"]["kind"] == kind
        assert json.loads(subprocess.check_output(claim))["action"] == "stale"
        assert work["packet"]["receipt"] not in message
        review = (
            {"verdict": "pass", "reason": "checked", "evidence": "fixture", "next_action": ""}
            if kind == "review"
            else None
        )
        observation = {"status": "sent"}
        assert (
            subprocess.check_output(
                [*send_report, work["lease"]], input=json.dumps(observation).encode()
            ).strip()
            == b"sent"
        )
        ack = await tool(
            g,
            "experiment_submit_review",
            experiment_id=eid,
            handoff_id=work["packet"]["handoff_id"],
            receipt=work["packet"]["receipt"],
            review=review,
        )
        assert ack["structuredContent"]["status"] == "accepted"

    try:
        await deliver("bind")
        async with running(g):
            await deliver("review")
            await phase(g, eid, "completed")
            assert await asyncio.wait_for(proc.stdout.readline(), timeout=10) == b"completed\n"
            assert await asyncio.wait_for(proc.wait(), timeout=5) == 0
        assert (trace / "ssh").read_text().splitlines().count("chrome-events") == 1 + disconnect
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


async def test_idle_subscription_wakes_after_commit_and_closes_on_eof(site):
    project, _, _, config, build = site
    g = build()
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "codex_chatgpt_bridge.cli",
        "--config",
        str(config),
        "chrome-events",
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    try:
        proc.stdin.write(json.dumps({"url": URL}).encode() + b"\n")
        await proc.stdin.drain()
        assert await asyncio.wait_for(proc.stdout.readline(), 5) == b'{"action": "listening"}\n'
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(proc.stdout.readline(), 0.2)
        eid = await start(g, project, "check")
        event = json.loads(await asyncio.wait_for(proc.stdout.readline(), 5))
        assert event["action"] == "notice" and event["experiment_id"] == eid
        proc.stdin.write(json.dumps({"ack": event["token"]}).encode() + b"\n")
        proc.stdin.close()
        assert await asyncio.wait_for(proc.wait(), 5) == 0
        assert exchange(g.experiments, URL, "notify")["wake_at"] is None
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


async def test_sent_event_stream_waits_for_web_callback_without_another_notice(site):
    project, _, _, config, build = site
    g = build()
    eid = await start(g, project, "check")
    work = exchange(g.experiments, URL, experiment_id=eid)
    assert report(g, work, status="sent") == "sent"
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "codex_chatgpt_bridge.cli",
        "--config",
        str(config),
        "chrome-events",
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    try:
        assert exchange(g.experiments, URL, "notify") == {"action": "idle"}
        proc.stdin.write(json.dumps({"url": URL, "experiment_id": eid}).encode() + b"\n")
        await proc.stdin.drain()
        assert (
            json.loads(await asyncio.wait_for(proc.stdout.readline(), 5))["action"] == "listening"
        )
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(proc.stdout.readline(), 0.25)
        await tool(
            g,
            "experiment_submit_review",
            experiment_id=eid,
            handoff_id=work["packet"]["handoff_id"],
            receipt=work["packet"]["receipt"],
            review=None,
        )
        async with running(g):
            event = json.loads(await asyncio.wait_for(proc.stdout.readline(), 8))
            assert event["action"] == "notice" and event["task"] != work["packet"]["handoff_id"]
        proc.stdin.close()
        assert await asyncio.wait_for(proc.wait(), 5) == 0
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
