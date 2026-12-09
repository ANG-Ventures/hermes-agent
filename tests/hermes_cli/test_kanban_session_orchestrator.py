"""Per-session orchestrator setting (t_eb93a88d): a create from a session that has
``<kanban_home>/state/session-orchestrator/<sid>`` and names NO home is REFUSED
(nothing created). An explicit home behaves as before. No setting = unchanged.
Never remapped (hermes-agent#787 was closed for remapping)."""

from __future__ import annotations

import json
import os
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


# --- Prism round 1 at c154ee8e9e99 (ruling t_eb93a88d-r2) ----------------------

def test_cli_continues_inherits_the_source_home_and_is_not_refused(kanban_home, capsys):
    # Prism 3314292d2202: create_task turns --continues into the parent; the check sees it.
    with kb.connect_closing() as conn:
        src = kb.create_task(conn, title="src", assignee="w", session_id=CALLER_SID,
                             session_explicit=True)
        conn.execute("UPDATE tasks SET workspace_path=? WHERE id=?",
                     (str(kanban_home / "ws-src"), src))
    _set()
    rc, out = _cli(f"--board default create succ --assignee w --continues {src}", capsys)
    assert "has an orchestrator" not in out, out
    assert rc == 0 and _home(_tid(out)) == CALLER_SID, out


def test_tool_continues_is_judged_on_the_source(kanban_home, monkeypatch):
    with kb.connect_closing() as conn:
        src = kb.create_task(conn, title="src", assignee="w", session_id=ORCH_SID,
                             session_explicit=True)
        conn.execute("UPDATE tasks SET workspace_path=? WHERE id=?",
                     (str(kanban_home / "ws-src"), src))
        assert kb.orchestrator_create_refusal(conn, CALLER_SID, (src,)) is None
    _set()
    res = _tool(monkeypatch, continues=src)
    assert "has an orchestrator" not in json.dumps(res), res
    assert res["ok"] and _home(res["task_id"]) == ORCH_SID, res


def test_tool_unresolved_session_id_is_not_explicit(kanban_home, monkeypatch):
    # Prism e4bda5926881: a raw session_id the tool discarded is not a named home.
    from tools import kanban_tools as kt

    _set()
    monkeypatch.setattr(kt, "_is_dispatcher_owned_worker", lambda: False)
    monkeypatch.setattr(kt, "_persisted_session_id",
                        lambda v: None if v == "20261208_000000_ghost" else (v or None))
    res = json.loads(kt._handle_create({"board": "default", "title": "t", "assignee": "peer",
                                        "session_id": "20261208_000000_ghost"}))
    # t_043d310e item 4: the unresolvable home is named as exactly that.
    assert res["error"] == ("kanban_create: home 20261208_000000_ghost is not a session of this "
                            "profile: create it from the CLI with --session 20261208_000000_ghost"), res
    assert _count() == 0


@pytest.mark.parametrize("bad", ["..\\example.txt", "a\\b", "c:x", "../x", ".", ".."])
def test_verb_refuses_a_session_that_is_not_one_file_name(kanban_home, capsys, bad):
    # Prism c66081cc0e09: no separator of any platform, no drive colon.
    victim = kanban_home / "state" / "example.txt"
    victim.parent.mkdir(parents=True, exist_ok=True)
    victim.write_text("keep")
    kb.session_orchestrator_dir().mkdir(parents=True, exist_ok=True)
    for action in ("clear", f"set {ORCH_SID}"):
        rc, out = _cli(f"session-orchestrator {action} --session {bad}", capsys)
        assert rc == 2, (action, out)
    assert victim.read_text() == "keep"
    assert [p.name for p in kb.session_orchestrator_dir().iterdir()] == []


def test_verb_set_replaces_a_symlink_and_never_writes_through_it(kanban_home, capsys):
    # Prism b6ac9a269121.
    target = kanban_home / "victim.txt"
    target.write_text("keep")
    d = kb.session_orchestrator_dir()
    d.mkdir(parents=True, exist_ok=True)
    (d / CALLER_SID).symlink_to(target)
    rc, out = _cli(f"session-orchestrator set {ORCH_SID} --session {CALLER_SID}", capsys)
    assert rc == 0, out
    assert target.read_text() == "keep"
    assert not (d / CALLER_SID).is_symlink()
    assert kb.session_orchestrator(CALLER_SID) == ORCH_SID
    assert sorted(p.name for p in d.iterdir()) == [CALLER_SID]


def test_verb_clear_removes_the_setting_wherever_show_finds_it(kanban_home, capsys, monkeypatch):
    # Prism 11b38a6f4f46: A and B share a home lineage.
    a, b = "20261208_000000_aaaa", "20261208_000001_bbbb"
    monkeypatch.setattr(kb, "home_ids", lambda sid, **kw: frozenset({a, b}) if sid in (a, b)
                        else frozenset({sid}))
    rc, out = _cli(f"session-orchestrator set {ORCH_SID} --session {a}", capsys)
    assert rc == 0, out
    rc, out = _cli(f"session-orchestrator show --session {b}", capsys)
    assert f"orchestrator {ORCH_SID}" in out
    rc, out = _cli(f"session-orchestrator clear --session {b}", capsys)
    assert rc == 0 and "cleared" in out, out
    rc, out = _cli(f"session-orchestrator show --session {b}", capsys)
    assert "no orchestrator set" in out, out


def test_verb_set_never_removes_another_setting_named_like_its_temp_file(kanban_home, capsys):
    # Prism b6ac9a269121 (round 2): the staging file must be created exclusively, so a
    # setting whose name matches an old predictable temp name is left alone.
    other = f".{CALLER_SID}.{os.getpid()}.tmp"
    rc, out = _cli(f"session-orchestrator set {ORCH_SID} --session {other}", capsys)
    assert rc == 0, out
    rc, out = _cli(f"session-orchestrator set {ORCH_SID} --session {CALLER_SID}", capsys)
    assert rc == 0, out
    assert kb.session_orchestrator(other) == ORCH_SID
    assert kb.session_orchestrator(CALLER_SID) == ORCH_SID
    assert sorted(p.name for p in kb.session_orchestrator_dir().iterdir()) == sorted([other, CALLER_SID])


# --- t_7d0e9a8e (safe half of hermes-agent#800, card t_043d310e) -----------

def test_tool_refusal_names_the_session_id_parameter(kanban_home, monkeypatch):
    _set()
    res = _tool(monkeypatch)
    assert (f"pass session_id={ORCH_SID}, or session_id={CALLER_SID} to keep it here"
            in res["error"]), res
    assert "--session" not in res["error"], res


def _slash(rest: str, *, chat_admin) -> str:
    return kc.run_slash(rest, session_id=CALLER_SID, chat_admin=chat_admin)


def test_non_admin_chat_may_not_set_or_clear_another_sessions_setting(kanban_home):
    other = "20261208_000000_other"
    for verb in (f"set {ORCH_SID}", "clear"):
        out = _slash(f"session-orchestrator {verb} --session {other}", chat_admin=False)
        assert "refused" in out and "Nothing was changed" in out, out
    assert kb.session_orchestrator(other) is None
    # Its own session (by --session or by default) is allowed from the same chat.
    out = _slash(f"session-orchestrator set {ORCH_SID} --session {CALLER_SID}", chat_admin=False)
    assert kb.session_orchestrator(CALLER_SID) == ORCH_SID, out
    out = _slash("session-orchestrator clear", chat_admin=False)
    assert kb.session_orchestrator(CALLER_SID) is None, out
    # An admin chat may still name another session.
    out = _slash(f"session-orchestrator set {ORCH_SID} --session {other}", chat_admin=True)
    assert kb.session_orchestrator(other) == ORCH_SID, out


def test_refused_non_admin_clear_leaves_a_seeded_setting_intact(kanban_home):
    # Prism P2 1f054bf153f6: a refused clear must not remove an existing setting.
    other = "20261208_000000_other"
    _set(other, ORCH_SID)
    out = _slash(f"session-orchestrator clear --session {other}", chat_admin=False)
    assert "refused" in out and "Nothing was changed" in out, out
    assert kb.session_orchestrator(other) == ORCH_SID
    out = _slash(f"session-orchestrator set {CALLER_SID} --session {other}", chat_admin=False)
    assert "refused" in out, out
    assert kb.session_orchestrator(other) == ORCH_SID


def test_set_refuses_a_target_in_the_same_lineage(kanban_home, capsys):
    from hermes_state import SessionDB

    a, b, key = "20261208_000000_aaaa", "20261208_000001_bbbb", "agent:main:discord:group:k"
    db = SessionDB()
    try:
        db.create_session(a, "discord", session_key=key)
        db.create_session(b, "discord", session_key=key, parent_session_id=a)
    finally:
        db.close()
    rc, out = _cli(f"session-orchestrator set {b} --session {a}", capsys)
    assert rc == 2, out
    assert not (kb.session_orchestrator_dir() / a).exists()


def test_reader_skips_an_invalid_file_and_keeps_looking_through_the_lineage(kanban_home, monkeypatch):
    a, b = "20261208_000000_aaaa", "20261208_000001_bbbb"
    monkeypatch.setattr(kb, "home_ids", lambda sid, **kw: frozenset({a, b}) if sid in (a, b)
                        else frozenset({sid}))
    _set(a, "two tokens")
    _set(b, ORCH_SID)
    assert kb.session_orchestrator(a) == ORCH_SID


def test_set_reads_a_fresh_lineage_not_a_cached_one(kanban_home, capsys):
    # Prism P1 6693304bd9e9: a lineage cached before the session rotated must not let
    # `set <its new descendant>` overwrite a valid setting with a self-pointing one.
    from hermes_state import SessionDB

    a, b, key = "20261208_000000_aaaa", "20261208_000001_bbbb", "agent:main:discord:group:k"
    db = SessionDB()
    try:
        db.create_session(a, "discord", session_key=key)
    finally:
        db.close()
    kb.clear_home_ids_cache()
    assert kb.home_ids(a) == frozenset({a})  # cached before the rotation
    db = SessionDB()
    try:
        db.create_session(b, "discord", session_key=key, parent_session_id=a)
    finally:
        db.close()
    _set(a, ORCH_SID)
    rc, out = _cli(f"session-orchestrator set {b} --session {a}", capsys)
    assert rc == 2, out
    assert kb.session_orchestrator(a) == ORCH_SID


def test_set_refuses_when_the_lineage_read_fails(kanban_home, capsys, monkeypatch):
    # Prism P1 6693304bd9e9 (round 2): a failed lineage read must not count as "no lineage"
    # and let `set` replace a valid setting; refuse and leave the seeded setting intact.
    import sqlite3

    from hermes_state import SessionDB

    a, b, key = "20261208_000000_aaaa", "20261208_000001_bbbb", "agent:main:discord:group:k"
    db = SessionDB()
    try:
        db.create_session(a, "discord", session_key=key)
        db.create_session(b, "discord", session_key=key, parent_session_id=a)
    finally:
        db.close()
    _set(a, ORCH_SID)

    def _locked(*_a, **_k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(kb, "_home_lineage_query", _locked)
    kb.clear_home_ids_cache()
    rc, out = _cli(f"session-orchestrator set {b} --session {a}", capsys)
    assert rc == 2, out
    assert kb.session_orchestrator(a) == ORCH_SID


def test_set_refuses_when_the_store_cannot_be_stat_ed(kanban_home, capsys, monkeypatch):
    # Prism P1 6693304bd9e9 (round 3): Path.is_file() answers False on EACCES, which read
    # as "no store" and let `set` replace a valid setting. Only a missing file is absent.
    from hermes_state import SessionDB, _default_db_path

    a, b, key = "20261208_000000_aaaa", "20261208_000001_bbbb", "agent:main:discord:group:k"
    db = SessionDB()
    try:
        db.create_session(a, "discord", session_key=key)
        db.create_session(b, "discord", session_key=key, parent_session_id=a)
    finally:
        db.close()
    _set(a, ORCH_SID)

    store = str(Path(_default_db_path()))
    real_stat = os.stat

    def _denied(path, *args, **kwargs):
        # os.stat backs both Path.stat and Path.is_file / os.path.isfile.
        if os.fspath(path) == store:
            raise PermissionError(13, "Permission denied", store)
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", _denied)
    kb.clear_home_ids_cache()
    rc, out = _cli(f"session-orchestrator set {b} --session {a}", capsys)
    assert rc == 2, out
    monkeypatch.setattr(os, "stat", real_stat)
    assert kb.session_orchestrator(a) == ORCH_SID
