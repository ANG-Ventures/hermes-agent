"""An operator comment posted during a live run reaches that run before it hands back (t_b2884e4e).

Start a fake run, comment as the operator, attempt the handback: it is refused with the comment
text surfaced and the card untouched; the next attempt (the worker has read it) proceeds.
"""
import json

import pytest


@pytest.fixture
def live_run(monkeypatch, tmp_path):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_PROFILE", "test-worker")
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    from pathlib import Path as _Path
    monkeypatch.setattr(_Path, "home", lambda: tmp_path)

    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    conn = kbc.connect()
    try:
        tid = kb.create_task(conn, title="live work", assignee="test-worker")
        kb.add_comment(conn, tid, "default", "context note posted before the run")
        assert kb.claim_task(conn, tid) is not None
        run_id = kb._current_run_id(conn, tid)
        # The run started a minute ago: everything posted from here on is newer than its context.
        with kb.write_txn(conn):
            conn.execute("UPDATE task_runs SET started_at = started_at - 60 WHERE id = ?", (run_id,))
            conn.execute("UPDATE task_comments SET created_at = created_at - 120 WHERE task_id = ?", (tid,))
    finally:
        conn.close()
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(run_id))
    return tid, run_id


_RECEIPT = {"read_back": "ok"}


def _comment(tid, author, body):
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    conn = kbc.connect()
    try:
        return kb.add_comment(conn, tid, author, body)
    finally:
        conn.close()


def _status(tid):
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    conn = kbc.connect()
    try:
        return kb.get_task(conn, tid).status
    finally:
        conn.close()


def test_complete_refused_once_with_comment_text_then_proceeds(live_run):
    from tools import kanban_tools as kt

    tid, run_id = live_run
    _comment(tid, "default", "also move the minted line to stderr")
    out = json.loads(kt._handle_complete({"task_id": tid, "summary": "done"}))
    assert "also move the minted line to stderr" in out["error"]
    assert f"after run {run_id} started" in out["error"]
    assert "context note posted before the run" not in out["error"]
    assert _status(tid) == "running"

    out = json.loads(kt._handle_complete({"task_id": tid, "summary": "done, minted line on stderr",
                                              "metadata": _RECEIPT}))
    assert not out.get("error"), out
    assert _status(tid) == "done"


def test_request_review_refused_then_proceeds(live_run):
    from tools import kanban_tools as kt

    tid, _ = live_run
    _comment(tid, "human:ace", "answer Prism P3 084000e1d91d too")
    out = json.loads(kt._handle_request_review({"task_id": tid, "summary": "built"}))
    assert "answer Prism P3 084000e1d91d too" in out["error"]
    assert _status(tid) == "running"
    out = json.loads(kt._handle_request_review({"task_id": tid, "summary": "built, P3 answered"}))
    assert not out.get("error"), out


def test_a_comment_after_the_refusal_is_surfaced_again(live_run):
    from tools import kanban_tools as kt

    tid, _ = live_run
    _comment(tid, "default", "first ask")
    assert "first ask" in json.loads(kt._handle_complete({"task_id": tid, "summary": "x"}))["error"]
    _comment(tid, "default", "second ask")
    err = json.loads(kt._handle_complete({"task_id": tid, "summary": "x"}))["error"]
    assert "second ask" in err and "first ask" not in err
    assert _status(tid) == "running"


def test_bot_and_own_comments_do_not_hold_the_handback(live_run):
    from tools import kanban_tools as kt

    tid, _ = live_run
    _comment(tid, "boomerang-wake", "[boomerang-wake] surfaced: status line")
    _comment(tid, "unverified:default", "FLEETREVIEW route note")
    _comment(tid, "dispatcher", "left state on ci-box")
    kt._handle_comment({"task_id": tid, "body": "worker's own note"})
    out = json.loads(kt._handle_complete({"task_id": tid, "summary": "done", "metadata": _RECEIPT}))
    assert not out.get("error"), out
    assert _status(tid) == "done"


@pytest.fixture
def same_second_run(live_run):
    """The run's context snapshot (its first kanban_show) and the next operator comment share
    started_at's integer second (t_b79643c0)."""
    from tools import kanban_tools as kt
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc

    tid, run_id = live_run
    _comment(tid, "default", "posted before the snapshot")
    assert not json.loads(kt._handle_show({"task_id": tid})).get("error")
    _comment(tid, "default", "posted after the snapshot")
    conn = kbc.connect()
    try:
        with kb.write_txn(conn):
            started = conn.execute("SELECT started_at FROM task_runs WHERE id = ?", (run_id,)).fetchone()[0]
            conn.execute("UPDATE task_comments SET created_at = ? WHERE task_id = ? AND body LIKE 'posted %'",
                         (started, tid))
    finally:
        conn.close()
    return tid, run_id


@pytest.mark.parametrize("verb", ["complete", "request_review"])
def test_same_second_comment_after_the_snapshot_is_delivered_once(same_second_run, verb):
    from tools import kanban_tools as kt

    tid, _ = same_second_run
    handle = kt._handle_complete if verb == "complete" else kt._handle_request_review
    args = {"task_id": tid, "summary": "done", "metadata": _RECEIPT}
    err = json.loads(handle(args)).get("error") or ""
    assert "posted after the snapshot" in err
    assert "posted before the snapshot" not in err and "context note posted before the run" not in err
    assert _status(tid) == "running"
    out = json.loads(handle(args))
    assert not out.get("error"), out


def test_a_second_show_keeps_the_first_snapshot(same_second_run):
    from tools import kanban_tools as kt

    tid, _ = same_second_run
    json.loads(kt._handle_show({"task_id": tid}))
    err = json.loads(kt._handle_complete({"task_id": tid, "summary": "x"}))["error"]
    assert "posted after the snapshot" in err


def test_same_second_bot_comment_after_the_snapshot_does_not_hold(live_run):
    from tools import kanban_tools as kt

    tid, _ = live_run
    json.loads(kt._handle_show({"task_id": tid}))
    _comment(tid, "boomerang-wake", "[boomerang-wake] surfaced: status line")
    out = json.loads(kt._handle_complete({"task_id": tid, "summary": "done", "metadata": _RECEIPT}))
    assert not out.get("error"), out


def test_poster_receipt_names_the_live_run(live_run):
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli.kanban_live_comments import poster_receipt

    tid, run_id = live_run
    conn = kbc.connect()
    try:
        assert poster_receipt(conn, tid, "default") == (
            f"run {run_id} is live on {tid}: it reads this comment before it can hand back")
        assert poster_receipt(conn, tid, "boomerang-wake") == (
            f"run {run_id} is live on {tid}, but 'boomerang-wake' is not an operator author: "
            "the run is not held to read it before handback")
        other = kb.create_task(conn, title="idle", assignee="test-worker")
        assert poster_receipt(conn, other, "default") == (
            f"no live run on {other}: the next run reads it in its context")
    finally:
        conn.close()


def test_cli_comment_tells_the_operator_which_run_reads_it(live_run, monkeypatch, capsys):
    import argparse

    from hermes_cli import kanban as kc
    from hermes_cli import kanban_db as kb

    tid, run_id = live_run
    monkeypatch.delenv("HERMES_KANBAN_TASK")
    monkeypatch.delenv("HERMES_KANBAN_RUN_ID")
    monkeypatch.setenv("HERMES_PROFILE", "default")
    (kb.operator_token_path().parent).mkdir(parents=True, exist_ok=True)
    kb.operator_token_path().write_text("tok\n", encoding="utf-8")
    monkeypatch.setenv(kb.OPERATOR_TOKEN_ENV, "tok")
    top = argparse.ArgumentParser(prog="hermes")
    kc.build_parser(top.add_subparsers(dest="command"))
    args = top.parse_args(["kanban", "comment", tid, "--author", "default", "one more ask"])
    assert kc.kanban_command(args) == 0
    assert f"run {run_id} is live on {tid}: it reads this comment before it can hand back" in capsys.readouterr().out
