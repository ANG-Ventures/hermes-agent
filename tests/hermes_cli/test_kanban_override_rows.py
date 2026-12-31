"""The Discord message an operator override cites is read when the override is written, not when a ruling is looked up."""
from __future__ import annotations

import pytest

from tests.hermes_cli import kanban_records_board as rec
from tests.hermes_cli.test_kanban_records_prs import _cli
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_identity as ident
from hermes_cli import kanban_records_decisions as krd
from hermes_cli import record_switch

OLD, NEW = 1585592084897988680, 1585592084897988681
OVERRIDES = [
    ({"by_sessions": ["home"], "reason": f"Ace, msg {OLD}"}, OLD),
    ({"by_sessions": ["home", "other"], "reason": f"msg {NEW} over msg {OLD}"}, NEW),
    ({"by_sessions": ["other"], "reason": f"msg {NEW}"}, None),          # somebody else's session
    ({"by_sessions": [], "reason": f"msg {NEW}"}, None),
    ({"by_sessions": "home", "reason": f"msg {NEW}"}, None),
    ({"by_sessions": ["home"], "reason": f"Discord {NEW}"}, None),       # no ``msg``: ambiguous
    ({"by_sessions": ["home"], "reason": "msg 123"}, None),
    ({"by_sessions": ["home"]}, None),
]


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = rec.isolate(tmp_path, monkeypatch)
    monkeypatch.setattr(ident, "operator_label_proven", lambda name: name == "apollo")
    kb.init_db()
    return home


@pytest.fixture
def conn(home):
    with kb.connect_closing() as c:
        yield c


def _mode(home, mode):
    rec.switch(home, decisions=mode)
    record_switch.mode("decisions", fresh=True)


@pytest.mark.parametrize("mode", ["off", "shadow", "on"])
@pytest.mark.parametrize("payload, cited", OVERRIDES)
def test_an_override_answers_alike_in_every_mode(home, conn, caplog, payload, cited, mode):
    _mode(home, mode)
    tid = kb.create_task(conn, title="t")
    kb._append_event(conn, tid, "operator_override", payload)
    assert kb.home_ruling_msg_id(conn, tid, "home") == cited and "record_mismatch" not in caplog.text


def test_the_row_answers_when_the_event_is_gone(home, conn):
    _mode(home, "on")
    tid = kb.create_task(conn, title="t")
    kb._append_event(conn, tid, "operator_override", OVERRIDES[0][0])
    conn.execute("DELETE FROM task_events")
    assert kb.home_ruling_msg_id(conn, tid, "home") == OLD
    with pytest.raises(kb.ForeignSessionMutationError, match="newer human ruling"):
        kb._check_ruling_precedence(conn, tid, "block", "home", f"msg {OLD - 1}")
    kb._check_ruling_precedence(conn, tid, "block", "home", f"msg {NEW}")


def test_an_override_is_no_ruling_and_answers_no_block(home, conn):
    _mode(home, "on")
    tid = kb.create_task(conn, title="t")
    kb._append_event(conn, tid, "blocked")
    kb._append_event(conn, tid, "operator_override", OVERRIDES[0][0])
    assert not kb._ruled_since_block(conn, tid)
    kb.add_comment(conn, tid, "worker", f"APOLLO RULED for ACE: msg {NEW}", session_ref=kb.derive_session_ref("home"))
    assert not kb._ruled_since_block(conn, tid) and kb.home_ruling_msg_id(conn, tid, "home") == OLD   # no operator wrote it


def test_a_rebuild_writes_each_citation_once(home, conn):
    tid = kb.create_task(conn, title="t")
    with rec.older_writers():
        for payload, _ in OVERRIDES:
            kb._append_event(conn, tid, "operator_override", payload)
    conn.execute("INSERT INTO task_events (task_id, kind, payload, created_at) VALUES (?, 'operator_override', '{broken', 1)", (tid,))
    base = ("--board", "default", "records", "rebuild")
    assert _cli(*base, "--check") == 1
    for _ in range(2):
        assert _cli(*base, "--apply") == 0
        rows = [(d.subject, d.source_msg, d.proof) for d in krd.decisions(task_id=tid, kind="override")]
        assert sorted(rows) == [("home", str(OLD), "rebuilt"), ("home", str(NEW), "rebuilt"), ("other", str(NEW), "rebuilt")]
    _mode(home, "on")
    assert _cli(*base, "--check") == 0 and kb.home_ruling_msg_id(conn, tid, "home") == NEW
    assert _cli(*base, "--undo", "--apply") == 0 and not krd.decisions(task_id=tid)
