"""What is left of ``hermes kanban notify-repair`` and ``home-lint``: one flag each. The rest says what replaced it."""
import argparse
import json

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_notify as kbn


@pytest.fixture
def boards(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    for var in ("HERMES_KANBAN_DB", "HERMES_KANBAN_BOARD", "HERMES_KANBAN_HOME", "HERMES_KANBAN_TASK"):
        monkeypatch.delenv(var, raising=False)
    assert str(tmp_path) in str(kb.kanban_db_path())
    kb.init_db()
    kb.create_board("second")


def _cli(*argv):
    root = argparse.ArgumentParser(prog="hermes")
    kc.build_parser(root.add_subparsers(dest="command"))
    return kc.kanban_command(root.parse_args(["kanban", *argv]))


@pytest.mark.parametrize("argv, left", [
    (("notify-repair",), "notify-repair --dedupe"),
    (("notify-repair", "--dry-run", "--all-boards", "--json"), "notify-repair --dedupe"),
    (("notify-repair", "--apply"), "notify-repair --dedupe"),
    (("home-lint",), "home-lint --open-prs"),
    (("home-lint", "--json"), "home-lint --open-prs"),
    (("home-lint", "--backfill", "--dry-run"), "home-lint --open-prs"),
])
def test_a_removed_command_names_what_replaced_it(boards, capsys, argv, left):
    with kb.connect_closing() as conn:
        before = list(conn.iterdump())
    assert _cli(*argv) == 2
    out, err = capsys.readouterr()
    assert out == "" and len(err.splitlines()) == 1
    assert "was removed" in err and "backfill-homes" in err and "open cards only" in err and left in err
    with kb.connect_closing() as conn:
        assert list(conn.iterdump()) == before


def test_dedupe_report_of_every_board(boards, capsys):
    """The shape ``notify-sub-dedupe-weekly`` parses."""
    rows = []
    for board in ("default", "second"):
        with kb.connect_closing(board=board) as conn:
            tid = kb.create_task(conn, title=board, assignee="worker")
            for chat in ("100", "101"):
                kbn.add_notify_sub(conn, task_id=tid, platform="discord", chat_id=chat, chat_type="group", also=True)
        rows.append({"task_id": tid, "platform": "discord", "reason": "oldest",
                     "kept": {"platform": "discord", "chat_id": "100", "thread_id": ""},
                     "dropped": [{"platform": "discord", "chat_id": "101", "thread_id": ""}], "board": board})
    for want in (rows, []):   # the second run finds nothing left
        assert _cli("notify-repair", "--dedupe", "--apply", "--all-boards", "--json") == 0
        assert json.loads(capsys.readouterr().out) == {
            "apply": True, "cards": len(want), "dropped": len(want), "failed": [], "rows": want}


def test_dedupe_text_report_lists_every_card(boards, capsys):
    tids = []
    with kb.connect_closing() as conn:
        for title in ("first", "second"):
            tids.append(kb.create_task(conn, title=title, assignee="worker"))
            for chat in ("100", "101"):
                kbn.add_notify_sub(conn, task_id=tids[-1], platform="discord", chat_id=chat, chat_type="group", also=True)
    assert _cli("notify-repair", "--dedupe", "--board", "default") == 0
    out = capsys.readouterr().out
    assert "2 card(s)" in out
    assert [tid for tid in tids if f"  {tid}  keep discord:100" not in out] == []
