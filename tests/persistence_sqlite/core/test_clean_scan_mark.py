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


@pytest.fixture
def held_store(tmp_path):
    """A WAL store a live foreign process holds open."""
    path = tmp_path / "state.db"
    child = subprocess.Popen([sys.executable, "-c", _HOLDER, os.fspath(path)],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "held"
        assert all(Path(f"{path}{suffix}").exists() for suffix in ("-wal", "-shm"))
        try:
            scanmark._write(os.fspath(path), b"probe")
            scanmark._remove(os.fspath(path))
        except OSError:
            pytest.skip("this filesystem has no extended attributes")
        yield path
    finally:
        child.stdin.close()
        child.wait(30)
        child.stdout.close()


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
