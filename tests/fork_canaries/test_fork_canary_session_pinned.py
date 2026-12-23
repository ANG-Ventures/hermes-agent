"""Fork canary: opening a chat says whether it is pinned on the server (audit S08).

Surfaces: ``tui_gateway/server.py::_session_info`` (upstream's file), the ``session.info`` payload every client
reads, and ``tui_gateway/methods_session.py::_session_row_summary``, the ``session.list`` rows. The live-session list (``_session_live_item``) is held by
``tests/tui_gateway/test_tui_gateway_server_prompt_submit.py::test_session_active_list_reports_live_sessions``; the platform and
channel name search by ``tests/persistence_sqlite/conversation_store/test_fork_store_verbs.py``.
"""

from __future__ import annotations

import types

from tests.tui_gateway.test_turn_system_context import _session
from tui_gateway import server
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_seed import seed_messages, seed_session


def test_session_info_says_the_session_is_pinned(tmp_path, monkeypatch):
    """RED-PROVABLE: drop the ``"pinned"`` key from ``_session_info``: a chat pinned on the server shows up
    unpinned in the client that opens it."""
    db = open_persistence(profile_scope(home=tmp_path))
    try:
        for key in ("kept", "plain"):
            seed_session(db, key, "desktop", pinned=key == "kept")
        monkeypatch.setattr(server, "_get_db", lambda: db)
        monkeypatch.setattr(server, "_load_cfg", lambda: {})
        agent = types.SimpleNamespace(model="m", provider="p", tools=[])
        info = {key: server._session_info(agent, _session(agent=agent, session_key=key, cwd=str(tmp_path)))
                for key in ("kept", "plain")}
    finally:
        db.close()
    assert info["kept"].get("pinned") is True and info["plain"].get("pinned") is False


def test_session_list_says_which_sessions_are_pinned(tmp_path, monkeypatch):
    """RED-PROVABLE: drop the ``"pinned"`` key from ``_session_row_summary``: the client's session list shows no
    pin at all."""
    db = open_persistence(profile_scope(home=tmp_path))
    try:
        for key in ("kept", "plain"):
            seed_session(db, key, "desktop", pinned=key == "kept")
            seed_messages(db, key, {"role": "user", "content": "hello"})
        monkeypatch.setattr(server, "_get_db", lambda: db)
        monkeypatch.setattr(server, "_load_cfg", lambda: {})
        answer = server._methods["session.list"]("r1", {})
    finally:
        db.close()
    rows = {row["id"]: row for row in answer["result"]["sessions"]}
    assert set(rows) == {"kept", "plain"}, answer
    assert rows["kept"].get("pinned") is True and rows["plain"].get("pinned") is False
