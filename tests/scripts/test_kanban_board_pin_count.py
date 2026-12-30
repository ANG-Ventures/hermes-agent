"""scripts/kanban_board_pin_count.py reads what a worker really prints in shadow (t_d1c65ac1)."""
from __future__ import annotations

import importlib.util
import os
import re
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "kanban_board_pin_count.py"


@pytest.fixture
def count(tmp_path, monkeypatch, capsys):
    spec = importlib.util.spec_from_file_location("kanban_board_pin_count", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text("records: {board_refs: shadow}\n")
    kb.init_db(board="default")
    kb.create_board("other")

    def run():
        code = mod.main(["--home", str(tmp_path)])
        return code, capsys.readouterr().out.splitlines()

    return run


def _worker(monkeypatch, capsys, name, *, board="default", claimed=None, moved_to=None, printed_at=None):
    """One run's log, written by the real run boundary, the real start check and, once the board's file was replaced
    by another's (``moved_to``), a real later open. A chat worker's log records go to its agent.log, not here."""
    from hermes_cli import kanban_board_ref as refs

    ref = refs.resolve(board)
    with monkeypatch.context() as env:
        env.delenv("HERMES_KANBAN_SANDBOX")  # kanban-sandbox: off — the pin under test, a board in tmp_path
        env.setenv("HERMES_KANBAN_DB", str(ref.db_path))
        env.setenv("HERMES_KANBAN_BOARD_ID", claimed or ref.board_id)
        assert refs.start_refusal() is None
        said = capsys.readouterr().err
        if printed_at:
            said = re.sub(r"shadow, [^)]+\)", f"shadow, {printed_at})", said)
        if moved_to:
            env.setenv("HERMES_KANBAN_DB", str(refs.resolve(moved_to).db_path))
            kb.connect().close()
            said += capsys.readouterr().err
    log = kb.worker_logs_dir(board=board) / name
    log.parent.mkdir(parents=True, exist_ok=True)
    kb._stamp_worker_log_run_boundary(log)
    with log.open("a") as out:
        out.write(said + "work\n")
    return log


def test_a_day_without_a_check_is_not_a_pass(count):
    assert count() == (1, ["checked 0 mismatches 0"])


def test_runs_of_every_board_are_counted_once_each(count, monkeypatch, capsys):
    log = _worker(monkeypatch, capsys, "t_1.log", printed_at="2020-01-01T00:00:00Z")   # an older run, same log
    _worker(monkeypatch, capsys, "t_1.log")
    _worker(monkeypatch, capsys, "t_1.log")
    _worker(monkeypatch, capsys, "t_2.log.1", board="other")
    with log.open("a") as out:      # a worker that shows the line in its own output
        out.write(f"  12: {log.read_text().splitlines()[-2]}\n")
    old = _worker(monkeypatch, capsys, "t_3.log")
    os.utime(old, (1, 1))
    assert count() == (0, ["checked 3 mismatches 0"])


def test_a_mismatch_is_counted_and_named(count, monkeypatch, capsys):
    _worker(monkeypatch, capsys, "t_1.log")
    log = _worker(monkeypatch, capsys, "t_2.log", board="other", claimed="brd_0123456789abcdef")
    code, lines = count()
    assert (code, lines[-1]) == (1, "checked 2 mismatches 1")
    assert len(lines) == 2 and lines[0].startswith(f"{log}: ") and "brd_0123456789abcdef" in lines[0]


@pytest.mark.parametrize("started,checked", [(None, 1), ("2020-01-01T00:00:00Z", 0)])
def test_a_mismatch_at_a_later_open_counts_at_its_own_time(count, monkeypatch, capsys, started, checked):
    _worker(monkeypatch, capsys, "t_1.log", moved_to="other", printed_at=started)
    code, lines = count()
    assert (code, lines[-1]) == (1, f"checked {checked} mismatches 1")


def test_an_old_mismatch_in_a_log_written_today_is_not_todays(count, monkeypatch, capsys):
    log = _worker(monkeypatch, capsys, "t_1.log", moved_to="other")
    log.write_text(re.sub(r"shadow, [^)]+\)", "shadow, 2020-01-01T00:00:00Z)", log.read_text()))
    _worker(monkeypatch, capsys, "t_1.log")
    assert count() == (0, ["checked 1 mismatches 0"])
