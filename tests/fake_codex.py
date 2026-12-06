"""Stdio Codex App Server fixture. Includes a controllable real child process."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from uuid import uuid4

trace = Path(os.environ["BRIDGE_TEST_TRACE"])
cwd = str(Path.cwd())


def write(kind, **data):
    with (trace / "calls").open("a") as f:
        print(json.dumps({"kind": kind, "pid": os.getpid(), **data}), file=f, flush=True)


def emit(obj):
    print(json.dumps(obj), flush=True)


def note(method, **params):
    emit({"method": method, "params": params})


def response(req, **result):
    emit({"id": req["id"], "result": result})


def project_job_fixture(config, common, existing_job=None):
    assert config is not None, "Project Job tools were not registered"
    with subprocess.Popen(
        [config["command"], *config["args"]],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as adapter:

        def rpc(method, **params):
            adapter.stdin.write(json.dumps({"id": 1, "method": method, "params": params}) + "\n")
            adapter.stdin.flush()
            return json.loads(adapter.stdout.readline())["result"]

        def call(name, args):
            item = {
                "type": "mcpToolCall",
                "server": "bridge_project",
                "id": str(uuid4()),
                "tool": name,
                "arguments": args,
            }
            note("item/started", **common, item=item)
            result = rpc("tools/call", name=name, arguments=args)
            note("item/completed", **common, item=item)
            assert not result["isError"], result
            return json.loads(result["content"][0]["text"])

        try:
            definitions = {t["name"]: t for t in rpc("tools/list")["tools"]}
            receipt = None
            if existing_job is None:
                assert config["tools"]["project_job_start"]["approval_mode"] == "approve"
                receipt = call(
                    "project_job_start",
                    {"argv": ["/bin/true"], "idempotency_key": "fixture-job", "timeout_s": 60},
                )
                job_id = receipt["job_id"]
            else:
                assert "project_job_start" not in definitions
                job_id = existing_job
            views = {}
            for name in ("project_job_status", "project_job_result", "project_job_logs"):
                assert config["tools"][name]["approval_mode"] == "approve"
                assert definitions[name]["annotations"]["readOnlyHint"] is True
                assert definitions[name]["annotations"]["destructiveHint"] is False
                views[name] = call(name, {"job_id": job_id})
                assert views[name]["job_id"] == job_id
            write(
                "project_job" if existing_job is None else "project_job_query",
                tools=list(definitions),
                enabled_tools=config["enabled_tools"],
                receipt=receipt,
                views=views,
                approval=approval,
                reviewer=reviewer,
            )
            forbidden = rpc("tools/call", name="project_job_cancel", arguments={"job_id": job_id})
            assert forbidden["isError"], forbidden
            if existing_job is not None:
                forbidden = rpc("tools/call", name="project_job_start", arguments={})
                assert forbidden["isError"], forbidden
            if approval == "never":
                forbidden = rpc("tools/call", name="reviewed_project_exec", arguments={})
                assert forbidden["isError"], forbidden
        finally:
            adapter.stdin.close()


write("process")
for line in sys.stdin:
    req = json.loads(line)
    m = req.get("method")
    p = req.get("params", {})
    if m == "initialize":
        response(req)
    elif m == "config/read":
        config = {"mcp_servers": {"fixture": {}}}
        if not (trace / "implicit-defaults").exists():
            config.update(model="fixture-default", model_reasoning_effort="xhigh")
        response(req, config=config)
    elif m == "model/list":
        response(
            req,
            data=[
                {
                    "id": "fixture-default",
                    "model": "fixture-default",
                    "isDefault": True,
                    "defaultReasoningEffort": "low",
                }
            ],
            nextCursor=None,
        )
    elif m == "thread/read":
        response(req, thread={"id": p["threadId"], "cwd": cwd})
    elif m in {"thread/start", "thread/resume"}:
        assert p["config"]["mcp_servers.fixture.enabled"] is False
        project_tools = p["config"].get("mcp_servers.bridge_project")
        approval = p["approvalPolicy"]
        reviewer = p.get("approvalsReviewer")
        if (trace / "delay-binding").exists():
            while not (trace / "allow-binding").exists():
                time.sleep(0.015)
        profile = p["permissions"]
        native = p.get("threadId", str(uuid4()))
        model = p.get("model", "fixture-default")
        effort = p["config"].get("model_reasoning_effort", "low")
        write(
            m,
            native=native,
            profile=profile,
            cwd=cwd,
            model=model,
            effort=effort,
            project_job_available=bool(
                project_tools and "project_job_start" in project_tools["enabled_tools"]
            ),
            project_tools=project_tools["enabled_tools"] if project_tools else [],
        )
        response(
            req,
            cwd=cwd,
            thread={"id": native, "cwd": cwd},
            model=model,
            reasoningEffort=effort,
            activePermissionProfile={"id": profile},
            approvalPolicy=approval,
            **({"approvalsReviewer": reviewer} if reviewer else {}),
        )
    elif m == "turn/start":
        assert (
            p["threadId"] == native
            and p["permissions"] == profile
            and p["approvalPolicy"] == approval
        )
        prompt = p["input"][0]["text"]
        turn = str(uuid4())
        common = {"threadId": native, "turnId": turn}
        write("turn", native=native, prompt=prompt, model=p.get("model"), effort=p.get("effort"))
        note("turn/started", threadId=native, turn={"id": turn})
        response(req, turn={"id": turn})
        if "project-job-fixture" in prompt:
            project_job_fixture(project_tools, common)
        elif prompt.startswith("project-job-query-fixture "):
            project_job_fixture(project_tools, common, existing_job=prompt.split()[1])
        note("item/completed", **common, item={"type": "reasoning", "text": "HIDDEN_FIXTURE"})
        note(
            "item/started", **common, item={"type": "commandExecution", "command": "HIDDEN_FIXTURE"}
        )
        note(
            "item/completed",
            **common,
            item={"type": "agentMessage", "phase": "commentary", "text": "public progress"},
        )
        if "activity-progress" in prompt:
            note(
                "item/completed",
                **common,
                item={
                    "type": "agentMessage",
                    "phase": "commentary",
                    "text": "Read fixture-connector\nChecking results",
                },
            )
            note(
                "item/completed",
                threadId=native,
                turnId=str(uuid4()),
                item={"type": "agentMessage", "phase": "commentary", "text": "wrong turn"},
            )
        if "stall" in prompt:
            while not (trace / "release").exists():
                time.sleep(0.015)
        if "activity-progress" in prompt:
            note(
                "item/completed",
                **common,
                item={"type": "commandExecution", "output": "HIDDEN_FIXTURE"},
            )
        if "crash" in prompt:
            sys.exit(7)
        text = "abc123" * 5200 if "large" in prompt else "done"
        if "secrets" in prompt:
            text = "public " + "sk-proj-" + "x" * 50 + " fixture-connector"
        note(
            "item/completed",
            **common,
            item={"type": "agentMessage", "phase": "final_answer", "text": text},
        )
        status = "failed" if "fail-turn" in prompt else "completed"
        note("turn/completed", threadId=native, turn={"id": turn, "status": status})
