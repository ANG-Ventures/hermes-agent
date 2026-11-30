"""t_0d987578 D4 / t_739b9cd6: ``lcm_connections`` / ``lcm_db_fds_peak`` / ``cached_agents`` in the
runtime-status payload.

The gauge runs on the ``gateway-runtime-status-writer`` thread only. It counts this process's
descriptors on lcm.db-wal (one per open sqlite connection) and on lcm.db (SQLite keeps those for
reuse, so the count is a peak), by ``(st_dev, st_ino)``. It records both and judges neither: no
threshold, no warning, no page (operator ruling on t_739b9cd6; gateway-fd-headroom-watch pages on
descriptor exhaustion). Clock injected.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading

import pytest

from gateway import status


class _Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def _gauge(clock, conns, cached, peak=(999,)):
    return status._LcmFdGauge(
        clock=clock, identities=lambda: {(1, 1)}, wal_identities=lambda: {(1, 2)},
        cached_agents=lambda: cached[0],
        count_fds=lambda ids: conns[0] if (1, 2) in ids else peak[0])


def test_count_fds_on_counts_real_descriptors_by_inode(tmp_path):
    db = tmp_path / "lcm.db"
    conns = [sqlite3.connect(db) for _ in range(3)]
    for c in conns:
        c.execute("select 1")
    st = db.stat()
    try:
        assert status.count_fds_on({(st.st_dev, st.st_ino)}) == 3
    finally:
        for c in conns:
            c.close()
    assert status.count_fds_on({(st.st_dev, st.st_ino)}) == 0


def test_payload_carries_connections_peak_and_cached_agents(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("LCM_DATABASE_PATH", raising=False)
    status._reset_identity_caches()
    db = tmp_path / "lcm.db"
    keeper = sqlite3.connect(db)
    keeper.execute("PRAGMA journal_mode=WAL")
    keeper.execute("create table if not exists t(x)")
    conns = [sqlite3.connect(db) for _ in range(2)]
    for c in conns:
        c.execute("select * from t").fetchall()
    conns.pop().close()  # its lcm.db fd stays (held for reuse); its -wal fd closes

    class _Runner:
        def __init__(self):
            self._agent_cache = {"a": 1, "b": 2, "c": 3, "d": 4}

        def count(self):
            return len(self._agent_cache)

    runner = _Runner()
    monkeypatch.setattr(status, "_cached_agents_source", None)
    status.set_cached_agents_source(runner.count)
    monkeypatch.setattr(status, "_LCM_FD_GAUGE", status._LcmFdGauge())
    seen_threads = []
    real_count = status.count_fds_on

    def spy(ids):
        seen_threads.append(threading.current_thread().name)
        return real_count(ids)

    monkeypatch.setattr(status._LCM_FD_GAUGE, "_count_fds", spy)
    try:
        writer = status._RuntimeStatusWriter()
        path = tmp_path / "gateway_state.json"
        assert writer.wait(writer.submit(path, {"gateway_state": "running"}), timeout=5)
        data = json.loads(path.read_text())
    finally:
        for c in conns:
            c.close()
        keeper.close()
    assert data["lcm_connections"] == 2, "two connections open: keeper + one reader"
    assert data["lcm_db_fds_peak"] == 3, "the closed reader's lcm.db fd is held by SQLite for reuse"
    assert data["cached_agents"] == 4
    assert "lcm_db_fds" not in data
    assert set(seen_threads) == {"gateway-runtime-status-writer"}, "fd scan must run on the status writer thread only"


def test_writer_drops_the_retired_lcm_db_fds_key_left_on_disk(tmp_path, monkeypatch):
    path = tmp_path / "gateway_state.json"
    path.write_text(json.dumps({"lcm_db_fds": 142, "desired_state": "running"}))
    clock = _Clock()
    monkeypatch.setattr(status, "_LCM_FD_GAUGE", _gauge(clock, [9], [3], peak=[143]))
    writer = status._RuntimeStatusWriter()
    assert writer.wait(writer.submit(path, {"gateway_state": "running"}), timeout=5)
    data = json.loads(path.read_text())
    assert "lcm_db_fds" not in data, "a frozen value from the old code must not survive the merge"
    assert data["lcm_connections"] == 9
    assert data["lcm_db_fds_peak"] == 143
    assert data["desired_state"] == "running", "other on-disk keys still survive the merge"


def test_records_any_count_and_never_logs_at_warning(caplog):
    """No line is drawn: the live 2026-11-30 11:28 reading (143 lcm.db fds, 102 open connections, 17
    cached, 6 active) that the old check called a leak 1,435 times, and the 2026-10-23 leak (1,996
    handles) alike are recorded and nothing is logged at WARNING or above."""
    caplog.set_level(logging.DEBUG, logger="gateway.status")
    for conns, peak, cached, active in [(102, 143, 17, 6), (1996, 1996, 17, 107), (0, 0, 0, 0),
                                        (500, 900, None, "junk")]:
        clock = _Clock()
        gauge = _gauge(clock, [conns], [cached], peak=(peak,))
        for _ in range(20):
            p = {"active_agents": active}
            gauge.annotate(p)
            assert p == {"active_agents": active, "lcm_connections": conns,
                         "lcm_db_fds_peak": peak, "cached_agents": cached}
            clock.t += 600
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


def test_no_threshold_or_pager_left_on_the_gauge():
    for name in ("LCM_CONNECTIONS_PER_AGENT", "_lcm_handles_per_engine", "_page_lcm_connections"):
        assert not hasattr(status, name), name
    assert not hasattr(status._LcmFdGauge, "_maybe_warn") and not hasattr(status._LcmFdGauge, "_check")


def test_scan_is_rate_limited_between_turn_boundary_writes():
    clock, calls = _Clock(), []
    gauge = status._LcmFdGauge(
        clock=clock, identities=lambda: {(1, 1)}, wal_identities=lambda: {(1, 2)},
        cached_agents=lambda: 1, count_fds=lambda ids: calls.append(1) or 2)
    for _ in range(50):
        p = {}
        gauge.annotate(p)
        assert p["lcm_connections"] == 2
        clock.t += 1.0
    assert len(calls) == 2  # one wal + one db count per scan
    clock.t += 60
    gauge.annotate({})
    assert len(calls) == 4


def test_wal_identity_is_restated_every_scan(tmp_path, monkeypatch):
    """SQLite deletes lcm.db-wal when the last connection closes; the next one gets a new inode."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("LCM_DATABASE_PATH", raising=False)
    db = tmp_path / "lcm.db"
    gauge = status._LcmFdGauge(clock=_Clock(), scan_interval_s=0.0, cached_agents=lambda: 1)
    for _ in range(2):
        c = sqlite3.connect(db)
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("create table if not exists t(x)")
        p = {}
        gauge.annotate(p)
        assert p["lcm_connections"] == 1
        c.close()
        assert not (tmp_path / "lcm.db-wal").exists()
        p = {}
        gauge.annotate(p)
        assert p["lcm_connections"] == 0


def test_gauge_failure_never_breaks_the_status_write(tmp_path, monkeypatch):
    def boom():
        raise RuntimeError("fstat exploded")

    monkeypatch.setattr(status, "_LCM_FD_GAUGE", status._LcmFdGauge(wal_identities=boom))
    writer = status._RuntimeStatusWriter()
    path = tmp_path / "gateway_state.json"
    assert writer.wait(writer.submit(path, {"gateway_state": "running"}), timeout=5)
    data = json.loads(path.read_text())
    assert data["gateway_state"] == "running"
    assert "lcm_connections" not in data


def test_runner_registers_cached_agent_count(monkeypatch):
    from collections import OrderedDict
    from gateway.run import GatewayRunner

    runner = GatewayRunner.__new__(GatewayRunner)
    runner._agent_cache = OrderedDict(a=1, b=2)
    monkeypatch.setattr(status, "_cached_agents_source", None)
    status.set_cached_agents_source(runner._cached_agent_count)
    assert status._cached_agents_now() == 2
    del runner
    import gc
    gc.collect()
    assert status._cached_agents_now() is None, "the source is held weakly; a dead runner reads as unknown"
