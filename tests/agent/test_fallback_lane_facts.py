"""Fallback reads the lane record (agent/lane_facts.py), not lists of lane names (ontology A1 L3).

A pool gets the behaviour its row in lane-names.json lists; a pin names its seat and never takes over
its pool's answers.
"""
import os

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


# ── a record that cannot be trusted never grants ──────────────────────────

_EVERYTHING = ["eligibility", "session_affinity", "seat_attribution"]
_RELAY_POOL = {"seat_signal": True, "eligibility_asked_by": "session", "seat_quota_is_the_relays": True,
               "refusal_hop": "hop=relay-200"}
# What fallback answered from its own lists, before it read any table.
_BEFORE_THE_TABLE = {**dict.fromkeys(_POOLS, _NOT_A_RELAY_POOL),
                     **dict.fromkeys(("claude-apr", "claude-alr", "claude-alrs", "claude-alrf", "claude-dalrs",
                                      "claude-dalrf"), _RELAY_POOL),
                     "claude-bpr": {**_RELAY_POOL, "eligibility_asked_by": "user"},
                     "claude-cpr": _NOT_A_RELAY_POOL, "claude-bpp": _NOT_A_RELAY_POOL}


def _with_dtlr(**changes):
    """The table with every grant on claude-dtlr's row, which has none of them, plus ``changes``."""
    return [{**row, "capabilities": _EVERYTHING, **changes} if row["name"] == "claude-dtlr" else row
            for row in _TABLE["pools"]]


_DTLR = next(row for row in _TABLE["pools"] if row["name"] == "claude-dtlr")
_BAD_POOLS = {
    "one lane twice": [*_TABLE["pools"], {**_DTLR, "capabilities": _EVERYTHING}],
    "one lane in two spellings": [*_with_dtlr(), {**_DTLR, "name": "claude-dtlrs"}],
    "a capability is a number": _with_dtlr(capabilities=[*_EVERYTHING, 7]),
    "capabilities is text": _with_dtlr(capabilities="eligibility"),
    "no capabilities (an older table)": [{k: v for k, v in row.items() if k != "capabilities"}
                                         for row in _with_dtlr()],
    "relay is a number": _with_dtlr(relay=18816),
    "relay is no url": _with_dtlr(relay="127.0.0.1:18816"),
    "relay has a bad port": _with_dtlr(relay="http://127.0.0.1:x"),
    "path is missing": _with_dtlr(path=None),
    "mode is a list": _with_dtlr(mode=["tui"]),
    "a lane the usage registry has no field for": [*_with_dtlr(), {**_DTLR, "name": "claude-cpr", "capabilities": _EVERYTHING}],
}


@pytest.fixture
def dials(monkeypatch):
    for name in _BEFORE_THE_TABLE:
        monkeypatch.setitem(_DIALS, name, _DIALS.get(name, _DIALS["claude-alr"]))


def _assert_answers_as_before_the_table():
    assert {name: _answers(name) for name in _BEFORE_THE_TABLE} == _BEFORE_THE_TABLE
    seats = {n: fp.pin_seat(n) for n in ("claude-apx-7", "claude-bpx-0", "claude-cpx-26", "claude-alx-7")}
    assert seats == {"claude-apx-7": "sub-vps-7", "claude-bpx-0": "local", "claude-cpx-26": "sub-vps-26",
                     "claude-alx-7": None}


@pytest.mark.parametrize("published", [False, True])
@pytest.mark.parametrize("running", [False, True], ids=["fresh process", "after a good table"])
@pytest.mark.parametrize("pools", _BAD_POOLS.values(), ids=_BAD_POOLS)
def test_a_table_with_one_bad_row_is_refused_whole(registry, lf, home, dials, pools, running, published):
    """Published or parsed, in a process that read a good table before or not: no row of it grants."""
    dtlr = lf.lane_of("claude-dtlr")
    if not running:
        lf._homes.clear()
    home.write_table(pools=pools)
    if published:                                            # the factory reads the same bad table
        lf.register(lf.LaneFacts(**{**vars(dtlr), "capabilities": frozenset(_EVERYTHING)}))
    _assert_answers_as_before_the_table()
    home.write_table()                                       # repaired: the table answers again
    assert _answers("claude-dtlr") == _NOT_A_RELAY_POOL
    assert _answers("claude-bpp") == _BEFORE_THE_TABLE["claude-bpr"]


def test_a_deleted_table_ends_its_grants_at_the_next_question(registry, home, dials):
    home.write_table(pools=_with_dtlr())
    assert _answers("claude-dtlr") == _RELAY_POOL
    home.table.unlink()
    _assert_answers_as_before_the_table()


def test_an_unknown_capability_word_is_never_true(registry, lf, home):
    home.write_table(pools=_with_dtlr(capabilities=["eligibility", "made_up"]))
    lf.register(lf.LaneFacts(**{**vars(lf.lane_of("claude-dtlr")), "capabilities": frozenset({"made_up"})}))
    assert "made_up" not in lf.lane_of("claude-dtlr").capabilities
    assert not fp.pool_can("claude-dtlr", "made_up")
    assert fp.pool_can("claude-dtlr", "eligibility")         # the known word beside it still counts


@pytest.mark.parametrize("name,seat", [
    ("claude-apx-00", "local"), ("claude-apx-016", "sub-vps-16"), ("claude-apx-07", "sub-vps-7"),
    ("claude-bpx-01", "sub-vps-1"), ("claude-cpx-07", "sub-vps-7"),
])
def test_a_zero_padded_pin_keeps_its_seat(registry, name, seat):
    assert fp.pin_seat(name) == seat
    assert fp.fill_pin_evidence({"from_provider": name, "http_status": 429})["seat"] == seat


# ── what one question costs, and what is remembered between two ───────────


@pytest.mark.parametrize("name", ["claude-apr", "claude-dtlr", "claude-alx-7", "openrouter"])
def test_a_hundred_questions_stat_the_table_once_each_and_read_the_name_once(registry, lf, home, monkeypatch, name):
    stats, parsed, stat, unalias = [], [], os.stat, lf.unalias
    monkeypatch.setattr(os, "stat", lambda path, *a, **kw: stats.append(str(path)) or stat(path, *a, **kw))
    monkeypatch.setattr(lf, "unalias", lambda table, n, **kw: parsed.append(n) or unalias(table, n, **kw))
    for _ in range(100):
        fp.pool_can(name, "eligibility")
    assert (stats.count(str(home.table)), parsed.count(name)) == (100, 1)


def test_a_remembered_answer_ends_with_the_table_or_the_publish_it_came_from(registry, lf, home):
    def words():
        return lf.pool_words("claude-dtlr"), lf.pool_words("claude-mine")

    assert words() == (_CAPS["claude-dtlr"], None)
    lf.register(lf.lane_of("claude-dtlr"), aliases=("claude-mine",))
    assert words() == (_CAPS["claude-dtlr"],) * 2
    home.write_table(pools=_with_dtlr())
    assert words() == (frozenset(_EVERYTHING),) * 2
    stamp, text = home.table.stat().st_mtime_ns, home.table.read_text(encoding="utf-8")
    home.table.unlink()
    assert words() == (lf.WITHOUT_A_TABLE["claude-dtlr"], None)
    home.table.write_text(text, encoding="utf-8")            # the same file back, with its old mtime
    os.utime(home.table, ns=(stamp, stamp))
    assert words() == (frozenset(_EVERYTHING),) * 2


def test_two_homes_asked_in_turn_keep_their_own_answers(lf, tmp_path):
    a, b = frozen._Home(tmp_path / "a"), frozen._Home(tmp_path / "b")
    a.write_table()
    b.write_table(pools=_with_dtlr())
    for _ in range(3):
        for root, want in (("a", _CAPS["claude-dtlr"]), ("b", frozenset(_EVERYTHING))):
            with frozen._bound(tmp_path / root):
                assert lf.pool_words("claude-dtlr") == want


def test_a_home_reached_through_a_link_reads_the_table_the_link_names_now(lf, tmp_path):
    a, b, link = frozen._Home(tmp_path / "a"), frozen._Home(tmp_path / "b"), tmp_path / "current"
    a.write_table()
    b.write_table()
    b.write_table(pools=_with_dtlr())                        # its own mtime

    def words(root):
        with frozen._bound(root):
            return lf.pool_words("claude-dtlr")

    try:
        link.symlink_to(tmp_path / "a", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("this platform or account cannot create symlinks")
    assert words(link) == words(tmp_path / "a") == _CAPS["claude-dtlr"]
    link.unlink()
    assert words(tmp_path / "a") == _CAPS["claude-dtlr"]      # the link is gone, the home is not
    link.symlink_to(tmp_path / "b", target_is_directory=True)
    assert words(link) == frozenset(_EVERYTHING)
    assert words(tmp_path / "a") == _CAPS["claude-dtlr"]


def test_the_memory_of_names_is_bounded(registry, lf, home):
    for n in range(3 * lf._WORDS_KEPT):
        assert lf.pool_words(f"vendor-{n}") is None
    assert len(lf._read(lf._bound_home()).words) <= lf._WORDS_KEPT
    assert lf.pool_words("claude-dtlr") == _CAPS["claude-dtlr"]


@pytest.mark.parametrize("nobody", [None, "", "  "])
def test_no_provider_has_no_capability_whatever_the_table_aliases(registry, lf, home, nobody):
    home.write_table(aliases=[*(_TABLE.get("aliases") or ()), {"old": "", "new": "claude-apr"}])
    assert lf.table_is_trusted() and fp.pool_can("claude-apr", "eligibility")
    assert not fp.pool_can(nobody, "eligibility")
    assert lf.lane_capabilities(nobody) == frozenset()


# The three lists fallback_policy, chat_completion_helpers and fallback_wiring held until ontology A1 L3.
_SEVEN = {"claude-apr", "claude-alr", "claude-alrs", "claude-alrf", "claude-dalrs", "claude-dalrf", "claude-bpr"}
_THE_LISTS = {"eligibility": _SEVEN, "seat_attribution": _SEVEN, "session_affinity": _SEVEN - {"claude-bpr"}}


@pytest.mark.parametrize("state", ["no table", "refused table", "table without capabilities"])
def test_without_a_table_to_trust_the_three_old_lists_answer(registry, lf, home, state):
    """And nothing more: a new pool belongs in the table, not in ``WITHOUT_A_TABLE``."""
    if state == "no table":
        home.table.unlink()
    else:
        home.write_table(pools=_BAD_POOLS["one lane twice" if state == "refused table"
                                          else "no capabilities (an older table)"])
    for word, names in _THE_LISTS.items():
        assert lf.pools(word) == names
        assert {n for n in (*_SEVEN, *_POOLS, "claude-dplr", "openrouter") if fp.pool_can(n, word)} == names
