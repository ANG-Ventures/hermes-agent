"""The clean-scan mark: skip the every-process holder scan while the sidecar generation is unchanged (t_89d544ee).

The open-path scan (:func:`dbfile.refuse_deleted_wal_generation`) looks for a process that still holds a ``-wal`` /
``-shm`` the paths no longer name. Once a finished scan found none, a new such holder can only appear after the paths
stop naming the files they named then: whoever opens the store meanwhile opens those same files. So a finished, clean
scan records on the main file, in one extended attribute, which sidecars the paths named; an open that finds the same
two files at the paths needs no second scan. A deleted, renamed or replaced sidecar is a different ``(st_dev, st_ino)``
(a held inode's number cannot be reused), and that open scans in full.

The mark is refused, and the open scans, when: it is missing, unreadable or malformed; either sidecar is absent; it was
written by another user, host or pid namespace (they see other processes); it is older than ``MARK_TTL_SECONDS``, which
bounds whatever one scan could not see (a process it could not read, sidecars moved away and later moved back); or the
database file is a symlink (SQLite versions disagree on where its sidecars live). A filesystem without extended
attributes simply never has a mark.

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


def _write(path: str, value: bytes) -> None:
    if sys.platform != "darwin":
        os.setxattr(path, MARK_ATTRIBUTE, value)
        return
    import ctypes

    if _darwin_libc().setxattr(os.fsencode(path), MARK_ATTRIBUTE.encode(), value, len(value), 0, 0) != 0:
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


def current_generation(db_path) -> Optional[tuple[str, str]]:
    """``(main file, the sidecars its paths name now)``, or None when no mark can stand for them."""
    if sys.platform != "darwin" and not hasattr(os, "getxattr"):
        return None
    literal = os.path.abspath(os.fspath(db_path))
    main = os.path.realpath(literal)
    if main != os.path.join(os.path.realpath(os.path.dirname(literal)), os.path.basename(literal)):
        return None
    wal, shm = stat_db_file_identity(main + "-wal"), stat_db_file_identity(main + "-shm")
    if wal is None or shm is None:
        return None
    return main, f"{wal[0]}:{wal[1]} {shm[0]}:{shm[1]}"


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
