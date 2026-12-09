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


# --- t_043d310e follow-ups ---------------------------------------------------

CHAN_A, CHAN_B = "111111111111111111", "222222222222222222"


def _numeric_chats(monkeypatch, foreign_home: str = ORCH_SID) -> None:
    """Caller A sits in Discord channel CHAN_A; home B's session lives in CHAN_B."""
    from hermes_state import SessionDB

    db = SessionDB()
    try:
        db.create_session(session_id=foreign_home + "_b", source="discord", origin_json=json.dumps({
            "platform": "discord", "chat_id": CHAN_B, "chat_type": "group",
            "user_id": "u1", "scope_id": "g1"}))
        store = Path(db.db_path)
    finally:
        db.close()
    from gateway import kanban_watchers_home as kwh

    monkeypatch.setattr(kwh, "_state_db_paths", lambda root: [store])
    monkeypatch.setenv("HERMES_SESSION_CHAT_ID", CHAN_A)
    monkeypatch.setenv("HERMES_SESSION_CHAT_NAME", "caller-chat")


def _page_target(tid: str, block: bool = True):
    """The (channel) the needs-input pager would post to for ``tid``."""
    from gateway.kanban_watchers_home import session_home_target

    with kb.connect_closing() as conn:
        if block:
            assert kb.block_task(conn, tid, reason="need a ruling", kind="needs_input")
        [item] = [c for c in kb.needs_input_page_candidates(conn) if c["task_id"] == tid]
    if item["channel"] is not None:
        return item["channel"]
    target = session_home_target(item["session_id"])
    return target[0] if target else None


def test_explicit_foreign_home_pages_the_home_chat_not_the_caller(kanban_home, monkeypatch, capsys):
    # Prism d3a9607b409c (hermes-agent#787): the origin line paired A's chat with B's session.
    home_b = ORCH_SID + "_b"
    _numeric_chats(monkeypatch)
    rc, out = _cli(f"--board default create card --assignee w --priority 100 --session {home_b}",
                   capsys)
    assert rc == 0, out
    tid = _tid(out)
    with kb.connect_closing() as conn:
        body = kb.get_task(conn, tid).body
    assert CHAN_A not in body, body
    assert body.startswith(f"origin: home session · session {home_b} · set by session {CALLER_SID}"), body
    assert CHAN_B not in body, body
    assert _page_target(tid) == CHAN_B


def test_own_home_keeps_the_caller_chat_on_the_origin_line(kanban_home, monkeypatch, capsys):
    _numeric_chats(monkeypatch)
    rc, out = _cli(f"--board default create card --assignee w --priority 100 --session {CALLER_SID}",
                   capsys)
    assert rc == 0, out
    tid = _tid(out)
    with kb.connect_closing() as conn:
        assert f"({CHAN_A}) · session {CALLER_SID}" in kb.get_task(conn, tid).body
    assert _page_target(tid) == CHAN_A


def test_idempotent_recreate_returns_the_existing_card_after_a_setting(kanban_home, capsys):
    argv = "--board default create card --assignee w --idempotency-key t043-k1"
    rc, out = _cli(argv, capsys)
    assert rc == 0, out
    first = _tid(out)
    _set()
    rc, out = _cli(argv, capsys)
    assert "has an orchestrator" not in out, out
    assert rc == 0 and first in out, out
    assert _count() == 1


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


def test_set_refuses_a_target_in_the_same_lineage(kanban_home, capsys, monkeypatch):
    a, b = "20261208_000000_aaaa", "20261208_000001_bbbb"
    monkeypatch.setattr(kb, "home_ids", lambda sid, **kw: frozenset({a, b}) if sid in (a, b)
                        else frozenset({sid}))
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


# --- t_043d310e Prism round 1 ------------------------------------------------

def test_idempotent_retry_subscribes_nobody_to_the_existing_card(kanban_home, capsys):
    # Prism 82b03cbafc08: the reused B-owned card must not gain a subscription for A.
    argv = f"--board default create card --assignee w --idempotency-key t043-k2"
    rc, out = _cli(argv + f" --session {ORCH_SID}", capsys)
    assert rc == 0, out
    first = _tid(out)
    assert _chats(first) == ["chat-orch"]
    _set()
    rc, out = _cli(argv, capsys)
    assert rc == 0 and first in out, out
    assert _chats(first) == ["chat-orch"]


def test_foreign_home_page_sends_as_the_homes_bot(kanban_home, monkeypatch, capsys):
    # Prism 177b7e7d7798: a channel from the origin line kept profile "default".
    from gateway import kanban_watchers as kw
    from gateway import kanban_watchers_home as kwh

    home_b = ORCH_SID + "_b"
    _numeric_chats(monkeypatch)
    rc, out = _cli(f"--board default create card --assignee w --priority 100 --session {home_b}", capsys)
    assert rc == 0, out
    tid = _tid(out)
    real = kwh.session_home_target
    monkeypatch.setattr(kwh, "session_home_target",
                        lambda sid, root=None: (real(sid, root)[0], "receiving_bot") if real(sid, root) else None)
    sent = []
    monkeypatch.setattr(kw, "_alert_notify_script", lambda: Path("/nonexistent/notify.py"))
    monkeypatch.setattr(kw, "_notify_send", lambda script, msg, extra, profile="default", producer=None:
                        sent.append((extra, profile)) or True)
    with kb.connect_closing() as conn:
        assert kb.block_task(conn, tid, reason="need a ruling", kind="needs_input")
        [item] = [c for c in kb.needs_input_page_candidates(conn) if c["task_id"] == tid]
    assert item["channel"] is None
    assert kw._send_needs_input_page("default", item)
    assert sent == [(["--target", CHAN_B], "receiving_bot")], sent


def test_slash_create_below_floor_pages_the_foreign_home(kanban_home, monkeypatch):
    # Prism 4f7110f039a6: a slash create binds no ambient session; the card still pages B.
    home_b = ORCH_SID + "_b"
    _numeric_chats(monkeypatch)
    for var in ("HERMES_SESSION_ID", "HERMES_SESSION_PLATFORM", "HERMES_SESSION_CHAT_ID",
                "HERMES_SESSION_CHAT_NAME", "HERMES_SESSION_CHAT_TYPE", "HERMES_SESSION_USER_ID"):
        monkeypatch.delenv(var, raising=False)
    out = kc.run_slash(f"--board default create card --assignee w --priority 50 --session {home_b}",
                       session_id=CALLER_SID, chat_admin=False)
    tid = _tid(out)
    with kb.connect_closing() as conn:
        assert kb.get_task(conn, tid).body.startswith(f"origin: home session · session {home_b}"), out
        assert kb.block_task(conn, tid, reason="need a ruling", kind="needs_input")
        [item] = [c for c in kb.needs_input_page_candidates(conn) if c["task_id"] == tid]
    assert item["channel"] is None
    assert _page_target(tid, block=False) == CHAN_B


# --- t_043d310e Prism round 2 ------------------------------------------------

def test_tool_idempotent_retry_subscribes_nobody(kanban_home, monkeypatch, capsys):
    # Prism 9c5b923d6e77: kanban_create with the same key returns B's card and adds no subscriber.
    rc, out = _cli(f"--board default create card --assignee w --idempotency-key t043-k3 "
                   f"--session {ORCH_SID}", capsys)
    first = _tid(out)
    before = _chats(first)
    _set()
    monkeypatch.setattr("tools.kanban_tools._current_session_id", lambda: CALLER_SID)
    res = _tool(monkeypatch, idempotency_key="t043-k3")
    assert res.get("task_id") == first, res
    assert res.get("subscribed") is False, res
    assert _chats(first) == before


def test_cli_idempotent_hit_says_so_after_the_created_line(kanban_home, capsys):
    argv = "--board default create card --assignee w --idempotency-key t043-k4"
    rc, out = _cli(argv, capsys)
    assert kc.IDEMPOTENT_HIT_PREFIX not in out, out
    first = _tid(out)
    rc, out = _cli(argv, capsys)
    assert rc == 0 and _tid(out) == first, out
    assert f"{kc.IDEMPOTENT_HIT_PREFIX} {first}:" in out, out


# --- t_043d310e operator ruling r1 (Prism f7c28a41d409) ----------------------

def test_rehomed_foreign_home_card_pages_its_new_home(kanban_home, monkeypatch, capsys):
    # The origin line must not carry the home's chat as a literal: after a rehome the
    # page goes to the NEW home's chat, never the old one.
    from gateway import kanban_watchers as kw
    from hermes_state import SessionDB

    home_b, home_c, chan_c = ORCH_SID + "_b", ORCH_SID + "_c", "333333333333333333"
    _numeric_chats(monkeypatch)
    db = SessionDB()
    try:
        db.create_session(session_id=home_c, source="discord", origin_json=json.dumps({
            "platform": "discord", "chat_id": chan_c, "chat_type": "group",
            "user_id": "u1", "scope_id": "g1"}))
    finally:
        db.close()
    monkeypatch.delenv("HERMES_SESSION_CHAT_ID", raising=False)
    monkeypatch.delenv("HERMES_SESSION_CHAT_NAME", raising=False)
    rc, out = _cli(f"--board default create card --assignee w --session {home_b}", capsys)
    assert rc == 0, out
    tid = _tid(out)
    with kb.connect_closing() as conn:
        assert kb.set_task_session(conn, tid, home_c)
        assert kb.block_task(conn, tid, reason="need a ruling", kind="needs_input")
        [item] = [c for c in kb.needs_input_page_candidates(conn) if c["task_id"] == tid]
    sent = []
    monkeypatch.setattr(kw, "_alert_notify_script", lambda: Path("/nonexistent/notify.py"))
    monkeypatch.setattr(kw, "_notify_send", lambda script, msg, extra, profile="default", producer=None:
                        sent.append(extra) or True)
    assert kw._send_needs_input_page("default", item)
    assert sent == [["--target", chan_c]], sent
