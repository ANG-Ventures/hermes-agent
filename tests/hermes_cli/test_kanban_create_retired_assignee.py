"""`kanban create` refuses an assignee whose profile is tombstoned (profiles/.deleted/<name>), t_beec8937.

A retired profile cannot be spawned, so a card assigned to it would sit in ready with no signal.
A live profile, an unknown name with no tombstone and a card with no assignee are unchanged."""
from __future__ import annotations

import argparse
from pathlib import Path

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    (home / "profiles" / "argus").mkdir(parents=True)
    (home / "profiles" / "argus" / "SOUL.md").write_text("x\n")
    (home / "profiles" / ".deleted").mkdir()
    (home / "profiles" / ".deleted" / "momus").write_text("retired 2026-12-19 t_beec8937\n")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _titles() -> set[str]:
    with kbc.connect_closing() as conn:
        return {t.title for t in kb.list_tasks(conn)}


def test_tombstoned_assignee_is_refused_with_the_reason(kanban_home):
    with kbc.connect_closing() as conn, pytest.raises(ValueError) as exc:
        kb.create_task(conn, title="for momus", assignee="momus", created_by="test")
    msg = str(exc.value)
    assert "'momus'" in msg and "retired 2026-12-19 t_beec8937" in msg and "hermes profile list" in msg
    assert "for momus" not in _titles()


def test_cli_create_to_tombstoned_assignee_exits_nonzero(kanban_home, capsys):
    root = argparse.ArgumentParser(prog="hermes")
    kc.build_parser(root.add_subparsers())
    args = root.parse_args(["kanban", "create", "cli momus", "--assignee", "momus", "--home", "operator"])
    assert kc._cmd_create(args) != 0
    assert "deleted/retired profile" in capsys.readouterr().err
    assert "cli momus" not in _titles()


@pytest.mark.parametrize("assignee", ["argus", "not-a-profile-yet", None])
def test_live_unknown_and_unassigned_are_unchanged(kanban_home, assignee):
    with kbc.connect_closing() as conn:
        kb.create_task(conn, title=f"card {assignee}", assignee=assignee, created_by="test")
    assert f"card {assignee}" in _titles()
