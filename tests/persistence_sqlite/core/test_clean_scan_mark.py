"""One finished clean scan clears a sidecar generation for later opens (t_89d544ee), and only that generation.

The every-process scan cost each worker start up to 5 s on a busy host. These tests hold the store open in ANOTHER
process, so the in-process registry cannot be what refuses.
"""

import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from persistence.sqlite._state import darwinfds, dbfile, scanmark
from persistence.sqlite._state.dbfile import refuse_deleted_wal_generation
from persistence.sqlite._state.errors import DeletedWalGenerationError

pytestmark = pytest.mark.platforms("linux", "macos")

_HOLDER = """
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1], isolation_level=None)
conn.execute("PRAGMA journal_mode=WAL")
conn.execute("CREATE TABLE IF NOT EXISTS t(x)")
conn.execute("INSERT INTO t VALUES (1)")
print("held", flush=True)
sys.stdin.read()
"""


def _hold(path):
    """Another process with *path* open through plain sqlite3: no check of ours runs in it."""
    child = subprocess.Popen([sys.executable, "-c", _HOLDER, os.fspath(path)],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    assert child.stdout.readline().strip() == "held"
    return child


def _release(child):
    if not child.stdin.closed:
        child.stdin.close()
        child.wait(30)
        child.stdout.close()


@pytest.fixture
def holder(tmp_path):
    child = _hold(tmp_path / "state.db")
    yield child
    _release(child)


@pytest.fixture
def held_store(tmp_path, holder):
    """A WAL store a live foreign process holds open."""
    path = tmp_path / "state.db"
    assert all(Path(f"{path}{suffix}").exists() for suffix in ("-wal", "-shm"))
    try:
        for name in (path, f"{path}-wal", f"{path}-shm"):
            scanmark._write(os.fspath(name), b"probe")
            scanmark._remove(os.fspath(name))
    except OSError:
        pytest.skip("this filesystem has no extended attributes")
    return path


@pytest.fixture
def scans(monkeypatch):
    """Every full scan the check runs, still doing the real work."""
    monkeypatch.delenv(dbfile.DELETED_WAL_CHECK_ENV, raising=False)
    seen, real = [], dbfile.iter_deleted_sqlite_sidecar_holders
    monkeypatch.setattr(dbfile, "iter_deleted_sqlite_sidecar_holders", lambda path: seen.append(path) or real(path))
    return seen


def _cleared(path, scans):
    refuse_deleted_wal_generation(path)
    refuse_deleted_wal_generation(path)
    assert len(scans) == 1, "the second open of a cleared generation must not scan"
    scans.clear()


def test_a_cleared_generation_is_not_scanned_again(held_store, scans):
    _cleared(held_store, scans)
    # Any process: the mark is on the file, not in this one.
    code = ("import sys; from persistence.sqlite._state import dbfile\n"
            "dbfile.iter_deleted_sqlite_sidecar_holders = lambda path: sys.exit('scanned')\n"
            "dbfile.refuse_deleted_wal_generation(sys.argv[1])")
    env = {k: v for k, v in os.environ.items() if k != dbfile.DELETED_WAL_CHECK_ENV}
    env["PYTHONPATH"] = os.fspath(Path(__file__).resolve().parents[3])
    done = subprocess.run([sys.executable, "-c", code, os.fspath(held_store)], env=env, capture_output=True,
                          text=True, check=False)
    assert (done.returncode, done.stderr) == (0, "")


@pytest.mark.parametrize("lost", [("-wal", "-shm"), ("-wal",), ("-shm",)])
@pytest.mark.parametrize("replaced", [False, True])
def test_a_generation_deleted_under_a_live_holder_still_refuses(held_store, scans, lost, replaced):
    _cleared(held_store, scans)
    for suffix in lost:
        side = Path(f"{held_store}{suffix}")
        side.unlink()
        if replaced:
            side.write_bytes(b"")
    for _ in range(2):  # and keeps refusing
        with pytest.raises(DeletedWalGenerationError):
            refuse_deleted_wal_generation(held_store)


def test_moving_the_cleared_sidecars_back_does_not_revive_the_mark(held_store, scans):
    """A second generation was opened while they were away: the check before that open must drop the mark."""
    _cleared(held_store, scans)
    sides = [Path(f"{held_store}{suffix}") for suffix in ("-wal", "-shm")]
    for side in sides:
        side.rename(f"{side}.away")
    refuse_deleted_wal_generation(held_store)  # the second opener's own check: nothing to mark, one mark to drop
    second = sqlite3.connect(held_store, isolation_level=None)  # holds a second generation
    try:
        second.execute("CREATE TABLE u(x)")
        for side in sides:
            Path(f"{side}.away").rename(side)
        with pytest.raises(DeletedWalGenerationError):
            refuse_deleted_wal_generation(held_store)
    finally:
        second.close()


def _sidecar_inodes(path):
    return [os.stat(f"{path}{suffix}").st_ino for suffix in ("-wal", "-shm")]


def test_a_new_generation_with_the_cleared_inode_numbers_is_scanned(held_store, holder, scans, tmp_path):
    """Once the cleared generation is closed its inode numbers are free, and XFS hands them out again at once. Two
    writers that never run the check can so leave the paths naming the cleared numbers over a deleted generation."""
    _cleared(held_store, scans)
    cleared = _sidecar_inodes(held_store)
    _release(holder)  # the last connection: SQLite deletes both sidecars
    fillers = [tmp_path / f"filler{i}" for i in range(4)]
    for filler in fillers:  # take the freed numbers, so that the next generation gets others
        filler.write_bytes(b"x")
    first = _hold(held_store)
    second = None
    try:
        for filler in fillers:
            if filler.stat().st_ino in cleared:
                filler.unlink()
        for suffix in ("-wal", "-shm"):
            os.unlink(f"{held_store}{suffix}")  # under the first writer, which keeps holding them
        second = _hold(held_store)
        if _sidecar_inodes(held_store) != cleared:
            pytest.skip("this filesystem did not hand the freed inode numbers out again")
        with pytest.raises(DeletedWalGenerationError):
            refuse_deleted_wal_generation(held_store)
    finally:
        _release(first)
        if second is not None:
            _release(second)


@pytest.mark.parametrize("verdict", ["unfinished", "failed"])
def test_a_scan_that_did_not_finish_clears_nothing(held_store, monkeypatch, verdict):
    monkeypatch.delenv(dbfile.DELETED_WAL_CHECK_ENV, raising=False)
    ran = []

    def broken():
        ran.append(True)
        raise OSError("process table unreadable")

    if verdict == "failed":
        monkeypatch.setattr(dbfile, "_iter_proc_fd_targets", broken)
        monkeypatch.setattr(darwinfds, "iter_darwin_fd_targets", broken)
    else:
        monkeypatch.setattr(dbfile, "iter_deleted_sqlite_sidecar_holders",
                            lambda path: ran.append(True) or darwinfds.UnfinishedScan())
    for _ in range(2):
        refuse_deleted_wal_generation(held_store)  # fails open, as before
    assert len(ran) == 2


def test_an_old_or_foreign_mark_is_not_trusted(held_store, scans, monkeypatch):
    _cleared(held_store, scans)
    now = time.time()
    with monkeypatch.context() as later:
        later.setattr(scanmark.time, "time", lambda: now + scanmark.MARK_TTL_SECONDS + 1)
        refuse_deleted_wal_generation(held_store)
    assert len(scans) == 1
    refuse_deleted_wal_generation(held_store)  # that scan's mark is from the future now
    assert len(scans) == 2
    monkeypatch.setattr(scanmark, "_observer", lambda: "another user, host or pid namespace")
    refuse_deleted_wal_generation(held_store)
    assert len(scans) == 3


@pytest.mark.parametrize("broken", ["is_marked_clean", "current_generation", "mark_clean"])
def test_an_error_in_the_mark_neither_fails_the_open_nor_skips_the_scan(held_store, scans, monkeypatch, broken):
    def fail(*_args, **_kwargs):
        raise TypeError("ctypes says no")

    monkeypatch.setattr(scanmark, broken, fail)
    refuse_deleted_wal_generation(held_store)
    refuse_deleted_wal_generation(held_store)
    assert len(scans) == 2


@pytest.mark.parametrize("sidecar", ["-wal", "-shm"])
@pytest.mark.parametrize("token", [None, b"another file's!!"])
def test_the_cleared_inode_number_without_its_token_is_scanned(held_store, scans, sidecar, token):
    """What a new file with a reused number looks like, on any filesystem: bare, or marked by a scan of its own."""
    _cleared(held_store, scans)
    side = f"{held_store}{sidecar}"
    scanmark._remove(side)
    if token is not None:
        assert len(token) == scanmark._TOKEN_BYTES
        scanmark._write(side, token)
    refuse_deleted_wal_generation(held_store)
    assert len(scans) == 1


@pytest.mark.parametrize("sidecar", ["-wal", "-shm"])
def test_a_sidecar_that_refuses_the_attribute_means_no_mark(held_store, scans, monkeypatch, sidecar):
    real = scanmark._write

    def write(path, value, **kwargs):
        if path.endswith(sidecar):
            raise OSError("not supported")
        real(path, value, **kwargs)

    monkeypatch.setattr(scanmark, "_write", write)
    refuse_deleted_wal_generation(held_store)
    refuse_deleted_wal_generation(held_store)
    assert len(scans) == 2


def test_a_copied_token_does_not_carry_the_mark(held_store, scans):
    """``cp`` on macOS and ``cp -a`` copy extended attributes."""
    _cleared(held_store, scans)
    for suffix in ("-wal", "-shm"):
        side = Path(f"{held_store}{suffix}")
        copy = Path(f"{side}.copy")
        copy.write_bytes(side.read_bytes())
        scanmark._write(os.fspath(copy), scanmark._read(os.fspath(side)))
        copy.replace(side)
    with pytest.raises(DeletedWalGenerationError):
        refuse_deleted_wal_generation(held_store)


def test_scans_that_overlap_agree_on_the_generation(held_store, scans, monkeypatch):
    """Worker starts come in bursts: a second scan that begins during the first must not void its mark."""
    counted, inner = dbfile.iter_deleted_sqlite_sidecar_holders, []

    def scan(path):
        if not inner:
            inner.append(scanmark.current_generation(path, set_tokens=True))
        return counted(path)

    monkeypatch.setattr(dbfile, "iter_deleted_sqlite_sidecar_holders", scan)
    _cleared(held_store, scans)
    assert inner == [scanmark.current_generation(held_store)]


def test_scan_mode_scans_every_time(held_store, scans, monkeypatch):
    _cleared(held_store, scans)
    monkeypatch.setenv(dbfile.DELETED_WAL_CHECK_ENV, "scan")
    refuse_deleted_wal_generation(held_store)
    refuse_deleted_wal_generation(held_store)
    assert len(scans) == 2


def test_a_store_without_sidecars_is_never_marked(tmp_path, scans):
    path = tmp_path / "state.db"
    sqlite3.connect(path).close()
    path.touch()
    refuse_deleted_wal_generation(path)
    refuse_deleted_wal_generation(path)
    assert len(scans) == 2
