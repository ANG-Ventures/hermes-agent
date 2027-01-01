"""Atomic, owner-only publication of backup archives."""
import errno
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import time
import zipfile
import zlib
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Optional

from hermes_cli.backup_leased_staging import STAGING_MARK
from hermes_cli.backup_staging import staged_backup_file
from utils import fsync_directory

INCOMPLETE_ZIP_SUFFIX = ".incomplete.zip"
# What a manual backup names an incomplete archive beside the good one: output stem, UTC time, pid.
KEPT_INCOMPLETE_NAME = re.compile(r"(.+)\.incomplete-\d{8}T\d{6}Z-\d+(?:-\d+)?\.zip")
_DIR_FSYNC_UNSUPPORTED = frozenset({errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP})

try:  # zipfile already imports lzma (free); it is absent only from Pythons built without liblzma
    import lzma
    _LZMA_ERRORS: tuple[type[BaseException], ...] = (lzma.LZMAError,)
except ImportError:  # pragma: no cover
    _LZMA_ERRORS = ()

# What reading a member's data raises when the archive itself is bad (a bzip2 bad stream and a
# media read error are OSError, caught alongside): bad deflate stream, bad CRC, truncated stream.
_ZIP_MEMBER_READ_ERRORS: tuple[type[BaseException], ...] = (
    zipfile.BadZipFile, zlib.error, EOFError, *_LZMA_ERRORS)


def _fsync_file(path: Path) -> None:
    """Flush *path*'s data to stable storage (O_RDWR: Windows ``_commit`` rejects a read-only fd)."""
    fd = os.open(path, os.O_RDWR)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_staged_dir(path: Path) -> None:
    """Flush a staged directory's entries, failing on real I/O errors.

    Unlike the best-effort ``fsync_directory`` used after a rename, this runs before publication:
    an EIO here means a staged file's name may not survive a crash, so the tree must not be
    published. A filesystem that cannot fsync directories at all (EINVAL/ENOTSUP) has nothing to
    wait for, so that is not a failure; neither is Windows, where directories cannot be opened.
    """
    if os.name == "nt":
        return
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    except OSError as exc:
        if exc.errno not in _DIR_FSYNC_UNSUPPORTED:
            raise
    finally:
        os.close(fd)


def _sync_tree(root: Path) -> None:
    """Flush every regular file under *root*, then every directory including *root*."""
    entries = [p for p in root.rglob("*") if not p.is_symlink()]
    for path in entries:
        if path.is_file():
            _fsync_file(path)
    for directory in (*(p for p in entries if p.is_dir()), root):
        _fsync_staged_dir(directory)


def _normalize_private_modes(root: Path, staging_dir: Path) -> None:
    """Owner-only on POSIX; on Windows only clear read-only (``copy2`` keeps it), which O_RDWR needs."""
    if os.name == "nt":
        for path in staging_dir.rglob("*"):
            if path.is_file() and not path.is_symlink():
                os.chmod(path, stat.S_IREAD | stat.S_IWRITE)
        return
    os.chmod(root, 0o700)
    os.chmod(staging_dir, 0o700)
    for path in staging_dir.rglob("*"):
        if path.is_dir():
            os.chmod(path, 0o700)
        elif path.is_file():
            os.chmod(path, 0o600)


def publish_private_tree(staging_dir: Path, final_dir: Path) -> None:
    """Make *staging_dir* owner-only and durable, then rename it to *final_dir* and sync the parent.

    The staging directory is private from creation, so copied source modes can be normalized
    before the rename exposes it. A chmod or sync failure is fatal (publishing a readable or
    possibly-zeroed recovery bundle is worse than reporting a failed snapshot); a failed sync
    removes the unpublished staging. The grandparent is synced too: the first snapshot also
    creates ``final_dir.parent``.
    """
    root = final_dir.parent
    _normalize_private_modes(root, staging_dir)
    try:
        _sync_tree(staging_dir)
    except OSError:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise
    (staging_dir / STAGING_MARK).unlink(missing_ok=True)  # last: until then a killed run's folder is known by it
    os.replace(staging_dir, final_dir)
    fsync_directory(root)
    fsync_directory(root.parent)


def _find_corrupt_members(zf: zipfile.ZipFile, members: list[str]) -> list[str]:
    """Return ``"<member>: <error>"`` for every member whose data does not decompress or
    fails its CRC, streaming each one in 1 MiB chunks so a multi-GB ``state.db`` is never
    held in memory.

    ``is_zipfile()``/``namelist()`` only read the central directory, so an archive with a
    rotten member passes them and the damage surfaces as ``zlib.error``/``BadZipFile`` in
    the middle of the restore, after earlier members already replaced the user's files
    (#121258). Not ``zf.testzip()``: it lets ``zlib.error`` escape and names at most the
    first bad member.
    """
    bad: list[str] = []
    for member in members:
        try:
            with zf.open(member) as src:
                while src.read(1 << 20):  # CRC is checked when the stream hits EOF
                    pass
        except (OSError, *_ZIP_MEMBER_READ_ERRORS) as exc:
            bad.append(f"{member}: {exc}")
    return bad


def salvage_path(out_path: Path) -> Path:
    """Where an archive that is not good is kept, beside the place it was made for."""
    return out_path.with_name(out_path.stem + INCOMPLETE_ZIP_SUFFIX)


def kept_incomplete(out_path: Path) -> list[Path]:
    """The incomplete archives of earlier manual backups to ``out_path``, by their names: to list them and to leave
    them out of the next archive, never to replace one."""
    named = ((path, KEPT_INCOMPLETE_NAME.fullmatch(path.name)) for path in sorted(out_path.parent.glob("*.zip")))
    return [path for path, name in named if name and name[1] == out_path.stem and path.is_file() and not path.is_symlink()]


def _claim(path: Path) -> bool:
    """Create ``path`` empty and owner-only; False when anything, a link too, already has that name."""
    try:
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    except FileExistsError:
        return False
    return True


def manual_backup_destination(partial: Path, out_path: Path, errors: list[str]) -> Path:
    """Where the finished archive ``partial`` of a manual backup goes. An archive already at ``out_path`` is
    replaced only by one that is complete and reads back whole; what that read found is added to ``errors``. Any
    other replaces no file: it goes to ``out_path`` when that is free, else to a new name beside it, created here."""
    if len(kept := kept_incomplete(out_path)) > 3:
        size = sum(path.stat().st_size for path in kept)
        print(f"\n{len(kept)} incomplete archives of earlier backups are in {out_path.parent} ({size / 1e6:,.1f} MB). "
              "Remove the ones you do not need:\n" + "\n".join(f"  {path.name}" for path in kept))
    if not errors and out_path.exists():
        try:
            with zipfile.ZipFile(partial) as zf:
                errors += _find_corrupt_members(zf, zf.namelist())
        except (OSError, zipfile.BadZipFile) as exc:
            errors.append(f"the new archive cannot be read back: {exc}")
    if not errors or _claim(out_path):
        return out_path
    stem = f"{out_path.stem}.incomplete-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{os.getpid()}"
    beside, number = out_path.with_name(f"{stem}.zip"), 2
    while not _claim(beside):
        beside, number = out_path.with_name(f"{stem}-{number}.zip"), number + 1
    print(f"\n{out_path} was left as it was: the new archive is not a good one and is kept beside it.")
    return beside


@contextmanager
def _atomic_output_path(final_path: Path, publish_path: Optional[Callable[[], Optional[Path]]] = None):
    """Yield a hidden sibling path and publish it only after a clean close.

    ``publish_path`` picks the destination at publish time (default ``final_path``) so a caller
    can divert an incomplete archive elsewhere without ever touching ``final_path``; returning
    ``None`` discards the partial instead of publishing it.

    The partial is fsynced before the rename and its new directory entry after it. Otherwise
    the rename can reach disk before the data: a crash or power loss soon after "Backup complete"
    leaves a published archive whose tail (the central directory and the last members) reads as
    zeros, and it may already have replaced the previous good backup of the same name.
    """
    with staged_backup_file(final_path.parent, "archive.partial") as partial_path:
        # Archives carry credentials: create the partial owner-only before any byte is written so
        # neither it nor the published file ever has umask-derived group/other bits. O_EXCL refuses
        # a file or symlink planted in the staging directory; the writer reopens and truncates
        # this inode, which keeps its mode.
        os.close(os.open(partial_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        yield partial_path
        _fsync_file(partial_path)  # first: ``publish_path`` may create the destination, empty until the rename
        destination = publish_path() if publish_path else final_path
        if destination is not None:
            os.replace(partial_path, destination)
            fsync_directory(destination.parent)
            fsync_directory(destination.parent.parent)  # the first backup may also create the directory


def _census_gate(files_to_add, census_out: str, gate_cmd: Optional[str]) -> None:
    """Write the would-carry census of THIS scan and let an external gate refuse the run before the zip opens.

    t_5bea54fb: the fleet runner's growth tripwire used to walk the tree itself and then let this command walk it
    again (>15 min each at load ~220). Reusing the scan's own list makes it one walk. Census shape (consumed by
    fleet-backup-rehome scripts/lib/full-tier-preflight.py --census-json): {"files", "bytes", "dirs":
    {"<dir, depth <= 2>": [files, bytes]}, "at"}. The gate is a command line run with no shell; its exit status
    is propagated as this command's exit status when nonzero (75 = refused, EX_TEMPFAIL), and no archive is made.
    """
    dirs: dict = {}
    files = size = 0
    for abs_path, rel in files_to_add:
        try:
            st = os.lstat(abs_path)
        except OSError:
            continue
        files += 1
        size += st.st_size
        parts = Path(rel).parts[:-1]
        for d in range(min(2, len(parts)) + 1):
            acc = dirs.setdefault("/".join(parts[:d]) or ".", [0, 0])
            acc[0] += 1
            acc[1] += st.st_size
    tmp = f"{census_out}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"files": files, "bytes": size, "dirs": dirs, "at": int(time.time())}, f)
    os.replace(tmp, census_out)
    print(f"Census: {files} files, {size} bytes -> {census_out}")
    if not gate_cmd:
        return
    rc = subprocess.run(shlex.split(gate_cmd), check=False).returncode
    if rc != 0:
        print(f"Census gate refused the backup (exit {rc}); no archive written.")
        raise SystemExit(rc)
