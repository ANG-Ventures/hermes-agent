"""A home change moves the chat subscription with it (t_5b6e3fc2).

Replays card t_2bdb4c16 on 2026-12-15: at 13:58 the #bookkeeping session ran
``edit --session <itself> --takeover`` (events 3795575/3795576); the only notify
sub stayed on the Vcna thread, so the 15:00 and 15:13 handbacks
(review_requested 3798279/3798324, 3798961/3798982) never reached the chat the
card's home lives in. Session rows are stubbed at the one state.db read.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

from gateway import kanban_home_route as hr
from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_notify as kbn
from hermes_cli import kanban_home_move as khm

S_VCNA = "20261210_020811_bb7db2c3"      # old home: #stocks / Vcna & veem thread
S_BOOK = "20261023_104818_32a4431a"      # new home: #bookkeeping
VCNA = "1580525897486831729"
BOOK = "1563247508111495320"
ACE = "117431298246705156"
SESSIONS = {
    S_VCNA: {"origin_json": json.dumps({"platform": "discord", "chat_id": VCNA, "thread_id": VCNA,
                                        "chat_type": "thread", "user_id": ACE, "profile": "default",
                                        "chat_name": "Daemonarchy / #stocks / Vcna & veem"})},
    S_BOOK: {"origin_json": json.dumps({"platform": "discord", "chat_id": BOOK, "chat_type": "group",
                                        "user_id": ACE, "profile": "default",
                                        "chat_name": "Daemonarchy / #bookkeeping"})},
}
TERMINAL_KINDS = ("completed", "blocked", "review_requested", "changes_requested", "unblocked")


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for var in ("HERMES_KANBAN_TASK", "HERMES_SESSION_ID", "HERMES_PROFILE",
                "HERMES_PROFILE_NAME"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(kb, "_caller_session_lineage", lambda sid: ())
    from hermes_cli import kanban_identity as _ki
    monkeypatch.setattr(_ki, "_runs_under_operator_gateway", lambda name: True)
    monkeypatch.setattr(hr, "read_session_row", SESSIONS.get)

    def home_chat(conn, task_id, profile=None):
        sid = conn.execute("SELECT session_id FROM tasks WHERE id = ?", (task_id,)).fetchone()[0]
        o = json.loads(SESSIONS[sid]["origin_json"])
        return o["platform"], o["chat_id"]

    monkeypatch.setattr(kbn, "card_home_chat", home_chat)
    sent = []
    monkeypatch.setattr(khm, "send_pointer", lambda sub, line: (sent.append((sub["chat_id"], line)) or (True, "")))
    kb.init_db()
    return sent


def _cli(monkeypatch, sid, argv):
    monkeypatch.setenv("HERMES_SESSION_ID", sid)
    monkeypatch.setenv("HERMES_PROFILE", "default")
    parser = kc.build_parser(argparse.ArgumentParser().add_subparsers(dest="_top"))
    return kc.kanban_command(parser.parse_args(argv))


def _card_homed_in_vcna():
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="Veem 2FA", assignee="daedalus", session_id=S_VCNA)
        kbn.add_notify_sub(conn, task_id=tid, platform="discord", chat_id=VCNA, thread_id=VCNA,
                           chat_type="thread", user_id=ACE, notifier_profile="default",
                           delivery_mode="notify+wake")
    return tid


def _replay_handbacks(tid):
    """15:00 and 15:13: worker hands back to _review-hold, then the hold hands to human:apollo."""
    with kb.connect_closing() as conn, kb.write_txn(conn):
        for exit_id in (0, 390542):
            kb._append_event(conn, tid, "review_requested", {
                "implementer": "daedalus", "reviewer": "_review-hold", "review_exit_id": exit_id,
                "summary": "auto-routed: PR ANG-Ventures/hermes-skills#1009 still open"})
            kb._append_event(conn, tid, "review_requested", {
                "implementer": "daedalus", "reviewer": "human:apollo", "handed_from": "_review-hold",
                "review_exit_id": exit_id, "summary": "review hold: handed to human:apollo"})


def test_update_session_moves_the_sub_and_the_new_home_gets_the_handbacks(board, monkeypatch, capsys):
    tid = _card_homed_in_vcna()
    rc = _cli(monkeypatch, S_BOOK, ["edit", tid, "--session", S_BOOK, "--takeover",
                                    "Ace 13:57 (#bookkeeping): hand all bookkeeping cards to this session"])
    assert rc == 0, capsys.readouterr().err
    with kb.connect_closing() as conn:
        assert kb.get_task(conn, tid).session_id == S_BOOK
        subs = [(s["chat_id"], s["delivery_mode"]) for s in kbn.list_notify_subs(conn, tid)]
        events = {e.kind: e.payload for e in kb.list_events(conn, tid)}
    assert subs == [(BOOK, "notify+wake")], "the wake moved with the home"
    assert events["takeover"]["home_transfer"] is True
    assert events["takeover"]["previous_home"][0]["chat_id"] == VCNA
    assert events["home_moved"]["previous_session"] == S_VCNA
    assert [p["chat_id"] for p in events["home_moved"]["pointers"]] == [VCNA]
    # The old chat gets exactly one line naming the new home.
    assert board == [(VCNA, f"card {tid} is now handled in Daemonarchy / #bookkeeping (<#{BOOK}>)")]

    _replay_handbacks(tid)
    with kb.connect_closing() as conn:
        _, _, woke = kbn.claim_unseen_events_for_sub(
            conn, task_id=tid, platform="discord", chat_id=BOOK, thread_id="", kinds=TERMINAL_KINDS)
        assert kbn.card_waker(conn, tid)["chat_id"] == BOOK
        _, _, old = kbn.claim_unseen_events_for_sub(
            conn, task_id=tid, platform="discord", chat_id=VCNA, thread_id=VCNA, kinds=TERMINAL_KINDS)
    assert [e.payload["reviewer"] for e in woke] == ["_review-hold", "human:apollo"] * 2
    assert old == [], "the old chat is no longer subscribed"
    assert len(board) == 1, "one pointer line, not one per event"


def test_old_home_acting_with_operator_gets_the_pointer(board, monkeypatch, capsys):
    tid = _card_homed_in_vcna()
    assert _cli(monkeypatch, S_BOOK, ["edit", tid, "--session", S_BOOK, "--takeover", "Ace: move it"]) == 0
    with kb.connect_closing() as conn:
        assert kb.block_task(conn, tid, reason="needs input", kind="needs_input")
    capsys.readouterr()
    # 14:47: the old home unblocks with --operator (events 3797626/7).
    rc = _cli(monkeypatch, S_VCNA, ["unblock", tid, "--operator", "apollo: Veem reset 2FA; enrol now"])
    out = capsys.readouterr()
    assert rc == 0, out.err
    assert f"note: card {tid} is now handled in Daemonarchy / #bookkeeping (<#{BOOK}>)" in out.out


def test_operator_on_a_card_that_never_moved_gets_no_pointer(board, monkeypatch, capsys):
    tid = _card_homed_in_vcna()
    with kb.connect_closing() as conn:
        assert kb.block_task(conn, tid, reason="needs input", kind="needs_input")
    rc = _cli(monkeypatch, S_BOOK, ["unblock", tid, "--operator", "apollo: ruled"])
    out = capsys.readouterr()
    assert rc == 0, out.err
    assert "now handled in" not in out.out


def test_pointer_names_the_latest_move_by_insertion_not_wall_clock(board):
    """Prism fa3e6aa6ffc2 (#1036): A->B then B->C with the clock stepped back between
    them. The pointer for A must name C, the current home, not B."""
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="Veem 2FA", assignee="daedalus", session_id="S_C")
        with kb.write_txn(conn):
            kb._append_event(conn, tid, khm.HOME_MOVED, {
                "previous_session": S_VCNA, "session_id": S_BOOK, "to_label": "B"})
            kb._append_event(conn, tid, khm.HOME_MOVED, {
                "previous_session": S_BOOK, "session_id": "S_C", "to_label": "C"})
            ids = [r[0] for r in conn.execute(
                "SELECT id FROM task_events WHERE task_id = ? AND kind = ? ORDER BY id",
                (tid, khm.HOME_MOVED))]
            conn.execute("UPDATE task_events SET created_at = 200 WHERE id = ?", (ids[0],))
            conn.execute("UPDATE task_events SET created_at = 190 WHERE id = ?", (ids[1],))
        assert khm.old_home_pointer(conn, tid, [S_VCNA]) == khm.pointer_line(tid, "C")


@pytest.mark.parametrize("has_profile", [True, False])
def test_rehome_resolves_the_fallback_profile_only_when_the_home_names_none(
        board, monkeypatch, has_profile):
    """Prism 8ae275941655 (#1036): the fallback identity scans every board, so it is
    resolved only when the destination session's origin names no profile."""
    calls = []
    monkeypatch.setattr(kc, "_profile_identity", lambda: calls.append(1) or "fallback")
    origin = json.loads(SESSIONS[S_BOOK]["origin_json"])
    if not has_profile:
        origin.pop("profile")
    row = {"origin_json": json.dumps(origin)}
    tid = _card_homed_in_vcna()
    with kb.connect_closing() as conn:
        assert kc.rehome_apply(conn, tid, S_BOOK, row, hr.home_from_row(S_BOOK, row).target)
        subs = [s["notifier_profile"] for s in kbn.list_notify_subs(conn, tid)]
    assert calls == ([] if has_profile else [1])
    assert subs == (["default"] if has_profile else ["fallback"])


def test_rehome_leaves_the_card_untouched_when_the_profile_resolver_raises(board, monkeypatch):
    """Prism 511ff17f6669 (#1042): a raising resolver must not leave a split home
    (session_id moved, subscription and home_moved event not)."""
    def boom():
        raise PermissionError("board unreadable")
    monkeypatch.setattr(kc, "_profile_identity", boom)
    origin = json.loads(SESSIONS[S_BOOK]["origin_json"])
    origin.pop("profile")
    row = {"origin_json": json.dumps(origin)}
    tid = _card_homed_in_vcna()

    def snapshot():
        with kb.connect_closing() as conn:
            return (kb.get_task(conn, tid).session_id,
                    [dict(s) for s in kbn.list_notify_subs(conn, tid)],
                    [(e.kind, e.payload) for e in kb.list_events(conn, tid)])

    before = snapshot()
    with kb.connect_closing() as conn, pytest.raises(PermissionError):
        kc.rehome_apply(conn, tid, S_BOOK, row, hr.home_from_row(S_BOOK, row).target)
    assert snapshot() == before
    assert before[0] == S_VCNA
    assert board == [], "no pointer line for a move that did not happen"


def test_a_move_between_telegram_topics_keeps_the_new_topic_and_drops_the_old(board):
    """Two topics of one Telegram chat differ only by ``thread_id`` (t_cb7634d6)."""
    new, old = "11", "22"
    target = hr.HomeTarget("telegram", "-100500", new)
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="topic card", assignee="daedalus", session_id=S_VCNA)
        before = [{"task_id": tid, "platform": "telegram", "chat_id": "-100500", "thread_id": t}
                  for t in (new, old)]
        with kb.write_txn(conn):
            conn.executemany(
                "INSERT INTO kanban_notify_subs (task_id, platform, chat_id, thread_id, created_at) "
                "VALUES (:task_id, :platform, :chat_id, :thread_id, 0)", before)
        assert [khm._same_chat(s, target) for s in before] == [True, False]
        payload = khm.finish_move(conn, tid, prev_session=S_VCNA, sid=S_BOOK, target=target,
                                  row=None, before=before)
        assert [s["thread_id"] for s in kbn.list_notify_subs(conn, tid)] == [new]
    assert [p["thread_id"] for p in payload["pointers"]] == [old]
