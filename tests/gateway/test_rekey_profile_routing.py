"""In-memory routing rekey for `hermes profile rename`.

The routing index lives in ``SessionStore._entries`` and is written back periodically, so a durable
DB rewrite alone is clobbered — the live store must rekey its in-memory copy too. This is why a
renamed profile's old namespace kept resurfacing until the gateway restarted.
"""
from __future__ import annotations


def _make_store(tmp_path):
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    store = SessionStore(
        sessions_dir,
        GatewayConfig(sessions_dir=sessions_dir, write_sessions_json=False,
                      multiplex_profiles=True),
    )
    store._ensure_loaded()
    return store


def _entry(session_key, chat_id, profile):
    from gateway.session import SessionEntry, SessionSource, Platform
    from gateway.session_lifecycle import _now
    now = _now()
    return SessionEntry(
        session_key=session_key, session_id=f"sid-{chat_id}",
        platform=Platform.MATTERMOST, chat_type="dm", created_at=now, updated_at=now,
        origin=SessionSource(platform=Platform.MATTERMOST, chat_id=chat_id, profile=profile),
    )


def test_rekeys_old_namespace_and_origin_profile(tmp_path):
    store = _make_store(tmp_path)
    with store._lock:
        store._entries["agent:oldname:mattermost:dm:chatA"] = _entry(
            "agent:oldname:mattermost:dm:chatA", "chatA", "oldname")
        store._entries["agent:keepme:mattermost:dm:chatB"] = _entry(
            "agent:keepme:mattermost:dm:chatB", "chatB", "keepme")

    moved = store.rekey_profile_routing("oldname", "newname")
    assert moved == 1

    assert "agent:oldname:mattermost:dm:chatA" not in store._entries
    new_entry = store._entries["agent:newname:mattermost:dm:chatA"]
    assert new_entry.session_key == "agent:newname:mattermost:dm:chatA"
    assert new_entry.origin.profile == "newname"
    # Bystander namespace untouched.
    assert store._entries["agent:keepme:mattermost:dm:chatB"].origin.profile == "keepme"


def test_does_not_overwrite_existing_new_namespace_key(tmp_path):
    store = _make_store(tmp_path)
    with store._lock:
        store._entries["agent:oldname:mattermost:dm:chatA"] = _entry(
            "agent:oldname:mattermost:dm:chatA", "chatA", "oldname")
        # A collision on the target key (should not happen in practice) is left alone.
        store._entries["agent:newname:mattermost:dm:chatA"] = _entry(
            "agent:newname:mattermost:dm:chatA", "chatA", "newname")

    import pytest
    with pytest.raises(ValueError, match="routing collision"):
        store.rekey_profile_routing("oldname", "newname")
    assert "agent:oldname:mattermost:dm:chatA" in store._entries
    assert "agent:newname:mattermost:dm:chatA" in store._entries


def test_profile_named_main_uses_its_marked_namespace(tmp_path):
    store = _make_store(tmp_path)
    default_key, main_key = "agent:main:mattermost:dm:chatA", "agent:main~:mattermost:dm:chatB"
    with store._lock:
        store._entries[default_key] = _entry(default_key, "chatA", None)
        store._entries[main_key] = _entry(main_key, "chatB", "main")

    assert store.rekey_profile_routing("main", "x") == 1
    assert set(store._entries) == {default_key, "agent:x:mattermost:dm:chatB"}
    assert store.rekey_profile_routing("x", "main") == 1
    assert set(store._entries) == {default_key, main_key}


def test_default_profile_is_refused(tmp_path):
    import pytest
    store = _make_store(tmp_path)
    for old, new in (("default", "x"), ("x", "default")):
        with pytest.raises(ValueError, match="named profiles only"):
            store.rekey_profile_routing(old, new)


def test_rename_verb_on_a_cold_store_does_not_reimport_the_old_keys(tmp_path):
    """The verb rekeys the DB first; a store that loads only afterwards would import the old key
    again from the legacy sessions.json and refuse the rename as a collision."""
    from types import SimpleNamespace
    from gateway.config import GatewayConfig
    from gateway.run_profile_reconcile import migrate_profile_identity_verb
    from gateway.session import SessionStore

    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    config = GatewayConfig(sessions_dir=sessions_dir, write_sessions_json=True, multiplex_profiles=True)
    old_key = "agent:oldname:mattermost:dm:chatA"
    warm = SessionStore(sessions_dir, config)
    warm._ensure_loaded()
    with warm._lock:
        warm._entries[old_key] = _entry(old_key, "chatA", "oldname")
        warm._save()
    assert old_key in (sessions_dir / "sessions.json").read_text(encoding="utf-8")

    cold = SessionStore(sessions_dir, config)
    result = migrate_profile_identity_verb(SimpleNamespace(session_store=cold))(
        {"old": "oldname", "new": "newname"})

    assert result["ok"], result
    assert set(cold._entries) == {"agent:newname:mattermost:dm:chatA"}
