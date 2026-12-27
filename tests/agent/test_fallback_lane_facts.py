"""Fallback reads the lane record (agent/lane_facts.py), not lists of lane names (ontology A1 L3).

A pool gets the behaviour its row in lane-names.json lists; a pin names its seat and never takes over
its pool's answers.
"""
import pytest

from agent import fallback_policy as fp
from tests.agent import test_lane_facts as frozen
from tests.agent.test_lane_facts import (
    _ANSWERS, _DIALS, _FACTS, _TABLE, _eligibility_session_key, _quota_seat_on_relay)

home, lf, registry = frozen.home, frozen.lf, frozen.registry   # its fixtures

_POOLS = [row["name"] for row in _TABLE["pools"]]
_CAPS = {row["name"]: frozenset(row["capabilities"]) for row in _TABLE["pools"]}
_REFUSED_200 = {"trigger_class": "refusal", "floor": {"site": "content_filter", "category": "cyber"}}


def _answers(name):
    """What fallback does for a primary on lane ``name``."""
    return {
        "seat_signal": fp.has_seat_signal(name),
        "eligibility_asked_by": _eligibility_session_key(name),
        "seat_quota_is_the_relays": _quota_seat_on_relay(name),
        "refusal_hop": fp._refusal_body({**_REFUSED_200, "from_provider": name}, True).split(" \u00b7 ")[1],
    }


_NOT_A_RELAY_POOL = {"seat_signal": False, "eligibility_asked_by": None, "seat_quota_is_the_relays": False,
                     "refusal_hop": "hop=200"}


def _publish(lf, name, pool):
    """Publish ``name`` as the pin factory does: a pin carries the list of the pool whose relay it dials."""
    lf.register(lf.LaneFacts(**{**vars(lf.lane_of(name)), "pool": pool, "capabilities": _CAPS[pool]}))


def test_a_local_pin_names_its_seat(registry):
    assert fp.pin_seat("claude-alx-7") == "sub-vps-7"
    assert fp.pin_seat("claude-alx-s") == "sub-vps-26"
    assert fp.pin_seat("claude-alr") is None


@pytest.mark.parametrize("listed,want", [
    (["eligibility", "session_affinity", "seat_attribution"],
     {"seat_signal": True, "eligibility_asked_by": "session", "seat_quota_is_the_relays": True,
      "refusal_hop": "hop=relay-200"}),
    (["eligibility"],
     {"seat_signal": True, "eligibility_asked_by": "user", "seat_quota_is_the_relays": False,
      "refusal_hop": "hop=200"}),
    (["seat_attribution"],
     {"seat_signal": False, "eligibility_asked_by": None, "seat_quota_is_the_relays": True,
      "refusal_hop": "hop=relay-200"}),
    ([], _NOT_A_RELAY_POOL),
])
def test_a_pool_added_only_to_the_table_gets_what_its_row_lists(registry, home, monkeypatch, listed, want):
    monkeypatch.setitem(_DIALS, "claude-dplr", "http://127.0.0.1:18899/v1")
    assert _answers("claude-dplr") == _NOT_A_RELAY_POOL
    home.write_table(
        families={**_TABLE["families"], "d": {**_TABLE["families"]["d"], "modes": ["t", "h", "s", "p"]}},
        modes={**_TABLE["modes"], "p": {"value": "print"}},
        pools=[*_TABLE["pools"], {"name": "claude-dplr", "relay": "http://127.0.0.1:18899", "path": "/v1",
                                  "capabilities": listed}])
    assert _answers("claude-dplr") == want


def test_dtlr_has_a_seat_signal_only_when_its_row_lists_eligibility(registry, home):
    assert not fp.has_seat_signal("claude-dtlr")
    home.write_table(pools=[{**row, "capabilities": ["eligibility"]} if row["name"] == "claude-dtlr" else row
                            for row in _TABLE["pools"]])
    assert fp.has_seat_signal("claude-dtlr")


@pytest.mark.parametrize("name", _POOLS)
def test_a_failed_publish_changes_no_pools_answers(registry, lf, name):
    unpublished = _answers(name)
    assert unpublished["seat_signal"] is ("eligibility" in _CAPS[name])
    assert unpublished["seat_quota_is_the_relays"] is ("seat_attribution" in _CAPS[name])
    lf.register(lf.lane_of(name))
    assert _answers(name) == unpublished


@pytest.mark.parametrize("name,pool", [
    ("claude-apx-7", "claude-apr"), ("claude-alx-7", "claude-alr"), ("claude-alxf-7", "claude-alrf"),
    ("claude-bpx-7", "claude-bpr"), ("claude-dslx-7", "claude-dtlr"),
])
def test_a_published_pin_does_not_take_over_its_pools_answers(registry, lf, name, pool):
    """A pin's record repeats its pool's list. Read as the pin's own, it would make every pin ask
    /eligibility and leave its one seat's quota to the relay. claude-dslx-N is the pin whose name
    does not say its pool, so without its publish it has no list at all."""
    unpublished = _answers(name)
    assert unpublished["seat_signal"] is _ANSWERS["fallback_policy.has_seat_signal"][name]
    assert unpublished["eligibility_asked_by"] is None and not unpublished["seat_quota_is_the_relays"]
    _publish(lf, name, pool)
    assert _answers(name) == unpublished
    assert fp.capacity_pin_on_relay(name, _DIALS[name]) is _ANSWERS["fallback_policy.capacity_pin_on_relay"][name]
    assert fp.pin_seat(name) == _FACTS[name]["seat"]


def test_names_outside_the_table(registry, monkeypatch):
    """The old lists also held three names without a row. claude-alrs spells claude-alr and keeps its
    answers; the other two name no lane. claude-bpp, the table's old spelling of claude-bpr, was missing."""
    for name, pool in (("claude-alrs", "claude-alr"), ("claude-bpp", "claude-bpr")):
        monkeypatch.setitem(_DIALS, name, _DIALS[pool])
        assert _answers(name) == _answers(pool) != _NOT_A_RELAY_POOL
    for name in ("claude-dalrs", "claude-dalrf"):
        monkeypatch.setitem(_DIALS, name, _DIALS["claude-alr"])
        assert _answers(name) == _NOT_A_RELAY_POOL
