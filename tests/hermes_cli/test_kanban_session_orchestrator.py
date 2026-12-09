"""Per-session orchestrator setting (t_eb93a88d): a create from a session that has
``<kanban_home>/state/session-orchestrator/<sid>`` and names NO home is REFUSED
(nothing created). An explicit home behaves as before. No setting = unchanged.
Never remapped (hermes-agent#787 was closed for remapping)."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_notify as kbn

CALLER_SID = "20261018_220948_caller"
ORCH_SID = "20260927_135034_orch"


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for var in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_HOME"):
        monkeypatch.delenv(var, raising=False)
    from gateway.session_context import reset_session_vars

    reset_session_vars()
    kb.init_db()
    (home / "config.yaml").write_text("kanban:\n  cli_auto_subscribe: true\n")
    from hermes_state import SessionDB

    db = SessionDB()
    try:
        for sid, chat in ((CALLER_SID, "chat-caller"), (ORCH_SID, "chat-orch")):
            db.create_session(session_id=sid, source="discord", origin_json=json.dumps({
                "platform": "discord", "chat_id": chat, "chat_type": "group",
                "user_id": "u1", "scope_id": "g1"}))
    finally:
        db.close()
    monkeypatch.setenv("HERMES_SESSION_ID", CALLER_SID)
    monkeypatch.setenv("HERMES_SESSION_PLATFORM", "discord")
    monkeypatch.setenv("HERMES_SESSION_CHAT_ID", "chat-caller")
    monkeypatch.setenv("HERMES_SESSION_CHAT_TYPE", "group")
    monkeypatch.setenv("HERMES_SESSION_USER_ID", "u1")
    return home


def _set(sid: str = CALLER_SID, orch: str = ORCH_SID) -> Path:
    d = kb.session_orchestrator_dir()
    d.mkdir(parents=True, exist_ok=True)
    p = d / sid
    p.write_text(orch + "\n", encoding="utf-8")
    return p


def _count() -> int:
    with kb.connect_closing() as conn:
        return conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]


def _home(tid: str) -> str:
    with kb.connect_closing() as conn:
        return kb.get_task(conn, tid).session_id


def _chats(tid: str) -> list[str]:
    with kb.connect_closing() as conn:
        return sorted(s["chat_id"] for s in kbn.list_notify_subs(conn, tid))


def _cli(argv: str, capsys) -> tuple[int, str]:
    import argparse

    root = argparse.ArgumentParser()
    kc.build_parser(root.add_subparsers(dest="command"))
    rc = kc.kanban_command(root.parse_args(["kanban", *argv.split()]))
    out = capsys.readouterr()
    return rc, out.out + out.err


def _tid(out: str) -> str:
    m = re.search(r"Created\s+(t_[0-9a-f]+)\b", out)
    assert m, out
    return m.group(1)


def _tool(monkeypatch, **extra) -> dict:
    from tools import kanban_tools as kt

    monkeypatch.setattr(kt, "_is_dispatcher_owned_worker", lambda: False)
    monkeypatch.setattr(kt, "_persisted_session_id", lambda v: v or None)
    return json.loads(kt._handle_create(
        {"board": "default", "title": "tool card", "assignee": "peer", **extra}))


# --- CLI ---------------------------------------------------------------------

def test_cli_create_with_setting_and_no_home_is_refused_and_creates_nothing(kanban_home, capsys):
    _set()
    rc, out = _cli("--board default create card --assignee worker1", capsys)
    assert rc != 0
    assert (f"this session has an orchestrator ({ORCH_SID}): pass --session {ORCH_SID}, "
            f"or --session {CALLER_SID} to keep it here") in out
    assert _count() == 0


def test_cli_create_with_session_orchestrator_homes_there_and_subscribes_it(kanban_home, capsys):
    _set()
    rc, out = _cli(f"--board default create card --assignee worker1 --session {ORCH_SID}", capsys)
    assert rc == 0, out
    tid = _tid(out)
    assert _home(tid) == ORCH_SID
    assert _chats(tid) == ["chat-orch"]  # the explicit-foreign-home path, as today


def test_cli_create_with_session_self_stays_here(kanban_home, capsys):
    _set()
    rc, out = _cli(f"--board default create card --assignee worker1 --session {CALLER_SID}", capsys)
    assert rc == 0, out
    tid = _tid(out)
    assert _home(tid) == CALLER_SID
    assert _chats(tid) == ["chat-caller"]


def test_cli_create_with_home_operator_is_explicit(kanban_home, capsys):
    _set()
    rc, out = _cli("--board default create card --assignee worker1 --home operator", capsys)
    assert rc == 0, out
    assert _home(_tid(out)) == kb.OPERATOR_HOME_SESSION


def test_cli_create_without_setting_is_unchanged(kanban_home, capsys):
    rc, out = _cli("--board default create card --assignee worker1", capsys)
    assert rc == 0, out
    assert _home(_tid(out)) == CALLER_SID


def test_cli_child_inheriting_a_foreign_parent_home_is_explicit(kanban_home, capsys):
    with kb.connect_closing() as conn:
        parent = kb.create_task(conn, title="p", assignee="w", session_id=ORCH_SID,
                                session_explicit=True)
    _set()
    rc, out = _cli(f"--board default create c --assignee w --parent {parent} --home-with-parent",
                   capsys)
    assert rc == 0, out
    assert _home(_tid(out)) == ORCH_SID
    # Without --home-with-parent the CLI keeps the child in the caller's home: refused.
    rc, out = _cli(f"--board default create c2 --assignee w --parent {parent}", capsys)
    assert rc != 0 and "has an orchestrator" in out


# --- create tool -------------------------------------------------------------

def test_tool_create_with_setting_and_no_home_is_refused_and_creates_nothing(kanban_home, monkeypatch):
    _set()
    res = _tool(monkeypatch)
    assert not res.get("ok", False) and res.get("success") is not True, res
    assert f"this session has an orchestrator ({ORCH_SID})" in json.dumps(res)
    assert _count() == 0


def test_tool_create_with_session_orchestrator_homes_there_and_subscribes_it(kanban_home, monkeypatch):
    _set()
    res = _tool(monkeypatch, session_id=ORCH_SID)
    assert res["ok"], res
    assert _home(res["task_id"]) == ORCH_SID
    assert _chats(res["task_id"]) == ["chat-orch"]


def test_tool_create_with_session_self_stays_here(kanban_home, monkeypatch):
    _set()
    res = _tool(monkeypatch, session_id=CALLER_SID)
    assert res["ok"], res
    assert _home(res["task_id"]) == CALLER_SID


def test_tool_create_without_setting_is_unchanged(kanban_home, monkeypatch):
    res = _tool(monkeypatch)
    assert res["ok"], res
    assert _home(res["task_id"]) == CALLER_SID


def test_tool_child_of_a_homed_parent_inherits_and_is_not_refused(kanban_home, monkeypatch):
    with kb.connect_closing() as conn:
        parent = kb.create_task(conn, title="p", assignee="w", session_id=ORCH_SID,
                                session_explicit=True)
    _set()
    res = _tool(monkeypatch, parents=[parent])
    assert res["ok"], res
    assert _home(res["task_id"]) == ORCH_SID


# --- the setting -------------------------------------------------------------

def test_a_setting_file_with_a_bom_is_read(kanban_home):
    # Windows editors (Notepad) write a UTF-8 BOM; the read must strip it.
    _set().write_bytes(b"\xef\xbb\xbf" + ORCH_SID.encode("utf-8") + b"\r\n")
    assert kb.session_orchestrator(CALLER_SID) == ORCH_SID


@pytest.mark.parametrize("value", ["", "   \n", "a b", CALLER_SID])
def test_a_blank_multi_token_or_self_setting_is_ignored(kanban_home, value):
    _set(CALLER_SID, value)
    assert kb.session_orchestrator(CALLER_SID) is None


def test_a_setting_for_another_session_does_not_apply(kanban_home):
    _set("20261208_000000_other", ORCH_SID)
    assert kb.session_orchestrator(CALLER_SID) is None


def test_verb_set_show_clear(kanban_home, capsys):
    rc, out = _cli(f"session-orchestrator set {ORCH_SID}", capsys)
    assert rc == 0, out
    assert (kb.session_orchestrator_dir() / CALLER_SID).read_text(encoding="utf-8").strip() == ORCH_SID
    rc, out = _cli("session-orchestrator show", capsys)
    assert rc == 0 and f"orchestrator {ORCH_SID}" in out
    rc, out = _cli("session-orchestrator clear", capsys)
    assert rc == 0 and not (kb.session_orchestrator_dir() / CALLER_SID).exists()
    rc, out = _cli("session-orchestrator show", capsys)
    assert rc == 0 and "no orchestrator set" in out


def test_verb_set_for_a_named_session_and_self_refused(kanban_home, capsys):
    rc, out = _cli(f"session-orchestrator set {ORCH_SID} --session 20261208_000000_other", capsys)
    assert rc == 0 and kb.session_orchestrator("20261208_000000_other") == ORCH_SID
    rc, out = _cli(f"session-orchestrator set {CALLER_SID}", capsys)
    assert rc == 2
