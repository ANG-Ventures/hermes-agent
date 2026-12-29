"""What a board write looks up or loads before it takes the write lock, not under it (t_de07374d)."""
import os
import sqlite3
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_identity, kanban_journal, kanban_ruling_citation


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    with kbc.connect_closing() as conn:
        yield conn


def _lock_is_free():
    other = sqlite3.connect(kb.kanban_db_path(), isolation_level=None, timeout=0)
    try:
        other.execute("BEGIN IMMEDIATE")
        other.execute("ROLLBACK")
        return True
    except sqlite3.OperationalError:
        return False
    finally:
        other.close()


@pytest.fixture
def cron_script(conn, tmp_path, monkeypatch):
    """This process is a scheduled script. ``ledger``: was the lock free at each read of the cron ledger, whose module
    is imported just before? ``checker``: at each load of the citation checker?"""
    import cron.executions

    seen = SimpleNamespace(ledger=[], checker=[])
    monkeypatch.setenv(kanban_identity.CRON_JOB_ID_ENV, "job")
    monkeypatch.setenv(kanban_identity.CRON_SCRIPT_RUN_TOKEN_ENV, "token")
    monkeypatch.setattr(cron.executions, "find_script_receipt", lambda *_a, **_kw: seen.ledger.append(_lock_is_free()))
    lint = tmp_path / "scripts/lints/ruling-citation-lint.py"
    lint.parent.mkdir(parents=True)
    lint.write_text("from hermes_cli import kanban_ruling_citation as rc\nrc.loads.append(rc.lock_is_free())\n"
                    "def check_fields(fields, _cites):\n"
                    "    return next((\"BLOCKED\" for _, text in fields if \"uncited\" in text), None)\n")
    monkeypatch.setattr(kanban_ruling_citation, "_fleet_root", lambda: tmp_path)
    monkeypatch.setattr(kanban_ruling_citation, "loads", seen.checker, raising=False)
    monkeypatch.setattr(kanban_ruling_citation, "lock_is_free", _lock_is_free, raising=False)
    return seen


def _in_review(conn):
    card = kb.create_task(conn, title="card", assignee="alpha", session_id="20260922_000000_home")
    run = kb.claim_task(conn, card, claimer="alpha:1")
    assert kb.request_review(conn, card, summary="ready", reviewer="human", expected_run_id=run.current_run_id)
    return card


def _taken_over(reason="home is gone"):
    return kb.mutation_actor(session_ids=("20260922_111111_other",), profile="apollo", foreign_ok=reason)


def test_a_send_back_from_another_session_loads_for_its_comment_before_the_lock(conn, cron_script):
    card = _in_review(conn)
    cron_script.ledger.clear(), cron_script.checker.clear()
    with _taken_over():
        assert kb.request_changes(conn, card, reason="rework", claimer="beta", operator="Apollo: rebase first")[0]
    assert cron_script.ledger[0] is True
    assert cron_script.checker and all(cron_script.checker)
    assert any(c.body.startswith("takeover:") for c in kb.list_comments(conn, card))


def test_an_unblock_with_a_comment_loads_for_it_before_the_lock(conn, cron_script):
    card = kb.create_task(conn, title="card", assignee="alpha")
    assert kb.block_task(conn, card, reason="waiting", kind="needs_input")
    cron_script.ledger.clear(), cron_script.checker.clear()
    with pytest.raises(ValueError, match="BLOCKED"):
        kb.unblock_task(conn, card, comment=("alpha", "uncited", None, None))
    assert kb.get_task(conn, card).status == "blocked"
    assert kb.unblock_task(conn, card, comment=("alpha", "go on", None, None))
    assert cron_script.ledger[0] is True
    assert cron_script.checker and all(cron_script.checker)
    assert [c.body for c in kb.list_comments(conn, card)][-1] == "go on"


def test_the_checker_is_read_again_for_the_next_write(conn, cron_script, tmp_path):
    with kanban_ruling_citation.checker_loaded():
        kanban_ruling_citation.validate_fields(conn, [("comment", "text")])
    (tmp_path / "scripts/lints/ruling-citation-lint.py").write_text("raise RuntimeError\n")
    with kanban_ruling_citation.checker_loaded(), pytest.raises(ValueError, match="checker unavailable"):
        kanban_ruling_citation.validate_fields(conn, [("comment", "text")])


@pytest.fixture
def lookups(conn, monkeypatch):
    """Was the lock free at each lookup of the board that the journal lines go to?"""
    seen, look = [], kb.board_for_conn
    monkeypatch.setattr(kb, "board_for_conn", lambda c: seen.append(_lock_is_free()) or look(c))
    return seen


def _lines(conn):
    return [(e["task_id"], e["kind"]) for e in kanban_journal.read_entries(kb._journal_board_slug(conn))]


def test_the_journals_board_is_looked_up_before_the_lock(conn, lookups):
    """The verbs whose holds the Studio's log shows after this lookup."""
    first, second = (kb.create_task(conn, title=t, assignee="alpha") for t in ("one", "two"))
    kb._record_dispatch_collision_warning(conn, first, [(second, ["a.py"])])
    run = kb.claim_task(conn, first).current_run_id
    assert kbd._set_worker_pid(conn, first, os.getpid(), run_id=run)
    assert kbd.heartbeat_worker(conn, first)
    assert kbd.heartbeat_worker(conn, first, note="half way")
    kb.add_comment(conn, first, "alpha", "text")
    assert kb.archive_task(conn, second)
    assert lookups and all(lookups)
    kinds = [kind for card, kind in _lines(conn) if card == first]
    assert [k for k in kinds if k in ("dispatch_collision_warning", "claimed", "spawned", "heartbeat", "comment_body")] == [
        "dispatch_collision_warning", "claimed", "spawned", "heartbeat", "heartbeat", "comment_body"]


def test_any_other_write_looks_once_for_all_its_lines(conn, lookups):
    card = kb.create_task(conn, title="card", assignee="alpha")
    lookups.clear()
    with kbc.write_txn(conn):
        kb._append_event(conn, card, "one")
        with kbc.write_txn(conn, allow_nested=True):
            kb._append_event(conn, card, "two")
    assert lookups == [False]
    with kbc.write_txn(conn):
        kb._append_event(conn, card, "three")
    assert lookups == [False, False]     # an answer ends with its transaction
    assert [kind for _, kind in _lines(conn)][-3:] == ["one", "two", "three"]


def test_a_lookup_that_names_no_board_is_made_again(conn, monkeypatch):
    card, look, answers = kb.create_task(conn, title="card", assignee="alpha"), kb.board_for_conn, [None, None]
    monkeypatch.setattr(kb, "board_for_conn", lambda c: answers.pop() if answers else look(c))
    with kbc.write_txn(conn, journals=True):
        kb._append_event(conn, card, "lost")
        kb._append_event(conn, card, "kept")
    assert [kind for _, kind in _lines(conn)][-1] == "kept"
