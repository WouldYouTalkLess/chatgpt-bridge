"""Private stdio adapter for a single reviewed Codex turn. No shell or file operations."""

import json
import socket
import sys

SERVER = "bridge_project"
BASE = "project_exec"
JOB = "project_job_start"
REVIEW = "reviewed_project_exec"
FILE = "reviewed_file_change"
GIT = "reviewed_git"
REVIEWED = (REVIEW, FILE, GIT)
ARGV = {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 128}


def definitions(global_files=False):
    tools = []
    for name, description in (
        (
            BASE,
            "Execute argv within the current task scope. To edit a normal project file use "
            '["apply_patch", "<complete patch>"]. Paths are relative to the task cwd or absolute.',
        ),
        (
            REVIEW,
            "Request official one-time approval to execute exactly argv with additional write "
            "access to one locally authorized directory. Include absolute write_path and "
            "justification. Git metadata permits git worktree add (--detach | -b NEW_BRANCH) "
            "[--no-checkout] DEST (HEAD | FULL_COMMIT_SHA). DEST is a new path in the project.",
        ),
    ):
        fields = {"argv": ARGV}
        if name == REVIEW:
            fields.update(write_path={"type": "string"}, justification={"type": "string"})
        tools.append(
            {
                "name": name,
                "description": description,
                "inputSchema": {
                    "type": "object",
                    "properties": fields,
                    "required": list(fields),
                    "additionalProperties": False,
                },
                "annotations": {
                    "readOnlyHint": False,
                    "destructiveHint": True,
                    "openWorldHint": False,
                },
            }
        )
    tools.append(
        {
            "name": JOB,
            "description": "Start a long foreground command in the ordinary scope. Returns "
            "job_id immediately. Reuse the same key within this session. Pass the authorized "
            "timeout_s and any shared absolute campaign deadline_at. Report job_id to the caller.",
            "inputSchema": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "argv": ARGV,
                    "idempotency_key": {"type": "string", "minLength": 1, "maxLength": 160},
                    "timeout_s": {"type": "integer", "minimum": 1, "maximum": 86400},
                    "deadline_at": {"type": "string", "format": "date-time"},
                },
                "required": ["argv", "idempotency_key", "timeout_s"],
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": True},
        }
    )
    tools.append(
        {
            "name": GIT,
            "description": "Request official approval for a single git add -- FILE ... "
            "or git commit -m MESSAGE in a worktree. Provide its absolute worktree "
            "root, current branch and the full HEAD commit ID. For commit include "
            "staged_paths listing every staged file. Use literal relative file names.",
            "inputSchema": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "worktree": {"type": "string"},
                    "branch": {"type": "string"},
                    "expected_head": {"type": "string"},
                    "argv": ARGV,
                    "staged_paths": ARGV,
                    "justification": {"type": "string"},
                },
                "required": ["worktree", "branch", "expected_head", "argv", "justification"],
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": False},
        }
    )
    if global_files:
        tools.append(
            {
                "name": FILE,
                "description": "Review one external file operation once. "
                "Use a canonical absolute path and justification. create/replace take literal "
                "UTF-8 content (<=256 KiB); replace/delete require expected_sha256 of the "
                "existing file. mkdir creates one new directory. No shell. In private stores "
                "only ordinary documents are eligible; do not read protected files.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "operation": {
                            "type": "string",
                            "enum": ["create", "replace", "delete", "mkdir"],
                        },
                        "path": {"type": "string"},
                        "justification": {"type": "string"},
                        "content": {"type": "string"},
                        "expected_sha256": {"type": "string"},
                    },
                    "required": ["operation", "path", "justification"],
                    "additionalProperties": False,
                },
                "annotations": {
                    "readOnlyHint": False,
                    "destructiveHint": True,
                    "openWorldHint": False,
                },
            }
        )
    return tools


def main(address, global_files=False):
    for line in sys.stdin:
        q = json.loads(line)
        if "id" not in q:
            continue
        method = q.get("method")
        if method == "initialize":
            result = {
                "protocolVersion": q["params"]["protocolVersion"],
                "serverInfo": {"name": SERVER, "version": "1"},
                "capabilities": {"tools": {}},
            }
        elif method == "tools/list":
            result = {"tools": definitions(global_files)}
        elif method == "tools/call":
            with socket.socket(socket.AF_UNIX) as conn:
                conn.settimeout(130)
                conn.connect(address)
                conn.sendall(json.dumps(q["params"]).encode() + b"\n")
                data = conn.makefile("rb").readline(256_000)
            result = json.loads(data)
        elif method == "ping":
            result = {}
        else:
            print(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": q["id"],
                        "error": {"code": -32601, "message": "Unsupported request"},
                    }
                ),
                flush=True,
            )
            continue
        print(json.dumps({"jsonrpc": "2.0", "id": q["id"], "result": result}), flush=True)


if __name__ == "__main__":
    main(sys.argv[1], "--global-files" in sys.argv[2:])
