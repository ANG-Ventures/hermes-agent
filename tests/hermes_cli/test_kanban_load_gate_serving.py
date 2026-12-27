"""The local Kanban load gate asks placement.serving_gate() before it admits (t_0d795367, Prism 35c7e9960b5e).

Property 1: on a ``closed_while_serving`` host the gate's allowance is 0, with serving_gate's own reason, while the
fleet pressure sample says a model is loaded, or the sample is missing or stale; a fresh ``serving: false`` sample
admits as before. Property 2: a host with no serving policy is unchanged, and an error from serving_gate is logged
and the tick goes on.
"""

from __future__ import annotations

import json
import logging
import time

import pytest

from hermes_cli import kanban_load_gate as klg
from hermes_cli.fleet_placement import admission as ad
from hermes_cli.fleet_placement import placement as pl


def _table(serving_policy):
    spec = pl.HostSpec(name="spark", cores=48, threads=48, mem_total_gb=121, mem_reserve_gb=0, cores_reserve=0,
                       ceilings={"kanban": 4}, aliases=("local",), serving_policy=serving_policy)
    return pl.HostTable(hosts={"spark": spec}, footprints={}, closed_when={}, path=None)


@pytest.fixture
def fleet(tmp_path, monkeypatch):
    """A fleet root holding only the pressure doc; ``write(row)`` sets spark's row (None = no row)."""
    monkeypatch.setattr(pl, "fleet_root", lambda root=None: tmp_path)
    monkeypatch.setattr(klg, "sample_psi", lambda: {"psi_cpu_some10": 0.0, "psi_mem_some10": 0.0, "psi_io_some10": 0.0})
    (tmp_path / "var").mkdir()

    def write(row):
        now = time.time()
        doc = {"at": now, "hosts": {} if row is None else {"spark": {"at": now - row.get("age_s", 5), **row}}}
        (tmp_path / pl.PRESSURE_REL).write_text(json.dumps(doc), encoding="utf-8")

    return write


def _ctx(monkeypatch, serving_policy, *, table=True):
    c = {"host": "spark", "ceiling": None, "ceiling_reason": "", "need": ad.Estimate(cpus=1.0, ram_gb=3.0, source="prior"),
         "limits": ad.Limits(mem_reserve_gb=8.0), "mem_available_gb": 100.0, "mem_total_gb": 121.0,
         "table": _table(serving_policy) if table else None}
    monkeypatch.setattr(klg, "utilization_context", lambda: dict(c))
    return c


def _admit():
    g = klg.LoadGate({"max_spawn_per_tick": 4}, 48)
    return g, g.admit(1.0, now=1000.0, running=0, cpu_busy=0.10)


SERVING = "closed_while_serving"


def test_serving_true_admits_nothing_with_serving_gates_reason(fleet, monkeypatch):
    _ctx(monkeypatch, SERVING)
    fleet({"age_s": 5, "serving": True})
    g, (a, why) = _admit()
    assert a == 0 and why.startswith("closed:serving a model is loaded"), why
    assert g.allowance == 0 and g.last_reason == why and g.spill_reason == "serving"


def test_sample_missing_admits_nothing(fleet, monkeypatch):
    _ctx(monkeypatch, SERVING)
    fleet(None)
    _g, (a, why) = _admit()
    assert a == 0 and why.startswith(("closed:no sample", "closed:no load reading")), why


def test_sample_stale_admits_nothing(fleet, monkeypatch):
    _ctx(monkeypatch, SERVING)
    fleet({"age_s": 3600, "serving": False})
    _g, (a, why) = _admit()
    assert a == 0 and why.startswith("closed:stale"), why


def test_sample_not_fresh_admits_nothing(fleet, monkeypatch):
    _ctx(monkeypatch, SERVING)
    fleet({"age_s": 5, "serving": False, "status": "unreachable"})
    _g, (a, why) = _admit()
    assert a == 0 and why.startswith("closed:absent"), why


def test_serving_false_admits(fleet, monkeypatch):
    _ctx(monkeypatch, SERVING)
    fleet({"age_s": 5, "serving": False})
    g, (a, why) = _admit()
    assert (a, why) == (4, None) and g.band == "admitting"


def test_no_serving_policy_is_unchanged_and_a_serving_gate_error_never_breaks_the_tick(fleet, monkeypatch, caplog):
    # baseline: no placement table at all, so serving_gate is never asked
    _ctx(monkeypatch, None, table=False)
    fleet({"age_s": 5, "serving": True})
    g0, base = _admit()
    # a host with no serving policy, a pressure sample that says serving: the same verdict and snapshot
    _ctx(monkeypatch, None)
    g1, got = _admit()
    assert got == base == (4, None)
    s0, s1 = g0.snapshot(), g1.snapshot()
    s0.pop("updated_at"), s1.pop("updated_at")
    assert s0 == s1
    # serving_gate raising: logged, and the tick admits as it does today
    def boom(*a, **k):
        raise pl.PlacementError("table exploded")
    monkeypatch.setattr(pl, "serving_gate", boom)
    _ctx(monkeypatch, SERVING)
    with caplog.at_level(logging.WARNING, logger=klg.__name__):
        _g2, got = _admit()
    assert got == base
    assert any("serving gate unreadable (PlacementError: table exploded)" in r.getMessage() for r in caplog.records)
