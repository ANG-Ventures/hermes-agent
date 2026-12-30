"""`kanban edit --body-file` — parity with create/comment (t_30b044af, papercut pc-7190480c).

A replacement body with backticks or ``$(...)`` otherwise has to cross the shell as
``--body "$(cat f)"``. ``--body-file PATH|-`` reads it from a file (``-`` = stdin) byte for byte.
"""

from __future__ import annotations

import argparse
import io
from pathlib import Path

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc

BODY = "run `make test` then $(cat /etc/hostname) and ${HOME}\n\"quoted\" 'single'\n--json\n"


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="PROBE", body="old body")
    return tid


def _edit(argv, monkeypatch=None, stdin=None):
    root = argparse.ArgumentParser(prog="hermes")
    kc.build_parser(root.add_subparsers())
    args = root.parse_args(["kanban", "edit", *argv])
    if stdin is not None:
        monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
    return kc._cmd_edit(args)


def _body(tid):
    with kbc.connect_closing() as conn:
        return kb.get_task(conn, tid).body


def test_edit_body_file_round_trips_byte_for_byte(kanban_home, tmp_path, capsys):
    f = tmp_path / "body.md"
    f.write_text(BODY, encoding="utf-8")
    assert _edit([kanban_home, "--body-file", str(f)]) == 0
    capsys.readouterr()
    assert _body(kanban_home) == BODY


def test_edit_body_file_dash_reads_stdin(kanban_home, monkeypatch, capsys):
    assert _edit([kanban_home, "--body-file", "-"], monkeypatch, stdin=BODY) == 0
    capsys.readouterr()
    assert _body(kanban_home) == BODY


def test_edit_body_and_body_file_are_exclusive(kanban_home, tmp_path, capsys):
    f = tmp_path / "body.md"
    f.write_text(BODY, encoding="utf-8")
    before = _body(kanban_home)
    assert _edit([kanban_home, "--body", "inline", "--body-file", str(f)]) == 2
    assert "mutually exclusive" in capsys.readouterr().err
    assert _body(kanban_home) == before


def test_edit_body_file_missing_path_refuses(kanban_home, tmp_path, capsys):
    before = _body(kanban_home)
    assert _edit([kanban_home, "--body-file", str(tmp_path / "nope.md")]) == 2
    assert "--body-file" in capsys.readouterr().err
    assert _body(kanban_home) == before


def test_slash_edit_body_file_dash_refuses_and_keeps_body(kanban_home, monkeypatch):
    # /kanban has no body stream: '-' would read the gateway's own stdin (EOF -> empty body).
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    before = _body(kanban_home)
    out = kc.run_slash(f"edit {kanban_home} --body-file -")
    assert "not available from /kanban" in out and "Edited" not in out
    assert _body(kanban_home) == before
