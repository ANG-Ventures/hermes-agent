"""complete_task asks hermes-home's close_receipts.py about a handback's follow-ups (t_f103998e).

The script is a stub in the test's hermes root here; its rule has its own tests in hermes-home.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from hermes_cli import kanban_close_receipts as receipts
from hermes_cli import kanban_db as kb

OPEN = "1 follow-up line(s) without a card or a reason:\n  fix a"
PR = "https://github.com/ANG-Ventures/hermes-home/pull/5"


@pytest.fixture
def board(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(kb, "configured_receipt_gate", lambda: False)
    kb.init_db()
    with kb.connect() as conn:
        yield conn


@pytest.fixture
def stub(board, tmp_path):
    """Install a script that records its call, prints ``out`` and exits ``rc``; -> the recorded (argv, handback)."""
    log = tmp_path / "calls.jsonl"

    def install(out, rc, switch="on"):
        root = tmp_path / "home"
        (root / "config").mkdir(exist_ok=True)
        (root / "config" / "landing-policy.json").write_text(json.dumps({"close_followups": switch}))
        script = root / "scripts" / "lib" / "close_receipts.py"
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text(
            "import json, sys\n"
            "a = sys.argv[1:]\n"
            "text = open(a[a.index('--handback-file') + 1]).read() if '--handback-file' in a else None\n"
            f"open({str(log)!r}, 'a').write(json.dumps([a, text]) + '\\n')\n"
            f"print({out!r})\n"
            f"sys.exit({rc})\n", encoding="utf-8")
        return lambda: [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []
    return install


def _card(conn, claim=True):
    tid = kb.create_task(conn, title="impl", assignee="daedalus")
    if claim:
        kb.claim_task(conn, tid)
    return tid


def _run(conn, tid):
    return kb.get_task(conn, tid).current_run_id


def _status(conn, tid):
    return tuple(conn.execute("SELECT status, assignee FROM tasks WHERE id=?", (tid,)).fetchone())


def _kinds(conn, tid):
    return [r["kind"] for r in conn.execute("SELECT kind FROM task_events WHERE task_id=? ORDER BY id", (tid,))]


def test_an_operator_close_is_refused_and_nothing_moves(board, stub):
    calls = stub(OPEN, 1)
    tid = _card(board, claim=False)
    with pytest.raises(receipts.CloseReceiptsError, match="fix a"):
        kb.complete_task(board, tid, summary="merged")
    assert _status(board, tid)[0] == "ready"
    assert receipts.BLOCKED in _kinds(board, tid) and "completed" not in _kinds(board, tid)
    argv, text = calls()[0]
    assert argv[argv.index("--card") + 1] == tid and text is None   # the rule reads the stored handback


def test_a_workers_open_follow_up_is_refused_in_his_run(board, stub):
    calls = stub(OPEN, 1)
    tid = _card(board)
    run = _run(board, tid)
    with pytest.raises(receipts.CloseReceiptsError, match="fix a"):
        kb.complete_task(board, tid, summary="Done.\nfollow-ups: fix a", result="r", expected_run_id=run)
    assert _status(board, tid) == ("running", "daedalus")
    assert calls()[0][1] == "Done.\nfollow-ups: fix a\n\nr"
    stub("", 0)
    assert kb.complete_task(board, tid, summary="Done.", expected_run_id=run)
    assert _status(board, tid) == ("done", "daedalus") and len(calls()) == 2


def test_the_tool_gives_a_worker_the_text(board, stub, monkeypatch):
    from tools import kanban_tools
    stub(OPEN, 1)
    tid = _card(board)
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(_run(board, tid)))
    out = json.loads(kanban_tools._handle_complete({"summary": "Done.\nfollow-ups: fix a"}))
    assert "fix a" in out["error"] and _status(board, tid)[0] == "running"


def test_an_open_pr_handback_is_asked_before_it_goes_to_review(board, stub, monkeypatch):
    from hermes_cli import kanban_open_pr
    monkeypatch.setattr(kanban_open_pr, "open_pr_refs", lambda *a, **kw: pytest.fail("asked GitHub first"))
    stub(OPEN, 1)
    tid = _card(board)
    with pytest.raises(receipts.CloseReceiptsError):
        kb.complete_task(board, tid, summary="Done.\nfollow-ups: fix a", metadata={"pr_url": PR},
                         expected_run_id=_run(board, tid))
    assert _status(board, tid)[0] == "running"


@pytest.mark.parametrize("out,rc", [("", 0), ("no board", 2), ("", 1)])
def test_a_pass_or_a_broken_script_closes(board, stub, out, rc):
    calls = stub(out, rc)
    tid = _card(board, claim=False)
    assert kb.complete_task(board, tid, summary="merged")
    assert _status(board, tid)[0] == "done" and len(calls()) == 1


def test_a_slow_or_missing_script_closes(board, stub, monkeypatch):
    stub(OPEN, 1)

    def slow(argv, timeout, env=None):
        raise receipts.subprocess.TimeoutExpired(argv, timeout)
    with monkeypatch.context() as patch:
        patch.setattr(receipts.shell_hook_spawner, "run", slow)
        assert kb.complete_task(board, _card(board, claim=False), summary="merged")
    (receipts.get_default_hermes_root() / "scripts" / "lib" / "close_receipts.py").unlink()
    assert kb.complete_task(board, _card(board, claim=False), summary="merged")


def test_a_superseded_close_and_the_off_switch_do_not_ask(board, stub):
    calls = stub(OPEN, 1)
    assert kb.complete_task(board, _card(board, claim=False), superseded_by="a" * 40)
    stub(OPEN, 1, switch="off")
    assert kb.complete_task(board, _card(board, claim=False), summary="merged")
    assert calls() == []


def test_the_cli_prints_the_refusal_and_exits_1(board, stub, capsys):
    import argparse

    from hermes_cli import kanban as cli
    stub(OPEN, 1)
    tid = _card(board, claim=False)
    board.commit()
    parser = argparse.ArgumentParser()
    cli.build_parser(parser.add_subparsers())
    rc = cli.kanban_command(parser.parse_args(["kanban", "complete", tid, "--summary", "merged"]))
    assert rc == 1 and f"cannot complete {tid}: 1 follow-up line(s)" in capsys.readouterr().err
