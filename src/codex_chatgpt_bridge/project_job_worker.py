"""One trusted local supervisor per job, launched independently of the HTTP service."""

import asyncio
import json
import os
import signal
import sys
import time
from contextlib import ExitStack, suppress
from pathlib import Path

from .config import load_config
from .gateway import LocalGateway
from .gpu_jobs import spawn_gpu_command
from .project_command import spawn_project_command
from .project_jobs import LOG_LIMIT, input_directory, lookup
from .task_mounts import MountTargets
from .task_store import TaskError, process_identity


class JobOutput:
    """Redact complete lines before persistence. Drop overlong lines and PEM bodies."""

    def __init__(self, store, job_id):
        self.store = store
        self.job_id = job_id
        self.pending = b""
        self.oversize = False
        self.in_key = False

    def feed(self, data, eof=False):
        lines = (self.pending + data).split(b"\n")
        self.pending = b"" if eof else lines.pop()
        output = []
        for index, line in enumerate(lines):
            key_start = b"-----BEGIN " in line and b"PRIVATE KEY-----" in line
            key_end = b"-----END " in line and b"PRIVATE KEY-----" in line
            if self.in_key or key_start or key_end:
                if not self.in_key:
                    output.append("[REDACTED]\n")
                self.in_key = not key_end
            elif self.oversize or len(line) > 16000:
                output.append("[long output line omitted]\n")
            else:
                ending = "" if eof and index == len(lines) - 1 else "\n"
                output.append(self.store.redact(line.decode(errors="replace")) + ending)
            self.oversize = False
        if len(self.pending) > 16000:
            if b"-----BEGIN " in self.pending and b"PRIVATE KEY-----" in self.pending:
                self.in_key = True
            self.pending = self.pending[-128:]
            self.oversize = True
        return "".join(output)

    def append(self, text):
        if not text:
            return
        with self.store.transaction() as db:
            row = lookup(db, self.job_id)
            combined = row["log"] + text
            db.execute(
                "UPDATE project_jobs SET log=?,log_offset=log_offset+?,log_updated=? WHERE id=?",
                (
                    combined[-LOG_LIMIT:],
                    max(0, len(combined) - LOG_LIMIT),
                    time.time(),
                    self.job_id,
                ),
            )

    async def drain(self, stream):
        while block := await stream.read(32768):
            self.append(self.feed(block))
            # Give deadline and grant checks a turn even on an always-readable pipe.
            await asyncio.sleep(0)
        self.append(self.feed(b"", eof=True))


async def supervise(gateway, job_id):
    jobs, store = gateway.project_jobs, gateway.task_store
    store.setup()
    identity = process_identity(os.getpid())
    if not identity:
        raise TaskError("Cannot identify the local job supervisor")
    with store.transaction() as db:
        claimed = db.execute(
            "UPDATE project_jobs SET state='running',started=?,pid=?,identity=? "
            "WHERE id=? AND state='queued'",
            (time.time(), os.getpid(), identity, job_id),
        )
        if not claimed.rowcount:
            return
        row = lookup(db, job_id)
        task = store.task(db, row["task"]) if row["task"] else None
    permissions = json.loads(row["permissions"])
    scope = json.loads(task["scope"] if task else row["direct_scope"])
    root = Path(scope["cwd"])
    resources = ExitStack()
    mounts = MountTargets()
    proc = drain = None
    state, reason, code = "interrupted", "Supervisor stopped before confirming the outcome", None
    try:
        while True:
            with store.transaction(False) as db:
                cancel = lookup(db, job_id)["cancel"]
                parent = store.task(db, task["id"]) if task else None
            if cancel or (
                parent and parent["state"] in {"cancelled", "cancelling", "failed", "abandoned"}
            ):
                state, reason = "cancelled", "Cancellation requested or parent task stopped"
                break
            if time.time() >= row["deadline"]:
                state, reason = "timed_out", "Original absolute job deadline reached"
                break
            current = jobs.permissions(task) if task else jobs.direct_permissions(scope)
            gpu = permissions.get("gpu")
            if gpu:
                current = jobs.with_gpu(current, scope, gpu["gpu_ids"])
            if current != permissions:
                raise TaskError("Project permissions changed during the job")
            if proc is None:
                argv = json.loads(row["argv"])
                options = {}
                if task is None and scope["interactive"]:
                    directory = input_directory(job_id)
                    directory.mkdir(mode=0o700)
                    socket = directory / "input"
                    resources.callback(directory.rmdir)
                    resources.callback(socket.unlink, missing_ok=True)
                    options["input_socket"] = str(socket)
                if gpu:
                    if not gpu["read_only"]:
                        mounts.prepare(
                            {
                                str(root): "write",
                                **{
                                    str(root / name): "deny"
                                    for name in (".git", ".agents", ".codex", ".aws")
                                },
                            }
                        )
                    proc = await spawn_gpu_command(root, argv, gpu, resources, **options)
                else:
                    mounts.prepare({str(root): "write"})
                    proc = await spawn_project_command(
                        root=root, argv=argv, **permissions, **options
                    )
                drain = asyncio.create_task(JobOutput(store, job_id).drain(proc.stdout))
            if drain.done():
                drain.result()
                if proc.returncode is not None:
                    code = proc.returncode
                    state, reason = (
                        ("succeeded", None) if code == 0 else ("failed", f"Command exited {code}")
                    )
                    break
            delay = min(0.5, max(0, row["deadline"] - time.time()))
            if drain.done():
                await asyncio.sleep(min(delay, 0.02))
            else:
                await asyncio.wait([drain], timeout=delay)
    except TaskError as exc:
        state, reason = "failed", store.redact(str(exc))[:500]
    except Exception as exc:
        state, reason = "failed", "Local job supervisor error: " + type(exc).__name__
    finally:
        if proc:
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            if drain:
                with suppress(Exception):
                    await asyncio.wait_for(drain, 2)
            if proc.returncode is None:
                with suppress(TimeoutError):
                    await asyncio.wait_for(proc.wait(), 2)
            if code is None:
                code = proc.returncode
        mounts.close()
        with suppress(OSError):
            resources.close()
        with store.transaction() as db:
            db.execute(
                "UPDATE project_jobs SET state=?,finished=?,exit_code=?,reason=? WHERE id=? "
                "AND state='running'",
                (state, time.time(), code, reason, job_id),
            )
            if task:
                store.event(
                    db,
                    task,
                    "project_job_finished",
                    {"job_id": job_id, "status": state, "exit_code": code},
                )


def main(config, legacy, job_id):
    gateway = LocalGateway(load_config(config), config_path=config, session_store_path=legacy)
    asyncio.run(supervise(gateway, job_id))


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3])
