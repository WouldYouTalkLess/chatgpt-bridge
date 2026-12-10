"""Cross-process wakeups for Chrome handoffs. The SQLite ledger owns delivery state."""

import errno
import os
import select
import stat
from contextlib import contextmanager, suppress
from pathlib import Path
from uuid import uuid4


def channel_dir(path):
    return path.with_name(path.name + ".chrome-events")


@contextmanager
def subscribe(path):
    directory = channel_dir(path)
    directory.mkdir(mode=0o700, exist_ok=True)
    name = uuid4().hex
    staging = directory / ("." + name)
    live = directory / name
    os.mkfifo(staging, 0o600)
    try:
        with open(staging, "rb+", buffering=0, opener=_nonblocking) as pipe:
            # Publish only after opening the reader. A writer may safely remove an orphan.
            staging.rename(live)
            yield pipe
    finally:
        live.unlink(missing_ok=True)
        staging.unlink(missing_ok=True)


def _nonblocking(path, flags):
    return os.open(path, flags | os.O_NONBLOCK | os.O_NOFOLLOW)


def signal_change(db):
    # Called under the writer lock. Woken subscribers take BEGIN IMMEDIATE for their
    # snapshot, so they see the commit (or rollback) even if the writer exits abruptly.
    path = Path(db.execute("PRAGMA database_list").fetchone()[2])
    directory = channel_dir(path)
    try:
        entries = list(directory.iterdir())
    except FileNotFoundError:
        return
    for entry in entries:
        if entry.name.startswith("."):
            continue
        try:
            fd = os.open(entry, os.O_WRONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
            try:
                if stat.S_ISFIFO(os.fstat(fd).st_mode):
                    os.write(fd, b"1")
            finally:
                os.close(fd)
        except (FileNotFoundError, BlockingIOError):
            pass  # An already full pipe is also a pending wakeup.
        except OSError as exc:
            if exc.errno not in {errno.ENXIO, errno.EPIPE}:
                raise
            with suppress(FileNotFoundError):
                entry.unlink()


def wait_for_change(pipe, client, timeout):
    ready, _, _ = select.select([pipe, client], [], [], timeout)
    if client in ready:
        # The protocol sends acknowledgements only immediately after a notification.
        if client.readline():
            raise ValueError("Unexpected Chrome event acknowledgement")
        return False
    if pipe in ready:
        os.read(pipe.fileno(), 65536)
    return True
