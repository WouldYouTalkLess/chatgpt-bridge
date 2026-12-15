"""Local stdio fixture for the orca-mcp action contract."""

import json
import subprocess
import sys
from pathlib import Path

state = Path(sys.argv[1])
receipt = state / "receipt.json"
calls = state / "calls"


def git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)


def action(args):
    name = args["action"]
    with calls.open("a") as log:
        log.write(name + "\n")
    ids = {"run_id": "run_fixture", "task_id": "task_fixture", "dispatch_id": "disp_fixture"}
    if name == "dispatch":
        assert args["agent"] == "codex"
        assert args["setup"] == "skip"
        assert args["worktree"] == "new-top-level"
        project = Path(args["repo"].removeprefix("path:"))
        worktree = state / "worker"
        git(project, "worktree", "add", "--detach", str(worktree), args["baseBranch"])
        (worktree / "committed.py").write_text("value = 2\n")
        git(worktree, "add", "committed.py")
        git(worktree, "commit", "-m", "Change committed file")
        (worktree / "mixed.py").write_text("value = 3\n")
        git(worktree, "add", "mixed.py")
        (worktree / "mixed.py").write_text("value = 4\n")
        (worktree / "new.py").write_text("value = 5\n")
        (worktree / ".env").write_text("DO_NOT_RETURN=fixture\n")
        (worktree / "external.py").symlink_to(state / "outside.py")
        reply = {**ids, "ok": True, "terminal_handle": "term_fixture", "worktree": str(worktree)}
        receipt.write_text(json.dumps(reply))
        if (state / "lost").exists():
            sys.exit(0)
        return reply
    if name == "await":
        assert args["runId"] == ids["run_id"]
        assert args["peek"] is True
        ready = (state / "done").exists() and args["types"] == "worker_done"
        if ready:
            outcome = "failed" if (state / "failed").exists() else "succeeded"
            done = {
                "taskId": ids["task_id"],
                "dispatchId": ids["dispatch_id"],
                "outcome": outcome,
                "body": "Final summary with fixture-bearer",
                "filesModified": ["committed.py", "mixed.py", "new.py"],
            }
            return {"ok": True, **ids, "summary": {"status": "worker_done", "worker_done": done}}
        progress = {
            "type": "status",
            "id": "message_fixture",
            "dispatchId": ids["dispatch_id"],
            "body": "Running the fixtures",
        }
        return {"ok": True, **ids, "summary": {}, "messages": [progress]}
    if name == "cli":
        selector = args["args"][:4]
        tail = ["pytest: 3 passed", "fixture-bearer"]
        if selector == ["orchestration", "worker-read", "--dispatch", ids["dispatch_id"]]:
            read = {"source": "terminal"}
            if not (state / "terminal_fallback").exists():
                read["lines"] = tail
        else:
            assert selector == ["terminal", "read", "--terminal", "term_fixture"]
            read = {"terminal": {"tail": tail}}
        return {"ok": True, "envelope": {"ok": True, "result": read}}
    if name == "release":
        assert args["dispatchId"] == ids["dispatch_id"]
        assert args["terminalHandle"] == "term_fixture"
        return {"ok": True}
    raise AssertionError(name)


for line in sys.stdin:
    request = json.loads(line)
    method = request["method"]
    if method == "initialize":
        result = {
            "protocolVersion": "2025-11-25",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "orca-bridge", "version": "0.3.6"},
        }
    elif method == "notifications/initialized":
        continue
    elif method == "tools/call":
        payload = action(request["params"]["arguments"])
        result = {"content": [{"type": "text", "text": json.dumps(payload)}], "isError": False}
        if request["params"]["arguments"]["action"] == "await":
            result["structuredContent"] = payload
    else:
        raise AssertionError(method)
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
