"""Writes a gateway service definition (systemd unit, launchd plist) so that a write that fails changes nothing.

The old file is what the service manager still starts, so it is never opened for truncation: the new text goes to a
temp file beside it, is synced, and is renamed over it. A locked or read-only file and a full disk raise
``ServiceFileWriteError``, whose message says what to do.

Its own module, stdlib only: a CLI process can hold the previous release's modules when the checkout moves and then
import the new ``hermes_cli.gateway`` (see ``gateway_service_writes``).
"""

from __future__ import annotations

import contextlib
import errno
import functools
import logging
import os
import secrets
import shlex
import stat
import sys
from pathlib import Path

logger = logging.getLogger(__name__)


class ServiceFileWriteError(OSError):
    """A service definition, or the launcher it names, could not be written. *path* is as it was."""

    def __init__(self, path: Path, cause: OSError):
        kept = f"{path.name} is unchanged" if path.exists() else "no service definition was written"
        what = path if cause.errno is None or not isinstance(cause.filename, str) else cause.filename
        super().__init__(f"Could not write {what} ({cause.strerror or cause}); {kept}. "
                         f"{_advice(str(what), cause.errno)}, then run this command again.")


def _advice(path: str, code: int | None) -> str:
    if code == errno.EPERM:
        return f"Unlock it (`{'chflags nouchg' if sys.platform == 'darwin' else 'sudo chattr -i'} {shlex.quote(path)}`)"
    if code in (errno.ENOSPC, getattr(errno, "EDQUOT", None)):
        return "Free disk space"
    if code in (errno.EACCES, errno.EROFS):
        return "Make it and its folder writable"
    return "Check that its folder is writable and that the disk is not full"


@contextlib.contextmanager
def _changing(path: Path):
    """Turn an ``OSError`` of the body into *path*'s ``ServiceFileWriteError``."""
    try:
        yield
    except OSError as exc:
        raise ServiceFileWriteError(path, exc) from exc


def write_service_file(path: Path, data: bytes) -> None:
    """Replace *path* (a symlink's target) with *data* in one rename, keeping its mode and owner. There is no
    in-place fallback: where a rename cannot replace the file (a bind mount), the write fails."""
    real = Path(os.path.realpath(path))
    # Neither launchd (*.plist) nor systemd (*.service) loads the temp name.
    staged = real.with_name(f".{real.name}.{secrets.token_hex(4)}.tmp")
    try:
        real.parent.mkdir(parents=True, exist_ok=True)
        installed = os.stat(real) if real.exists() else None
        if installed is not None:
            if not stat.S_ISREG(installed.st_mode):  # a masked unit links to /dev/null: never rename over that
                raise OSError(errno.EINVAL, "it is not a regular file")
            # A rename ignores the file's own read-only bit, which an operator may have set to keep the file.
            os.close(os.open(real, os.O_WRONLY))
        try:
            # Never wider than the file it replaces, whose Environment= lines can hold secrets.
            mode = 0o600 if installed is None else stat.S_IMODE(installed.st_mode)
            fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                if installed is not None:
                    new = os.fstat(handle.fileno())
                    if (new.st_uid, new.st_gid) != (installed.st_uid, installed.st_gid):
                        with contextlib.suppress(PermissionError):  # only root can give a file away
                            os.chown(staged, installed.st_uid, installed.st_gid)
                    os.chmod(staged, mode)  # the umask narrowed it, a chown can clear bits
                else:  # a new definition ends as any new file does: `gateway status` reads a system unit without sudo
                    os.umask(umask := os.umask(0o077))
                    os.chmod(staged, 0o666 & ~umask)
                os.fsync(handle.fileno())
            os.replace(staged, real)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(staged)
            raise
    except OSError as exc:  # name the definition, not the temp file
        raise OSError(exc.errno, exc.strerror or str(exc), str(path)) from exc
    with contextlib.suppress(OSError):  # the rename itself survives a power cut
        folder = os.open(real.parent, os.O_RDONLY)
        try:
            os.fsync(folder)
        finally:
            os.close(folder)


def publish_service_definition(path: Path, text: str, prepare_launcher) -> None:
    """Publish the launcher the definition names (*prepare_launcher*), then write *text* to *path*."""
    with _changing(path):
        prepare_launcher()
        write_service_file(path, text.encode("utf-8"))


def remove_service_file(path: Path) -> None:
    """Unlink *path*, part of an installed definition (a drop-in)."""
    with _changing(path):
        path.unlink()


def publish_or_exit(path: Path, text: str, prepare_launcher) -> None:
    """``publish_service_definition`` for a command asked to install *path*: a failed write is reported and exits 1."""
    try:
        publish_service_definition(path, text, prepare_launcher)
    except ServiceFileWriteError as exc:
        report(exc)
        sys.exit(1)


def report(exc: ServiceFileWriteError) -> None:
    print(f"⚠ {exc}")
    logger.warning("%s", exc)


def keeps_installed_definition(refresh):
    """For a refresh of an installed definition: a failed write is reported and answered with None (falsy, like
    "nothing was rewritten"), so start, restart and ``hermes update`` go on with the file as it is."""
    @functools.wraps(refresh)
    def guarded(*args, **kwargs):
        try:
            return refresh(*args, **kwargs)
        except ServiceFileWriteError as exc:
            report(exc)
            return None
    return guarded
