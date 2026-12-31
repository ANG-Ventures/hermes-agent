"""A finished card loses its chat's subscription after the last delivery; reopening it must bring that back (t_a19512d0)."""
from __future__ import annotations

import pytest

from agent.runtime_scope import bind_profile_scope
from hermes_constants import get_hermes_home
from hermes_cli import kanban_db as kb, kanban_db_notify as kbn, kanban_status_move as ksm
from tests.hermes_cli.test_kanban_auto_subscribe_redirect_chats import _cfg
from tests.hermes_cli.test_kanban_boomerang_home_default import (  # noqa: F401  (fixture)
    CLI_SID, HOME_SID, _cli_create, script_env,
)

pytestmark = pytest.mark.usefixtures("script_env")
_KINDS = ("review_requested", "completed")


def _rows(conn, tid):
    """The card's subscriptions without what differs per insert."""
    return [{k: v for k, v in s.items() if k not in ("created_at", "last_event_id", "made")}
            for s in kbn.list_notify_subs(conn, tid)]


def _close(conn, tid, status="done"):
    """Close the card and drop each subscription as the gateway does once it has delivered the close."""
    assert kb.complete_task(conn, tid, result="r", summary="s")
    if status == "archived":
        assert kb.archive_task(conn, tid)
    before = _rows(conn, tid)
    for s in kbn.list_notify_subs(conn, tid):
        assert kbn.remove_notify_sub(conn, task_id=tid, platform=s["platform"], chat_id=s["chat_id"],
                                     thread_id=s["thread_id"], made=s["made"])
    return before


def _unseen(conn, tid):
    (s,) = kbn.list_notify_subs(conn, tid)
    return [e.kind for e in kbn.unseen_events_for_sub(
        conn, task_id=tid, platform=s["platform"], chat_id=s["chat_id"], thread_id=s["thread_id"], kinds=_KINDS)[1]]


def _reopen(conn, tid, to_status="review"):
    return kb.reopen_task(conn, tid, actor="script", reason="its PR is still open", to_status=to_status)


def test_reopened_card_tells_its_home_chat_again():
    tid = _cli_create(f"--session {HOME_SID}")
    with kb.connect_closing() as conn:
        before = _close(conn, tid)
        assert [s["chat_id"] for s in before] == ["chat-home"]
        assert _reopen(conn, tid) == (True, None)
        assert _rows(conn, tid) == before
        # The review request is written by the reopen itself. The old completion was delivered: not again.
        assert _unseen(conn, tid) == ["review_requested"]
        assert kb.complete_task(conn, tid, result="r", summary="s", force=True)
        assert _unseen(conn, tid) == ["review_requested", "completed"]


@pytest.mark.parametrize("closed", ["done", "archived"])
def test_status_move_out_of_a_closed_state_subscribes_the_home_chat(closed):
    tid = _cli_create(f"--session {HOME_SID}")
    with kb.connect_closing() as conn:
        before = _close(conn, tid, closed)
        assert before and ksm._set_status_direct(conn, tid, "todo")
        assert _rows(conn, tid) == before


def test_done_descendant_of_a_reopened_card_subscribes_its_home_chat():
    parent = _cli_create("")
    child = _cli_create(f"--parent {parent} --session {HOME_SID}")
    with kb.connect_closing() as conn:
        _close(conn, parent)
        before = _close(conn, child)
        assert before and ksm._set_status_direct(conn, parent, "todo")
        assert kb.get_task(conn, child).status == "todo"
        assert _rows(conn, child) == before


@pytest.mark.parametrize("home", [f"--session {CLI_SID}", "--session operator:apollo", ""])
def test_home_that_is_no_chat_gets_no_subscription(home):
    tid = _cli_create(home)
    with kb.connect_closing() as conn:
        _close(conn, tid)
        assert _reopen(conn, tid, "ready") == (True, None)
        assert _rows(conn, tid) == []


def test_redirected_home_chat_stays_redirected():
    _cfg(get_hermes_home(), "    chat-home: chat-dest\n")
    tid = _cli_create(f"--session {HOME_SID}")
    with kb.connect_closing() as conn:
        before = _close(conn, tid)
        assert [s["chat_id"] for s in before] == ["chat-dest"]
        assert _reopen(conn, tid) == (True, None)
        assert _rows(conn, tid) == before


def test_reopen_from_another_profile_keeps_the_home_profiles_redirect():
    """Only the home's profile lists the excluded chat; the profile that reopens the card does not."""
    _cfg(get_hermes_home(), "    chat-home: chat-dest\n")
    ops = get_hermes_home() / "profiles" / "ops"
    ops.mkdir(parents=True)
    tid = _cli_create(f"--session {HOME_SID}")
    with kb.connect_closing() as conn:
        before = _close(conn, tid)
        with bind_profile_scope(ops, hydrate_secrets=False):
            assert _reopen(conn, tid) == (True, None)
        assert [s["chat_id"] for s in before] == ["chat-dest"]
        assert _rows(conn, tid) == before


def test_removal_still_in_flight_does_not_take_a_reopened_cards_subscription():
    """The gateway read the row, delivered the completion and removes the row only after the reopen."""
    tid = _cli_create(f"--session {HOME_SID}")
    with kb.connect_closing() as conn:
        assert kb.complete_task(conn, tid, result="r", summary="s")
        (read,) = kbn.list_notify_subs(conn, tid)
        assert _reopen(conn, tid) == (True, None)
        kbn.remove_notify_sub(conn, task_id=tid, platform=read["platform"], chat_id=read["chat_id"],
                              thread_id=read["thread_id"], made=read["made"])
        assert [s["chat_id"] for s in _rows(conn, tid)] == ["chat-home"]


def test_refused_reopen_subscribes_nobody():
    tid = _cli_create(f"--session {HOME_SID}")
    with kb.connect_closing() as conn:
        _close(conn, tid)
        with kb.write_txn(conn):   # no implementer to bind: the review reopen is refused inside its transaction
            conn.execute("UPDATE tasks SET assignee = 'human:apollo' WHERE id = ?", (tid,))
            conn.execute("UPDATE task_runs SET profile = NULL WHERE task_id = ?", (tid,))
        ok, why = _reopen(conn, tid)
        assert not ok and "implementer" in why
        assert _rows(conn, tid) == []


def test_unreadable_home_does_not_stop_the_reopen(monkeypatch, caplog):
    from tools import kanban_tools

    def broken(*_a, **_k):
        raise RuntimeError("no session store")

    tid = _cli_create(f"--session {HOME_SID}")
    with kb.connect_closing() as conn:
        _close(conn, tid)
        monkeypatch.setattr(kanban_tools, "routable_home_target", broken)
        assert _reopen(conn, tid) == (True, None)
        assert _rows(conn, tid) == []
    assert "no session store" in caplog.text
