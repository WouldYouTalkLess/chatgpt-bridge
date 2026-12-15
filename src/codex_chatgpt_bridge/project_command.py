"""Run a detached experiment through the configured local Codex App Server."""

import asyncio
import base64
import json
import subprocess
import sys
from pathlib import Path


async def spawn_project_command(root, argv, executable, permission_profile):
    from . import job_exec_guard

    return await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        str(Path(job_exec_guard.__file__).resolve()),
        sys.executable,
        "-I",
        str(Path(__file__).resolve()),
        executable,
        permission_profile or "",
        *argv,
        cwd=root,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        start_new_session=True,
    )


def run(executable, profile, argv):
    cwd = str(Path.cwd())
    with subprocess.Popen(
        [executable, "app-server", "--listen", "stdio://"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as server:

        def send(frame):
            server.stdin.write(json.dumps(frame).encode() + b"\n")
            server.stdin.flush()

        def reply(seq):
            for line in server.stdout:
                msg = json.loads(line)
                if msg.get("id") == seq and "method" not in msg:
                    if "error" in msg:
                        error = msg["error"]
                        detail = error.get("message") if isinstance(error, dict) else None
                        reason = detail[:600] if isinstance(detail, str) else "Unknown RPC error"
                        raise RuntimeError(f"Codex rejected the experiment request: {reason}")
                    return msg["result"]
                if msg.get("method") == "command/exec/outputDelta":
                    data = msg["params"]
                    if data["processId"] == "experiment":
                        sys.stdout.buffer.write(
                            base64.b64decode(data["deltaBase64"], validate=True)
                        )
                        sys.stdout.buffer.flush()
                elif "method" in msg and "id" in msg:
                    send(
                        {
                            "id": msg["id"],
                            "error": {
                                "code": -32601,
                                "message": "Unavailable during detached execution",
                            },
                        }
                    )
            raise RuntimeError("Codex closed before confirming the experiment outcome")

        try:
            send(
                {
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "clientInfo": {"name": "bridge_experiment", "version": "1"},
                        "capabilities": {"experimentalApi": True},
                    },
                }
            )
            reply(1)
            send({"method": "initialized", "params": {}})
            params = {
                "cwd": cwd,
                "command": argv,
                "processId": "experiment",
                "streamStdoutStderr": True,
                "disableTimeout": True,
                "disableOutputCap": True,
            }
            if profile:
                params["permissionProfile"] = profile
            send({"id": 2, "method": "command/exec", "params": params})
            return reply(2)["exitCode"]
        finally:
            server.stdin.close()
            server.terminate()


if __name__ == "__main__":
    try:
        sys.exit(run(sys.argv[1], sys.argv[2], sys.argv[3:]))
    except (RuntimeError, OSError, ValueError, KeyError) as exc:
        print(
            "Codex experiment failed:",
            str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__,
            file=sys.stderr,
        )
        sys.exit(1)
