"""``hermes kanban complete --dry-run`` says what the close would do and writes nothing (t_9b1f298d).

An operator who passed ``--result probe`` only to read a card's refusal closed the card: its gates were already met.
"""
from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_open_pr as op
from hermes_cli import kanban_pr_freshness as fresh

PR = "https://github.com/ANG-Ventures/r/pull/5"


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / ".hermes"
    root.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for var in ("HERMES_KANBAN_TASK", "HERMES_CRON_JOB_ID", "HERMES_CRON_SCRIPT"):
        monkeypatch.delenv(var, raising=False)
    kb.init_db()
    return root


def card(**kw):
    with kb.connect_closing() as conn:
        return kb.create_task(conn, title="card", assignee="worker-a", **kw)


def complete(*argv):
    parser = kc.build_parser(argparse.ArgumentParser().add_subparsers(dest="_top"))
    return kc.kanban_command(parser.parse_args(["complete", *argv]))


def state(root):
    """Every row of the board, and every other file below the home with its content."""
    with kb.connect_closing() as conn:
        rows = list(conn.iterdump())
    return rows, {p: p.read_bytes() for p in root.rglob("*")
                  if p.is_file() and not p.name.startswith("kanban.db") and "logs" not in p.parts}


def git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), "-c", "user.name=T", "-c", "user.email=t@example.com", "-c",
                    "commit.gpgsign=false", *args], check=True, capture_output=True)


def test_a_completable_card_stays_as_it_was_and_then_really_closes(home, capsys):
    tid = card()
    before = state(home)
    assert complete(tid, "--result", "probe", "--dry-run") == 0
    assert f"OK: {tid} would be done" in capsys.readouterr().out
    assert state(home) == before
    with kb.connect_closing() as conn:
        task = kb.get_task(conn, tid)
    assert (task.status, task.result) == ("ready", None)
    assert complete(tid, "--result", "real") == 0
    with kb.connect_closing() as conn:
        assert kb.get_task(conn, tid).status == "done"


def test_every_refusal_is_printed_not_only_the_first(home, monkeypatch, capsys):
    monkeypatch.setattr(kc.kanban_close_receipts, "refusal", lambda tid, _author: f"cannot complete {tid}: follow-ups")
    monkeypatch.setattr(op, "_default_query", lambda: lambda _repo, _n: {"state": "CLOSED"})
    tid = card()
    args = (tid, "--metadata", json.dumps({"pr_url": PR, "changed_files": ["a.py"]}))
    before = state(home)
    assert complete(*args, "--dry-run") == 1
    said = capsys.readouterr()
    assert f"REFUSED: {tid}" in said.out
    for part in ("follow-ups", "ANG-Ventures/r#5", "survivor_unavailable", "no result or summary evidence"):
        assert part in said.err, said.err
    assert state(home) == before


def test_work_that_is_not_pushed_is_captured_only_by_the_real_close(home, tmp_path, capsys):
    ws = tmp_path / "ws"
    (ws / "repo").mkdir(parents=True)
    git(ws / "repo", "init", "-q")
    (ws / "repo" / "a.py").write_text("x = 1\n")
    git(ws / "repo", "add", "a.py")
    git(ws / "repo", "commit", "-q", "-m", "work")
    tid = card(workspace_kind="scratch", workspace_path=str(ws))
    before = state(home)
    assert complete(tid, "--summary", "s", "--dry-run") == 0, capsys.readouterr().err
    assert state(home) == before and (ws / "repo" / "a.py").exists()
    assert complete(tid, "--summary", "s") == 0
    assert [p.name for p in home.rglob("*.bundle")] == ["implementation-0.bundle"]


def test_an_open_pr_is_reported_and_github_is_only_read(home, monkeypatch, capsys):
    """The handoff would update the stale branch of this PR; a dry run may not."""
    calls = []

    class Gh:
        returncode, stderr = 0, ""

        def __init__(self, argv):
            calls.append(argv)
            self.stdout = json.dumps({"behind_by": 999} if "/compare/" in argv[2] else {
                "state": "open", "draft": False, "mergeable_state": "behind",
                "head": {"sha": "a" * 40, "ref": "b"}, "base": {"ref": "main"}})

    monkeypatch.setattr(op, "_default_query", lambda: lambda _repo, _n: {"state": "OPEN"})
    monkeypatch.setattr(fresh, "_default_gh", lambda: fresh.gh_api)
    real = subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda argv, *a, **k: Gh(argv) if argv[0] == "gh" else real(argv, *a, **k))
    tid = card()
    before = state(home)
    assert complete(tid, "--summary", "s", "--metadata", json.dumps({"pr_url": PR}), "--dry-run") == 0
    assert "would go to review, not done" in capsys.readouterr().out
    assert any("/compare/" in c[2] for c in calls) and not any("-X" in c for c in calls)
    assert state(home) == before


def test_a_done_card_and_an_open_parent_are_refused(home, capsys):
    parent = card()
    child = card(parents=[parent])
    assert complete(child, "--summary", "s", "--dry-run") == 1
    assert parent in capsys.readouterr().err
    assert complete(parent, "--summary", "s") == 0
    assert complete(parent, "--summary", "s", "--dry-run") == 1
    assert "already done" in capsys.readouterr().err


def test_an_unreachable_goal_judge_is_not_recorded(home, monkeypatch):
    from hermes_cli import goals

    def judge(**_kw):
        raise TimeoutError

    monkeypatch.setattr(goals, "goal_judge_available", lambda: True)
    monkeypatch.setattr(goals, "judge_goal", judge)
    tid = card(goal_mode=True)
    before = state(home)
    assert complete(tid, "--summary", "s", "--dry-run") == 0
    assert state(home) == before
    assert complete(tid, "--summary", "s") == 0
    assert any("judge_error" in row for row in state(home)[0])


def test_a_live_run_is_refused_without_touching_it(home, monkeypatch, capsys):
    tid = card()
    with kb.connect_closing() as conn:
        kb.claim_task(conn, tid)
    monkeypatch.setattr(kb, "_claim_is_live", lambda _row: True)
    before = state(home)
    assert complete(tid, "--summary", "s", "--dry-run") == 1
    assert "a live worker is running it" in capsys.readouterr().err
    assert state(home) == before


def test_help_documents_it(capsys):
    with pytest.raises(SystemExit):
        complete("-h")
    assert "--dry-run" in capsys.readouterr().out
