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
                assert "tools" not in config
                assert "summary" in definitions["project_job_start"]["inputSchema"]["required"]
                receipt = call(
                    "project_job_start",
                    {
                        "argv": ["/bin/true"],
                        "idempotency_key": "fixture-job",
                        "timeout_s": 60,
                        "summary": "检查后台作业是否能启动。",
                    },
                )
                assert receipt["summary"] == "检查后台作业是否能启动。"
                job_id = receipt["job_id"]
            else:
                assert "project_job_status" in definitions
                job_id = existing_job
            views = {}
            for name in ("project_job_status", "project_job_result", "project_job_logs"):
                assert "tools" not in config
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
    elif m == "configRequirements/read":
        assert p is None
        response(
            req,
            requirements={"allowedApprovalsReviewers": ["user"]}
            if (trace / "managed-user-only").exists()
            else None,
        )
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
        assert "mcp_servers.fixture.enabled" not in p["config"]
        assert not {"approvalPolicy", "permissions", "sandbox"} & p.keys()
        project_tools = p["config"].get("mcp_servers.bridge_project")
        approval = "on-request"
        reviewer = p.get("approvalsReviewer", "user")
        if (trace / "managed-user-only").exists():
            assert reviewer == "user"
        if (trace / "delay-binding").exists():
            while not (trace / "allow-binding").exists():
                time.sleep(0.015)
        profile = ":workspace"
        native = p.get("threadId", str(uuid4()))
        model = p.get("model", "fixture-default")
        effort = p["config"].get("model_reasoning_effort", "low")
        write(
            m,
            native=native,
            profile=profile,
            reviewer=reviewer,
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
        assert p["threadId"] == native
        assert (
            not {"approvalPolicy", "permissions", "sandboxPolicy", "approvalsReviewer"} & p.keys()
        )
        prompt = p["input"][0]["text"]
        turn = str(uuid4())
        common = {"threadId": native, "turnId": turn}
        write(
            "turn",
            native=native,
            prompt=prompt,
            model=p.get("model"),
            effort=p.get("effort"),
            approval=approval,
            native_environment=p.get("environments") != [],
        )
        note("turn/started", threadId=native, turn={"id": turn})
        response(req, turn={"id": turn})
        if prompt in {"human-review-fixture", "cancel-only-fixture"} or (
            p.get("outputSchema") and "dual-approval-fixture" in prompt
        ):
            operation = {"command": "fixture-only", "cwd": cwd}
            if prompt == "cancel-only-fixture":
                operation["availableDecisions"] = ["cancel"]
            emit(
                {
                    "id": "fixture-confirm",
                    "method": "item/commandExecution/requestApproval",
                    "params": {**common, **operation},
                }
            )
            reply = json.loads(next(sys.stdin))
            assert reply["id"] == "fixture-confirm"
            write("human_response", decision=reply["result"]["decision"])
        if p.get("outputSchema"):
            assert p["outputSchema"]["properties"]["verdict"]["enum"] == [
                "pass",
                "rework",
                "blocked",
            ]
            handoff = json.loads(prompt.split("\nHandoff:\n", 1)[1])
            for job in handoff["jobs"]:
                project_job_fixture(project_tools, common, existing_job=job["id"])
        elif "dual-artifact-fixture" in prompt and "Stage 1, round 2." in prompt:
            Path("metric.json").write_text('{"accuracy": 0.42}')
        elif "project-job-fixture" in prompt:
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
        if p.get("outputSchema") and "invalid-review-fixture" not in prompt:
            found = Path("metric.json").is_file()
            verdict = "pass" if found else "rework"
            if "needs-decision-fixture" in prompt:
                verdict = "blocked"
            text = json.dumps(
                {
                    "verdict": verdict,
                    "reason": "metric checked",
                    "evidence": Path("metric.json").read_text() if found else "missing metric.json",
                    "next_action": "" if verdict == "pass" else "Produce metric.json",
                }
            )
        if "secrets" in prompt:
            text = "public " + "sk-proj-" + "x" * 50 + " fixture-connector"
        note(
            "item/completed",
            **common,
            item={"type": "agentMessage", "phase": "final_answer", "text": text},
        )
        status = "failed" if "fail-turn" in prompt else "completed"
        note("turn/completed", threadId=native, turn={"id": turn, "status": status})
