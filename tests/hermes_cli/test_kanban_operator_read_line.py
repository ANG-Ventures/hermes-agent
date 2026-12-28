"""``kanban create`` with the operator token and a worker assignee needs an operator-read line (t_c2f03490).

2026-12-05: three operator-minted worker cards (t_2a41afba, t_197c36cc, t_4db30a6a) lacked
``operator-read: required`` and their PRs merged on a derived approve before the operator read them.
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_operator_read as kor

TOKEN = "t0ken-for-tests"
REQUIRED = "Fix the thing.\noperator-read: required\n"
NOT_NEEDED = "Fix the thing.\noperator-read: not-needed -- docs typo, nothing to read\n"
NEITHER = "Fix the thing.\n"
BOTH = REQUIRED + "operator-read: not-needed -- no\n"

# hermes-home scripts/lib/operator_read.py FLAG, copied verbatim (hermes-home#16170 head 72a7ee9f, t_90d8166f):
# the marker the landing rule reads, anywhere in the body unless a backtick or quote sits directly before it.
LANDING_FLAG = re.compile(r"(?i)(?<![`'\"\u2018\u2019\u201c\u201d])operator-read:\s*required\b")


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "kanban.db"))
    for name in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID", "HERMES_KANBAN_OWNER_PID",
                 kb.CRON_JOB_ID_ENV, "HERMES_CRON_SCRIPT", kb.OPERATOR_TOKEN_ENV):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    return home


@pytest.fixture
def operator(board, monkeypatch):
    path = kb.operator_token_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(TOKEN, encoding="utf-8")
    monkeypatch.setenv(kb.OPERATOR_TOKEN_ENV, TOKEN)
    assert kb._operator_token_state() == "ok"
    return board


def _parse(*argv):
    root = argparse.ArgumentParser(prog="hermes")
    kc.build_parser(root.add_subparsers())
    return root.parse_args(["kanban", *argv])


def _create(body, assignee, *extra):
    return kc._cmd_create(_parse("create", "fix the thing", "--body", body, "--unhomed",
                                 "--assignee", assignee, *extra))


def _ids():
    with kbc.connect_closing() as conn:
        return [t.id for t in kb.list_tasks(conn)]


@pytest.mark.parametrize("body", [REQUIRED, NOT_NEEDED, "x\n- **operator-read: required**\n",
                                  "x\n- **operator-read: not-needed -- docs only**\n",
                                  "x\nsee operator-read: required mid-sentence\n",  # the landing rule reads it (t_90d8166f)
                                  "x\nHand back. operator-read: not-needed -- docs only\n"])
def test_operator_worker_create_with_one_line_is_accepted(operator, body):
    assert _create(body, "daedalus") == 0
    assert len(_ids()) == 1


@pytest.mark.parametrize("body,warned", [
    (REQUIRED, 1),
    ("operator-read: required --\nnext line\n", 1),  # no reason on the line: hermes-home reads it as the bare line
    ("operator-read: required -- live credentials\n", 0),  # t_4ebec70b: a reason holds the PR, whatever it changes
    ("operator-read: required \u2014 live credentials\n", 0),
    (NOT_NEEDED, 0),
])
def test_create_warns_once_that_a_line_without_a_reason_holds_only_kept_paths(operator, capsys, body, warned):
    """t_26322f3b: hermes-agent#1598 landed unread although its card carried the bare line."""
    assert _create(body, "daedalus") == 0
    lines = [ln for ln in capsys.readouterr().err.splitlines() if "kept-class" in ln]
    assert len(lines) == warned
    assert all("`operator-read: required -- <why>`" in ln for ln in lines)


@pytest.mark.parametrize("body,said", [
    (REQUIRED, 0),
    ("operator-read: required -- live credentials\n", 1),
    ("operator-read: required \u2014 live credentials\n", 1),
    (NOT_NEEDED, 0),
])
def test_create_says_once_that_a_line_with_a_reason_holds_every_pr(operator, capsys, body, said):
    """t_768e456e: hermes-home#20858 holds every PR of such a card the first time it is seen."""
    assert _create(body, "daedalus") == 0
    assert capsys.readouterr().err.count("held at first sight") == said


@pytest.mark.parametrize("body", [
    NEITHER,
    BOTH,
    "x\noperator-read: not-needed\n",          # a reason is required
    "x\noperator-read: not-needed --  \n",
    "x\n- **operator-read: not-needed --**\n",  # closing markup is not a reason (Prism 158547a3fd70)
    "x\noperator-read: not-needed -- _\n",
    "x\noperator-read: not-needed --`\n",
    "x\noperator-read: not-needed ---\n",
    "x\noperator-read: not-needed -- .\n",
    "x\noperator-read: not-needed -- <reason>\n",  # the refusal message's placeholder, pasted as is
    "x\nsee `operator-read: required` quoted\n",  # quoted: the landing rule does not read it either
    "x\nthe form is `operator-read: not-needed -- docs only`\n",  # a quoted example is not the declaration
])
def test_operator_worker_create_without_exactly_one_line_is_refused(operator, body, capsys):
    assert _create(body, "daedalus") == 2
    err = capsys.readouterr().err
    assert "operator-read: required" in err and "operator-read: not-needed -- <reason>" in err
    assert len(err.strip().splitlines()) == 1
    assert _ids() == []


def test_refusal_offers_the_three_forms_and_says_what_each_holds(operator, capsys):
    """t_88b0440b: the refusal offered only the bare line, which leaves a PR outside the kept paths unread."""
    assert _create(NEITHER, "daedalus") == 2
    err = capsys.readouterr().err
    offered = ["'operator-read: required -- <why>' (holds any PR of the card)",
               "'operator-read: required' (holds only a PR that changes a kept path, every PR while auto-approve is paused)",
               "'operator-read: not-needed -- <reason>' (adds no hold;"]
    assert [form for form in offered if form not in err] == []


def test_create_preflight_reports_the_operator_read_refusal(operator, capsys):
    """--why predicts the same refusal the real create gives (Prism b748f13994b2)."""
    assert _create(NEITHER, "daedalus", "--why") == 0
    out = capsys.readouterr().out
    assert "input: body: an operator-minted worker card needs exactly one of" in out
    assert "no refusal predicted" not in out
    assert _create(REQUIRED, "daedalus", "--why") == 0
    assert "no refusal predicted" in capsys.readouterr().out
    assert _ids() == []


@pytest.mark.parametrize("assignee", ["human", "human:apollo"])
def test_human_assignee_is_unaffected(operator, assignee):
    assert _create(NEITHER, assignee) == 0


def test_create_without_the_operator_token_is_unaffected(board):
    assert kb._operator_token_state() == "absent"
    assert _create(NEITHER, "daedalus") == 0


def test_worker_minted_create_is_unaffected(operator, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_deadbeef")
    assert kb.classify_create_origin() == kb.CREATE_ORIGIN_WORKER
    assert kor.refusal(NEITHER, "daedalus", "user") is None


def test_cron_minted_create_is_unaffected(operator, monkeypatch):
    monkeypatch.setenv(kb.CRON_JOB_ID_ENV, "abc123")
    assert kor.refusal(NEITHER, "daedalus", "user") is None


def test_machine_minter_with_the_token_is_unaffected(operator):
    """kanban-review-merge-pass / merge_policy / home-autocommit present the token and pass --created-by."""
    assert _create(NEITHER, "daedalus", "--created-by", "review-merge-pass") == 0


def test_not_needed_never_matches_the_landing_flag():
    assert LANDING_FLAG.search(REQUIRED)
    assert not LANDING_FLAG.search(NOT_NEEDED)
    assert kor.REQUIRED_RE.pattern == LANDING_FLAG.pattern


# t_f231642e: the case table of hermes-home scripts/tests/test_derived_approve.py (t_90d8166f, hermes-home#16170:
# MIDLINE_CARDS, the comma/dash/colon lines, and the not-needed/quoted lines). True = the derived approver holds the
# PR. The create-time check must read every row the same way, or the two disagree about one card body.
LANDING_CASES = [
    ("Hand back with the PR ready, not draft. operator-read: required (workflow file).", True),  # t_9ffc3c05
    ("Nothing else: no change to Linear, to the factory poller, or to existing cards. Hand back with the PR "
     "ready, not draft; the operator reads it before it lands (operator-read: required).", True),  # t_c341e866
    ("Not in this card: no hermes-home edit, no poller change, no deploy. Hand back with the PR ready. "
     "operator-read: required (workflow file and the agent's environment).", True),  # t_c32aa366
    ("Hand back with the PR ready, not draft, operator-read: required", True),
    ("Hand back with the PR ready - operator-read: required", True),
    ("Note: operator-read: required", True),
    ("Hand back with the PR ready, not draft. operator-read: not-needed -- operator's own one-file note", False),
    ("operator-read: not-needed -- tracking card, no code", False),
    ("also create one worker card with the finding's text and `operator-read: required` (one card per pull).", False),
    ('a card body line "operator-read: required", automatic (name the rule).', False),
    ("the card says \u201coperator-read: required\u201d in curly quotes", False),
    ("prose that says `operator-read: required` mid-line", False),
]


@pytest.mark.parametrize("line,held", LANDING_CASES)
def test_required_reads_the_body_as_the_landing_flag_does(line, held):
    body = "Repo: x\n" + line + "\n"
    assert bool(LANDING_FLAG.search(body)) is held
    assert bool(kor.REQUIRED_RE.search(body)) is held


@pytest.mark.parametrize("line,held", LANDING_CASES)
def test_operator_create_accepts_a_held_card_and_never_a_held_card_as_not_needed(operator, line, held):
    """Every held row is accepted as `required`; a not-needed row is accepted only where the approver holds nothing."""
    body = "Repo: x\n" + line + "\n"
    assert kor.refusal(body, "daedalus", "user") is None or not held
    if held:
        assert kor.refusal(body + "operator-read: not-needed -- docs only\n", "daedalus", "user")  # carries both
