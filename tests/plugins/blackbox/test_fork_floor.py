"""t_81c46ea5: requested vs actual route on a child's turn row, and the fork first-call cache floor.

Tokens a daily job counts: ``blackbox.fork_route_mismatch`` (requested fork, got not fork) and
``blackbox.fork_first_call_cold`` (one line per fork child whose first call missed the floor).
"""
from __future__ import annotations

import logging
import time
from types import SimpleNamespace

import pytest

from agent.usage_pricing import CanonicalUsage
from plugins.blackbox import fork_floor as ff
from tests.plugins.blackbox.test_turn_inherit_route import _end, bb  # noqa: F401  (fixture)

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
    parent._blackbox_last_call = {"ts": time.time() - 30, "seat": "sub-vps-16", "model": "m"}
    pairs = []
    for mode in ("fork", None):
        child = _build(parent, mode=mode)
        try:
            pairs.append((child._inherit_route_requested, child._inherit_route))
            ff.check_route_pair(child._inherit_route_requested, child._inherit_route, child.session_id)
            if mode == "fork":   # the parent's last call rides to the child for the first-call floor
                assert child._fork_parent_last_call == parent._blackbox_last_call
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
                           _fork_parent_last_call=parent_last or {})


_NOW = 1_800_000_000.0
_WARM = {"ts": _NOW - 60, "seat": "sub-a", "model": "m1"}


@pytest.mark.parametrize("share,fires", [(0.79, True), (0.81, False)])
def test_share_floor_at_079_and_not_at_081(caplog, share, fires):
    caplog.set_level(logging.WARNING)
    ff.observe_call(_child(_WARM), ts=_NOW, seat="sub-a", model="m1", usage=_usage(int(15_000 * share), 15_000))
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


@pytest.mark.parametrize("parent,seat,model,cause", [
    ({**_WARM, "ts": _NOW - 56 * 60}, "sub-b", "m2", "cold_parent_expected"),
    (_WARM, "sub-b", "m2", "seat_differs"),
    (_WARM, "sub-a", "m2", "model_differs"),
    (_WARM, "sub-a", "m1", "unexplained"),
    ({}, "sub-a", "m1", "unexplained"),
])
def test_each_cause_label(caplog, parent, seat, model, cause):
    caplog.set_level(logging.WARNING)
    ff.observe_call(_child(parent), ts=_NOW, seat=seat, model=model, usage=_usage(0, 20_000))
    (line,) = _lines(caplog, _COLD)
    assert line.getMessage().endswith(f"cause={cause}")


def test_written_once_on_a_multi_call_child_and_never_for_a_fresh_child(caplog):
    caplog.set_level(logging.WARNING)
    child = _child(_WARM)
    ff.observe_call(child, ts=_NOW, seat="sub-a", model="m1", usage=CanonicalUsage())   # usage-less: not a reading
    for _ in range(3):
        ff.observe_call(child, ts=_NOW, seat="sub-a", model="m1", usage=_usage(0, 20_000))
    assert len(_lines(caplog, _COLD)) == 1
    assert child._blackbox_last_call == {"ts": _NOW, "seat": "sub-a", "model": "m1"}
    ff.observe_call(_child(_WARM, route="none"), ts=_NOW, seat="sub-a", model="m1", usage=_usage(0, 20_000))
    assert len(_lines(caplog, _COLD)) == 1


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
