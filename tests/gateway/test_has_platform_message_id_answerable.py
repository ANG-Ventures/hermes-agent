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


def _adapter_of_bot(profile):
    """The Discord adapter of ``profile``'s bot in a multiplexed gateway launched from ``default``."""
    from gateway.config import Platform

    return SimpleNamespace(
        platform=Platform.DISCORD, _owner_profile=None if profile == "default" else profile,
        gateway_runner=SimpleNamespace(_primary_profile_name="default", _owning_profile=lambda *_args: (True, None)))


@pytest.fixture
def two_profiles(tmp_path, monkeypatch):
    """A gateway launched from one profile; ``work``'s store has a thread session that ``run_by`` names."""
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
    store._profile_home_cache["work"] = work
    with open_persistence(profile_scope(home=work)) as other:
        for message_id, bot in (("42", "work"), ("43", "default"), ("44", None)):
            seed_session(other, f"thread-{message_id}", "discord", transport_profile=bot)
            seed_messages(other, f"thread-{message_id}", {"role": "user", "content": "hi", "platform_message_id": message_id})
    yield store
    store.close_all_db_handles()


def test_every_store_this_bot_routed_to_is_asked(two_profiles, monkeypatch):
    """A deleted profile's leftover key does not make the question unanswerable; a store that cannot open does."""
    store, bot = two_profiles, _adapter_of_bot("default")
    knows = store.knows_platform_message_id_answerable
    assert knows("43", bot) == (True, False), "no session or route of this bot leads to the store"
    store._entries.update({key: SimpleNamespace(transport_profile="default")
                           for key in ("agent:work:discord:group:1", "agent:gone:discord:group:2")})
    assert [knows(id_, bot) for id_ in ("42", "43", "44")] == [(True, False), (True, True), (True, False)]
    monkeypatch.setattr(store, "_persistence_for_key", lambda _key: None)
    assert knows("43", bot) == (False, False)


@pytest.mark.parametrize("route, known", [
    ({"platform": "discord"}, True), ({"platform": "slack"}, False), ({"platform": "discord", "bot_profile": "x"}, False)])
def test_an_archived_answer_is_found_without_a_live_session(two_profiles, route, known):
    """Archiving a profile's last session removes its route from the index and keeps the rows. The bot's own profile
    is still asked, and so is a profile that this bot's configured routes lead to."""
    from gateway.profile_routing import ProfileRoute

    store = two_profiles
    assert store._entries == {}
    assert store.knows_platform_message_id_answerable("42", _adapter_of_bot("work")) == (True, True)
    store.config.profile_routes.append(ProfileRoute(name="r", profile="work", chat_id="1", **route))
    assert store.knows_platform_message_id_answerable("43", _adapter_of_bot("default")) == (True, known)


def test_an_adapter_of_no_known_bot_has_no_proof(two_profiles):
    store, stray = two_profiles, SimpleNamespace(gateway_runner=None)
    store._entries["agent:work:discord:group:1"] = SimpleNamespace(transport_profile="work")
    assert store.knows_platform_message_id_answerable("42", stray) == (True, False)
    store.config.multiplex_profiles = False  # one bot, and its store answers for it
    seed_session(store._persistence_for_key(None), "s", "discord")
    seed_messages(store._persistence_for_key(None), "s", {"role": "user", "content": "hi", "platform_message_id": "45"})
    assert store.knows_platform_message_id_answerable("45", stray) == (True, True)
