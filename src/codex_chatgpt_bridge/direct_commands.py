"""Direct command admission and interactive input. No native conversation is created."""

import asyncio
import json
import os
import time
from datetime import datetime
from uuid import uuid4

from .project_jobs import check_capacity, input_directory, lookup, receipt, validate_command
from .task_policy import native_scope
from .task_store import TaskError, audit, canonical, digest, reconcile_jobs
from .task_tools import BackgroundCommand, Command


def register(gateway, command: Command):
    background = isinstance(command, BackgroundCommand)
    scope = {**native_scope(command.cwd), "interactive": background and command.interactive}
    permissions = gateway.project_jobs.direct_permissions(scope)
    permissions = gateway.project_jobs.with_gpu(permissions, scope, command.gpu_ids)
    if background and not gateway._config_path.is_file():
        raise TaskError("Background execution requires a saved Bridge configuration")
    store = gateway.task_store
    argv, timeout_s = command.argv, command.timeout_s
    key = command.idempotency_key if command.idempotency_key is not None else str(uuid4())
    label = validate_command(store, argv, key, timeout_s, command.summary) or "Direct command"
    key = digest(key)
    signature = digest(canonical([scope, argv, timeout_s, background, permissions]))
    store.setup()
    with store.transaction() as db:
        reconcile_jobs(db)
        prev = db.execute(
            "SELECT * FROM project_jobs WHERE task IS NULL AND key_hash=?", (key,)
        ).fetchone()
        if prev:
            if prev["signature"] != signature:
                raise TaskError("Job key already used for a different command, budget or scope")
            return receipt(prev), False
        check_capacity(
            db, {"session": None, "scope": canonical(scope)}, direct=True, gpu_ids=command.gpu_ids
        )
        job_id = str(uuid4())
        stamp = time.time()
        db.execute(
            """INSERT INTO project_jobs(id,key_hash,signature,argv,permissions,state,
                      created,deadline,summary,direct_scope)
               VALUES(?,?,?,?,?,'queued',?,?,?,?)""",
            (
                job_id,
                key,
                signature,
                canonical(argv),
                canonical(permissions),
                stamp,
                stamp + timeout_s,
                label,
                canonical(scope),
            ),
        )
        row = lookup(db, job_id)
    audit("direct_job_registered", job_id=job_id, interactive=scope["interactive"])
    return receipt(row), True


async def submit(gateway, command: Command):
    from .project_job_worker import supervise

    view, fresh = await asyncio.to_thread(register, gateway, command)
    job_id = view["job_id"]
    if isinstance(command, BackgroundCommand):
        if fresh:
            return await asyncio.to_thread(gateway.project_jobs.dispatch, job_id, command.timeout_s)
        return view
    if fresh:
        await supervise(gateway, job_id)
    # A retry can arrive while the original HTTP request is still executing.
    # Keep the original deadline and allow the supervisor time to reap the process.
    deadline = datetime.fromisoformat(view["deadline_at"]).timestamp()
    while True:
        result = await asyncio.to_thread(gateway.project_jobs.query, job_id, "output")
        if result["ready"]:
            return result
        if time.time() >= deadline + 5:
            raise TaskError(
                f"Command outcome not yet confirmed. Check project_job_status for {job_id}"
            )
        await asyncio.sleep(0.1)


async def send_input(gateway, job_id, text, close):
    if not text and not close:
        raise TaskError("Supply text or close stdin")
    view = await gateway.project_job_status(job_id=job_id)
    if not view.get("stdin_ready"):
        raise TaskError("Expected a running interactive direct job")
    directory = input_directory(view["job_id"])
    try:
        async with asyncio.timeout(5):
            info = directory.lstat()
            if directory.is_symlink() or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise TaskError("Private input channel unavailable")
            reader, writer = await asyncio.open_unix_connection(str(directory / "input"))
            try:
                writer.write(json.dumps([text, close], ensure_ascii=False).encode() + b"\n")
                await writer.drain()
                if await reader.readline() != b"ok\n":
                    raise TaskError("Command did not confirm stdin")
            finally:
                writer.close()
    except OSError:
        raise TaskError("Command input unavailable or unconfirmed. Check job logs") from None
    return {"job_id": job_id, "bytes": len(text.encode()), "closed": close}
