"""Fork canary K03: kanban admission verbs an operator types (run resources, ASAP).

Upstream has neither verb's store. A merge that takes its side of ``kanban.py`` / ``kanban_db.py`` leaves the
commands accepted and doing nothing. The load-gate consumer of this feature is already covered by
``tests/hermes_cli/test_kanban_memory_guard_fwa.py``. RED-proven 2026-12-22 (card t_18be4f4b, lane 05).
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / ".hermes"
    root.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setenv("ALLOCATION_HOME", str(tmp_path / "fleet-root"))  # the door's state root
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for var in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID", "HERMES_KANBAN_OWNER_PID", "HERMES_SESSION_ID"):
        monkeypatch.delenv(var, raising=False)
    kb.init_db()
    return root


def _cli(*argv) -> int:
    """The shell path: the real parser, then the real verb dispatch."""
    top = argparse.ArgumentParser(prog="hermes")
    kc.build_parser(top.add_subparsers(dest="command"))
    return kc.kanban_command(top.parse_args(["kanban", "--board", "default", *argv]))


# Red if: _cmd_resource stops reaching kanban_resources (add records nothing, check reports a clean card).
def test_resource_verb_records_lists_and_holds_the_closeout(home, capsys):
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="drill", assignee="daedalus")
        assert kb.claim_task(conn, tid) is not None
    rig = ("--kind", "container", "--id", "rig-1", "--host", "local")
    assert _cli("resource", "add", tid, *rig) == 0
    assert "recorded container rig-1 on local" in capsys.readouterr().out
    assert _cli("resource", "check", tid) == 1
    assert "RESOURCES=open outstanding=1" in capsys.readouterr().out
    assert _cli("resource", "mark", tid, *rig, "--state", "stopped", "--reason", "by hand") == 0
    capsys.readouterr()
    assert _cli("resource", "check", tid) == 0
    assert "RESOURCES=ok outstanding=0" in capsys.readouterr().out
    assert _cli("resource", "list", tid, "--json") == 0
    (row,) = json.loads(capsys.readouterr().out)
    assert (row["id"], row["state"]) == ("rig-1", "stopped")


# Red if: SqliteRecordStore.set_asap stops reaching kanban_priority: the CLI still prints "ASAP on" but the
# card is not urgent, or a caller with no operator token is let through.
def test_edit_asap_marks_the_card_for_an_operator_only(home, monkeypatch, capsys):
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="urgent")

    def asap():
        with kb.connect_closing() as conn:
            return kb.get_task(conn, tid).asap

    monkeypatch.setenv("HERMES_PROFILE", "apollo")
    monkeypatch.delenv(kb.OPERATOR_TOKEN_ENV, raising=False)
    assert _cli("edit", tid, "--asap") == 1
    assert "operator-set only" in capsys.readouterr().err
    assert asap() is False

    kb.operator_token_path().parent.mkdir(parents=True, exist_ok=True)
    kb.operator_token_path().write_text("op\n", encoding="utf-8")
    monkeypatch.setenv(kb.OPERATOR_TOKEN_ENV, "op")
    assert _cli("edit", tid, "--asap") == 0
    assert asap() is True
    assert _cli("edit", tid, "--no-asap") == 0
    assert asap() is False
