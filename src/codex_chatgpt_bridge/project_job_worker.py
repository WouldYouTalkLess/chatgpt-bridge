"""One trusted local supervisor per job, launched independently of the HTTP service."""

import asyncio
import json
import os
import signal
import sys
import time
from contextlib import suppress
from pathlib import Path

from .config import load_config
from .gateway import LocalGateway
from .git_operation import direct_git
from .project_command import spawn_project_command
from .project_jobs import LOG_LIMIT, lookup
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
        for line in lines:
            key_start = b"-----BEGIN " in line and b"PRIVATE KEY-----" in line
            key_end = b"-----END " in line and b"PRIVATE KEY-----" in line
            if self.in_key or key_start or key_end:
                if not self.in_key:
                    output.append("[REDACTED]\n")
                self.in_key = not key_end
            elif self.oversize or len(line) > 16000:
                output.append("[long output line omitted]\n")
            elif line or not eof:
                output.append(self.store.redact(line.decode(errors="replace")) + "\n")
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
        task = store.task(db, row["task"])
    permissions = json.loads(row["permissions"])
    root = Path(json.loads(task["scope"])["cwd"])
    proc = drain = None
    mounts = MountTargets()
    state, reason, code = "interrupted", "Supervisor stopped before confirming the outcome", None
    try:
        while True:
            with store.transaction(False) as db:
                cancel = lookup(db, job_id)["cancel"]
                parent = store.task(db, task["id"])
            if cancel or parent["state"] in {"cancelled", "cancelling", "failed", "abandoned"}:
                state, reason = "cancelled", "Cancellation requested or parent task stopped"
                break
            if time.time() >= row["deadline"]:
                state, reason = "timed_out", "Original absolute job deadline reached"
                break
            if jobs.permissions(task) != permissions:
                raise TaskError("Project permissions changed during the job")
            if proc is None:
                argv = json.loads(row["argv"])
                effective = dict(permissions)
                direct = direct_git(argv, effective["policy"])
                if direct:
                    argv, effective["policy"] = direct
                    effective.update(network_access=False, private_network_access=False)
                mounts.prepare(effective["policy"])
                proc = await spawn_project_command(root=root, argv=argv, **effective)
                drain = asyncio.create_task(JobOutput(store, job_id).drain(proc.stdout))
            if drain.done():
                drain.result()
                if proc.returncode is not None:
                    code = proc.returncode
                    state, reason = (
                        ("succeeded", None) if code == 0 else ("failed", f"Command exited {code}")
                    )
                    break
            await asyncio.sleep(min(0.5, max(0, row["deadline"] - time.time())))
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
        with store.transaction() as db:
            db.execute(
                "UPDATE project_jobs SET state=?,finished=?,exit_code=?,reason=? WHERE id=? "
                "AND state='running'",
                (state, time.time(), code, reason, job_id),
            )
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
