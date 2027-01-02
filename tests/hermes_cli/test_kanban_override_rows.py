"""The Discord message an operator override cites is read when the override is written, not when a ruling is looked up."""
from __future__ import annotations

import sqlite3

import pytest

from tests.hermes_cli import kanban_records_board as rec
from tests.hermes_cli.test_kanban_records_prs import _cli
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_identity as ident
from hermes_cli import kanban_journal as journal
from hermes_cli import kanban_journal_replay as replay
from hermes_cli import kanban_records_decisions as krd
from hermes_cli import record_switch

OLD, NEW = 1585592084897988680, 1585592084897988681
REBUILD = ("--board", "default", "records", "rebuild")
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
    base = REBUILD
    assert _cli(*base, "--check") == 1
    for _ in range(2):
        assert _cli(*base, "--apply") == 0
        rows = [(d.subject, d.source_msg, d.proof) for d in krd.decisions(task_id=tid, kind="override")]
        assert sorted(rows) == [("home", str(OLD), "rebuilt"), ("home", str(NEW), "rebuilt"), ("other", str(NEW), "rebuilt")]
    _mode(home, "on")
    assert _cli(*base, "--check") == 0 and kb.home_ruling_msg_id(conn, tid, "home") == NEW
    assert _cli(*base, "--undo", "--apply") == 1 and len(krd.decisions(task_id=tid)) == 3   # refused while it is on
    _mode(home, "off")
    assert _cli(*base, "--undo", "--apply") == 0 and not krd.decisions(task_id=tid)


def _before_the_rows(conn, payload):
    """A card with an override that a build before the rows wrote."""
    tid = kb.create_task(conn, title="t")
    with rec.older_writers():
        kb._append_event(conn, tid, "operator_override", payload)
    return tid


@pytest.mark.parametrize("pruned", [False, True])
def test_a_live_repeat_takes_a_rebuilt_citation_over(home, conn, pruned):
    both = {"by_sessions": ["home", "other"], "reason": f"msg {OLD}"}
    tid = _before_the_rows(conn, both)
    assert _cli(*REBUILD, "--apply") == 0
    kb._append_event(conn, tid, "operator_override", OVERRIDES[0][0])   # only the home says it again
    assert _cli(*REBUILD, "--apply") == 0                                # and another rebuild does not take it back
    assert sorted((d.subject, d.proof) for d in krd.decisions(task_id=tid)) == [("home", "session"), ("other", "rebuilt")]
    if pruned:
        conn.execute("DELETE FROM task_events")
    assert _cli(*REBUILD, "--undo", "--apply") == 0
    assert [(d.subject, d.proof) for d in krd.decisions(task_id=tid)] == [("home", "session")]
    _mode(home, "on")
    assert kb.home_ruling_msg_id(conn, tid, "home") == OLD


@pytest.mark.parametrize("who", ["apollo", None])
def test_a_rebuilt_citation_names_who_wrote_the_override(home, conn, who):
    tid = _before_the_rows(conn, {**OVERRIDES[0][0], "by_profile": who})
    assert _cli(*REBUILD, "--apply") == 0
    assert [(d.by_actor, d.proof) for d in krd.decisions(task_id=tid)] == [(who or "unknown", "rebuilt")]


def test_a_reader_can_name_the_proof_of_a_live_override(home, conn):
    tid = kb.create_task(conn, title="t")
    kb._append_event(conn, tid, "operator_override", OVERRIDES[0][0])
    found = krd.decision(tid, "override", "home", proofs={"session"}, conn=conn)
    assert found is not None and found.source_msg == str(OLD)


def _snapshot(conn, path):
    with sqlite3.connect(path) as copy:
        conn.backup(copy)
    copy.close()
    return path


@pytest.mark.parametrize("rebuilt", [False, True])
def test_a_replayed_override_gets_its_row_back(home, conn, tmp_path, rebuilt):
    """``rebuilt``: the snapshot has the citation from a rebuild, and the lost write had taken it over."""
    tid = _before_the_rows(conn, OVERRIDES[0][0]) if rebuilt else kb.create_task(conn, title="t")
    assert not rebuilt or _cli(*REBUILD, "--apply") == 0
    snapshot = _snapshot(conn, tmp_path / "snapshot.db")
    with kb.event_actor("apollo"):   # as both live writers: the payload names the writer that the event is stamped with
        for payload, _ in OVERRIDES:
            kb._append_event(conn, tid, "operator_override", {**payload, "by_profile": "apollo"})
    lost = sorted((d.subject, d.source_msg, d.proof, d.by_actor) for d in krd.decisions(task_id=tid, conn=conn))
    assert len(lost) == 3 and {who for *_, who in lost} == {"apollo"}
    result = replay.replay_into(None, snapshot, tmp_path / "back.db")
    assert (result.events_restored, result.override_record_failures) == (len(OVERRIDES), 0)
    _mode(home, "on")
    with kb.connect_closing(tmp_path / "back.db") as back:
        assert sorted((d.subject, d.source_msg, d.proof, d.by_actor) for d in krd.decisions(task_id=tid, conn=back)) == lost
        assert kb.home_ruling_msg_id(back, tid, "home") == NEW
        with pytest.raises(kb.ForeignSessionMutationError, match="newer human ruling"):
            kb._check_ruling_precedence(back, tid, "block", "home", f"msg {OLD}")


@pytest.mark.parametrize("broken, failures", [
    ("DROP TABLE decisions", 0),   # from before the records: nothing to write to
    ("CREATE TRIGGER no BEFORE INSERT ON decisions BEGIN SELECT RAISE(ABORT, 'no'); END", 1)])
def test_an_override_whose_row_cannot_come_back_still_does(home, conn, tmp_path, broken, failures):
    tid = kb.create_task(conn, title="t")
    snapshot = _snapshot(conn, tmp_path / "snapshot.db")
    with sqlite3.connect(snapshot) as old:
        old.execute(broken)
    old.close()
    kb._append_event(conn, tid, "operator_override", OVERRIDES[0][0])
    result = replay.replay_into(None, snapshot, tmp_path / "back.db")
    assert (result.events_restored, result.as_dict()["override_record_failures"]) == (1, failures)


@pytest.mark.parametrize("mode", ["off", "on"])
def test_an_override_outside_a_transaction_is_written_whole_or_not_at_all(home, conn, mode):
    _mode(home, mode)
    tid = kb.create_task(conn, title="t")
    conn.execute("CREATE TRIGGER no BEFORE INSERT ON decisions BEGIN SELECT RAISE(ABORT, 'no'); END")
    lines = len(list(journal.read_entries(None)))
    with pytest.raises(sqlite3.Error, match="no"):
        kb._append_event(conn, tid, "operator_override", OVERRIDES[0][0])
    assert not conn.in_transaction and len(list(journal.read_entries(None))) == lines
    assert conn.execute("SELECT count(*) FROM task_events WHERE kind = 'operator_override'").fetchone()[0] == 0


def test_the_way_to_on(home, conn):
    """The order in docs/ontology/d1-decisions-switch-runbook.md: before it, the check says no and ``on`` would miss a ruling."""
    tid = _before_the_rows(conn, OVERRIDES[0][0])
    assert _cli(*REBUILD, "--check") == 1
    _mode(home, "on")
    assert kb.home_ruling_msg_id(conn, tid, "home") is None
    _mode(home, "off")
    assert _cli(*REBUILD, "--apply") == 0 and _cli(*REBUILD, "--check") == 0
    _mode(home, "on")
    assert kb.home_ruling_msg_id(conn, tid, "home") == OLD


def test_a_refused_commit_leaves_no_journal_line(home, conn):
    """Prism 83563a6a78fa: an archive of a card in review whose COMMIT fails."""
    tid = kb.create_task(conn, title="t", assignee="worker")
    assert kb.claim_task(conn, tid) and kb.request_review(conn, tid, summary="s", reviewer="human:one", force=True)
    lines, refused = list(journal.read_entries(None)), []

    def deny(action, what, *_):
        if action == sqlite3.SQLITE_TRANSACTION and what == "COMMIT":
            refused.append(what)
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK
    conn.set_authorizer(deny)
    try:
        with pytest.raises(sqlite3.DatabaseError):
            kb.archive_task(conn, tid)
    finally:
        conn.set_authorizer(None)
    assert refused and not conn.in_transaction and kb.get_task(conn, tid).status == "review"
    assert list(journal.read_entries(None)) == lines
    assert kb.archive_task(conn, tid) and len(list(journal.read_entries(None))) > len(lines)
