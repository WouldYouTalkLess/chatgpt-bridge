"""Shared restricted Codex launcher for interactive commands and background experiments."""

import asyncio
import json
import sys
from pathlib import Path
from uuid import uuid4

from . import review_exec_guard
from .task_policy import network_args


async def spawn_project_command(
    root, policy, argv, executable, network_access, private_network_access, *, merge_stderr=True
):
    policy = dict(policy)
    patch_dir = Path(__file__).resolve().parent / "bin"
    policy[str(patch_dir)] = "read"
    policy[executable] = "read"
    if argv[0] == "apply_patch":
        argv = [str(patch_dir / "apply_patch"), *argv[1:]]
    profile = "bridge_command_" + uuid4().hex
    conf = (
        "permissions."
        + profile
        + ".filesystem={"
        + ", ".join(json.dumps(k) + "=" + json.dumps(v) for k, v in policy.items())
        + "}"
    )
    return await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        str(Path(review_exec_guard.__file__).resolve()),
        executable,
        "sandbox",
        "-C",
        str(root),
        "-P",
        profile,
        "-c",
        conf,
        *network_args(profile, network_access, private_network_access=private_network_access),
        "--",
        *argv,
        cwd=root,
        env={
            "HOME": str(Path.home()),
            "PATH": f"{patch_dir}:/usr/bin:/bin",
            "BRIDGE_CODEX_EXECUTABLE": executable,
            "LANG": "C.UTF-8",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ALLOW_PROTOCOL": "",
        },
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT if merge_stderr else asyncio.subprocess.PIPE,
        start_new_session=True,
    )
