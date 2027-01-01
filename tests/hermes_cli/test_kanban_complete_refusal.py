"""complete_task refusals name the real reason (t_ef1ba08b).

A worker retrying a timed-out complete used to read "unknown id or terminal
state" for both an unknown id and a card that was already closed.
"""
from __future__ import annotations

import argparse
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb, kanban_pr_acceptance_store


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    """Isolated HERMES_HOME with an empty kanban DB."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def test_unknown_id(kanban_home):
    with kb.connect() as conn:
        assert kb.explain_complete_refusal(conn, "t_doesnotexist") == "unknown id"


def test_already_done_names_who_and_when(kanban_home):
    with kb.connect() as conn:
        t = kb.create_task(conn, title="x", assignee="daedalus")
        claimed = kb.claim_task(conn, t)
        assert claimed is not None
        assert kb.complete_task(conn, t, summary="done", metadata={"tests_run": 1},
                                expected_run_id=claimed.current_run_id)
        assert not kb.complete_task(conn, t, summary="again")
        msg = kb.explain_complete_refusal(conn, t)
    assert msg.startswith("already done by daedalus at 20"), msg
    assert "outcome completed" in msg
    assert "unknown id" not in msg


def test_stale_run_is_named(kanban_home):
    with kb.connect() as conn:
        t = kb.create_task(conn, title="x", assignee="daedalus")
        run_id = kb.claim_task(conn, t).current_run_id
        stale = run_id + 1000
        assert not kb.complete_task(conn, t, summary="s", expected_run_id=stale)
        msg = kb.explain_complete_refusal(conn, t, expected_run_id=stale)
    assert f"run {stale} is no longer the current run (current: {run_id})" in msg


def _in_review(conn):
    t = kb.create_task(conn, title="x", assignee="daedalus")
    run_id = kb.claim_task(conn, t).current_run_id
    assert kb.request_review(conn, t, summary="handed back", reviewer="human:apollo", expected_run_id=run_id)
    assert kb.get_task(conn, t).status == "review"
    return t


def _park(conn, t):
    assert kb.block_task(conn, t, reason="apply the ACL after it merges", kind="deferred", until=4102444800)
    assert kb.get_task(conn, t).status == "scheduled"


def test_expect_status_refuses_a_card_parked_before_or_during_the_close(kanban_home, monkeypatch):
    """t_b0fa780c: an automated closer read `review`; the operator parked the card before its write."""
    with kb.connect() as conn:
        t = _in_review(conn)
        _park(conn, t)
        assert not kb.complete_task(conn, t, summary="landed", scheduled_ok=True, expect_status="review")
        assert "status is 'scheduled'" in kb.explain_complete_refusal(conn, t)

        # Parked after the entry checks, before the write transaction.
        late = _in_review(conn)
        prepare = kanban_pr_acceptance_store.prepare_acceptance

        def parked_meanwhile(*args, **kwargs):
            _park(conn, late)
            return prepare(*args, **kwargs)

        monkeypatch.setattr(kanban_pr_acceptance_store, "prepare_acceptance", parked_meanwhile)
        assert not kb.complete_task(conn, late, summary="landed", scheduled_ok=True, expect_status="review")
        assert kb.get_task(conn, late).status == "scheduled"


def test_cli_expect_status_reaches_the_write(kanban_home, capsys):
    from hermes_cli import kanban as kcli

    def complete(t):
        parser = kcli.build_parser(argparse.ArgumentParser().add_subparsers(dest="_top"))
        return kcli.kanban_command(parser.parse_args(["complete", t, "--summary", "landed", "--expect-status", "review"]))

    with kb.connect() as conn:
        parked, waiting = _in_review(conn), _in_review(conn)
        _park(conn, parked)
    assert complete(parked) == 1
    assert "status is 'scheduled'" in capsys.readouterr().err
    assert complete(waiting) == 0
    with kb.connect() as conn:
        assert [kb.get_task(conn, t).status for t in (parked, waiting)] == ["scheduled", "done"]


def test_cli_expect_status_mismatch_is_named_when_nothing_changed(kanban_home, capsys):
    """t_7ccfade5: a closable card that simply is not in the expected status was called a concurrent change."""
    from hermes_cli import kanban as kcli

    with kb.connect() as conn:
        t = kb.create_task(conn, title="x", assignee="daedalus")
    parser = kcli.build_parser(argparse.ArgumentParser().add_subparsers(dest="_top"))
    assert kcli.kanban_command(parser.parse_args(["complete", t, "--summary", "s", "--expect-status", "review"])) == 1
    said = capsys.readouterr().err
    assert "status is 'ready', not the expected 'review'" in said
    assert "changed" not in said
