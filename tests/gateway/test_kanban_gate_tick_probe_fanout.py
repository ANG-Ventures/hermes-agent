"""The pool's probes run at once and the tick does not wait for a host that is gone (t_d8da4bc1).

Measured on the Studio 2026-12-29: 17 hosts asked one after the other cost 20.3 s of every tick, 14.1 s of it
the one host that was off the network. The real ``kwp.probe_host`` runs here behind a fake ssh runner.
"""

import dataclasses
import json
import threading
import time
from types import SimpleNamespace

import pytest

from gateway import kanban_gate_tick as kgt
from hermes_cli import kanban_worker_pool as kwp
from tests.waiting import wait_until


def _host(name, absence="required"):
    return kwp.PoolHost(name=name, ssh_host=name, ssh_user=kwp.SSH_USER, slots=2, capacity_pct=0.8,
                        absence=absence, profiles=("alpha",), state="active", enabled=True, priority=0)


class Ssh:
    """A fake ``subprocess.run`` for ssh: ``hang`` hosts block until :meth:`release`, then fail at the transport."""

    def __init__(self, hang=()):
        self.hang, self.calls, self._gate = set(hang), [], threading.Event()

    def release(self):
        self._gate.set()

    def __call__(self, argv, **kw):
        name = next(h for h in ("alpha-box", "beta-box", "gone-box") if any(a.endswith("@" + h) for a in argv))
        self.calls.append(name)
        if name in self.hang:
            self._gate.wait(30)
            return SimpleNamespace(returncode=255, stdout="", stderr="ssh: connect to host: Operation timed out")
        return SimpleNamespace(returncode=0, stdout="1.0 0.9\n16\n", stderr="")


@pytest.fixture
def pool(monkeypatch):
    memory = kwp.ProbeMemory()
    monkeypatch.setattr(kwp, "_PROBE_MEMORY", memory)
    ssh = Ssh(hang={"gone-box"})
    hosts = [_host("alpha-box"), _host("gone-box"), _host("beta-box")]
    yield SimpleNamespace(ssh=ssh, hosts=hosts, memory=memory,
                          probe=lambda h, **kw: kwp.probe_host(h, ssh, memory=memory, **kw))
    ssh.release()


def _settled(pool, name, fails):
    host = next(h for h in pool.hosts if h.name == name)
    return wait_until(lambda: (rec := pool.memory.get(host)) is not None and rec.fails == fails,
                      what=f"{name}'s probe to end at fails={fails}")


def test_a_host_that_does_not_answer_holds_no_other_host(pool):
    fanout = kgt.ProbeFanout(wait_s=0.3)
    t0 = time.monotonic()
    plan = kwp.plan(pool.hosts, {}, probe=fanout.tick(pool.probe, pool.hosts, None))
    assert time.monotonic() - t0 < 5, "the tick waited for the host that never answered"
    assert plan.slots == {"alpha-box": 2, "gone-box": 0, "beta-box": 2}
    assert plan.detail["gone-box"]["reachable"] is False and plan.detail["alpha-box"]["reachable"] is True

    # While that probe runs the host is not asked a second time.
    kwp.plan(pool.hosts, {}, probe=fanout.tick(pool.probe, pool.hosts, None))
    assert pool.ssh.calls.count("gone-box") == 1

    # Its probe ends as a failure (mux, then the direct retry): from then on a tick does not wait for it at all.
    pool.ssh.release()
    _settled(pool, "gone-box", fails=1)
    pool.ssh._gate.clear()
    patient = kgt.ProbeFanout(wait_s=20)
    t0 = time.monotonic()
    plan = kwp.plan(pool.hosts, {}, probe=patient.tick(pool.probe, pool.hosts, None))
    assert time.monotonic() - t0 < 5, "a host whose last probe failed was waited for"
    assert plan.slots == {"alpha-box": 2, "gone-box": 0, "beta-box": 2}


def test_an_unanswered_host_reads_its_last_sample_inside_the_grace_and_unreachable_after(pool, caplog):
    gone = pool.hosts[1]
    rec = pool.memory.row(gone)
    rec.last_ok_at = rec.last_tried_at = time.time() - 60
    rec.last_sample = kwp.HostSample(3.0, 16, workspace_states={"/w/t_1": "nonempty"})
    fanout = kgt.ProbeFanout(wait_s=0.2)
    with caplog.at_level("WARNING", logger="gateway.kanban_watchers"):
        got = fanout.tick(pool.probe, pool.hosts, None)(gone)
    assert (got.load1, got.ncpu, got.workspace_states) == (3.0, 16, None)   # load only: never a stale file state
    assert "has not answered, still running; this tick reads its last sample" in caplog.text

    rec.last_ok_at = time.time() - kwp.PROBE_GRACE_SECONDS - 1
    assert fanout.tick(pool.probe, pool.hosts, None)(gone) is None
    rec.last_ok_at = time.time() - 60
    away = dataclasses.replace(gone, absence="optional")                    # a roaming laptop gets no grace
    assert fanout.tick(pool.probe, [pool.hosts[0], away, pool.hosts[2]], None)(away) is None


def test_an_answer_that_comes_after_the_wait_is_read_by_the_next_tick_once(monkeypatch):
    """A roaming host (no grace) whose probe always outlasts the wait is placed on one tick late, not never, and
    a host key that changed after the wait still reaches the plan."""
    monkeypatch.setattr(kwp, "_PROBE_MEMORY", kwp.ProbeMemory())
    slow, keyed = _host("alpha-box", absence="optional"), _host("beta-box", absence="optional")
    hosts, gates, ended = [slow, keyed], [], []

    def probe(h, **kw):
        gate = threading.Event()
        gates.append(gate)
        gate.wait(30)
        ended.append(h.name)
        if h is keyed:
            raise kwp.HostKeyChanged(h.name)
        return kwp.HostSample(1.0, 16, workspace_states={"/w/t_1": "nonempty"})

    def tick():
        paths = {"beta-box": ["/w/t_1"]}
        return kwp.plan(hosts, {}, probe=fanout.tick(probe, hosts, paths), workspace_paths=paths)

    fanout = kgt.ProbeFanout(wait_s=0.05)
    assert tick().slots == {"alpha-box": 0, "beta-box": 0}
    for gate in list(gates):                       # both probes answer, after their tick moved on
        gate.set()
    wait_until(lambda: len(ended) == 2, what="the first probes to end")
    plan = tick()                                  # this tick's own probes are unanswered again
    assert plan.slots == {"alpha-box": 2, "beta-box": 0}
    assert plan.continuation_states == {("beta-box", "/w/t_1"): "host_key_mismatch"}
    assert tick().slots == {"alpha-box": 0, "beta-box": 0}, "one late answer was read by two ticks"
    for gate in gates:
        gate.set()


def test_a_host_that_always_answers_after_the_wait_keeps_its_continuations(monkeypatch):
    """A host that always answers after the wait is not counted lost and its continuation cards are not stranded
    (Prism 66c21e0c2b72): a ``nonempty`` one tick old stands, an ``empty`` that old reads ``unknown``."""
    monkeypatch.setattr(kwp, "_PROBE_MEMORY", kwp.ProbeMemory())
    hosts, gates, ended = [_host("alpha-box")], [], []
    paths = {"alpha-box": ["/w/t_1", "/w/t_2", "/w/t_3"]}

    def probe(h, **kw):
        gate = threading.Event()
        gates.append(gate)
        gate.wait(30)
        ended.append(h.name)
        return kwp.HostSample(1.0, 16, workspace_states={"/w/t_1": "nonempty", "/w/t_2": "empty"})  # t_3 not read

    def tick():
        return kwp.plan(hosts, {}, probe=fanout.tick(probe, hosts, paths), workspace_paths=paths)

    fanout = kgt.ProbeFanout(wait_s=0.05)
    assert tick().continuation_states == {}        # no answer yet: nothing proves the host was reached
    for n in (1, 2):                               # every tick: the answer of the tick before, never its own
        gates[-1].set()
        wait_until(lambda: len(ended) == n, what=f"probe {n} to end")
        assert tick().continuation_states == {("alpha-box", "/w/t_1"): "nonempty", ("alpha-box", "/w/t_2"): "unknown"}
    for gate in gates:
        gate.set()


def test_only_the_ticks_own_probe_may_say_a_workspace_is_empty(monkeypatch):
    """A probe an earlier tick started and that ends while a later tick waits is an old answer (Prism
    93c079bdc992): its ``empty`` must not clear a card's origin, and past one tick its ``nonempty`` is old too."""
    monkeypatch.setattr(kwp, "_PROBE_MEMORY", kwp.ProbeMemory())
    hosts, gate, ended = [_host("alpha-box")], threading.Event(), []
    paths = {"alpha-box": ["/w/t_1", "/w/t_2"]}

    def probe(h, **kw):
        gate.wait(30)
        ended.append(h.name)
        return kwp.HostSample(1.0, 16, workspace_states={"/w/t_1": "empty", "/w/t_2": "nonempty"})

    def plan(ask):
        return kwp.plan(hosts, {}, probe=ask, workspace_paths=paths).continuation_states

    fanout = kgt.ProbeFanout(wait_s=0.05)
    assert plan(fanout.tick(probe, hosts, paths)) == {}
    ask = fanout.tick(probe, hosts, paths)         # tick 2 starts while tick 1's probe is still out ...
    gate.set()                                     # ... and that probe answers before tick 2 reads it
    wait_until(lambda: ended, what="the first probe to end")
    assert plan(ask) == {("alpha-box", "/w/t_1"): "unknown", ("alpha-box", "/w/t_2"): "nonempty"}
    assert len(ended) == 1, "tick 2 read tick 1's answer; no probe of its own ran"

    gate.clear()                                   # two ticks old: nothing it saw in a workspace stands
    assert plan(fanout.tick(probe, hosts, paths)) == {}
    fanout.tick(probe, hosts, paths)
    held = fanout.tick(probe, hosts, paths)
    gate.set()
    wait_until(lambda: len(ended) == 2, what="the second probe to end")
    assert plan(held) == {("alpha-box", "/w/t_1"): "unknown", ("alpha-box", "/w/t_2"): "unknown"}


def test_a_host_that_takes_no_work_and_holds_no_state_is_not_probed(pool):
    draining = dataclasses.replace(pool.hosts[0], state="draining")
    hosts = [draining, pool.hosts[2]]
    plan = kwp.plan(hosts, {}, probe=kgt.ProbeFanout(wait_s=5).tick(pool.probe, hosts, None))
    assert pool.ssh.calls == ["beta-box"] and plan.slots == {"alpha-box": 0, "beta-box": 2}
    kgt.ProbeFanout(wait_s=5).tick(pool.probe, hosts, {"alpha-box": ["/w/t_1"]})
    assert "alpha-box" in pool.ssh.calls                                    # continuation state rides the probe


def test_the_gateway_plan_is_not_held_by_a_host_that_does_not_answer(tmp_path, monkeypatch):
    """Through the builder every dispatcher path uses (gateway tick, standalone daemon, `kanban admit`)."""
    monkeypatch.setattr(kwp, "_PROBE_MEMORY", kwp.ProbeMemory())
    monkeypatch.setattr(kgt, "any_ready", lambda *a, **k: True)
    fleet = tmp_path / "fleet"
    fleet.mkdir()
    (fleet / kwp.ROLES_FILE).write_text(json.dumps({"schema": 1, "hosts": {
        name: {"roles": {"kanban-worker": {"slots": 4}}, "state": "active"} for name in ("gone-box", "beta-box")}}))
    (fleet / kwp.SIDECAR_FILE).write_text(json.dumps({
        "schema": 1, "ssh_user": "ace", "ssh_identity": "/k/worker", "priority": ["gone-box", "beta-box"],
        "profiles": ["alpha"], "hosts": {name: {"enabled": True, "absence": "required"}
                                         for name in ("gone-box", "beta-box")}}))
    gate, asked = threading.Event(), []

    def probe_host(h, **kw):
        asked.append(h.name)
        if h.name == "gone-box":
            gate.wait(90)
            return None
        return (1.0, 16)

    monkeypatch.setattr(kwp, "probe_host", probe_host)
    cfg = {"placement": {"read_signal": False}}
    builder = kgt.GateTickBuilder(SimpleNamespace(band="admitting", spill_reason=None, remote_allowed=True, pool=None),
                                  fleet_dir=lambda: fleet, kanban_cfg=lambda: cfg, ledger=lambda boards: {},
                                  connect=lambda board=None: None)
    try:
        t0 = time.monotonic()
        plan = builder.plan_pool([], {})
        assert time.monotonic() - t0 < 45, "the plan waited for the host that never answered"
        assert plan.slots["gone-box"] == 0 and plan.slots["beta-box"] > 0
        assert sorted(asked) == ["beta-box", "gone-box"]
    finally:
        gate.set()
