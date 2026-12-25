"""The clean-scan mark: skip the every-process holder scan while the sidecar generation is unchanged (t_89d544ee).

The open-path scan (:func:`dbfile.refuse_deleted_wal_generation`) looks for a process that still holds a ``-wal`` /
``-shm`` the paths no longer name. Once a finished scan found none, a new such holder can only appear after the paths
stop naming the files they named then: whoever opens the store meanwhile opens those same files. So a finished, clean
scan records on the main file, in one extended attribute, which sidecars the paths named; an open that finds the same
two files at the paths needs no second scan. A deleted, renamed or replaced sidecar is a different file, and that open
scans in full.

Which files they are is ``(st_dev, st_ino)`` plus a random token that the scan sets on each sidecar, in the same
attribute, before it looks. The number alone is not enough: once a generation is fully closed its numbers are free,
and XFS gives them to the next files at once. The token goes with the inode, so a new file never has it. The token
alone is not enough either: a copy can carry it. A token is set once and then kept, so scans that overlap agree.

The mark is refused, and the open scans, when: it is missing, unreadable or malformed; either sidecar is absent; it was
written by another user, host or pid namespace (they see other processes); it is older than ``MARK_TTL_SECONDS``, which
bounds whatever one scan could not see (a process it could not read, sidecars moved away and later moved back); or the
database file is a symlink (SQLite versions disagree on where its sidecars live). A filesystem that refuses the
attribute, on the main file or on either sidecar, simply never has a mark.

Everything here goes through path calls: no descriptor of the database is opened, because closing one would cancel this
process's POSIX locks on it.
"""

from __future__ import annotations

import functools
import os
import sys
import time
from typing import Optional

from persistence.sqlite._state.common import stat_db_file_identity

MARK_ATTRIBUTE = "user.hermes.wal-scan"
MARK_TTL_SECONDS = 3600.0
_MAX_MARK_BYTES = 512
_TOKEN_BYTES = 16


@functools.cache
def _darwin_libc():
    """macOS has the calls but Python's ``os`` does not wrap them there."""
    import ctypes

    lib = ctypes.CDLL(None, use_errno=True)
    lib.getxattr.restype = ctypes.c_ssize_t
    lib.getxattr.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t,
                             ctypes.c_uint32, ctypes.c_int)
    lib.setxattr.restype = ctypes.c_int
    lib.setxattr.argtypes = lib.getxattr.argtypes
    lib.removexattr.restype = ctypes.c_int
    lib.removexattr.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int)
    return lib


def _read(path: str) -> bytes:
    if sys.platform != "darwin":
        return os.getxattr(path, MARK_ATTRIBUTE)
    import ctypes

    buffer = ctypes.create_string_buffer(_MAX_MARK_BYTES)
    size = _darwin_libc().getxattr(os.fsencode(path), MARK_ATTRIBUTE.encode(), buffer, _MAX_MARK_BYTES, 0, 0)
    if size < 0:
        raise OSError(ctypes.get_errno(), "getxattr", path)
    return buffer.raw[:size]


def _write(path: str, value: bytes, *, create: bool = False) -> None:
    """Set the attribute; with *create*, fail when there already is one."""
    if sys.platform != "darwin":
        os.setxattr(path, MARK_ATTRIBUTE, value, os.XATTR_CREATE if create else 0)
        return
    import ctypes

    if _darwin_libc().setxattr(os.fsencode(path), MARK_ATTRIBUTE.encode(), value, len(value), 0,
                               2 if create else 0) != 0:  # 2 is XATTR_CREATE
        raise OSError(ctypes.get_errno(), "setxattr", path)


def _remove(path: str) -> None:
    if sys.platform != "darwin":
        os.removexattr(path, MARK_ATTRIBUTE)
        return
    import ctypes

    if _darwin_libc().removexattr(os.fsencode(path), MARK_ATTRIBUTE.encode(), 0) != 0:
        raise OSError(ctypes.get_errno(), "removexattr", path)


def _observer() -> str:
    """Whose view of the process table a scan by this process is."""
    try:
        pid_namespace = os.readlink("/proc/self/ns/pid")
    except OSError:
        pid_namespace = "-"
    return f"{os.geteuid()} {os.uname().nodename} {pid_namespace}"


def _sidecar_key(path: str, set_token: bool) -> Optional[str]:
    """The file *path* names now, as ``dev:ino:token``; None when it is absent or has no token."""
    identity = stat_db_file_identity(path)
    if identity is None:
        return None
    if set_token:
        try:
            _write(path, os.urandom(_TOKEN_BYTES), create=True)
        except OSError:
            pass  # it has one (another scan's is as good), or cannot: the read below tells
    try:
        token = _read(path)
    except OSError:
        return None
    return f"{identity[0]}:{identity[1]}:{token.hex()}" if len(token) == _TOKEN_BYTES else None


def current_generation(db_path, *, set_tokens: bool = False) -> Optional[tuple[str, str]]:
    """``(main file, the sidecars its paths name now)``, or None when no mark can stand for them. A scan that wants to
    leave a mark calls this first with *set_tokens*: what it then clears is the files that carry these tokens."""
    if sys.platform != "darwin" and not hasattr(os, "getxattr"):
        return None
    literal = os.path.abspath(os.fspath(db_path))
    main = os.path.realpath(literal)
    if main != os.path.join(os.path.realpath(os.path.dirname(literal)), os.path.basename(literal)):
        return None
    wal, shm = _sidecar_key(main + "-wal", set_tokens), _sidecar_key(main + "-shm", set_tokens)
    if wal is None or shm is None:
        return None
    return main, f"{wal} {shm}"


def is_marked_clean(db_path) -> bool:
    """Whether a recent finished scan found no holder of any generation but the one the paths name now. A mark that
    does not say so is removed: were it left, moving its sidecars back later would make it true again unscanned."""
    try:
        generation = current_generation(db_path)
        main = os.path.realpath(os.path.abspath(os.fspath(db_path)))
        written, _, rest = _read(main).decode().partition(" ")
        if generation is not None and rest == f"{generation[1]} {_observer()}":
            if 0 <= time.time() - float(written) < MARK_TTL_SECONDS:
                return True
        _remove(main)
    except (OSError, ValueError, AttributeError):
        pass  # no mark, or no extended attributes here
    return False


def mark_clean(db_path, before: Optional[tuple[str, str]]) -> None:
    """Record a finished scan that found no holder. *before* is :func:`current_generation` from before the scan began:
    unless the paths still name it, the scan does not speak for what they name now."""
    if before is None or current_generation(db_path) != before:
        return
    try:
        _write(before[0], f"{int(time.time())} {before[1]} {_observer()}".encode())
    except OSError:
        pass  # read-only or no extended attributes: the next open scans again
