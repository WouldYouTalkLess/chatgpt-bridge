"""Private stdio adapter for a single managed Codex turn. No shell or file operations."""

import json
import socket
import sys

SERVER = "bridge_project"
JOB = "project_job_start"
JOB_STATUS = "project_job_status"
JOB_RESULT = "project_job_result"
JOB_LOGS = "project_job_logs"
JOB_QUERIES = {JOB_STATUS: "status", JOB_RESULT: "result", JOB_LOGS: "logs"}
SUMMARY_LIMIT = 200
ARGV = {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 128}


def tool_names(*, query_only=False):
    return tuple(JOB_QUERIES) if query_only else (JOB, *JOB_QUERIES)


def definitions(*, query_only=False):
    tools = []
    tools.append(
        {
            "name": JOB,
            "description": "Start a long foreground command in the ordinary scope. Returns "
            "job_id immediately. Reuse the same key within this session. Pass the authorized "
            "timeout_s and any shared absolute campaign deadline_at. Report job_id to the caller. "
            "Use gpu only for authorized GPU work in a locally enabled project. It runs offline "
            "with physical gpu_ids in CUDA order.",
            "inputSchema": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "argv": ARGV,
                    "execution_mode": {
                        "type": "string",
                        "enum": ["codex", "gpu"],
                        "default": "codex",
                    },
                    "gpu_ids": {
                        "type": "array",
                        "items": {"type": "integer", "minimum": 0, "maximum": 65535},
                        "maxItems": 32,
                        "uniqueItems": True,
                    },
                    "summary": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": SUMMARY_LIMIT,
                        "description": "One short sentence in the user's language describing what "
                        "this specific job will do. Name the check or experiment. Shown in "
                        "job status from submission onward. Omit credentials and commands.",
                    },
                    "idempotency_key": {"type": "string", "minLength": 1, "maxLength": 160},
                    "timeout_s": {"type": "integer", "minimum": 1, "maximum": 86400},
                    "deadline_at": {"type": "string", "format": "date-time"},
                },
                "required": ["argv", "summary", "idempotency_key", "timeout_s"],
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": True},
        }
    )
    for name, description in (
        (JOB_STATUS, "Read current job status and absolute deadline."),
        (JOB_RESULT, "Read ready, terminal exit code and bounded output; poll until ready."),
        (JOB_LOGS, "Read bounded redacted job output; continue using next_cursor."),
    ):
        fields = {"job_id": {"type": "string", "minLength": 1, "maxLength": 96}}
        if name == JOB_LOGS:
            fields.update(
                cursor={"type": "integer", "minimum": 0, "maximum": 2**53 - 1, "default": 0},
                limit={"type": "integer", "minimum": 1, "maximum": 16000, "default": 4000},
            )
        tools.append(
            {
                "name": name,
                "description": description
                + " Only jobs owned by the current Bridge session are accessible.",
                "inputSchema": {
                    "type": "object",
                    "properties": fields,
                    "required": ["job_id"],
                    "additionalProperties": False,
                },
                "annotations": {
                    "readOnlyHint": True,
                    "destructiveHint": False,
                    "openWorldHint": False,
                },
            }
        )
    allowed = tool_names(query_only=query_only)
    return [tool for tool in tools if tool["name"] in allowed]


def main(address, *, query_only=False):
    tools = definitions(query_only=query_only)
    allowed = {tool["name"] for tool in tools}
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
            result = {"tools": tools}
        elif method == "tools/call":
            if q["params"].get("name") not in allowed:
                result = {
                    "content": [{"type": "text", "text": "Unknown project operation"}],
                    "isError": True,
                }
            else:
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
    main(sys.argv[1], query_only="--query-only" in sys.argv[2:])
