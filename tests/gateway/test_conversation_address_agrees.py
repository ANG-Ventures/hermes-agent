"""The address the writer stores is the address the lookup asks for, for every key shape (t_0458b8aa).

The lookup reads the member from the sender, the writer from the saved key. Where the two part, the lookup misses the
chat's own row, or finds the row of another lane.
"""
from dataclasses import replace

import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.session import SessionSource, SessionStore
from tests.hermes_cli import kanban_records_board as rec
from hermes_cli import conversations as db, record_switch

D, T, S, W, M = Platform.DISCORD, Platform.TELEGRAM, Platform.SLACK, Platform.WHATSAPP, Platform.MATRIX


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = rec.isolate(tmp_path, monkeypatch)
    rec.switch(home, conversations="on", conversation_address="on")
    db.ensure()
    return home


def _store(home, *, group=True, thread=False, **extra) -> SessionStore:
    return SessionStore(home / "sessions", GatewayConfig(
        group_sessions_per_user=group, thread_sessions_per_user=thread,
        platforms={T: PlatformConfig(enabled=True, token="t", extra=extra)}))


def _asked(monkeypatch, store, source) -> db.Address:
    """What the lookup asks the store for when *source* arrives."""
    asked = []
    real = db.by_address
    with monkeypatch.context() as patch:
        patch.setattr(db, "by_address", lambda profile, address: asked.append(address) or real(profile, address))
        store._generate_session_key(source)
    return asked[-1]


SHAPES = {
    "dm": (SessionSource(M, "!r:x", user_id="@a:x"), {}),
    "dm in a thread": (SessionSource(T, "7", user_id="7", thread_id="101"), {}),
    "dm in a thread, threads shared": (SessionSource(T, "7", user_id="7", thread_id="101"), {"dm_threads": "shared"}),
    "group per member": (SessionSource(T, "-100", chat_type="group", user_id="1", user_id_alt="u1"), {}),
    "group shared": (SessionSource(T, "-100", chat_type="group", user_id="1"), {"group": False}),
    "group marked shared": (SessionSource(T, "-100", chat_type="group", user_id="1", shared_session=True), {}),
    "topic shared": (SessionSource(T, "-100", chat_type="group", user_id="1", thread_id="5"), {}),
    "topic per member": (SessionSource(T, "-100", chat_type="group", user_id="1", thread_id="5"), {"thread": True}),
    "discord channel": (SessionSource(D, "C", chat_type="group", user_id="1", scope_id="G"), {}),
    "discord thread shared": (SessionSource(D, "T", chat_type="thread", user_id="1", thread_id="T", scope_id="G"), {}),
    "discord thread per member": (
        SessionSource(D, "T", chat_type="thread", user_id="1", thread_id="T", scope_id="G"), {"thread": True}),
    "discord thread to be opened": (
        SessionSource(D, "C", chat_type="group", user_id="1", prospective_thread_id="T"), {"thread": True}),
    "slack channel": (SessionSource(S, "C1", chat_type="group", user_id="U1", scope_id="T01"), {}),
    "slack thread": (SessionSource(S, "C1", chat_type="group", user_id="U1", scope_id="T01", thread_id="17.1"), {}),
    "slack thread per member": (
        SessionSource(S, "C1", chat_type="group", user_id="U1", scope_id="T01", thread_id="17.1"), {"thread": True}),
    "slack dm": (SessionSource(S, "D1", user_id="U1", scope_id="T01"), {}),
    "whatsapp dm by alias": (SessionSource(W, "15551234567:3@s.whatsapp.net", user_id="15551234567@s.whatsapp.net"), {}),
    "whatsapp group member by alias": (
        SessionSource(W, "9@g.us", chat_type="group", user_id="15551234567:3@s.whatsapp.net"), {}),
}


@pytest.mark.parametrize("shape", SHAPES)
def test_the_writer_stores_the_address_the_lookup_asks_for(home, monkeypatch, shape):
    source, settings = SHAPES[shape]
    store = _store(home, **settings)
    entry = store.get_or_create_session(replace(source))
    assert store._conversations.drain()
    (row,) = db.live()
    stored = db.Address(row.platform, row.scope_id, row.chat_id, row.thread_id, row.participant_id)
    assert stored == _asked(monkeypatch, store, replace(source))
    assert store._generate_session_key(replace(source)) == row.session_key == entry.session_key


def test_a_member_keeps_the_address_once_the_thread_is_open(home, monkeypatch):
    """The first message names the parent channel, the next ones the thread; the route's origin follows them."""
    store = _store(home, thread=True)
    first = store.get_or_create_session(replace(SHAPES["discord thread to be opened"][0]))
    assert store._conversations.drain()
    inside = SessionSource(D, "T", chat_type="thread", user_id="1", thread_id="T")
    assert store.get_or_create_session(inside).session_key == first.session_key
    with store._lock:
        store._entries[first.session_key].origin = inside
    store._conversations.kick()
    assert store._conversations.drain()
    (row,) = db.live()
    assert (row.chat_id, row.thread_id, row.participant_id) == ("T", "", "1")
    other = replace(inside, user_id="2")
    assert store._generate_session_key(other) != first.session_key


def test_a_shared_dm_does_not_take_the_address_of_the_thread_that_opened_it(home):
    """Prism c9605e4b3f4d: with ``dm_threads`` back on ``per_thread`` that thread has a chat of its own."""
    source = SHAPES["dm in a thread"][0]
    shared = _store(home, dm_threads="shared").get_or_create_session(replace(source)).session_key
    store = _store(home)
    store._ensure_loaded()
    store._conversations.kick()
    assert store._conversations.drain()
    assert shared == "agent:main:telegram:dm:7"
    assert store._generate_session_key(replace(source)) == shared + ":101"


def test_off_stores_what_it_stored_before(home):
    rec.switch(home, conversations="on", conversation_address="off")
    assert record_switch.mode("conversation_address", fresh=True) == "off"
    store = _store(home, dm_threads="shared")
    store.get_or_create_session(replace(SHAPES["dm in a thread"][0]))
    store.get_or_create_session(replace(SHAPES["discord channel"][0]))
    assert store._conversations.drain()
    assert {(r.platform, r.scope_id, r.chat_id, r.thread_id, r.participant_id) for r in db.live()} == {
        ("telegram", "", "7", "101", ""), ("discord", "G", "C", "", "1")}
