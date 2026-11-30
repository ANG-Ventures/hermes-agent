"""t_739b9cd6: the gateway's lcm store gauge records two numbers and judges nothing.

SQLite's unix VFS keeps a closed connection's lcm.db descriptor open while any other connection in
the process holds a lock on the file (every WAL connection does), and hands it to the next
connection that opens. So the lcm.db descriptor count is a peak, not a leak; the -wal descriptors are
one per OPEN connection. The old check warned of a descriptor leak on the peak (1,435 times in five
weeks, no leak); the operator ruled it out (no threshold, no warning, no page) because
gateway-fd-headroom-watch pages on descriptor exhaustion whatever the cause.

These tests drive REAL ``LCMEngine``s on a scratch lcm.db through the REAL gateway eviction path and
the real status gauge (real fd scan, real identities, real cached-agent counter); only the clock is
injected.
"""

from __future__ import annotations

import gc
import logging
import os
import threading
from collections import OrderedDict

import pytest

from gateway import status


class _Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def lcm_home(tmp_path, monkeypatch):
    home = tmp_path / "hermes-home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv("LCM_DATABASE_PATH", raising=False)
    status._reset_identity_caches()
    if not os.path.isdir("/dev/fd"):
        pytest.skip("no /dev/fd on this platform")
    return home


def _engine(home, session_id: str):
    from plugins.context_engine import load_context_engine

    engine = load_context_engine("lcm")
    assert engine is not None and engine.name == "lcm"
    engine.on_session_start(session_id, hermes_home=str(home), platform="discord")
    engine.ingest([{"role": "user", "content": f"q {session_id}"},
                   {"role": "assistant", "content": f"a {session_id}"}])
    return engine


def _agent(engine):
    from run_agent import AIAgent

    agent = AIAgent(
        model="anthropic/claude-sonnet-4", api_key="test",
        base_url="https://openrouter.ai/api/v1", provider="openrouter",
        max_iterations=5, quiet_mode=True, skip_context_files=True, skip_memory=True,
    )
    agent.context_compressor = engine
    return agent


def _runner():
    from gateway.run import GatewayRunner

    runner = GatewayRunner.__new__(GatewayRunner)
    runner._agent_cache = OrderedDict()
    runner._agent_cache_lock = threading.Lock()
    runner._running_agents = {}
    return runner


def _join_release_threads(timeout: float = 10.0) -> None:
    for t in [t for t in threading.enumerate() if t.name.startswith("agent-evict-")]:
        t.join(timeout)
        assert not t.is_alive(), f"release thread {t.name} still running after {timeout}s"


def _gauge(runner, clock):
    return status._LcmFdGauge(clock=clock, cached_agents=lambda: len(runner._agent_cache))


def _scan(gauge, clock, caplog, *, scans: int = 3) -> dict:
    """Run ``scans`` gauge scans a minute apart; assert nothing logged at WARNING; return the last payload."""
    caplog.clear()
    payload: dict = {}
    for _ in range(scans):
        payload = {"active_agents": 0}
        gauge.annotate(payload)
        clock.t += 61.0
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert warnings == [], warnings
    return payload


def _connections_of_one_engine(lcm_home) -> int:
    probe = _engine(lcm_home, "probe")
    n = status.count_fds_on(status._lcm_wal_identities())
    probe.shutdown()
    assert n and n > 0
    return n


def test_keeper_plus_five_evicted_engines_logs_nothing_and_records_both_numbers(lcm_home, caplog):
    """The old rule warned here: 18+ lcm.db descriptors against a line of 2 x 6 x 1 = 12, though every
    evicted engine closed its connections (the -wal count is back to the keeper's)."""
    caplog.set_level(logging.WARNING, logger="gateway.status")
    runner, clock = _runner(), _Clock()
    runner._agent_cache["discord:keeper"] = (_agent(_engine(lcm_home, "keeper")), "sig")
    keeper_conns = status.count_fds_on(status._lcm_wal_identities())
    assert keeper_conns and keeper_conns > 0
    for i in range(5):
        runner._agent_cache[f"discord:s{i}"] = (_agent(_engine(lcm_home, f"s{i}")), "sig")
    for i in range(5):
        runner._evict_cached_agent(f"discord:s{i}")
    _join_release_threads()
    assert len(runner._agent_cache) == 1

    payload = _scan(_gauge(runner, clock), clock, caplog)
    assert payload["cached_agents"] == 1
    assert payload["lcm_connections"] == keeper_conns, payload
    assert payload["lcm_db_fds_peak"] > keeper_conns, "premise: SQLite still holds the evicted engines' lcm.db fds"
    assert "lcm_db_fds" not in payload
    runner._agent_cache["discord:keeper"][0].release_clients()


def test_five_engines_dropped_without_eviction_log_nothing_and_show_in_lcm_connections(lcm_home, caplog):
    """The 2026-10-23 class: agents leave the cache but nobody shuts their engines down. No warning;
    ``lcm_connections`` shows the leaked engines' open connections (that is the number's job)."""
    caplog.set_level(logging.WARNING, logger="gateway.status")
    per_engine = _connections_of_one_engine(lcm_home)
    runner, clock = _runner(), _Clock()
    keeper = _agent(_engine(lcm_home, "keeper"))
    runner._agent_cache["discord:keeper"] = (keeper, "sig")
    leaked = [_agent(_engine(lcm_home, f"leak{i}")) for i in range(5)]  # never cached, never shut down
    gauge = _gauge(runner, clock)

    payload = _scan(gauge, clock, caplog, scans=12)
    assert payload["cached_agents"] == 1
    assert payload["lcm_connections"] == 6 * per_engine, (payload, per_engine)

    for agent in leaked:
        agent.release_clients()
    del leaked
    gc.collect()
    payload = _scan(gauge, clock, caplog, scans=1)
    assert payload["lcm_connections"] == per_engine, payload
    keeper.release_clients()
