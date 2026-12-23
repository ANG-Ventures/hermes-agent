"""Fork canary K13: one chat has one session route, in ``sessions.json`` too.

Kanban lifecycle lines and wakes find a card's home chat through the session routing index. When state.db is not
available ``sessions.json`` is the primary copy, and ``_save_sessions_json`` compares the new index with the file on
disk before it replaces it. Without that check a gateway whose memory is behind silently deletes the route another
process wrote for the same chat, and that chat's session (and every wake to it) forks.

RED: drop ``assert_unique_routing_entries`` from ``SessionPersistenceMixin._save_sessions_json``.
"""
from __future__ import annotations

import json

import pytest

from gateway.config import GatewayConfig, Platform
from gateway.routing_identity import SessionKeyConflict
from gateway.session import SessionSource, SessionStore

CHAT, OTHER, USER = "1553876718639390760", "1553876718639390999", "117431298246705156"


def _source(chat: str) -> SessionSource:
    return SessionSource(platform=Platform.DISCORD, chat_id=chat, chat_type="group", user_id=USER)


def _routes(path) -> dict:
    return {k: v for k, v in json.loads(path.read_text(encoding="utf-8")).items() if not k.startswith("_")}


def test_a_route_another_process_wrote_for_the_chat_is_not_overwritten(tmp_path):
    store = SessionStore(sessions_dir=tmp_path / "sessions", config=GatewayConfig())
    store._db = None  # state.db unavailable: sessions.json is the primary copy
    told: list = []
    store.on_session_key_conflict = told.append
    store.get_or_create_session(_source(OTHER))  # this gateway has loaded its index
    index = tmp_path / "sessions" / "sessions.json"

    # Another process adds the same chat under the older "channel" spelling of the key.
    (other_key, row), = _routes(index).items()
    foreign_key = other_key.replace(":group:", ":channel:").replace(OTHER, CHAT)
    foreign = {**row, "session_key": foreign_key, "session_id": "20261222_000000_foreign",
               "origin": {**row["origin"], "chat_id": CHAT, "chat_type": "channel"}}
    index.write_text(json.dumps({**_routes(index), foreign_key: foreign}), encoding="utf-8")

    with pytest.raises(SessionKeyConflict, match=f"session-key collision refused: discord {CHAT}"):
        store.get_or_create_session(_source(CHAT))

    assert _routes(index)[foreign_key]["session_id"] == "20261222_000000_foreign"
    assert [c.chat_id for c in told] == [CHAT], "nobody was told about the refused route"
