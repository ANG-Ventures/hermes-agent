"""The board back on this computer after a spell on another one: the rows its home left owed (t_6f36cfcc; the
moved-board faults 2 and 3 an independent read of #2103 found).

Same rig as ``test_kanban_coordinator``: a kanban home stands in for the computer.
"""
from __future__ import annotations

import json
import logging
import time

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc

from tests.hermes_cli import test_kanban_coordinator as _rig
from tests.hermes_cli.test_kanban_board_away_faults import _blocked_for_input

pytestmark = pytest.mark.platforms("posix")      # the rig's /bin/sh stand-in for ssh
hosts = _rig.hosts


def _blocked_event(card: str) -> int:
    with kbc.connect_closing() as conn:
        return conn.execute("SELECT MAX(id) FROM task_events WHERE task_id = ? AND kind = 'blocked'",
                            (card,)).fetchone()[0]


def _back_with_one_owed_row(ow, tmp_path) -> tuple:
    """The board is this computer's again and its home left one row owed behind the cursor: ``(state, card,
    event)``."""
    owed = _blocked_for_input("s1", title="owed")
    event = _blocked_event(owed)
    state = ow.WakeState(tmp_path / "wake.json")
    state.cursors["default"] = state.comment_floor["default"] = event
    state.row_failures[f"default|{event}"] = 1
    return state, owed, event


def _fails_for(ow, monkeypatch, event: int) -> None:
    real = ow._classify_row

    def classify(kb_, conn, row, *rest):
        if int(row["id"]) == event:
            raise RuntimeError("cannot be classified")
        return real(kb_, conn, row, *rest)
    monkeypatch.setattr(ow, "_classify_row", classify)


def test_a_new_row_that_fails_to_classify_holds_up_no_owed_row(hosts, monkeypatch, tmp_path):
    """The scan here stopped at a new row that failed, before it read the owed rows: a healthy owed row waited as
    long as the new one failed (10 ticks, or for ever under a gateway restarted at every tick)."""
    from gateway import kanban_owner_wake as ow
    hosts("b")
    state, owed, _event = _back_with_one_owed_row(ow, tmp_path)
    new = _blocked_for_input("s1", title="new")
    after = _blocked_for_input("s1", title="after the new one")
    _fails_for(ow, monkeypatch, _blocked_event(new))
    ow.scan(state, time.time(), None)
    assert {card["task_id"] for card in state.pending.values()} == {owed}
    assert state.cursors["default"] < _blocked_event(new)       # the new row is read again, and those after it wait
    assert after not in {card["task_id"] for card in state.pending.values()}
    assert ow.owed_ids(state, "default") == []


def test_an_owed_row_that_never_classifies_is_given_up_here_as_a_new_row_is(hosts, monkeypatch, tmp_path, caplog):
    """An owed row that failed at every scan was read again for ever: one more count in the state file, and so one
    write of it, at every tick, and nothing said. A new row is skipped, loudly, after ``ROW_RETRY_LIMIT``."""
    from gateway import kanban_owner_wake as ow
    hosts("b")
    state, _owed, event = _back_with_one_owed_row(ow, tmp_path)
    _fails_for(ow, monkeypatch, event)
    now = time.time()
    with caplog.at_level(logging.WARNING, logger="gateway.kanban_owner_wake"):
        for tick in range(ow.ROW_RETRY_LIMIT - 2):
            ow.scan(state, now + tick, None)
        assert ow.owed_ids(state, "default") == [event]         # still owed, and still read
        assert not [r for r in caplog.records if "skipping it" in r.getMessage()]
        ow.scan(state, now + 60, None)
    assert ow.owed_ids(state, "default") == [] and state.row_failures == {}
    assert len([r for r in caplog.records if f"event {event}" in r.getMessage() and "skipping it" in r.getMessage()]) == 1
    state.write_owner_wake_state(now + 60)
    saved = (tmp_path / "wake.json").read_text()
    assert "owed" not in json.loads(saved)
    ow.scan(state, now + 120, None)
    state.write_owner_wake_state(now + 120)
    assert (tmp_path / "wake.json").read_text() == saved       # no write a tick


def test_the_scan_on_the_boards_home_gives_up_no_row(hosts, monkeypatch):
    """A row its home cannot read stays owed and named there: the gateway that asks pages it."""
    from gateway import kanban_owner_wake as ow
    from tests.hermes_cli.test_kanban_board_away_faults import _scan_state, _sent_again
    hosts("b")
    card = _blocked_for_input("s1", title="bad")
    _fails_for(ow, monkeypatch, _blocked_event(card))
    answer = ow.home_scan(_scan_state(), time.time())
    for _ in range(ow.ROW_RETRY_LIMIT + 2):
        answer = ow.home_scan(_sent_again(answer), time.time())
    assert answer["row_failures"] == {f"default|{_blocked_event(card)}": ow.ROW_RETRY_LIMIT + 3}
    assert [name for name in answer["left_out"] if name.startswith("default")]
