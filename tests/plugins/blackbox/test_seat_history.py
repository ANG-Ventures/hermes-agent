"""/cost seats (t_6bc0c975): the proven seat of each call of one conversation, and where it switched."""
import sqlite3

import pytest

from agent.usage_pricing import CanonicalUsage
from plugins.blackbox import commands, seats, store

ID_A, ID_B, ID_C, ID_D = "0000000a", "0000000b", "0000000c", "0000000d"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    session = {"HERMES_SESSION_PLATFORM": "discord", "HERMES_SESSION_CHAT_ID": "c1"}
    monkeypatch.setattr(commands, "_session_value", lambda name: session.get(name, ""))
    store._connect().close()
    return tmp_path


def _turn(turn_id, *, ts=1.0, end=None, platform="discord", chat_id="c1", parent=None, api_calls=1, interrupted=0):
    with store._connect() as conn:
        conn.execute("INSERT INTO turns (turn_id, platform, chat_id, is_subagent, parent_turn_id, ts_start, ts_end,"
                     " api_calls, interrupted) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                     (turn_id, platform, chat_id, int(parent is not None), parent, ts, end or ts + 1, api_calls, interrupted))


def _call(turn_id, seq, ts, *, read=0, write=0, out=1, **kw):
    args = dict(ts=ts, provider="claude-apr", model="m", usage=CanonicalUsage(10, out, read, write, 0),
                sub_key=None, attribution="wire", http_status=200)
    store.insert_api_call(turn_id, seq, **{**args, **kw})


def _cpa_ledger(home, links, seats_by_id, began=0.0):
    """The two databases hermes-home writes, with the columns this view reads."""
    folder = home / "var" / "ledger"
    folder.mkdir(parents=True)
    conn = sqlite3.connect(folder / "cpa-links.db")
    conn.execute("CREATE TABLE links (store, turn_id, seq, request_id, last_selected_seat, state)")
    conn.execute("CREATE TABLE capture_start (store, ts)")
    conn.execute("INSERT INTO capture_start VALUES ('default', ?)", (began,))
    conn.executemany("INSERT INTO links VALUES ('default', ?, ?, ?, 'last-picked', ?)", links)
    conn.commit()
    conn.close()
    conn = sqlite3.connect(folder / "ledger.db")
    conn.execute("CREATE TABLE external_calls (request_id PRIMARY KEY, source, sub_key)")
    conn.executemany("INSERT INTO external_calls VALUES (?, 'cliproxyapi', ?)", seats_by_id.items())
    conn.commit()
    conn.close()


def _moa(turn_id, seq, ts, *members):
    """One MoA call at *seq*: its virtual row, then its advisors and last the aggregator, each (provider, seat, status)."""
    _call(turn_id, seq, ts, provider="moa")
    store.insert_composite_calls(turn_id, seq, sub_harness="moa:x", calls=[
        {"seq": seq + i, "ts": ts, "provider": provider, "model": "m", "usage": CanonicalUsage(10, 1, 0, 0, 0),
         "sub_key": seat, "http_status": status} for i, (provider, seat, status) in enumerate(members, 1)])


def _history(limit=50, **kw):
    return seats.seat_history(("discord",), "c1", limit, **kw)


def _seen(history):
    return [(c.turn_id, c.seq, c.seat, c.source) for c in history.calls]


def test_one_seat_has_no_switch(home):
    for turn in (1, 2):
        _turn(f"s1:t{turn}", ts=turn * 10)
        for seq in (1, 2):
            _call(f"s1:t{turn}", seq, turn * 10 + seq, sub_key="sub-vps-3", read=5000)
    text = commands.handle_cost("seats")
    assert "4 calls in 2 turns (0 child), 0 seat switch(es)" in text
    assert "Seat known: 4 of 4 (receipt 4)" in text and "Blank" not in text
    assert "⇄" not in text
    assert [c.final for c in _history().calls] == [False, True, False, True]


def test_mixed_seats_mark_each_switch_and_show_no_cache_figure(home):
    _turn("s1:t1")
    _call("s1:t1", 1, 1, sub_key="sub-vps-3", read=90_000)
    _call("s1:t1", 2, 2, sub_key="sub-vps-7", write=91_000)
    _call("s1:t1", 3, 3, sub_key="sub-vps-7", out=0, usage_deferred=True)
    _call("s1:t1", 4, 4, sub_key="sub-vps-3", read=92_000)
    text = commands.handle_cost("seats")
    assert "2 seat switch(es)" in text
    assert [line.strip() for line in text.splitlines() if "⇄" in line] == [
        "⇄ seat switch at call 2: sub-vps-3 → sub-vps-7", "⇄ seat switch at call 4: sub-vps-7 → sub-vps-3"]
    assert "cache" not in text.lower()
    assert not any(figure in text for figure in ("90k", "91k", "92k", "90000", "91000", "92000", "90,000", "91,000", "92,000"))


def test_a_gap_stays_blank_and_is_named_in_the_switch_after_it(home):
    _turn("s1:t1")
    _call("s1:t1", 1, 1, sub_key="sub-vps-3")
    _call("s1:t1", 2, 2)
    _call("s1:t1", 3, 3, sub_key="none")
    _call("s1:t1", 4, 4, sub_key="sub-vps-7")
    history = _history()
    assert _seen(history)[1:3] == [("s1:t1", 2, None, "no receipt"), ("s1:t1", 3, None, "no receipt")]
    (note,) = seats.switches(history.calls).values()
    assert note == "⇄ seat switch at call 4: sub-vps-3 → sub-vps-7 · seat unknown for 2 calls between"


def test_a_failed_attempt_is_not_the_serving_seat_and_the_fallback_is_a_switch(home):
    _turn("s1:t1")
    _call("s1:t1", 1, 1, sub_key="sub-vps-3")
    _call("s1:t1", 2, 2, sub_key="sub-vps-9", http_status=429, out=0)
    _call("s1:t1", 3, 3, http_status=None, out=0)
    _call("s1:t1", 4, 4, provider="openai-codex", sub_key="codex:0123abcd")
    history = _history()
    assert [(c.seat, c.source, c.answered, c.final) for c in history.calls] == [
        ("sub-vps-3", "receipt", True, False), ("sub-vps-9", "receipt", False, False),
        (None, "failed", False, False), ("codex:0123abcd", "receipt", True, True)]
    (note,) = seats.switches(history.calls).values()
    assert note == "⇄ seat switch at call 4: sub-vps-3 → codex:0123abcd"
    text = seats.render(history)
    assert "attempt failed (429)" in text and "attempt failed (no status)" in text


def test_a_provider_change_is_a_switch_only_between_two_different_proven_seats(home):
    _turn("s1:t1")
    _call("s1:t1", 1, 1, sub_key="sub-vps-3")
    _call("s1:t1", 2, 2, provider="claude-bpr")
    _call("s1:t1", 3, 3, provider="claude-bpr", sub_key="sub-vps-3")
    assert seats.switches(_history().calls) == {}


def test_an_interrupted_turn_has_no_final_response(home):
    _turn("s1:t1", interrupted=1)
    _call("s1:t1", 1, 1, sub_key="sub-vps-3")
    assert [c.final for c in _history().calls] == [False]


def test_cpa_seat_comes_only_from_the_agreeing_link_by_request_id(home):
    _turn("s1:t1", ts=100)
    for seq, request_id in enumerate((ID_A, ID_B, ID_C, ID_D, None), 1):
        _call("s1:t1", seq, 100 + seq, provider="cpa", cpa_request_id=request_id)
    _call("s1:t1", 6, 90, provider="cpa")
    _cpa_ledger(home, [("s1:t1", 1, ID_A, "linked"), ("s1:t1", 2, ID_B, "numbers_differ"),
                       ("s1:t1", 3, ID_D, "linked"), ("s1:t1", 4, ID_D, "pending")],
                {ID_A: "codex:1", ID_B: "codex:2", ID_C: "codex:3", ID_D: "codex:4"}, began=100.0)
    assert [(seat, source) for _t, _s, seat, source in _seen(_history())] == [
        ("codex:1", "CPA link"), (None, "usage row disagrees"),
        (None, "no linked usage row yet"),  # its link row is for another request id
        (None, "no linked usage row yet"), (None, "no receipt"), (None, "before capture")]


def test_a_linked_row_that_names_no_seat_stays_blank(home):
    _turn("s1:t1")
    _call("s1:t1", 1, 1, provider="cpa", cpa_request_id=ID_A)
    _cpa_ledger(home, [("s1:t1", 1, ID_A, "linked")], {ID_A: "none"})
    assert _seen(_history()) == [("s1:t1", 1, None, "no receipt")]


def test_cpa_without_the_ledger_still_lists_the_calls(home):
    _turn("s1:t1")
    _call("s1:t1", 1, 1, provider="cpa", cpa_request_id=ID_A)
    assert _seen(_history()) == [("s1:t1", 1, None, "CPA link data not readable")]
    assert not (home / "var").exists()


@pytest.mark.parametrize("provider, sub_key, attribution", [
    ("claude-apx-4", "claude-apx-4", "pinned"), ("claude-apx-4", "claude-apx-4", "aux:vision"),
    ("gemini-bridge", "gemini", "aux:vision"), ("claude-apr", "someone@example.com", "wire")])
def test_a_configured_name_or_an_address_is_not_shown_as_a_seat(home, provider, sub_key, attribution):
    _turn("s1:t1")
    _call("s1:t1", 1, 1, provider=provider, sub_key=sub_key, attribution=attribution)
    (call,) = _history().calls
    assert call.seat is None
    assert "example.com" not in commands.handle_cost("seats")


def test_a_gemini_bridge_receipt_is_a_proven_seat_and_its_pinned_key_is_not(home):
    _turn("s1:t1")
    _call("s1:t1", 1, 1, provider="gemini-bridge", sub_key="gemini", attribution="pinned")
    _call("s1:t1", 2, 2, provider="gemini-bridge", sub_key="gemini", attribution="wire")
    assert _seen(_history()) == [("s1:t1", 1, None, "no receipt"), ("s1:t1", 2, "gemini", "receipt")]


def test_children_are_marked_and_keep_their_own_line(home):
    _turn("s1:t1", ts=1)
    _turn("k1:sa-0-x", ts=2, platform="subagent", chat_id="", parent="s1")
    _turn("k2:sa-0-y", ts=3, platform="subagent", chat_id="", parent="k1")
    _turn("k9:sa-0-z", ts=3, platform="subagent", chat_id="", parent="other")
    _call("s1:t1", 1, 1, sub_key="sub-vps-1")
    _call("k1:sa-0-x", 1, 2, sub_key="sub-vps-2")
    _call("k2:sa-0-y", 1, 3, sub_key="sub-vps-3")
    _call("k9:sa-0-z", 1, 3, sub_key="sub-vps-4")
    _call("s1:t1", 2, 4, sub_key="sub-vps-1")
    history = _history()
    assert [(c.turn_id, c.seq, c.child) for c in history.calls] == [
        ("s1:t1", 1, False), ("s1:t1", 2, False), ("k1:sa-0-x", 1, True), ("k2:sa-0-y", 1, True)]
    assert seats.switches(history.calls) == {}
    assert "↳ Child turn k1:sa-0-x" in seats.render(history)


def test_children_of_every_session_of_the_channel_are_listed(home):
    """A gateway child names its parent's session key, which in a group differs per user."""
    for user, ts in (("u1", 1), ("u2", 10)):
        _turn(f"{user}:t1", ts=ts)
        _call(f"{user}:t1", 1, ts, sub_key="sub-vps-1")
        _turn(f"k-{user}:sa", ts=ts + 1, platform="subagent", parent=f"agent:main:discord:group:c1:{user}")
        _call(f"k-{user}:sa", 1, ts + 1, sub_key="sub-vps-2")
    _turn("k-tg:sa", ts=2, platform="subagent", parent="agent:main:telegram:dm:c1")  # another platform's chat c1
    _call("k-tg:sa", 1, 2, sub_key="sub-vps-3")
    history = _history(session_key="agent:main:discord:group:c1:u2")
    assert [(c.turn_id, c.child) for c in history.calls] == [
        ("u1:t1", False), ("k-u1:sa", True), ("u2:t1", False), ("k-u2:sa", True)]


def test_overlapping_turns_switch_in_time_order(home):
    _turn("s1:t1", ts=1)
    _turn("s1:t2", ts=2)
    _call("s1:t1", 1, 1, sub_key="sub-vps-1")
    _call("s1:t2", 1, 2, sub_key="sub-vps-2")
    _call("s1:t1", 2, 3, sub_key="sub-vps-1")
    assert list(seats.switches(_history().calls)) == [("s1:t2", 1), ("s1:t1", 2)]


def test_aux_calls_are_listed_but_never_switch(home):
    _turn("s1:t1")
    _call("s1:t1", 1, 1, sub_key="sub-vps-1")
    _call("s1:t1", 2, 2, sub_key="sub-vps-2", attribution="aux:compression")
    _call("s1:t1", 3, 3, sub_key="sub-vps-1")
    history = _history()
    assert [c.seq for c in history.calls] == [1, 2, 3]
    assert seats.switches(history.calls) == {}
    assert "aux compression" in seats.render(history)


def test_multi_model_turns_are_counted_and_not_shown(home):
    _turn("s1:t1", ts=1)
    _call("s1:t1", 1, 1, sub_key="sub-vps-1")
    _turn("s1:t2", ts=2)
    _moa("s1:t2", 1, 2, ("openai-codex", "codex:1", 200), ("claude-bpr", "sub-vps-2", 200))
    _call("s1:t2", 4, 2, sub_key="sub-vps-5")  # an ordinary call of the same turn goes with it
    _turn("s1:t3", ts=3)
    _call("s1:t3", 1, 3, provider="moa", http_status=500, out=0)  # failed before it had members
    _turn("s1:t4", ts=4)
    _call("s1:t4", 1, 4, sub_key="sub-vps-1")
    history = _history()
    assert [c.turn_id for c in history.calls] == ["s1:t1", "s1:t4"] and history.unrecorded_turns == 0
    text = commands.handle_cost("seats")
    assert "2 multi-model turns not shown" in text.splitlines()
    assert "Seat known: 2 of 2" in text and "⇄" not in text
    assert not any(name in text for name in ("moa", "s1:t2", "s1:t3", "codex:1", "sub-vps-2", "sub-vps-5"))


def test_a_conversation_of_only_multi_model_turns_says_so(home):
    _turn("s1:t1")
    _moa("s1:t1", 1, 1, ("claude-apr", "sub-vps-1", 200))
    assert commands.handle_cost("seats") == "No calls to show.\n1 multi-model turns not shown"


def test_the_newest_calls_are_chosen_by_call_time_not_by_turn_end(home):
    """Two later-ending turns whose calls are older must not push out the turn with the newest call."""
    _turn("s1:t1", ts=1, end=31)
    _call("s1:t1", 1, 30, sub_key="sub-vps-1")
    for n, end in ((2, 40), (3, 41)):
        _turn(f"s1:t{n}", ts=n, end=end)
        _call(f"s1:t{n}", 1, n + 1, sub_key="sub-vps-1")
    assert [c.turn_id for c in _history(limit=1).calls] == ["s1:t1"]


@pytest.mark.parametrize("chat_id, parent", [("c1", "agent:main:discord:group:c1:u1"), ("", "s1")])
def test_a_child_that_started_before_the_listed_turns_is_found(home, chat_id, parent):
    _turn("k1:sa", ts=1, end=31, platform="subagent", chat_id=chat_id, parent=parent)
    _call("k1:sa", 1, 30, sub_key="sub-vps-2")
    for n in (1, 2):
        _turn(f"s1:t{n}", ts=n * 10)
        _call(f"s1:t{n}", 1, n * 10, sub_key="sub-vps-1")
    assert [(c.turn_id, c.child) for c in _history(limit=1).calls] == [("k1:sa", True)]


def test_turns_without_call_rows_do_not_hide_older_calls(home):
    _turn("s1:t1", ts=1)
    _turn("s1:t2", ts=2)
    _call("s1:t1", 1, 1, sub_key="sub-vps-1")
    _call("s1:t2", 1, 2, sub_key="sub-vps-1")
    _turn("s1:t3", ts=3, api_calls=7)
    history = _history(limit=1)
    assert ([c.turn_id for c in history.calls], history.more, history.unrecorded_turns) == (["s1:t2"], True, 1)


def test_scope_limit_and_turns_without_call_rows(home):
    _turn("s0:old", ts=1, api_calls=7)
    _turn("s1:t1", ts=10)
    for seq in range(1, 6):
        _call("s1:t1", seq, 10 + seq, sub_key="sub-vps-1")
    _turn("s2:t1", ts=10, chat_id="other")
    _call("s2:t1", 1, 11, sub_key="sub-vps-8")
    _call("s3:inflight", 1, 12, sub_key="sub-vps-2")  # no turns row yet
    history = _history()
    assert {c.turn_id for c in history.calls} == {"s1:t1"}
    assert (history.more, history.unrecorded_turns) == (False, 1)
    newest = _history(limit=2)
    assert ([c.seq for c in newest.calls], newest.more, newest.unrecorded_turns) == ([4, 5], True, 0)
    assert "newest 2 calls" in commands.handle_cost("seats 2")
    assert commands.handle_cost("seats x").startswith("Usage:")


def test_the_view_writes_nothing(home):
    _turn("s1:t1")
    _call("s1:t1", 1, 1, sub_key="sub-vps-1")
    with sqlite3.connect(store._db_path()) as conn:
        before = list(conn.iterdump())
    commands.handle_cost("seats")
    with sqlite3.connect(store._db_path()) as conn:
        assert list(conn.iterdump()) == before
    with seats._open(store._db_path()) as conn, pytest.raises(sqlite3.OperationalError, match="readonly"):
        conn.execute("DELETE FROM turns")
