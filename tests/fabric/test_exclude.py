"""FAB-X1 (t_ea5cc359): an excluded computer is skipped at take(), and a pin to one says why.

`fleet-pause kind pause <host> --work agents --why "<reason>"` (hermes-home) writes an fwa hold on lane kanban under
``<kanban home>/state/fwa/holds/<host>/``. With ``kanban.placement.exclude_take: on`` SpilloverPlan.take() leaves that
host out before it picks; off (the default) is the path before, with no read of the holds.

Run: pytest tests/fabric/test_exclude.py -q
"""

from __future__ import annotations

import json
import random
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_pause_hold as kph
from hermes_cli import kanban_worker_pool as kwp

HOSTS = ("ci-box", "ace-ai", "ace-media")
WHY = "let it calm down"


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "root"
    (h / "profiles" / "alpha").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(h / "profiles" / "alpha"))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(h))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert kb.kanban_home() == h
    return h


def switch(home, value) -> None:
    (home / "config.yaml").write_text(f"kanban:\n  placement:\n    exclude_take: {value}\n" if value else "kanban: {}\n")


def hold(home, host, *, until=None, exclude="absent", raw=None, lanes=("kanban",)) -> Path:
    """The record `fleet-pause kind pause <host> --work agents` writes (hermes-home fwa.build + ``exclude``)."""
    d = home / "state" / "fwa" / "holds" / host
    d.mkdir(parents=True, exist_ok=True)
    now = time.time()
    end = now + 3600 if until is None else until
    doc = {"schema": 1, "id": f"20261225T000000Z-{host}-fab00001", "host": host, "kind": "pause", "lanes": list(lanes),
           "owner": f"agents-exclude:{host}:1", "drive": False, "by": "apollo", "card": None, "reason": WHY,
           "since": now - 60, "until": end, "end": {"kind": "time", "until": end}, "state": "held"}
    if exclude != "absent":
        doc["exclude"] = {"until": exclude, "at": now - 60, "reminded_at": now - 60}
    p = d / f"{doc['id']}.json"
    p.write_text(raw if raw is not None else json.dumps(doc), encoding="utf-8")
    return p


def plan(slots=1000):
    hosts = [kwp.PoolHost(name=n, ssh_host=n, ssh_user=kwp.SSH_USER, slots=slots, capacity_pct=0.8, absence="required",
                          profiles=("alpha",), state="active", enabled=True, priority=i) for i, n in enumerate(HOSTS)]
    return kwp.plan(hosts, {}, probe=lambda h: (1.0, 16))


def draws(n, seed=7):
    """n unpinned takes over shuffled candidate lists and preferences -> the hosts picked (None = refused)."""
    rng, p, out = random.Random(seed), plan(), []
    for _ in range(n):
        kw = {}
        if rng.random() < 0.5:
            kw["only"] = rng.sample(HOSTS, rng.randint(1, 3))
        if rng.random() < 0.5:
            kw["prefer"] = [rng.choice(HOSTS)]
        host = p.take("alpha", **kw)
        out.append(host.name if host else None)
        if host:
            p.release(host)
    return out


def test_excluded_host_is_never_taken_over_1000_draws_and_returns_when_lifted(home):
    switch(home, "on")
    assert "ace-ai" in draws(200)
    record = hold(home, "ace-ai")
    held = draws(1000)
    assert len(held) == 1000 and "ace-ai" not in held and {"ci-box", "ace-media"} <= set(held)
    record.unlink()                                    # `kind resume`: the hold leaves the live directory
    assert "ace-ai" in draws(200)


def test_a_take_that_names_only_the_excluded_host_is_refused_with_the_stored_reason_and_name(home):
    switch(home, "on")
    p = plan()
    assert p.take("alpha", only=["ace-ai"]).name == "ace-ai"
    hold(home, "ace-ai", exclude=None)                 # no end time; written mid-plan: it binds the very next take
    assert p.take("alpha", only=["ace-ai"]) is None
    assert p.refusal == f"pool_unavailable (ace-ai is excluded until resumed ({WHY}) by apollo)"
    assert p.take("alpha", only=["ace-ai", "ci-box"]).name == "ci-box"      # with another host named, it goes there


def test_pin_to_an_excluded_host_waits_with_the_line_and_never_runs_elsewhere(home):
    switch(home, "on")
    end = time.time() + 3 * 86400                      # the exclude outlasts its 24 h hold
    hold(home, "ace-ai", exclude=end)
    p = plan()
    when = time.strftime("%m-%d %H:%M", time.localtime(end))
    want = f"pin_host_excluded (ace-ai is excluded until {when} ({WHY}) by apollo)"
    assert p.take("alpha", pin="ace-ai") is None and p.refusal == want
    assert p.take("alpha", pin="ace-ai", skip_admission=True) is None and p.refusal == want    # `kanban admit --host`
    assert p.pin_host_refusal("ace-ai") == want and p.taken == {}
    assert p.take("alpha", pin="ci-box").name == "ci-box"


def test_an_unreadable_hold_file_closes_the_host(home):
    switch(home, "on")
    hold(home, "ace-ai", raw="{not json")
    assert "ace-ai" not in draws(100)
    p = plan()
    assert p.take("alpha", pin="ace-ai") is None
    assert p.refusal == "pin_host_excluded (ace-ai is excluded until its record reads again (fwa:unreadable))"


def test_a_hold_on_another_lane_or_past_its_end_excludes_nothing(home):
    switch(home, "on")
    hold(home, "ace-ai", lanes=("ci",))
    hold(home, "ace-media", until=time.time() - 5)
    assert {"ace-ai", "ace-media"} <= set(draws(100))


@pytest.mark.parametrize("value", [None, "off"])
def test_switch_off_is_the_path_before_and_reads_no_hold(home, monkeypatch, value):
    """Off (unset or off): take() asks the hold reader nothing, and picks exactly what it picked before."""
    switch(home, "on")
    hold(home, "ace-ai")
    assert "ace-ai" not in draws(100)
    switch(home, value)

    def boom(*a, **kw):
        raise AssertionError("a hold read on the off path")
    for name in ("destination_wait", "fwa_entries", "fwa_verdict", "_host_names"):
        monkeypatch.setattr(kph, name, boom)
    off = draws(100)
    p = plan()
    assert p.take("alpha", pin="ace-ai").name == "ace-ai" and p.pin_host_refusal("ace-ai") is None
    monkeypatch.setattr(kwp.SpilloverPlan, "excluded", lambda self, names: {})     # the feature cut out of take()
    assert off == draws(100) and "ace-ai" in off
