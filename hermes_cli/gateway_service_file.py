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


_DISK_FULL = (errno.ENOSPC, getattr(errno, "EDQUOT", None))


class ServiceFileWriteError(OSError):
    """A service definition, or the launcher it names, could not be written. *path* is as it was."""

    def __init__(self, path: Path, cause: OSError, *, verb: str = "write", kept: str | None = None):
        if kept is None:
            kept = (f"{path.name} was NOT updated and still names the old service definition" if path.exists()
                    else "no service definition was written")
        what = path if cause.errno is None or not isinstance(cause.filename, str) else cause.filename
        self.reason = str(cause.strerror or cause)
        self.advice = _advice(str(what), cause.errno)
        super().__init__(f"Could not {verb} {what} ({self.reason}); {kept}. "
                         f"{self.advice}, then run this command again.")


# Definitions a command in this process tried to update and could not. ``hermes update`` ends with one line for each.
not_updated: dict[Path, ServiceFileWriteError] = {}


def _locked(path: Path) -> Path:
    """What an EPERM on *path* is about: the file, or its folder when the file itself opens for writing."""
    try:
        os.close(os.open(path, os.O_WRONLY))
    except FileNotFoundError:
        pass
    except OSError:
        return path
    return next(folder for folder in path.parents if folder.exists())


def _advice(path: str, code: int | None) -> str:
    if code == errno.EPERM:
        locked = _locked(Path(os.path.realpath(path)))
        unlock = "chflags nouchg" if sys.platform == "darwin" else "sudo chattr -i"
        return f"Unlock {'its folder' if locked.is_dir() else 'it'} (`{unlock} {shlex.quote(str(locked))}`)"
    if code in _DISK_FULL:
        return "Free disk space"
    if code in (errno.EACCES, errno.EROFS):
        return "Make it and its folder writable"
    if code == errno.EBUSY:
        return f"Unmount it (`sudo umount {shlex.quote(os.path.realpath(path))}`)"
    return "Check that its folder is writable and that the disk is not full"


def write_service_file(path: Path, data: bytes, *, private: bool = False) -> None:
    """Replace *path* (a symlink's target) with *data* in one rename, keeping its mode and owner. A *private* file gets
    mode 0600, and a link at *path* is replaced itself: its target can be another service's definition. There is no
    in-place fallback: where a rename cannot replace the file (a bind mount), the write fails. An ACL on the old file
    is not kept."""
    real = path if private and path.is_symlink() else Path(os.path.realpath(path))
    # Neither launchd (*.plist) nor systemd (*.service) loads the temp name.
    staged = real.with_name(f".{real.name}.{secrets.token_hex(4)}.tmp")
    try:
        real.parent.mkdir(parents=True, exist_ok=True)
        installed = os.stat(real) if real.exists() and not real.is_symlink() else None
        if installed is not None:
            if not stat.S_ISREG(installed.st_mode):  # a masked unit links to /dev/null: never rename over that
                raise OSError(errno.EINVAL, "it is not a regular file")
            # A rename ignores the file's own read-only bit, which an operator may have set to keep the file.
            os.close(os.open(real, os.O_WRONLY))
        try:
            # Never wider than the file it replaces, whose Environment= lines can hold secrets.
            mode = 0o600 if private or installed is None else stat.S_IMODE(installed.st_mode)
            fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                if installed is not None:
                    new = os.fstat(handle.fileno())
                    if (new.st_uid, new.st_gid) != (installed.st_uid, installed.st_gid):
                        with contextlib.suppress(PermissionError):  # only root can give a file away
                            os.chown(staged, installed.st_uid, installed.st_gid)
                if installed is not None or private:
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
    try:
        prepare_launcher()
        write_service_file(path, text.encode("utf-8"))
    except OSError as exc:
        not_updated[path] = failed = ServiceFileWriteError(path, exc)
        raise failed from exc
    not_updated.pop(path, None)


def remove_service_file(path: Path) -> None:
    """Unlink *path*, part of an installed definition (a drop-in)."""
    try:
        path.unlink()
    except OSError as exc:
        raise ServiceFileWriteError(path, exc, verb="remove", kept=f"{path.name} is unchanged") from exc


def _is_mount_point(path: Path) -> bool:
    """``os.path.ismount`` misses a file bind-mounted from its own filesystem; Linux lists every mount."""
    real = os.path.join(os.path.realpath(path.parent), path.name)
    if os.path.ismount(real):
        return True
    try:
        mounts = Path("/proc/self/mountinfo").read_text(encoding="utf-8", errors="surrogateescape")
    except OSError:  # not Linux
        return False
    listed = real.replace("\\", r"\134").replace(" ", r"\040").replace("\t", r"\011").replace("\n", r"\012")
    return any(line.split(" ")[4] == listed for line in mounts.split("\n") if line)


def exit_unless_removable(path: Path) -> None:
    """Before an uninstall stops anything: exit 1 with one line when *path* is installed and could not be deleted.

    A delete needs an unlocked file in a folder that takes changes. Creating a file there proves the folder; a full
    disk fails that but not the delete. The file's own read-only bit does not stop a delete either. A file that is a
    mount point passes both, and its delete fails with EBUSY."""
    if not path.exists():
        return
    probe = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    try:
        if _is_mount_point(path):
            raise OSError(errno.EBUSY, "it is a mount point")
        try:
            os.close(os.open(path, os.O_WRONLY | os.O_NOFOLLOW))  # a link is deleted itself, whatever its target is
        except OSError as exc:
            if exc.errno == errno.EPERM:
                raise
        os.close(os.open(probe, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        os.unlink(probe)
    except OSError as exc:
        if exc.errno in _DISK_FULL:
            return
        named = OSError(exc.errno, exc.strerror, str(path))
        report(ServiceFileWriteError(path, named, verb="remove", kept="nothing was stopped or removed"))
        sys.exit(1)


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
