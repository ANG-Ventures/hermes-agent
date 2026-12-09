"""Per-session orchestrator setting (t_f71bd3fc): a create from a session that has
``<kanban_home>/state/session-orchestrator/<sid>`` is homed to the orchestrator
named in that file; an explicit session still wins; no file = unchanged."""

from __future__ import annotations

from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb

MAIN = "20261017_083333_mainmain"
ORCH = "20261206_185014_orchorch"
OTHER = "20261208_000000_otherses"


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for var in ("HERMES_KANBAN_TASK", "HERMES_SESSION_ID", "HERMES_PROFILE",
                "HERMES_PROFILE_NAME", "HERMES_KANBAN_HOME"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(kb, "home_ids", lambda sid, **_: frozenset({sid}) if sid else frozenset())
    kb.init_db()
    return home


def _set(sid: str, orch: str) -> Path:
    d = kb.session_orchestrator_dir()
    d.mkdir(parents=True, exist_ok=True)
    p = d / sid
    p.write_text(orch + "\n", encoding="utf-8")
    return p


def _home(conn, tid):
    return kb.get_task(conn, tid).session_id


def test_create_from_a_session_with_the_setting_homes_to_the_orchestrator(kanban_home):
    _set(MAIN, ORCH)
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="t", assignee="w", session_id=MAIN)
        assert _home(conn, tid) == ORCH


def test_a_setting_file_with_a_bom_still_homes_to_the_orchestrator(kanban_home):
    # Windows editors (Notepad) write a UTF-8 BOM; the read must strip it.
    _set(MAIN, ORCH).write_bytes(b"\xef\xbb\xbf" + ORCH.encode("utf-8") + b"\r\n")
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="t", assignee="w", session_id=MAIN)
        assert _home(conn, tid) == ORCH


def test_explicit_session_still_wins(kanban_home):
    _set(MAIN, ORCH)
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="t", assignee="w", session_id=MAIN, session_explicit=True)
        assert _home(conn, tid) == MAIN


def test_without_the_setting_behaviour_is_unchanged(kanban_home):
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="t", assignee="w", session_id=MAIN)
        assert _home(conn, tid) == MAIN


def test_a_setting_for_another_session_does_not_apply(kanban_home):
    _set(OTHER, ORCH)
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="t", assignee="w", session_id=MAIN)
        assert _home(conn, tid) == MAIN


def test_deleting_the_setting_is_the_undo(kanban_home):
    p = _set(MAIN, ORCH)
    p.unlink()
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="t", assignee="w", session_id=MAIN)
        assert _home(conn, tid) == MAIN


def test_any_id_of_the_session_lineage_matches(kanban_home, monkeypatch):
    rotated = "20261208_120000_mainrot2"
    monkeypatch.setattr(kb, "home_ids", lambda sid, **_: frozenset({MAIN, rotated}) if sid else frozenset())
    _set(MAIN, ORCH)
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="t", assignee="w", session_id=rotated)
        assert _home(conn, tid) == ORCH


def test_cli_child_of_a_main_homed_parent_goes_to_the_orchestrator(kanban_home):
    # `hermes kanban create` passes home_with_parent=False unless --home-with-parent is given
    with kb.connect_closing() as conn:
        parent = kb.create_task(conn, title="p", assignee="w", session_id=MAIN)
        _set(MAIN, ORCH)
        tid = kb.create_task(conn, title="c", assignee="w", session_id=MAIN, parents=(parent,),
                             home_with_parent=False)
        assert _home(conn, tid) == ORCH


@pytest.mark.parametrize("value", ["", "   \n", "a b", MAIN])
def test_a_blank_multi_token_or_self_setting_is_ignored(kanban_home, value):
    _set(MAIN, value)
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="t", assignee="w", session_id=MAIN)
        assert _home(conn, tid) == MAIN
