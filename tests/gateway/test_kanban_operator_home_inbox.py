"""t_39664f57: an event that needs a reader, on a card homed to ``operator:<name>`` that no chat is subscribed to, is
one agent-inbox item.

Replays t_f6417f62 (event 4931171, 2026-12-29 07:16): a handback on such a card reached nobody for 4 h. The inbox
library is a stand-in with the contract of hermes-home ``scripts/lib/agent_inbox.py``: an item per producer and
family key, and a send for a resolved item re-opens it.
"""
from __future__ import annotations

import asyncio
import json

import pytest

from cron.fork_ext import alerts_audience_gate as gate_lib
from gateway import dead_home_wake as dhw
from gateway import kanban_operator_home as oph
from gateway import kanban_owner_wake as ow
from tests.gateway.test_kanban_hold_wake import _operator_card, gate  # noqa: F401
from tests.gateway.test_kanban_owner_wake import _event, _tick, env  # noqa: F401
from hermes_cli import kanban_db as kb
from hermes_constants import get_default_hermes_root

LIB = '''
import hashlib, json
from pathlib import Path

def inbox_dir(root):
    return Path(root) / "inbox"

def stamp_key(key):
    return str(key)

def family_key(message):
    return next(line for line in message.splitlines() if line.startswith("-# fault="))

def item_id(producer, family):
    return hashlib.sha256((producer + family).encode()).hexdigest()[:12]

class Inbox:
    def __init__(self, d):
        self.dir = Path(d)
        self.dir.mkdir(parents=True, exist_ok=True)

    def get(self, iid):
        path = self.dir / f"{iid}.json"
        return json.loads(path.read_text()) if path.exists() else None

    def record(self, producer, sev, message):
        if (self.dir / "broken").exists():
            raise OSError("inbox locked")
        iid = item_id(producer, family_key(message))
        old = self.get(iid) or {}
        item = {"id": iid, "sev": sev, "text": message, "state": "open", "sends": old.get("sends", 0) + 1}
        (self.dir / f"{iid}.json").write_text(json.dumps(item))
        return item
'''

STATUS = {"blocked": "blocked", "review_requested": "review", "changes_requested": "ready", "crashed": "ready",
          "completed": "done"}


@pytest.fixture
def inbox(env, gate, tmp_path, monkeypatch):  # health: allow F811 -- pytest fixtures
    root = tmp_path / "fleet"
    (root / "scripts" / "lib").mkdir(parents=True)
    (root / "scripts" / "lib" / "agent_inbox.py").write_text(LIB, encoding="utf-8")
    monkeypatch.setattr(gate_lib, "_fleet_root", lambda home: root)
    (root / "inbox").mkdir()
    return root / "inbox"


def _items(inbox):
    return [json.loads(p.read_text()) for p in sorted(inbox.glob("*.json"))]


def _card(home="operator:apollo", **kw):
    with kb.connect_closing() as conn:
        return kb.create_task(conn, title="router watch", assignee="daedalus", session_id=home, boomerang_wake=False, **kw)


def _happens(tid, kind, payload=None):
    with kb.connect_closing() as conn, kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (STATUS[kind], tid))
    _event(tid, kind, payload)


@pytest.mark.parametrize(("kind", "payload", "says"), [
    ("blocked", {"kind": "needs_input", "reason": "Need: A or B"}, "Need: A or B"),
    ("blocked", {"kind": "capability", "reason": "no key for the NAS"}, "no key for the NAS"),
    ("review_requested", {"summary": "PR hermes-home#22028 still open", "reviewer": "human:apollo"}, "#22028"),
    ("changes_requested", {"reason": "red at head"}, "red at head"),
    ("crashed", {"pid": 1, "exit_kind": "nonzero_exit", "exit_code": 78}, "nonzero_exit 78"),   # the reaper's payload
])
def test_an_event_nobody_is_subscribed_to_is_one_inbox_item(env, inbox, kind, payload, says):  # health: allow F811 -- a pytest fixture
    tid = _card()
    _happens(tid, kind, payload)
    assert _tick(env) == [] and env["adapter"].sent == []
    _tick(env)
    [item] = _items(inbox)
    assert item["sends"] == 1 and tid in item["text"] and kind in item["text"] and says in item["text"]
    [row] = [json.loads(line) for line in dhw.record_path().read_text().splitlines()]
    assert row["cards"] == [tid] and row["session_key"] == "operator:apollo"


def test_two_events_of_one_card_are_two_items(env, inbox):  # health: allow F811 -- a pytest fixture
    tid = _card()
    _happens(tid, "crashed", {"error": "same"})
    _happens(tid, "crashed", {"error": "same"})
    _tick(env)
    assert [i["sends"] for i in _items(inbox)] == [1, 1]


def test_a_completion_files_nothing(env, inbox):  # health: allow F811 -- a pytest fixture
    _happens(_card(), "completed", {"summary": "installed what main has"})
    _tick(env)
    assert _items(inbox) == []


@pytest.mark.parametrize("card", [
    lambda _e: _operator_card(mode="notify"),               # its chat gets the notifier's line
    lambda e: _card(home=e["owner"].session_id),           # its home session gets the turn
    lambda _e: _card(body="wake: off"),
])
def test_a_card_with_somebody_to_tell_files_nothing(env, inbox, card):  # health: allow F811 -- a pytest fixture
    _happens(card(env), "blocked", {"kind": "needs_input", "reason": "Need: A or B"})
    _tick(env)
    assert _items(inbox) == []


def test_a_handled_item_is_not_filed_again_by_a_rescan_or_a_second_gateway(env, inbox, tmp_path):  # health: allow F811 -- a pytest fixture
    _happens(_card(), "blocked", {"kind": "needs_input", "reason": "Need: A or B"})
    _tick(env)
    [item] = _items(inbox)
    (inbox / f"{item['id']}.json").write_text(json.dumps({**item, "state": "resolved"}))
    ow.runner_state(env["runner"]).cursors = {"default": 0}     # a restart that lost the last state write
    _tick(env)
    env["runner"]._active_profile_name = lambda: "aegis"        # the other gateway: its own cursor, the same board
    other = ow.WakeState(tmp_path / "aegis" / ow.STATE_FILENAME)
    asyncio.run(ow.tick(env["runner"], state=other, use_default_pr_health=False))
    assert other.cursors["default"] > 0 and other.pending == {}
    [item] = _items(inbox)
    assert item["sends"] == 1 and item["state"] == "resolved"


@pytest.mark.parametrize("fault", ["locked", "no library"])
def test_an_item_the_inbox_did_not_take_is_filed_on_a_later_tick(env, inbox, monkeypatch, fault):  # health: allow F811 -- a pytest fixture
    _happens(_card(), "blocked", {"kind": "needs_input", "reason": "Need: A or B"})
    with monkeypatch.context() as m:
        if fault == "locked":
            (inbox / "broken").touch()
        else:
            m.setattr(gate_lib, "_fleet_root", lambda home: None)
        _tick(env)
        assert _items(inbox) == []
    (inbox / "broken").unlink(missing_ok=True)
    _tick(env)
    assert len(_items(inbox)) == 1 and ow.runner_state(env["runner"]).pending == {}


def test_the_operators_own_handback_is_filed_while_its_pr_cannot_be_read(env, inbox):  # health: allow F811 -- a pytest fixture
    """The wake of such a handback asks GitHub about the PR and gives the row up after ``ROW_RETRY_LIMIT`` ticks."""
    tid = _card()
    _happens(tid, "review_requested", {"summary": "ANG-Ventures/hermes-agent#987654"})
    with kb.connect_closing() as conn, kb.write_txn(conn):
        conn.execute("UPDATE task_events SET actor_profile = 'apollo' WHERE task_id = ? AND kind = 'review_requested'", (tid,))
    for _ in range(ow.ROW_RETRY_LIMIT + 1):
        asyncio.run(ow.tick(env["runner"], pr_health=lambda repo, n: None))
    [item] = _items(inbox)
    assert item["sends"] == 1 and tid in item["text"]


def test_an_event_held_for_a_board_that_is_away_is_not_tried_for_ever(env, inbox):  # health: allow F811 -- a pytest fixture
    """``held_away`` exempts an event from the age limit; the hour then counts from its first try."""
    _happens(_card(), "blocked", {"kind": "needs_input", "reason": "Need: A or B"})
    (inbox / "broken").touch()
    state = ow.runner_state(env["runner"])
    state.cursors = {"default": 0}

    def tick(now):
        for card in state.pending.values():
            for item in card["items"]:
                item["held_away"] = True
        asyncio.run(ow.tick(env["runner"], now=now, state=state, use_default_pr_health=False))

    tick(1000.0)
    tick(1000.0 + ow.PENDING_MAX_AGE_SECONDS)
    assert state.pending
    tick(1001.0 + ow.PENDING_MAX_AGE_SECONDS)
    assert state.pending == {}


def test_an_event_that_cannot_be_saved_costs_that_event_only(env, inbox):  # health: allow F811 -- a pytest fixture
    """Held, a BLOB made every state write of the gateway raise, and with it every tick before delivery."""
    bad, good = _card(), _card()
    _happens(bad, "changes_requested", {"reason": "lost"})
    with kb.connect_closing() as conn, kb.write_txn(conn):
        conn.execute("UPDATE task_events SET created_at = X'FF' WHERE task_id = ? AND kind = 'changes_requested'", (bad,))
    _happens(good, "blocked", {"kind": "needs_input", "reason": "Need: A or B"})
    for _ in range(ow.ROW_RETRY_LIMIT):
        _tick(env)
    [item] = _items(inbox)
    assert good in item["text"] and ow.runner_state(env["runner"]).pending == {}


def test_the_operator_home_switch_turns_it_off(env, inbox):  # health: allow F811 -- a pytest fixture
    path = get_default_hermes_root().joinpath(*oph.OFF)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    _happens(_card(), "blocked", {"kind": "needs_input", "reason": "Need: A or B"})
    _tick(env)
    assert _items(inbox) == []
