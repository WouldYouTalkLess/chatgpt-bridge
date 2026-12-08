"""Private stdio adapter for a single managed Codex turn. No shell or file operations."""

import json
import socket
import sys

SERVER = "bridge_project"
BASE = "project_exec"
JOB = "project_job_start"
JOB_STATUS = "project_job_status"
JOB_RESULT = "project_job_result"
JOB_LOGS = "project_job_logs"
JOB_QUERIES = {JOB_STATUS: "status", JOB_RESULT: "result", JOB_LOGS: "logs"}
REVIEW = "reviewed_project_exec"
FILE = "reviewed_file_change"
GIT = "reviewed_git"
GIT_INSPECT = "git_transaction_inspect"
REVIEWED = (REVIEW, FILE, GIT)
ARGV = {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 128}


def tool_names(global_files=False, *, job_only=False, query_only=False):
    if query_only:
        return tuple(JOB_QUERIES)
    if job_only:
        return (JOB, *JOB_QUERIES)
    return (BASE, JOB, *JOB_QUERIES, REVIEW, GIT, GIT_INSPECT) + ((FILE,) if global_files else ())


def definitions(global_files=False, *, job_only=False, query_only=False):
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
    tools.append(
        {
            "name": GIT,
            "description": "Request official Auto-review for one Git mutation or remote action. "
            "Use project_exec for direct read-only Git queries. Bind argv to the absolute "
            "registered worktree, checked-out branch and full expected_head (explicit null for "
            "add, first commit or local identity on an unborn primary branch). Compatible "
            "syntax is default; strict is optional. Broad add (-A, -u, directory or .) requires "
            "exact affected_paths and is checked against observed effects. Multiple -m/--message "
            "arguments are supported; commit requires all staged_paths. Create one new primary "
            "local branch or lightweight tag at HEAD or a full commit ID; repository-local "
            "user.name/user.email changes are supported. For merge --ff-only supply the full "
            "target commit ID. Remote fetch/ls-remote/push require an explicit HTTPS URL and "
            "one full ref (push HEAD:refs/heads/NAME). Pull takes --ff-only, --no-rebase or "
            "--rebase followed by an HTTPS URL and refs/heads/NAME. For offline native "
            "metadata changes declare config_keys or create_ref. Each receipt covers one call.",
            "inputSchema": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "worktree": {"type": "string"},
                    "branch": {"type": "string"},
                    "expected_head": {
                        "type": ["string", "null"],
                        "description": "Full current commit ID, or explicit null for add or "
                        "first commit or local identity on an unborn primary branch.",
                    },
                    "syntax_mode": {
                        "type": "string",
                        "enum": ["compatible", "strict"],
                        "default": "compatible",
                        "description": "Use compatible native syntax with the same reviewed "
                        "effect boundaries, or select legacy strict syntax.",
                    },
                    "target_head": {
                        "type": "string",
                        "description": "Full destination commit for switch/checkout NAME",
                    },
                    "argv": ARGV,
                    "transaction_id": {
                        "type": "string",
                        "description": "Durable integration ID; choose a new literal "
                        "ID at start and reuse it across turns.",
                    },
                    "transaction_action": {
                        "type": "string",
                        "enum": ["start", "step", "publish", "discard"],
                        "description": "Start native integration with full commit IDs; "
                        "step with native add/rm/continue/skip/abort/commit or apply_patch argv; "
                        "publish a ready candidate with exact affected_paths; discard privately. "
                        "Publish and discard omit argv. Use git_transaction_inspect for state.",
                    },
                    "revision": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "Current durable candidate revision, required after start.",
                    },
                    "config_keys": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 32,
                        "uniqueItems": True,
                        "items": {"type": "string"},
                        "description": "Permitted repository-local keys. For git remote add origin "
                        "URL declare remote.origin.url and remote.origin.fetch. Remote url, "
                        "pushurl, the default fetch mapping and user.name/email are supported.",
                    },
                    "create_ref": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {"name": {"type": "string"}, "target": {"type": "string"}},
                        "required": ["name", "target"],
                        "description": "Allow creation of exactly one refs/heads/ or refs/tags/ "
                        "ref at the specified full commit ID, in the primary worktree.",
                    },
                    "staged_paths": ARGV,
                    "affected_paths": {
                        "type": "array",
                        "items": {"type": "string"},
                        "maxItems": 512,
                        "description": (
                            "Explicit worktree-relative paths. For literal add, match argv paths; "
                            "for broad add, list exactly every intended changed file. For commit, "
                            "match staged_paths. For other local "
                            "operations, list the exact affected paths."
                        ),
                    },
                    "justification": {"type": "string"},
                },
                "required": ["worktree", "branch", "expected_head", "justification"],
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": True},
        }
    )
    tools.append(
        {
            "name": GIT_INSPECT,
            "description": "Inspect a session-owned durable Git transaction. Returns current "
            "revision, state, candidate HEAD, conflicts and affected paths. Optionally read one "
            "UTF-8 candidate file by its exact worktree-relative path. "
            "No real checkout is changed.",
            "inputSchema": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "transaction_id": {"type": "string"},
                    "path": {"type": "string"},
                },
                "required": ["transaction_id"],
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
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
    allowed = tool_names(global_files, job_only=job_only, query_only=query_only)
    return [tool for tool in tools if tool["name"] in allowed]


def main(address, global_files=False, *, job_only=False, query_only=False):
    tools = definitions(global_files, job_only=job_only, query_only=query_only)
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
    main(
        sys.argv[1],
        "--global-files" in sys.argv[2:],
        job_only="--job-only" in sys.argv[2:],
        query_only="--query-only" in sys.argv[2:],
    )
