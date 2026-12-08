"""Reversible publication of verified ordinary Git checkout files on Linux."""

import ctypes
import os
import shutil
import stat
import uuid
from contextlib import ExitStack, contextmanager

from .task_worktree import CommandFailure, check_write, directory, invalid, remove_empty_directory


async def checkout_options(query, common):
    """Copy inert conversion settings; external attribute sources require a local checkout."""
    attrs = common / "info/attributes"
    if attrs.is_symlink() or attrs.exists() and attrs.stat().st_size:
        invalid("Repository-specific info/attributes requires the local checkout workflow")
    options = []
    for key, default, values in (
        ("core.attributesFile", "/dev/null", {"/dev/null"}),
        ("core.autocrlf", "false", {"true", "false", "input", "yes", "no", "on", "off", "0", "1"}),
        ("core.eol", "native", {"native", "lf", "crlf"}),
        ("core.safecrlf", "false", {"true", "false", "warn", "yes", "no", "on", "off", "0", "1"}),
    ):
        value = (await query(key, default)).strip().lower()
        if value not in values:
            invalid(f"Unsupported checkout setting {key}; use the local workflow")
        options.extend(["-c", key + "=" + value])
    return options


def rename_entry(source_fd, source, dest_fd, dest, *, exchange=False):
    # RENAME_NOREPLACE never clobbers a newly arrived path. RENAME_EXCHANGE
    # atomically installs the new inode while retaining the original for rollback.
    rename = ctypes.CDLL(None, use_errno=True).renameat2
    if rename(source_fd, os.fsencode(source), dest_fd, os.fsencode(dest), 2 if exchange else 1):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), dest)


def signature(info):
    # rename changes ctime, but must preserve the identity, contents and permissions.
    return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns


@contextmanager
def install_file(parent, name, original, source, cleanup):
    slot = ".bridge-checkout-" + uuid.uuid4().hex
    if original is not None:
        current = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if not stat.S_ISREG(current.st_mode) or signature(current) != signature(original):
            invalid(f"Tracked file changed before checkout: {name}")
    installed = None
    if source is not None:
        fd = os.open(slot, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=parent)
        try:
            with os.fdopen(fd, "wb") as out, source.open("rb") as inp:
                shutil.copyfileobj(inp, out)
                os.fchmod(out.fileno(), stat.S_IMODE(os.fstat(inp.fileno()).st_mode))
                out.flush()
                os.fsync(out.fileno())
                installed = signature(os.fstat(out.fileno()))
            rename_entry(parent, slot, parent, name, exchange=original is not None)
        except BaseException:
            os.unlink(slot, dir_fd=parent)
            raise
    else:
        rename_entry(parent, name, parent, slot)

    try:
        if original is not None:
            saved = os.stat(slot, dir_fd=parent, follow_symlinks=False)
            if signature(saved) != signature(original):
                invalid(f"Tracked file changed during checkout: {name}")
        yield
    except BaseException:
        if installed is not None:
            current = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if signature(current) != installed:
                invalid(f"Concurrent edit during checkout rollback: {name}")
        if original is None:
            os.unlink(name, dir_fd=parent)
        else:
            rename_entry(parent, slot, parent, name, exchange=installed is not None)
            if installed is not None:
                os.unlink(slot, dir_fd=parent)
        raise
    else:
        if original is not None:
            cleanup.callback(os.unlink, slot, dir_fd=parent)


@contextmanager
def install_checkout(root, originals, prepared, incoming, policy):
    with ExitStack() as handles, ExitStack() as cleanup, ExitStack() as files:
        parents = {}
        deleted_parents = {}

        def pin(path):
            if path not in parents:
                parents[path] = handles.enter_context(
                    directory(root, path, rollback=True, mode=0o777)
                )
            fd = parents[path]
            if os.readlink(f"/proc/self/fd/{fd}") != str(path):
                invalid("Worktree directory moved during checkout")
            return fd

        for name, original in originals.items():
            target = root / name
            parent = pin(target.parent)
            source = prepared / name if name in incoming else None
            if source is None:
                # Native checkout prunes emptied parents of deleted tracked files.
                # A file-only grant must leave its parent directory in place.
                for path in target.parents:
                    if path == root or path in deleted_parents:
                        break
                    try:
                        check_write(policy, path)
                    except CommandFailure:
                        break
                    deleted_parents[path] = (pin(path.parent), path.name, os.fstat(pin(path)))
            files.enter_context(install_file(parent, target.name, original, source, cleanup))
        yield
        # File contexts register their backup cleanup after these callbacks, so
        # the backups are gone before we try the deepest empty directories.
        for path in sorted(deleted_parents, key=lambda p: len(p.parts)):
            cleanup.callback(remove_empty_directory, *deleted_parents[path], best_effort=True)
