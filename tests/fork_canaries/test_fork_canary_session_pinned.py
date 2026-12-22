"""Fork canary: opening a chat says whether it is pinned on the server (audit S08).

Surface: ``tui_gateway/server.py::_session_info`` (upstream's file), the ``session.info`` payload every client
reads. The live-session list (``_session_live_item``) is held by
``tests/tui_gateway/test_tui_gateway_server.py::test_session_active_list_reports_live_sessions``; the platform and
channel name search by ``tests/test_hermes_state_core.py::TestSearchSessionsByTitle``.
"""

from __future__ import annotations

import types

from tests.tui_gateway.test_turn_system_context import _session
from tui_gateway import server
from hermes_state import SessionDB


def test_session_info_says_the_session_is_pinned(tmp_path, monkeypatch):
    """RED-PROVABLE: drop the ``"pinned"`` key from ``_session_info``: a chat pinned on the server shows up
    unpinned in the client that opens it."""
    db = SessionDB(db_path=tmp_path / "state.db")
    try:
        for key in ("kept", "plain"):
            db.create_session(session_id=key, source="desktop")
        db.set_session_pinned("kept", True)
        monkeypatch.setattr(server, "_get_db", lambda: db)
        monkeypatch.setattr(server, "_load_cfg", lambda: {})
        agent = types.SimpleNamespace(model="m", provider="p", tools=[])
        info = {key: server._session_info(agent, _session(agent=agent, session_key=key, cwd=str(tmp_path)))
                for key in ("kept", "plain")}
    finally:
        db.close()
    assert info["kept"].get("pinned") is True and info["plain"].get("pinned") is False
