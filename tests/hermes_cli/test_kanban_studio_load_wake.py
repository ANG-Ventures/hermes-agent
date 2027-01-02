"""A ready card the Studio start line holds for 30 minutes wakes its home session (t_33fac8f7).

2026-12-24: t_12d5e882 sat ready 02:21 -> 05:15 on ``studio_load``. The board wrote 11 allocation_wait rows and one
priority_starved row (a channel line at 2 h, not a wake), and its home session never got a turn."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest

from gateway.kanban_wake_disposition import AUTO, SURFACE, classify
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_studio_load_wake as slw

from tests.hermes_cli.test_agent_start_line import _cards, _dispatch, load
from tests.hermes_cli.test_kanban_pause_hold import _no_real_spawn, _set, home

MIN = 60
WHY = "studio_load (held since 02:07: load 71 tasks / 32t and 3 starts in the last 3 min reached 80; starts again under 50)"


def _row(conn, tid, ago_min, kind="allocation_wait", code="studio_load", **payload):
    if kind == "allocation_wait" and not payload:
        payload = {"code": code, "reason": WHY if code == "studio_load" else code, "route": "portable", "host": None}
    conn.execute("INSERT INTO task_events (task_id, kind, payload, created_at) VALUES (?,?,?,?)",
                 (tid, kind, json.dumps(payload), int(time.time()) - ago_min * MIN))
    conn.commit()


def _wakes(conn, tid):
    return [e.payload for e in kb.list_events(conn, tid) if e.kind == "mechanical_wake"]


def _age(conn, tid, minutes):
    """Move the card's whole history back."""
    conn.execute("UPDATE task_events SET created_at = created_at - ? WHERE task_id = ?", (minutes * MIN, tid))
    conn.commit()


def test_a_card_held_30_minutes_wakes_once_then_every_2_hours_through_dispatch(load):  # health: allow F811 -- pytest injects the imported fixture by parameter name
    load[0] = 90.0
    with kb.connect_closing() as conn:
        tid, = _cards(conn, 1)
        _dispatch(conn)
        assert _wakes(conn, tid) == []
        _age(conn, tid, 29)
        _dispatch(conn)
        assert _wakes(conn, tid) == []
        _age(conn, tid, 2)
        _dispatch(conn)
        _dispatch(conn)
        wake, = _wakes(conn, tid)
        assert wake["source"] == slw.WAKE_SOURCE
        assert tid in wake["text"] and "31 min" in wake["text"] and "load 90" in wake["text"]
        assert "--host" not in wake["text"] and "state/agent-start-line.off" in wake["text"]    # its loop runs here
        _age(conn, tid, 119)
        _dispatch(conn)
        assert len(_wakes(conn, tid)) == 1
        _age(conn, tid, 2)
        _dispatch(conn)
        assert len(_wakes(conn, tid)) == 2


@pytest.mark.usefixtures("home")
def test_admit_is_named_only_for_a_card_whose_loop_runs_on_a_pool_host(monkeypatch):
    """t_46ec20a5: t_22df2f70 was admitted to a pool host as the wake said, and its loop ran on the Studio."""
    from hermes_cli import kanban_loop_host
    asked = []
    monkeypatch.setattr(kanban_loop_host, "loops_on_host", lambda conn, task, host: asked.append(host) or len(asked) == 1)
    with kb.connect_closing() as conn:
        stub, full = _cards(conn, 2)
        for t in (stub, full):
            _row(conn, t, 90)
        assert slw.notify(conn, {stub: WHY, full: WHY}) == [stub, full]
        assert f"hermes kanban --board default admit {stub} --host any" in _wakes(conn, stub)[0]["text"]
        assert "--host" not in _wakes(conn, full)[0]["text"] and asked == ["portable"] * 2


def test_a_hold_that_clears_inside_30_minutes_says_nothing(load):  # health: allow F811 -- pytest injects the imported fixture by parameter name
    load[0] = 90.0
    with kb.connect_closing() as conn:
        tid, = _cards(conn, 1)
        _dispatch(conn)
        _age(conn, tid, 25)
        load[0] = 10.0
        assert [t for t, _h in _dispatch(conn)[1]] == [tid]
        assert _wakes(conn, tid) == []


@pytest.mark.usefixtures("home")
def test_cards_that_come_due_together_wake_three_chats_a_tick_longest_held_first():
    """2026-12-26 02:10: 76 held cards came due in 5 minutes and about 20 chats woke within 3 seconds."""
    with kb.connect_closing() as conn:
        cards = _cards(conn, 76)
        chat = {t: f"chat-{i % 20}" for i, t in enumerate(cards)}
        for i, t in enumerate(cards):
            _set(conn, t, session_id=chat[t])
            _row(conn, t, 200 - i)
        ticks = []
        while (woke := slw.notify(conn, dict.fromkeys(reversed(cards), WHY))):
            ticks.append(woke)
        assert [len({chat[t] for t in woke}) for woke in ticks] == [3] * 6 + [2]
        assert [chat[woke[0]] for woke in ticks] == [f"chat-{n}" for n in range(0, 20, 3)]
        assert sorted(t for woke in ticks for t in woke) == sorted(cards)       # nobody is dropped
        assert all(len(_wakes(conn, t)) == 1 for t in cards)


@pytest.mark.usefixtures("home")
def test_a_card_with_no_home_session_takes_no_chats_place():
    with kb.connect_closing() as conn:
        cards = _cards(conn, 8)
        for i, t in enumerate(cards):
            _set(conn, t, session_id=None if i < 4 else f"chat-{i}")
            _row(conn, t, 90 - i)
        assert slw.notify(conn, dict.fromkeys(cards, WHY)) == cards[:7]


@pytest.mark.parametrize("between", [
    dict(kind="claimed", x=1), dict(kind="allocation_wait", cleared=True), dict(code="local_full")])
@pytest.mark.usefixtures("home")
def test_the_clock_restarts_when_something_else_ended_the_hold(between):
    with kb.connect_closing() as conn:
        tid, = _cards(conn, 1)
        _row(conn, tid, 90)
        _row(conn, tid, 20, **between)
        _row(conn, tid, 10)
        assert slw.notify(conn, {tid: WHY}) == []
        assert slw.notify(conn, {tid: WHY}, now=int(time.time()) + 21 * MIN) == [tid]


@pytest.mark.usefixtures("home")
def test_only_a_ready_card_held_by_the_start_line_wakes():
    with kb.connect_closing() as conn:
        other, review = _cards(conn, 2)
        for t in (other, review):
            _row(conn, t, 90)
        _set(conn, review, status="review")
        assert slw.notify(conn, {other: "local_full", review: WHY}) == []


@pytest.mark.usefixtures("home")
def test_a_new_hold_owes_its_first_wake_whatever_an_earlier_hold_sent():
    """Prism 9557313ceef2: the 2 h repeat counts wakes of the current hold only."""
    with kb.connect_closing() as conn:
        tid, = _cards(conn, 1)
        _row(conn, tid, 80)
        _row(conn, tid, 50, kind="mechanical_wake", source=slw.WAKE_SOURCE)
        _row(conn, tid, 40, kind="requeued", x=1)
        _row(conn, tid, 29)
        assert slw.notify(conn, {tid: WHY}) == []
        _age(conn, tid, 1)
        assert slw.notify(conn, {tid: WHY}) == [tid]
        assert slw.notify(conn, {tid: WHY}) == []


@pytest.mark.usefixtures("home")
def test_a_wake_recorded_in_the_second_the_next_hold_starts_belongs_to_the_earlier_hold(monkeypatch):
    """Prism 00a02d91d67e: event order, not the timestamp, says which hold a wake belongs to."""
    start = int(time.time())
    monkeypatch.setattr(time, "time", lambda: start)
    with kb.connect_closing() as conn:
        tid, = _cards(conn, 1)
        _row(conn, tid, 61)
        _row(conn, tid, 31, kind="mechanical_wake", source=slw.WAKE_SOURCE)
        _row(conn, tid, 31, kind="requeued", x=1)
        _row(conn, tid, 31)
        assert slw.notify(conn, {tid: WHY}) == [tid]
        assert slw.notify(conn, {tid: WHY}) == []


@pytest.mark.usefixtures("home")
def test_a_flapping_row_that_names_the_start_line_is_part_of_the_hold(monkeypatch):
    """Prism 8bb063e52814: A, B, A is recorded as one ``flapping`` row, then nothing until the window passes."""
    start, clock = int(time.time()), [0]
    with kb.connect_closing() as conn:
        tid, = _cards(conn, 1)
        monkeypatch.setattr(time, "time", lambda: start + clock[0] * MIN)
        woke = []
        for clock[0] in range(38):
            waits = {tid: "local_full" if clock[0] == 1 else WHY}
            kbd._record_placement_waits(conn, SimpleNamespace(placement_waits=waits, placement_affinity={}, spawned=[]),
                                        {}, False)
            woke += [clock[0] for _t in slw.notify(conn, waits)]
        codes = [e.payload["code"] for e in kb.list_events(conn, tid) if e.kind == "allocation_wait"]
        assert codes[:4] == ["studio_load", "local_full", "flapping", "studio_load"]
        assert woke == [33]                                     # 30 min after the flapping row of minute 3


@pytest.mark.usefixtures("home")
def test_a_flapping_row_between_other_reasons_ends_the_hold():
    with kb.connect_closing() as conn:
        tid, = _cards(conn, 1)
        _row(conn, tid, 90)
        _row(conn, tid, 40, code="flapping", detail="local_full|pool_full", reason="flapping (local_full|pool_full)")
        _row(conn, tid, 10)
        assert slw.notify(conn, {tid: WHY}) == []


@pytest.fixture
def host_loops(monkeypatch):
    """Every card's loop runs on its pool host."""
    from hermes_cli import kanban_loop_host
    monkeypatch.setattr(kanban_loop_host, "loops_on_host", lambda conn, task, host: True)


@pytest.mark.usefixtures("home", "host_loops")
def test_an_unassigned_card_is_skipped_and_the_text_promises_no_start():
    """Prism 1defcde46693: the start line is checked before the other gates, so it may not be the only one."""
    with kb.connect_closing() as conn:
        loose, tid = _cards(conn, 2)
        _set(conn, loose, assignee=None)
        for t in (loose, tid):
            _row(conn, t, 31)
        assert slw.notify(conn, {loose: WHY, tid: WHY}) == [tid]
        text = _wakes(conn, tid)[0]["text"]
        assert "start line has refused it for 31 min" in text and WHY in text and f"admit {tid} --host" in text
        assert "only" not in text and "by itself" not in text


@pytest.mark.usefixtures("home", "host_loops")
def test_a_pinned_card_names_its_host_in_the_command():
    with kb.connect_closing() as conn:
        tid, = _cards(conn, 1)
        _row(conn, tid, 40, reason=WHY, code="studio_load", host="ci-box")
        assert slw.notify(conn, {tid: WHY}, board="ops", routed=lambda task: (True, "ci-box")) == [tid]
        assert f"hermes kanban --board ops admit {tid} --host ci-box --reason" in _wakes(conn, tid)[0]["text"]


@pytest.mark.parametrize("value,after", [
    (None, 30), (45, 45), ("45", 45), (0, None), (False, None), ("off", None), (-1, None), (True, 30), ("x", 30),
    (float("nan"), 30)])
def test_the_config_key_sets_the_minutes_and_zero_switches_it_off(value, after):
    kcfg = {} if value is None else {slw.CONFIG_KEY: value}
    assert slw.after_seconds(kcfg) == (None if after is None else after * MIN)


def test_the_root_config_switches_it_off_in_the_dispatcher(home, load):  # health: allow F811 -- pytest injects the imported fixture by parameter name
    (home / "config.yaml").write_text("kanban:\n  studio_load_wake_minutes: 0\n", encoding="utf-8")
    load[0] = 90.0
    with kb.connect_closing() as conn:
        tid, = _cards(conn, 1)
        _row(conn, tid, 300)
        _dispatch(conn)
        assert _wakes(conn, tid) == []


def test_the_default_config_names_the_key():
    from hermes_cli.config_defaults import DEFAULT_CONFIG
    assert DEFAULT_CONFIG["kanban"][slw.CONFIG_KEY] == slw.DEFAULT_MINUTES == 30


def test_the_wake_is_the_owners_turn_not_a_child_per_held_card():
    """A boomerang child per card would start an agent per card on the host that is refusing starts."""
    card = {"id": "t_1", "title": "x", "body": "", "boomerang_wake": 1}
    assert classify("mechanical_wake", {"source": slw.WAKE_SOURCE}, card).verdict == SURFACE
    assert classify("mechanical_wake", {"source": "detached-run"}, card).verdict == AUTO
