"""A park on a future date is answered with the owner's bring-it-forward rule and the question it
turns on (t_31d91e31). A reminder only: the park lands, and a wake that is due now says nothing."""

from __future__ import annotations

import json
import time

import pytest

from hermes_cli import kanban as kb_cli
from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_schedule import park_reminder

LATER = "2099-01-01T09:00:00+00:00"


@pytest.fixture
def board(monkeypatch):
    for name in ("HERMES_KANBAN_DB", "HERMES_KANBAN_BOARD", "HERMES_KANBAN_TASK"):
        monkeypatch.delenv(name, raising=False)
    kb.init_db()
    with kb.connect_closing() as conn:
        yield conn


def _card(conn, **kw) -> str:
    return kb.create_task(conn, title="gated", assignee="worker", **kw)


@pytest.mark.parametrize("line", [
    "schedule {a} vendor --at " + LATER,
    "schedule {a} vendor --until " + LATER,
    "block {a} vendor --kind deferred --until +6h",
])
def test_command_reminds_once_and_still_parks(board, line) -> None:
    a = _card(board)
    out = kb_cli.run_slash(line.format(a=a))
    assert out.count(park_reminder(kb.parse_wake_at(LATER))) == 1, out
    assert kb.get_task(board, a).status == "scheduled"
    assert kb.get_task(board, a).next_eligible_at > time.time()


def test_moving_a_parked_card_to_another_date_reminds_too(board) -> None:
    a = _card(board)
    kb_cli.run_slash(f"schedule {a} --at {LATER}")
    assert park_reminder(kb.parse_wake_at(LATER)) in kb_cli.run_slash(f"schedule {a} --at {LATER}")


@pytest.mark.parametrize("call", [
    ("_handle_schedule", {"reason": "vendor", "until": LATER}),
    ("_handle_schedule", {"reason": f"SCHEDULED_UNTIL={LATER} vendor"}),
    ("_handle_block", {"reason": "vendor", "kind": "deferred", "until": "+6h"}),
])
def test_tool_carries_the_same_line(board, call) -> None:
    from tools import kanban_tools

    name, args = call
    a = _card(board)
    out = json.loads(getattr(kanban_tools, name)({"task_id": a, "board": "default", **args}))
    assert (out["ok"], out["status"]) == (True, "scheduled")
    assert out["reminder"] == park_reminder(kb.parse_wake_at(LATER))


def test_no_reminder_without_a_future_date(board) -> None:
    """Woken now, parked on an event, or refused: there is no date to question."""
    from tools import kanban_tools

    line = park_reminder(kb.parse_wake_at(LATER))
    assert line and "\n" not in line
    assert park_reminder(None) == park_reminder(int(time.time())) == ""
    now, event, bare = _card(board), _card(board, body="unblock_when: event:deploy"), _card(board)
    assert line not in kb_cli.run_slash(f"schedule {now} --now")
    assert line not in kb_cli.run_slash(f"schedule {event} waits")
    assert line not in kb_cli.run_slash(f"schedule t_00000000 --at {LATER}")
    assert "reminder" not in json.loads(kanban_tools._handle_block(
        {"task_id": bare, "board": "default", "reason": "no key\nunblock_when: after:+6h", "kind": "capability"}))
