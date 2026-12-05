import pytest

from codex_chatgpt_bridge.orca_native import OrcaNative, summarize_completion
from codex_chatgpt_bridge.orca_task import output_text


@pytest.fixture
def completion_message():
    return {
        "id": "message_one",
        "type": "worker_done",
        "body": "The test passed.",
        "payload": {"taskId": "task_one", "dispatchId": "ctx_one", "outcome": "succeeded"},
    }


async def test_native_dispatch_and_completion(monkeypatch, completion_message):
    client = OrcaNative("/path/to/orca-ide")
    commands = []

    async def command(*args, stdin=None, **opts):
        commands.append(args)
        if args[:2] == ("terminal", "create"):
            return {"ok": True, "result": {"terminal": {"handle": "term_coord"}}}
        if args[:2] == ("orchestration", "run-create"):
            assert args[-2:] == ("--from", "term_coord")
            return {"ok": True, "result": {"runId": "run_one"}}
        if args[:2] == ("orchestration", "worker-start"):
            assert stdin == b"prompt"
            assert args[args.index("--spec-file") :][:2] == ("--spec-file", "-")
            return {
                "ok": True,
                "result": {
                    "state": "ready",
                    "taskId": "task_one",
                    "dispatchId": "ctx_one",
                    "effects": [
                        {"kind": "worktree", "id": "repo_id::/fixture/bridge-worktree"},
                        {"kind": "dispatch_input", "id": "structworker_one"},
                    ],
                },
            }
        if args[:2] == ("orchestration", "check"):
            assert "--peek" in args and "term_coord" in args
            return {"ok": True, "result": {"messages": [completion_message]}}
        assert args[:2] in (("orchestration", "worker-stop"), ("terminal", "close"))
        return {"ok": True, "result": {}}

    monkeypatch.setattr(client, "command", command)
    receipt = await client.call(
        "dispatch", name="bridge-task", repo="path:/project", spec="prompt", baseBranch="base"
    )
    assert receipt["ok"] and receipt["terminal_handle"] == "structworker_one"
    assert receipt["worktree"] == "/fixture/bridge-worktree"
    assert receipt["coordinator_handle"] == "term_coord"
    result = await client.call("await", runId="run_one", types="worker_done")
    assert result["summary"]["worker_done"]["taskId"] == "task_one"
    assert result["summary"]["worker_done"]["outcome"] == "succeeded"
    await client.call("stop", dispatchId="ctx_one")
    assert commands[-2] == ("orchestration", "worker-stop", "--dispatch", "ctx_one")
    assert commands[-1] == ("terminal", "close", "--terminal", "term_coord")


def test_native_completion_checks_dispatch_and_lifecycle(completion_message):
    assert summarize_completion([completion_message], "ctx_other") == {"status": "empty"}
    completion_message["payload"]["_orcaLifecycleRejection"] = "fixture"
    assert summarize_completion([completion_message], "ctx_one")["status"] == "rejected_worker_done"


def test_native_transcript_reads_visible_blocks_and_tool_results():
    transcript = {
        "transcript": {
            "messages": [
                {"role": "user", "blocks": [{"type": "text", "text": "Injected worker prompt"}]},
                {
                    "role": "assistant",
                    "blocks": [
                        {"type": "thinking", "text": "Internal thought"},
                        {"type": "tool-call", "text": "Raw arguments"},
                        {"type": "text", "text": "Running tests."},
                    ],
                },
                {"role": "tool", "blocks": [{"type": "tool-result", "output": "Tests passed."}]},
            ]
        }
    }
    assert output_text(transcript) == "Running tests.\nTests passed."
