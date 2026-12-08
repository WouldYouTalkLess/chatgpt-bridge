"""Inspect persistent index features that Git tree IDs do not describe."""

from .task_worktree import invalid


def index_version(data, oid_size, *, allow_monitor_cache=False):
    if len(data) < 12 + oid_size or data[:4] != b"DIRC":
        invalid("Invalid Git index header")
    version = int.from_bytes(data[4:8], "big")
    if version not in (2, 3, 4):
        invalid("Unsupported Git index version")
    end = len(data) - oid_size
    pos = 12
    for _ in range(int.from_bytes(data[8:12], "big")):
        start = pos
        pos += 40 + oid_size
        if pos + 2 > end:
            invalid("Incomplete Git index entry")
        flags = int.from_bytes(data[pos : pos + 2], "big")
        pos += 2
        if flags & 0x4000:
            pos += 2
        if version == 4:
            while pos < end and data[pos] & 0x80:
                pos += 1
            pos += 1
        nul = data.find(b"\0", pos, end)
        if nul < 0:
            invalid("Incomplete Git index pathname")
        pos = nul + 1
        if version < 4:
            pos = start + ((pos - start + 7) // 8) * 8
    while pos < end:
        kind = data[pos : pos + 4]
        if pos + 8 > end or (
            kind not in (b"TREE", b"EOIE", b"IEOT")
            and not (allow_monitor_cache and kind == b"FSMN")
        ):
            invalid("Unsupported persistent Git index extension; use the local workflow")
        pos += 8 + int.from_bytes(data[pos + 4 : pos + 8], "big")
    if pos != end:
        invalid("Invalid Git index length")
    return version
