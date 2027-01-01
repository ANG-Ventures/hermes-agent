"""Regression tests for issue #68483.

Running a state-writing ``hermes cron`` CLI command as root (the default for
``docker exec``) rewrote ``jobs.json`` as ``root:root`` mode 600 via the
mkstemp + atomic_replace pattern, silently locking out the unprivileged
gateway ticker — which then failed every tick with PermissionError while the
liveness heartbeat stayed fresh, so nothing surfaced the outage.

Two behavior contracts are pinned here:

1. Ownership preservation: a privileged (euid 0) writer must hand ownership
   of the rewritten ``jobs.json`` back to its previous owner; unprivileged
   writers must not attempt a chown at all.
2. Zombie-ticker surfacing: a failing tick must persist the failure reason
   (``ticker_last_error``) where ``hermes cron status`` can show it, and a
   subsequent clean tick must clear it.
"""

import os
import sys
import threading

import pytest

from cron import jobs, store_pair


pytestmark = pytest.mark.platforms("posix")  # POSIX-only: uid/gid ownership semantics


@pytest.fixture()
def cron_store(tmp_path, monkeypatch):
    """Route the cron store to an isolated temp dir."""
    cron_dir = tmp_path / "cron"
    monkeypatch.setattr(jobs, "CRON_DIR", cron_dir)
    monkeypatch.setattr(jobs, "JOBS_FILE", cron_dir / "jobs.json")
    monkeypatch.setattr(jobs, "OUTPUT_DIR", cron_dir / "output")
    return cron_dir


# =========================================================================
# 1. Ownership preservation on save (root writer)
# =========================================================================


class TestSaveJobsOwnershipPreservation:
    def test_root_writer_restores_previous_owner(self, cron_store, monkeypatch):
        """When euid==0 and jobs.json was owned by another uid/gid, the
        rewrite must chown the new file back to that owner."""
        jobs.save_jobs([{"id": "seed", "prompt": "hello"}])
        jobs_file = cron_store / "jobs.json"
        assert jobs_file.exists()

        chown_calls = []

        # Pretend the existing file is owned by the gateway user (uid 1000)
        # and that WE are root.
        real_stat = os.stat

        class _FakeStat:
            def __init__(self, wrapped):
                self._wrapped = wrapped
                self.st_uid = 1000
                self.st_gid = 1000

            def __getattr__(self, name):
                return getattr(self._wrapped, name)

        def fake_stat(path, *a, **k):
            result = real_stat(path, *a, **k)
            if str(path) == str(jobs_file):
                return _FakeStat(result)
            return result

        monkeypatch.setattr(jobs.os, "stat", fake_stat)
        monkeypatch.setattr(jobs.os, "geteuid", lambda: 0)
        monkeypatch.setattr(jobs.os, "getegid", lambda: 0)
        monkeypatch.setattr(
            jobs.os, "chown", lambda path, uid, gid, **_: chown_calls.append((str(path), uid, gid))
        )

        jobs.save_jobs([{"id": "seed", "prompt": "updated"}])

        assert chown_calls == [(str(jobs_file), 1000, 1000)], (
            "root rewrite must hand jobs.json back to the previous owner "
            "(uid/gid 1000) instead of leaving it root:600 (#68483)"
        )


    def test_unprivileged_writer_never_chowns(self, cron_store, monkeypatch):
        """A same-uid (non-root) writer must not attempt chown at all —
        it would raise EPERM for foreign-owned files anyway."""
        jobs.save_jobs([{"id": "seed", "prompt": "hello"}])

        def _fail_chown(*a, **k):
            raise AssertionError("unprivileged save must not call os.chown")

        monkeypatch.setattr(jobs.os, "chown", _fail_chown)
        jobs.save_jobs([{"id": "seed", "prompt": "updated"}])  # must not raise

    def test_chown_failure_never_breaks_save(self, cron_store, monkeypatch):
        """A chown failure is logged, but the save itself must succeed."""
        jobs.save_jobs([{"id": "seed", "prompt": "hello"}])
        jobs_file = cron_store / "jobs.json"

        real_stat = os.stat

        class _FakeStat:
            def __init__(self, wrapped):
                self._wrapped = wrapped
                self.st_uid = 1000
                self.st_gid = 1000

            def __getattr__(self, name):
                return getattr(self._wrapped, name)

        def fake_stat(path, *a, **k):
            result = real_stat(path, *a, **k)
            if str(path) == str(jobs_file):
                return _FakeStat(result)
            return result

        def _broken_chown(*a, **k):
            raise PermissionError("simulated chown failure")

        monkeypatch.setattr(jobs.os, "stat", fake_stat)
        monkeypatch.setattr(jobs.os, "geteuid", lambda: 0)
        monkeypatch.setattr(jobs.os, "getegid", lambda: 0)
        monkeypatch.setattr(jobs.os, "chown", _broken_chown)

        jobs.save_jobs([{"id": "seed", "prompt": "updated"}])  # must not raise
        assert jobs.load_jobs()[0]["prompt"] == "updated"


@pytest.fixture()
def root_writer(monkeypatch):
    """This process as root; the list gets the real file each chown would change."""
    given = []

    def chown(path, _uid, _gid, *, follow_symlinks=True):
        given.append(os.path.realpath(path) if follow_symlinks else os.fspath(path))

    monkeypatch.setattr(jobs.os, "geteuid", lambda: 0)
    monkeypatch.setattr(jobs.os, "getegid", lambda: -1)  # no file is ours already
    monkeypatch.setattr(jobs.os, "chown", chown)
    return given


STORE_WRITES = {
    "save": ("jobs.json", lambda: jobs.save_jobs([{"id": "seed", "prompt": "new"}])),
    "definitions": ("jobs.json", lambda: jobs._write_definitions_file([{"id": "seed", "prompt": "new"}])),
    "mirror": (jobs._rs.RUNTIME_MIRROR_NAME, lambda: jobs._publish_runtime_mirror([{"id": "seed"}], None)),
    "restore": ("jobs.json", lambda: store_pair._publish_jobs(jobs, jobs.JOBS_FILE, b'{"jobs": []}')),
}


@pytest.mark.require_symlinks
@pytest.mark.parametrize("name, write", STORE_WRITES.values(), ids=STORE_WRITES)
def test_root_hands_back_the_file_it_published_never_a_link(cron_store, tmp_path, monkeypatch, root_writer, name, write):
    """A store file that is a link keeps working: the real file goes back to its owner. A link swapped in for
    the published file (its folder is the gateway user's) does not get its target given away."""
    jobs.save_jobs([{"id": "seed", "prompt": "old"}])
    store_file, real, secret = cron_store / name, tmp_path / "real.json", tmp_path / "secret"
    real.write_text('{"jobs": []}')
    secret.write_text("root's")
    store_file.unlink(missing_ok=True)
    store_file.symlink_to(real)
    root_writer.clear()
    write()
    assert store_file.is_symlink() and str(real) in root_writer

    secured = []
    monkeypatch.setattr(jobs, "_secure_file", secured.append)
    write()
    assert real in secured and store_file not in secured  # the shared helper refuses a link

    def swap(path):  # runs between the publish and the chown
        if path == store_file:
            path.unlink()
            path.symlink_to(secret)

    store_file.unlink()
    store_file.write_text('{"jobs": []}')
    monkeypatch.setattr(jobs, "_secure_file", swap)
    root_writer.clear()
    write()
    assert store_file.is_symlink() and str(store_file) in root_writer and str(secret) not in root_writer


# =========================================================================
# 2. Zombie-ticker surfacing (ticker_last_error marker)
# =========================================================================


class TestTickerLoopRecordsErrors:
    def _run_one_tick(self, monkeypatch, tick_fn):
        """Run one iteration of the built-in ticker loop with a stubbed tick."""
        from cron.scheduler_provider import InProcessCronScheduler

        provider = InProcessCronScheduler()
        monkeypatch.setattr(provider, "recover_interrupted", lambda: 0)
        monkeypatch.setattr("cron.scheduler.tick", tick_fn)

        stop_event = threading.Event()
        original_wait = stop_event.wait

        def _stop_after_first_tick(timeout=None):
            stop_event.set()
            return original_wait(0)

        stop_event.wait = _stop_after_first_tick
        provider.start(stop_event)

    def test_failing_tick_persists_error(self, cron_store, monkeypatch):
        def _boom(**kwargs):
            raise RuntimeError(
                "Failed to read cron database: [Errno 13] Permission denied"
            )

        self._run_one_tick(monkeypatch, _boom)

        msg = jobs.get_ticker_last_error()
        assert msg is not None, (
            "a failing tick must persist its reason for `hermes cron status` "
            "to surface (#68483)"
        )
        assert "Permission denied" in msg

    def test_successful_tick_clears_error(self, cron_store, monkeypatch):
        jobs.record_ticker_error("RuntimeError: stale failure")

        from cron.lanes import TickOutcome

        # A real tick reports one outcome per return; an admitted one is the clean tick.
        self._run_one_tick(monkeypatch, lambda **kwargs: kwargs["report"](TickOutcome.ADMITTED))

        assert jobs.get_ticker_last_error() is None, (
            "a clean tick must clear the stale error marker"
        )


# =========================================================================
# 3. `hermes cron status` surfaces the failure reason
# =========================================================================


class TestCronStatusSurfacesError:
    def test_status_shows_last_error_and_permission_hint(self, monkeypatch, capsys):
        from hermes_cli import cron as cron_cli

        monkeypatch.setattr("hermes_cli.gateway.find_gateway_pids", lambda: [4321])
        monkeypatch.setattr(jobs, "get_ticker_heartbeat_age", lambda: 5.0)   # alive
        monkeypatch.setattr(jobs, "get_ticker_success_age", lambda: 9_999.0)  # failing
        monkeypatch.setattr(
            jobs,
            "get_ticker_last_error",
            lambda: (
                "RuntimeError: Failed to read cron database: "
                "[Errno 13] Permission denied: '/opt/data/cron/jobs.json'"
            ),
        )
        monkeypatch.setattr("cron.jobs.list_jobs", lambda **k: [])

        cron_cli.cron_status()
        out = capsys.readouterr().out
        assert "Permission denied" in out
