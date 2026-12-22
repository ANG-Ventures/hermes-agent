"""Fork canary K11: a Linear board without credentials is refused by name, and nothing on it changes.

The Linear verbs name the two missing variables through ``kanban_mirror_sender`` (the backend ships off, so this
refusal is what an operator meets first). Two consumers: ``_linear_sync_run`` (``linear-sync``) and
``_linear_bound`` (``linear-release``, ``linear-unenrol``).

RED: drop the ``kanban_mirror_sender`` import from either function: the command dies with a NameError.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_capture as cap
from hermes_cli import kanban_linear_out as lo

MISSING = "missing KANBAN_MIRROR_CLIENT_ID / KANBAN_MIRROR_CLIENT_SECRET"


@pytest.fixture
def enrolled_card(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    for key in [k for k in os.environ if k.startswith(("HERMES_KANBAN", "KANBAN_MIRROR"))]:
        monkeypatch.delenv(key)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    (home / "config.yaml").write_text(
        "kanban:\n  backend:\n    boards:\n      default: linear\n  linear:\n    boards:\n      default:\n"
        "        namespace: canary-ns\n        team_id: team\n        workspace_id: org\n", encoding="utf-8")
    kb.init_db()
    with kb.connect_closing(board="default") as conn:
        card = kb.create_task(conn, title="alpha card", body="synthetic note")
        lo.enroll(conn, "canary-ns", board="default")
    return card


def _kanban(*argv: str) -> int:
    top = argparse.ArgumentParser(prog="hermes", add_help=False)
    parser = kc.build_parser(top.add_subparsers(dest="_top"))
    return kc.kanban_command(parser.parse_args(["--board", "default", *argv]))


@pytest.mark.parametrize("argv", [
    ["linear-sync"],
    ["linear-release", "CARD", "--stands", "agent"],
    ["linear-unenrol"],
], ids=lambda a: a[0])
def test_missing_credentials_are_named_and_nothing_changes(enrolled_card, capsys, argv):
    argv = [enrolled_card if a == "CARD" else a for a in argv]
    assert _kanban(*argv) == 2
    err = capsys.readouterr().err
    assert "refused" in err and MISSING in err, err
    with kb.connect_closing(board="default") as conn:
        assert cap.enrollment(conn) is not None
        assert lo.card_state(conn, enrolled_card) == lo.PENDING
