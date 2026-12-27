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


def _source_of_bot(profile, home):
    """A Discord source received by ``profile``'s bot, as the adapter's ``_canonicalize`` leaves it."""
    from gateway.config import Platform
    from gateway.session import SessionSource
    from gateway.session_identity import RoutingIdentity

    source = SessionSource(platform=Platform.DISCORD, chat_id="")
    source._identity = RoutingIdentity(
        transport_profile=profile, runtime_profile=profile, authorization_home=home, runtime_home=home)
    return source


@pytest.fixture
def two_profiles(tmp_path, monkeypatch):
    """A gateway launched from one profile; message 42 is in a thread session in the store of the other, ``work``."""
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
        seed_session(other, "thread", "discord")
        seed_messages(other, "thread", {"role": "user", "content": "hi", "platform_message_id": "42"})
    yield store, _source_of_bot("default", launch), _source_of_bot("work", work)
    store.close_all_db_handles()


def test_every_routed_profiles_store_is_asked(two_profiles, monkeypatch):
    """One gateway, two profiles: the message ran in the other profile's store. A deleted profile's leftover key does
    not make the question unanswerable; a store that cannot open does."""
    store, default_bot, work_bot = two_profiles
    knows = store.knows_platform_message_id_answerable
    store._entries.update(dict.fromkeys(("agent:work:discord:group:1", "agent:gone:discord:group:2")))
    assert knows("42") == (True, True)
    assert knows("43") == (True, False)
    # A profile only another bot routed to is not asked, so its store cannot stop this bot's sweep.
    store._entries["agent:work:discord:group:1"] = SimpleNamespace(transport_profile="work")
    assert knows("42", default_bot) == (True, False)
    assert knows("42", work_bot) == (True, True)
    monkeypatch.setattr(store, "_persistence_for_key", lambda _key: None)
    assert knows("42") == (False, False)


@pytest.mark.parametrize("routed_platform, known", [("discord", True), ("slack", False)])
def test_an_archived_answer_is_found_without_a_live_session(two_profiles, routed_platform, known):
    """Archiving a profile's last session removes its route from the index and keeps the rows. The bot's own profile
    is still asked, and so is a profile that this bot's configured routes lead to."""
    from gateway.profile_routing import ProfileRoute

    store, default_bot, work_bot = two_profiles
    assert store._entries == {}
    assert store.knows_platform_message_id_answerable("42", work_bot) == (True, True)
    store.config.profile_routes.append(ProfileRoute(name="r", platform=routed_platform, profile="work", chat_id="1"))
    assert store.knows_platform_message_id_answerable("42", default_bot) == (True, known)
