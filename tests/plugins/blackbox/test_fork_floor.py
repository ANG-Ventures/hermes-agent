"""t_81c46ea5: requested vs actual route on a child's turn row, and the fork first-call cache floor.

Tokens a daily job counts: ``blackbox.fork_route_mismatch`` (requested fork, got not fork) and
``blackbox.fork_first_call_cold`` (one line per fork child whose first call missed the floor).
"""
from __future__ import annotations

import json
import logging
import sqlite3
import time
from types import SimpleNamespace

import pytest

from agent.usage_pricing import CanonicalUsage
from plugins.blackbox import fork_floor as ff
from tests.plugins.blackbox.test_turn_inherit_route import _end, bb  # noqa: F401  (fixture)

pytestmark = pytest.mark.usefixtures("no_endpoint_probes")  # AIAgent init probes its lane-door base_url (t_cb24c786)

_MISMATCH = ff.ROUTE_MISMATCH_TOKEN
_COLD = ff.COLD_TOKEN


def _lines(caplog, token):
    return [r for r in caplog.records if token in r.getMessage()]


# ---- 1. requested route beside the route it got ----------------------------------------------

@pytest.mark.parametrize("requested,got", [("fork", "fork"), ("none", "none"), ("none", "fork"), ("fork", "none")])
def test_each_pair_is_recorded(bb, caplog, requested, got):  # noqa: F811
    caplog.set_level(logging.WARNING)
    row = _end(bb, f"turn_{requested}_{got}", inherit_route=got, inherit_route_requested=requested)
    assert (row["inherit_route_requested"], row["inherit_route"]) == (requested, got)
    loud = _lines(caplog, _MISMATCH)
    if (requested, got) == ("fork", "none"):   # impossible since t_cbd87e59: written loudly, never hidden
        assert len(loud) == 1 and loud[0].levelno == logging.WARNING
        assert loud[0].getMessage() == f"{_MISMATCH} child=s1 requested=fork got=none"
    else:
        assert loud == []


def test_plain_turn_leaves_both_columns_null(bb):  # noqa: F811
    row = _end(bb, "turn_plain2")
    assert (row["inherit_route_requested"], row["inherit_route"]) == (None, None)


def test_the_delegate_path_never_hands_the_recorder_requested_fork_without_a_fork(caplog):
    """Real ``_build_child_agent``: a requested fork is a fork (or refused, no child); a fresh child is none."""
    from tests.tools.test_delegate_tool_fork_mode import _build, _warm_parent

    caplog.set_level(logging.WARNING)
    parent = _warm_parent()
    # The parent's own delegate_task runs inside its turn: the prefix ends at its last FINISHED turn's call.
    parent._blackbox_last_finished_call = {"ts": time.time() - 30, "provider": parent.provider, "seat": "sub-vps-16",
                                           "model": parent.model, "cached": 15_000}   # the parent's route (t_61eb98ce)
    parent._blackbox_last_call = {**parent._blackbox_last_finished_call, "cached": 40_000}
    pairs = []
    for mode in ("fork", None):
        child = _build(parent, mode=mode)
        try:
            pairs.append((child._inherit_route_requested, child._inherit_route))
            ff.check_route_pair(child._inherit_route_requested, child._inherit_route, child.session_id)
            if mode == "fork":   # the parent's last call rides to the child for the floor and the column
                fp = child._fork_parent
                assert (fp["call"], fp["seat"], fp["cached"], fp["warm"]) == ("last_finished_turn", "sub-vps-16", 15_000,
                                                                              True)
        finally:
            child.close()
    parent.close()
    assert pairs == [("fork", "fork"), ("none", "none")]
    assert _lines(caplog, _MISMATCH) == []


# ---- 2. the fork's first call -----------------------------------------------------------------

def _usage(read, prompt, write=0):
    return CanonicalUsage(input_tokens=prompt - read - write, cache_read_tokens=read, cache_write_tokens=write)


def _child(parent_last=None, route="fork"):
    return SimpleNamespace(session_id="child-1", _inherit_route=route, _fork_parent_session_id="parent-1",
                           _fork_parent=parent_last or {}, _current_turn_id="ct-1")


def _obs(agent, *, ts=None, seat="sub-a", model="m1", usage=None):
    ff.observe_call(agent, ts=_NOW if ts is None else ts, provider="claude-apr", seat=seat, model=model,
                    usage=usage)


_NOW = 1_800_000_000.0
_WARM = {"ts": _NOW - 60, "seat": "sub-a", "model": "m1"}


@pytest.mark.parametrize("share,fires", [(0.79, True), (0.81, False)])
def test_share_floor_at_079_and_not_at_081(caplog, share, fires):
    caplog.set_level(logging.WARNING)
    _obs(_child(_WARM), usage=_usage(int(15_000 * share), 15_000))
    lines = _lines(caplog, _COLD)
    assert len(lines) == (1 if fires else 0)
    if fires:
        assert lines[0].getMessage() == (
            f"{_COLD} child=child-1 parent_session=parent-1 parent_seat=sub-a child_seat=sub-a read=11850 "
            "prompt=15000 share=0.790 test=share cause=unexplained")


def test_share_line_only_for_prompts_over_10k():
    # A correct fork of a 3k parent: reads all of it, ~720 fresh tokens, share ~0.76 (puppet rig).
    assert ff.first_call_fault(2_300, 3_020) is None


def test_uncached_bound_from_the_measured_forks():
    assert ff.first_call_fault(12_732, 13_456) is None              # rig: 0.946 on a 13k parent, correct
    assert ff.first_call_fault(618_099, 620_416) is None            # widest correct fork measured: 2,317
    assert ff.first_call_fault(16_372, 253_294) == "uncached_bound"  # measured miss: read system+tools only
    assert ff.first_call_fault(0, 4_001) == "uncached_bound"
    assert ff.first_call_fault(0, 4_000) is None


def test_a_first_call_that_read_all_the_parent_had_cached_is_no_miss(caplog):
    """t_13861fa4: 20261229_001519_dc7fa5 read 376,803 of 376,803 cached; the 4,297 left are the parent's last answer, the
    frame and the brief. One token short of the parent's cache with that much left is a miss."""
    caplog.set_level(logging.WARNING)
    parent = {**_WARM, "cached": 376_803}
    _obs(_child(parent), usage=_usage(376_803, 381_100))
    assert _lines(caplog, _COLD) == []
    _obs(_child(parent), usage=_usage(376_802, 381_100))
    assert len(_lines(caplog, _COLD)) == 1
    assert ff.first_call_fault(0, 20_000, 0) == "uncached_bound"   # an OpenAI seat reports no cache write


@pytest.mark.parametrize("parent,seat,model,cause", [
    ({**_WARM, "ts": _NOW - 56 * 60}, "sub-b", "m2", "cold_parent_expected"),
    (_WARM, "sub-b", "m2", "seat_differs"),
    (_WARM, "sub-a", "m2", "model_differs"),
    (_WARM, "sub-a", "m1", "unexplained"),
    ({}, "sub-a", "m1", "unexplained"),
])
def test_each_cause_label(caplog, parent, seat, model, cause):
    caplog.set_level(logging.WARNING)
    _obs(_child(parent), seat=seat, model=model, usage=_usage(0, 20_000))
    (line,) = _lines(caplog, _COLD)
    assert line.getMessage().endswith(f"cause={cause}")


def test_written_once_on_a_multi_call_child_and_never_for_a_fresh_child(caplog):
    caplog.set_level(logging.WARNING)
    child = _child(_WARM)
    for _ in range(3):
        _obs(child, usage=_usage(0, 20_000))
    assert len(_lines(caplog, _COLD)) == 1
    assert child._blackbox_last_call == {"ts": _NOW, "provider": "claude-apr", "seat": "sub-a", "model": "m1",
                                         "cached": 0}
    _obs(_child(_WARM, route="none"), usage=_usage(0, 20_000))
    assert len(_lines(caplog, _COLD)) == 1


def test_a_served_first_call_with_unknown_cache_usage_is_counted_unmeasured(caplog):
    caplog.set_level(logging.WARNING)
    child = _child(_WARM)
    _obs(child, usage=CanonicalUsage(input_tokens=20_000, cache_read_tokens_unknown=True))
    _obs(child, usage=_usage(0, 20_000))   # a cold second call is not the first call
    (line,) = _lines(caplog, _COLD)
    assert line.getMessage() == (f"{_COLD} child=child-1 parent_session=parent-1 parent_seat=sub-a child_seat=sub-a "
                                 "read=0 prompt=20000 share=0.000 test=unmeasured cause=unexplained")


# t_90438b0f: a refused attempt (relay 503 pin_refused, no usage) served no tokens; it is not the first call.
_REFUSED = [None, CanonicalUsage(), CanonicalUsage(cache_read_tokens_unknown=True)]


@pytest.mark.parametrize("refused", _REFUSED)
def test_a_refused_attempt_then_a_warm_served_retry_writes_no_cold_line(caplog, refused):
    caplog.set_level(logging.INFO)
    child = _child(_WARM)
    _obs(child, seat=None, usage=refused)
    _obs(child, usage=_usage(17_800, 20_000))   # measured retry: read 0.89 of the prefix
    assert _lines(caplog, _COLD) == []
    assert len(_lines(caplog, ff.UNSERVED_TOKEN)) == 1
    _obs(child, usage=_usage(0, 20_000))        # graded once already: a later cold call is not the first
    assert _lines(caplog, _COLD) == []


@pytest.mark.parametrize("refused", _REFUSED)
def test_a_fork_refused_on_every_attempt_logs_its_refusals_not_a_cold_call(caplog, refused):
    caplog.set_level(logging.INFO)
    child = _child(_WARM)
    for _ in range(3):
        _obs(child, seat=None, usage=refused)
    assert _lines(caplog, _COLD) == []
    unserved = _lines(caplog, ff.UNSERVED_TOKEN)
    assert [r.levelno for r in unserved] == [logging.INFO] * 3
    assert unserved[0].getMessage() == f"{ff.UNSERVED_TOKEN} child=child-1 seat=-"


def test_a_refused_attempt_then_a_cold_served_retry_still_warns_on_the_served_call(caplog):
    caplog.set_level(logging.WARNING)
    child = _child(_WARM)
    _obs(child, seat=None, usage=None)
    _obs(child, seat="sub-b", usage=_usage(1_000, 20_000))
    (line,) = _lines(caplog, _COLD)
    assert line.getMessage() == (f"{_COLD} child=child-1 parent_session=parent-1 parent_seat=sub-a child_seat=sub-b "
                                 "read=1000 prompt=20000 share=0.050 test=uncached_bound cause=seat_differs")


def test_the_failed_call_record_site_does_not_spend_the_first_call(monkeypatch, caplog):
    """The real refusal path: ``_record_failed_api_call`` (a 503 with no usage) then a served call."""
    import plugins.blackbox as blackbox
    from agent.chat_completion_helpers import _emit_api_call_record, _record_failed_api_call

    caplog.set_level(logging.WARNING)
    monkeypatch.setattr(blackbox, "record_api_call", lambda **kw: None)
    child = _child({**_WARM, "ts": time.time() - 60})
    child.__dict__.update(provider="claude-alr", model="m1", base_url="", api_mode="anthropic_messages",
                          _current_turn_id="turn-c")
    err = RuntimeError("pin_refused:quota_model")
    err.status_code = 503
    _record_failed_api_call(child, err)
    assert _lines(caplog, _COLD) == []
    _emit_api_call_record(child, usage={"input_tokens": 9_000, "cache_read_input_tokens": 1_000,
                                        "cache_creation_input_tokens": 0}, headers={})
    (line,) = _lines(caplog, _COLD)
    assert "read=1000 prompt=10000" in line.getMessage() and "test=uncached_bound" in line.getMessage()


def test_the_transport_record_site_feeds_the_floor(monkeypatch, caplog):
    """``_emit_api_call_record`` (every billed main-lane call) is where the floor reads the call."""
    import plugins.blackbox as blackbox
    from agent.chat_completion_helpers import _emit_api_call_record

    caplog.set_level(logging.WARNING)
    monkeypatch.setattr(blackbox, "record_api_call", lambda **kw: None)
    child = _child({**_WARM, "ts": time.time() - 60})
    child.__dict__.update(provider="claude-alr", model="m1", base_url="", api_mode="anthropic_messages",
                          _current_turn_id="turn-c")
    raw = {"input_tokens": 9_000, "cache_read_input_tokens": 1_000, "cache_creation_input_tokens": 0,
           "output_tokens": 5}
    _emit_api_call_record(child, usage=raw, headers={})
    _emit_api_call_record(child, usage=raw, headers={})
    (line,) = _lines(caplog, _COLD)
    assert "read=1000 prompt=10000" in line.getMessage() and "test=uncached_bound" in line.getMessage()
    assert child._blackbox_last_call["seat"] is None and child._blackbox_last_call["model"] == "m1"


def test_a_recording_failure_does_not_move_the_measured_call(monkeypatch, caplog):
    """Prism 9694c1b35811: the floor reads the call BEFORE record_api_call, so a raise there cannot hand
    the measurement to the next (warm) call."""
    import plugins.blackbox as blackbox
    from agent.chat_completion_helpers import _emit_api_call_record

    caplog.set_level(logging.WARNING)

    def _boom(**kw):
        raise RuntimeError("store down")

    monkeypatch.setattr(blackbox, "record_api_call", _boom)
    child = _child({**_WARM, "ts": time.time() - 60})
    child.__dict__.update(provider="claude-alr", model="m1", base_url="", api_mode="anthropic_messages",
                          _current_turn_id="turn-c")
    cold = {"input_tokens": 9_000, "cache_read_input_tokens": 1_000, "cache_creation_input_tokens": 0}
    warm = {"input_tokens": 100, "cache_read_input_tokens": 9_900, "cache_creation_input_tokens": 0}
    _emit_api_call_record(child, usage=cold, headers={})
    monkeypatch.setattr(blackbox, "record_api_call", lambda **kw: None)
    _emit_api_call_record(child, usage=warm, headers={})
    (line,) = _lines(caplog, _COLD)
    assert "read=1000 prompt=10000" in line.getMessage()


# ---- 3. turns.fork_parent_json: the parent call the fork's prefix was cut at -------------------

def test_parent_facts_take_the_last_finished_turns_call_for_a_mid_turn_parent():
    parent = SimpleNamespace(provider="claude-apr", _current_turn_id="t1")
    _obs(parent, ts=_NOW - 600, usage=_usage(9_000, 10_000, write=500))          # turn t1, first call
    _obs(parent, ts=_NOW - 500, seat="sub-b", usage=_usage(12_000, 13_000, write=700))  # t1's last call
    parent._current_turn_id = "t2"   # the turn in flight: its call is not in a prefix cut at t1's answer
    _obs(parent, ts=_NOW - 10, seat="sub-c", usage=_usage(20_000, 25_000, write=4_000))
    mid = ff.parent_facts(parent, cut=True, now=_NOW)
    assert mid == {"call": "last_finished_turn", "provider": "claude-apr", "seat": "sub-b", "model": "m1",
                   "ts": _NOW - 500, "cached": 12_700, "warm_gap_s": 500, "warm_bound_s": 3300, "warm": True}
    idle = ff.parent_facts(parent, cut=False, now=_NOW)
    assert (idle["call"], idle["seat"], idle["cached"], idle["warm_gap_s"]) == ("latest", "sub-c", 24_000, 10)


def test_parent_facts_warm_bound_and_no_known_call():
    parent = SimpleNamespace(provider="claude-apr", _current_turn_id="t1")
    _obs(parent, ts=_NOW - 3301, usage=_usage(9_000, 10_000))
    assert ff.parent_facts(parent, cut=False, now=_NOW)["warm"] is False
    assert ff.parent_facts(parent, cut=False, now=_NOW - 1)["warm"] is True
    none = ff.parent_facts(SimpleNamespace(provider="cpa"), cut=False, now=_NOW)
    assert none == {"call": "none", "provider": "cpa", "seat": None, "model": None, "ts": None, "cached": None,
                    "warm_gap_s": None, "warm_bound_s": 3300, "warm": None}


def _parent_history_841(parent):
    """``_parent_history`` as hermes-agent PR 841 (t_e2e44436) makes it: the finished-turn rows mid-turn."""
    turns = getattr(parent, "_fork_turn_prefix", None)
    if isinstance(turns, list):
        return turns
    history = getattr(parent, "_session_messages", None)
    return getattr(parent, "conversation_history", None) if history is None else history


@pytest.mark.parametrize("shape", ["main", "pr841"])
def test_the_overlay_cuts_at_the_finished_turn_when_the_parent_delegates_mid_turn(monkeypatch, shape):
    """Real ``_build_child_agent`` from a parent whose history holds an in-flight tool round. ``pr841``:
    ``_fork_turn_prefix`` holds the finished rows, so the fork history is as long as the parent's."""
    from tests.tools.test_delegate_tool_fork_mode import _build, _warm_parent
    from tools import delegate_tool_fork as fork

    parent = _warm_parent()
    if shape == "pr841":
        monkeypatch.setattr(fork, "_parent_history", _parent_history_841)
    parent._blackbox_last_finished_call = {"ts": time.time() - 30, "provider": parent.provider, "seat": "sub-a",
                                           "model": parent.model, "cached": 12_000}   # the parent's route (t_61eb98ce)
    parent._blackbox_last_call = {**parent._blackbox_last_finished_call, "seat": "sub-z", "cached": 99_000}
    hist = getattr(parent, "_session_messages", None)
    hist = parent.conversation_history if hist is None else hist
    hist.append({"role": "user", "content": "go"})
    hist.append({"role": "assistant", "content": "", "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": "delegate_task", "arguments": "{}"}}]})
    if shape == "pr841":
        parent._fork_turn_prefix = list(hist[:-2])
    child = _build(parent, mode="fork")
    try:
        assert child._inherit_route == "fork"
        assert (child._fork_parent["call"], child._fork_parent["seat"], child._fork_parent["cached"]) == (
            "last_finished_turn", "sub-a", 12_000)
    finally:
        child.close()
        parent.close()


def test_a_busy_cut_before_the_new_turns_first_call_takes_the_finished_turns_call():
    """Prism a1ac87e32448: t1 finishes on sub-a, t2's user row is persisted, t2's first response is
    held; a fork cut from ``_busy_fork_parent`` records t1's call, not ``none``/the turn before t1."""
    from gateway import kanban_boomerang_wake as ah
    from tests.tools.test_boomerang_busy_parent_fork import _busy_parent, _wake_build

    parent, _ = _busy_parent()
    parent._current_turn_id = "t1"
    ff.observe_call(parent, ts=time.time() - 40, provider=parent.provider, seat="sub-a", model=parent.model,
                    usage=_usage(12_000, 13_000, write=700))  # t1's only call, on the parent's route (t_61eb98ce)
    parent._current_turn_id = "t2"   # t2 started, its user row persisted, no API response yet
    view = ah._busy_fork_parent(parent)
    assert view is not None and view._fork_turn_in_flight is True
    child = _wake_build(view, mode="fork")
    try:
        fp = child._fork_parent
        assert (fp["call"], fp["seat"], fp["cached"]) == ("last_finished_turn", "sub-a", 12_700)
    finally:
        child.close()
        parent.close()


def test_an_idle_wake_parent_is_not_cut():
    """A wake fork from an IDLE live parent (not its own tool call): its latest call is the prefix's."""
    from tests.tools.test_boomerang_busy_parent_fork import _wake_build
    from tests.tools.test_delegate_tool_fork_mode import _warm_parent

    parent = _warm_parent()
    parent._blackbox_last_finished_call = {"ts": time.time() - 900, "seat": "sub-old", "cached": 1}
    parent._blackbox_last_call = {"ts": time.time() - 30, "provider": parent.provider, "seat": "sub-a", "cached": 12_000}
    child = _wake_build(parent, mode="fork")
    try:
        assert (child._fork_parent["call"], child._fork_parent["seat"]) == ("latest", "sub-a")
    finally:
        child.close()
        parent.close()


def test_a_raising_parent_facts_never_changes_the_fork(monkeypatch, caplog):
    """The record never refuses or alters a fork: on any fault the child gets ``_fork_parent`` None,
    one debug line, and every other overlay field is what it is with the record working."""
    from tests.tools.test_delegate_tool_fork_mode import _build, _warm_parent

    fields = ("_inherit_mode", "_inherit_route", "_fork_history", "_fork_parent_session_id", "_fork_turn_in_flight",
              "_cached_system_prompt", "_cache_ttl", "tools", "_fork_denied_tool_names", "_tool_snapshot_generation")

    parent = _warm_parent()

    def build():
        child = _build(parent, mode="fork")
        try:
            return {k: getattr(child, k, None) for k in fields}, child._fork_parent
        finally:
            child.close()

    try:
        good, facts = build()
        assert isinstance(facts, dict)

        def boom(*a, **k):
            raise TypeError("ts is not a number")

        monkeypatch.setattr(ff, "parent_facts", boom)
        with caplog.at_level(logging.DEBUG, logger="tools.delegate_tool"):
            bad, facts = build()
    finally:
        parent.close()
    assert facts is None and bad == good and bad["_inherit_mode"] == "fork"
    assert [r for r in caplog.records if "blackbox fork parent facts failed" in r.getMessage()]


def test_fork_parent_json_on_the_row_and_null_otherwise(bb):  # noqa: F811
    facts = ff.parent_facts(SimpleNamespace(provider="cpa"), cut=False, now=_NOW)
    row = _end(bb, "turn_fp", inherit_route="fork", inherit_route_requested="fork", fork_parent=facts)
    assert json.loads(row["fork_parent_json"]) == facts
    assert _end(bb, "turn_fp_none", inherit_route="none", inherit_route_requested="none")["fork_parent_json"] is None


def test_an_older_store_gains_fork_parent_json_null(bb):  # noqa: F811
    from plugins.blackbox import store

    db = store._db_path()
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE turns (turn_id TEXT PRIMARY KEY, ts_start REAL, ts_end REAL, provider TEXT, "
                 "model TEXT, platform TEXT, chat_id TEXT, input_tokens INT, output_tokens INT, "
                 "cost_usd REAL, cost_status TEXT)")
    conn.execute("INSERT INTO turns (turn_id, model) VALUES ('turn_old', 'm')")
    conn.commit()
    conn.close()
    c = store._connect()
    try:
        old = c.execute("SELECT fork_parent_json, inherit_route_requested FROM turns WHERE turn_id='turn_old'")
        assert tuple(old.fetchone()) == (None, None)
    finally:
        c.close()
