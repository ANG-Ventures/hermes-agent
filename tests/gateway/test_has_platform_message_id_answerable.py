"""Phase 3 (drain-window recovery): the INV-9 answerability primitive.

Unit-proves SessionStore.has_platform_message_id_answerable returns the
tri-state (answered, present) — distinguishing "provably absent" from
"could not determine" — which the backfill relies on to fail toward no-dup.
"""
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tests.fixtures.storage_seed import seed_messages, seed_session


def _make_store(tmp_path, with_db=True):
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    from persistence_assembly import open_persistence, profile_scope

    config = GatewayConfig()
    with patch("gateway.session.SessionStore._ensure_loaded"):
        store = SessionStore(sessions_dir=tmp_path / "sessions", config=config)
    if with_db:
        store._db = open_persistence(profile_scope(home=tmp_path))
    else:
        store._db = None
    store._loaded = True
    return store


def test_answerable_present_true(tmp_path):
    store = _make_store(tmp_path)
    seed_session(store._db, "s1", "test")
    seed_messages(store._db, "s1", {"role": "user", "content": "hi", "platform_message_id": "42"})
    answered, present = store.has_platform_message_id_answerable("s1", "42")
    assert (answered, present) == (True, True)


def test_answerable_positively_absent(tmp_path):
    store = _make_store(tmp_path)
    seed_session(store._db, "s1", "test")
    answered, present = store.has_platform_message_id_answerable("s1", "does-not-exist")
    assert (answered, present) == (True, False), "a real DB miss must be answered=True, present=False"


def test_unanswerable_when_no_db(tmp_path):
    store = _make_store(tmp_path, with_db=False)
    answered, present = store.has_platform_message_id_answerable("s1", "42")
    assert (answered, present) == (False, False), "no DB ⇒ cannot answer"


def test_unanswerable_when_lookup_raises(tmp_path, monkeypatch):
    store = _make_store(tmp_path)

    def _boom(*a, **k):
        raise RuntimeError("db locked")
    monkeypatch.setattr(store._db.messages, "has_platform_message_id", _boom)

    answered, present = store.has_platform_message_id_answerable("s1", "42")
    assert (answered, present) == (False, False), "a raised lookup ⇒ cannot answer"


def test_plain_wrapper_still_collapses_to_false(tmp_path):
    """Regression: the existing plain has_platform_message_id keeps its
    fail-to-False behavior (the #47237 re-persist guard depends on it)."""
    store = _make_store(tmp_path, with_db=False)
    assert store.has_platform_message_id("s1", "42") is False


def test_every_routed_profiles_store_is_asked(tmp_path, monkeypatch):
    """One gateway, two profiles: the message ran in the other profile's store. A deleted profile's leftover key does
    not make the question unanswerable; a store that cannot open does."""
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    from persistence_assembly import open_persistence, profile_scope

    launch, work = tmp_path / "launch", tmp_path / "profiles" / "work"
    for home in (launch, work):
        home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(launch))
    with patch("gateway.session.SessionStore._ensure_loaded"):
        store = SessionStore(sessions_dir=launch / "sessions", config=GatewayConfig(multiplex_profiles=True))
    store._loaded = True
    store._entries.update(dict.fromkeys(("agent:work:discord:group:1", "agent:gone:discord:group:2")))
    store._profile_home_cache["work"] = work
    with open_persistence(profile_scope(home=work)) as other:
        seed_session(other, "thread", "discord")
        seed_messages(other, "thread", {"role": "user", "content": "hi", "platform_message_id": "42"})
    try:
        assert store.knows_platform_message_id_answerable("42") == (True, True)
        assert store.knows_platform_message_id_answerable("43") == (True, False)
        # A profile only another bot routed to is not asked, so its store cannot stop this bot's sweep.
        store._entries["agent:work:discord:group:1"] = SimpleNamespace(transport_profile="work")
        assert store.knows_platform_message_id_answerable("42", "default") == (True, False)
        assert store.knows_platform_message_id_answerable("42", "work") == (True, True)
        monkeypatch.setattr(store, "_persistence_for_key", lambda _key: None)
        assert store.knows_platform_message_id_answerable("42") == (False, False)
    finally:
        store.close_all_db_handles()
