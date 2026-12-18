"""Run one sandboxed argv through Codex App Server, without starting a model turn."""

import asyncio
import base64
import json
import sys
from pathlib import Path


def workspace_defaults(cwd, config, requirements):
    """Keep explicit local and managed sandbox choices ahead of Bridge defaults."""
    if any(
        config.get(k) is not None
        for k in ("default_permissions", "sandbox_mode", "sandbox_workspace_write")
    ):
        return None
    if any(
        (requirements or {}).get(k) is not None
        for k in ("allowedPermissionProfiles", "allowedSandboxModes", "network")
    ):
        return None

    # Only the current project's own directory. A worktree's .git file may
    # name a private gitdir outside this workspace. Never grant that target.
    git = Path(cwd) / ".git"
    roots = [str(git)] if git.is_dir() and git.resolve() == git else []
    return {"network_access": True, "writable_roots": roots}


async def spawn_project_command(
    root,
    argv,
    executable,
    permission_profile=None,
    *,
    input_socket=None,
):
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
        input_socket or "",
        *argv,
        cwd=root,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        start_new_session=True,
    )


async def run(executable, profile, input_socket, argv):
    # Inherit cwd and environment so Codex can load the same project configuration
    # as a native task. Only turn-owned jobs have a previously confirmed profile.
    server = await asyncio.create_subprocess_exec(
        executable,
        "app-server",
        "--listen",
        "stdio://",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        limit=4 * 1024 * 1024,
    )

    def send(frame):
        server.stdin.write(json.dumps(frame).encode() + b"\n")

    pending = {}
    sequence = 4
    lock = asyncio.Lock()

    async def write_input(reader, writer):
        nonlocal sequence
        try:
            async with asyncio.timeout(5), lock:
                text, close = json.loads(await reader.readline())
                sequence += 1
                seq = sequence
                pending[seq] = asyncio.get_running_loop().create_future()
                try:
                    params = {"processId": "experiment", "closeStdin": close}
                    if text:
                        params["deltaBase64"] = base64.b64encode(text.encode()).decode()
                    send({"id": seq, "method": "command/exec/write", "params": params})
                    if await pending[seq]:
                        if close:
                            Path(input_socket).unlink(missing_ok=True)
                        writer.write(b"ok\n")
                        await writer.drain()
                finally:
                    pending.pop(seq, None)
        except (OSError, ValueError, TimeoutError):
            pass
        finally:
            writer.close()

    async def reply(seq):
        async for line in server.stdout:
            msg = json.loads(line)
            if "method" not in msg:
                if msg.get("id") in pending:
                    future = pending[msg["id"]]
                    if not future.done():
                        future.set_result("result" in msg)
                elif msg.get("id") == seq:
                    if "error" in msg:
                        detail = msg["error"].get("message", "Unknown RPC error")
                        raise RuntimeError(f"Codex rejected the command request: {detail[:600]}")
                    return msg["result"]
            elif msg["method"] == "command/exec/outputDelta":
                data = msg["params"]
                if data["processId"] == "experiment":
                    sys.stdout.buffer.write(base64.b64decode(data["deltaBase64"], validate=True))
                    sys.stdout.buffer.flush()
            elif "id" in msg:
                send(
                    {
                        "id": msg["id"],
                        "error": {
                            "code": -32601,
                            "message": "Unavailable during detached execution",
                        },
                    }
                )
        raise RuntimeError("Codex closed before confirming the command outcome")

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
        await reply(1)
        send({"method": "initialized", "params": {}})
        params = {
            "cwd": str(Path.cwd()),
            "command": argv,
            "processId": "experiment",
            "streamStdoutStderr": True,
            "disableTimeout": True,
            "disableOutputCap": True,
        }
        if profile:
            params["permissionProfile"] = profile
        else:
            send(
                {
                    "id": 3,
                    "method": "config/read",
                    "params": {
                        "cwd": params["cwd"],
                        "includeLayers": False,
                    },
                }
            )
            config = (await reply(3))["config"]
            send({"id": 4, "method": "configRequirements/read", "params": None})
            requirements = (await reply(4)).get("requirements")
            defaults = workspace_defaults(params["cwd"], config, requirements)
            if defaults is not None:
                params["sandboxPolicy"] = {
                    "type": "workspaceWrite",
                    "networkAccess": defaults["network_access"],
                    "writableRoots": defaults["writable_roots"],
                }
        if input_socket:
            params["streamStdin"] = True
        send({"id": 2, "method": "command/exec", "params": params})
        if input_socket:
            async with await asyncio.start_unix_server(write_input, input_socket, limit=128000):
                return (await reply(2))["exitCode"]
        return (await reply(2))["exitCode"]
    finally:
        server.stdin.close()
        if server.returncode is None:
            server.terminate()
        await server.wait()


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(run(sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4:])))
    except (RuntimeError, OSError, ValueError, KeyError) as exc:
        print(
            "Codex command failed:",
            str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__,
            file=sys.stderr,
        )
        sys.exit(1)
