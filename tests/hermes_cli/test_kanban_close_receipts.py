"""``hermes kanban complete`` by an operator asks hermes-home's close_receipts.py about the last handback (t_0dd59243).

The script is a stub in the test's hermes root; the rule has its own tests in hermes-home.
"""
from __future__ import annotations

import argparse
import json
import shlex
import tempfile
from pathlib import Path

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_close_receipts as receipts
from hermes_cli import kanban_db as kb

OPEN = "1 follow-up(s) of run 1 without a card or a reason\\n- fix a.py\\nCard or drop each one."
REFUSE = f"print('{OPEN}')"


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / ".hermes"
    (root / "scripts" / "lib").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for var in ("HERMES_KANBAN_TASK", "HERMES_CRON_JOB_ID", "HERMES_CRON_SCRIPT"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("KANBAN_LANDING_POLICY", str(root / "landing-policy.json"))
    monkeypatch.setattr(kc, "_profile_author", lambda: "default")
    switch(root, "on")
    kb.init_db()
    return root


def switch(root, value):
    (root / "landing-policy.json").write_text(json.dumps({"close_followups": value}))


def stub(root, code):
    """Install a script that records its arguments, then runs ``code``."""
    log = root / "calls.txt"
    (root / "scripts" / "lib" / "close_receipts.py").write_text(
        f"import sys, time\nopen({str(log)!r}, 'a').write(' '.join(sys.argv[1:]) + '\\n')\n{code}\n")
    return lambda: log.read_text().splitlines() if log.exists() else []


def close():
    """Complete a new card through the real verb; -> (card, rc, its status)."""
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="card", assignee="worker-a")
    parser = kc.build_parser(argparse.ArgumentParser().add_subparsers(dest="_top"))
    rc = kc.kanban_command(parser.parse_args(["complete", tid, "--summary", "merged"]))
    with kb.connect_closing() as conn:
        return tid, rc, kb.get_task(conn, tid).status


def test_an_operator_close_with_an_open_line_is_refused_and_told_how_to_answer(home, capsys):
    calls = stub(home, REFUSE)
    tid, rc, status = close()
    err = capsys.readouterr().err
    assert (rc, status) == (1, "ready")
    assert f"cannot complete {tid}: 1 follow-up(s)" in err and "\n- fix a.py\n" in err
    (argv,) = calls()
    assert argv == f"check --db {home / 'kanban.db'} {tid}"


def test_the_printed_answer_works_when_pasted(home, tmp_path, monkeypatch, capsys):
    """It names the caller, and stores whole a line that a shell would change: close_receipts.py matches it exactly."""
    line = """- `a.py` says "it's $HOME" and is_operator("user") is False"""
    stub(home, f"print({line!r})")
    (tmp_path / "a dir").mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "a dir"))
    tid = close()[0]
    err = capsys.readouterr().err
    assert 'copied whole from its "- "' in err
    pasted = shlex.split(err.strip().splitlines()[-1])
    assert pasted[:-1] == ["hermes", "kanban", "comment", tid, "--author", "default", "--body-file"]
    Path(pasted[-1]).write_text(f"{line} dropped -- not worth it\n", encoding="utf-8")
    top = argparse.ArgumentParser()
    kc.build_parser(top.add_subparsers(dest="_top"))
    assert kc.kanban_command(top.parse_args(pasted[1:])) == 0
    with kb.connect_closing() as conn:
        row = conn.execute("SELECT author, body FROM task_comments WHERE task_id = ?", (tid,)).fetchone()
    assert (row[0], row[1].strip()) == ("default", f"{line} dropped -- not worth it")


@pytest.mark.parametrize("code", ["pass", f"{REFUSE}; sys.exit(2)", "raise OSError('x')", "time.sleep(60)", None])
def test_no_open_line_or_a_missing_broken_or_slow_script_closes(home, code, monkeypatch):
    if code:
        stub(home, code)
    assert receipts.TIMEOUT_S == 2.0
    if code == "time.sleep(60)":
        monkeypatch.setattr(receipts, "TIMEOUT_S", 0.5)
    assert close()[1:] == (0, "done")


@pytest.mark.parametrize("who", ["off", "worker", "worker shell", "operator-profile worker shell", "cron", "unproven"])
def test_only_an_operator_is_asked_and_only_when_it_is_on(home, who, monkeypatch):
    calls = stub(home, REFUSE)
    if who == "off":
        switch(home, "off")
    elif who == "cron":
        monkeypatch.setenv("HERMES_CRON_JOB_ID", "c6c86efd0ac8")
    elif who == "operator-profile worker shell":   # env dropped; the ancestry still names the run (Prism a0af9b494e3a)
        monkeypatch.setattr("hermes_cli.kanban_identity.worker_ancestor_profile", lambda: "default")
    elif who != "worker":
        # what verified_profile_author gives a worker that dropped its env, and a caller with no operator proof
        author = "daedalus" if who == "worker shell" else "unverified:default"
        monkeypatch.setattr(kc, "_profile_author", lambda: author)
    if who == "worker":
        with kb.connect_closing() as conn:
            tid = kb.create_task(conn, title="card", assignee="default")
            monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
            assert receipts.refusal(tid, "default") is None
    else:
        assert close()[1:] == (0, "done")
    assert calls() == []
