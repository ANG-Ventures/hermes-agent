"""The host pin (FAB-X2): ``/host`` at three levels, and a pinned computer that is down waits 600 s and fails."""
import asyncio
import json
import sqlite3
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from gateway import host_pin, slash_host
from gateway.chat_host_pins import ChatHostPins
from gateway.config import GatewayConfig, Platform
from gateway.session import SessionSource, SessionStore

ALICE = SessionSource(platform=Platform.DISCORD, chat_id="123", chat_type="group", user_id="alice")
FLEET = ("msa2-3", "msa2-4", "ace-ai")
FABRIC = {"placement": {"sessions": "fabric"}}
REQUEST = {"consumer": "kanban", "job_id": "session:abc#1", "ttl_s": 60.0, "class": None, "footprint": None,
           "job": {}, "previous": "msa2-4"}


def make_store(tmp_path):
    store = SessionStore(config=GatewayConfig(), sessions_dir=tmp_path)
    store._db = None
    return store


def key_for(store, source=ALICE):
    return store.get_or_create_session(source).session_key


def host(store, key, config=FABRIC):
    return host_pin.resolve(store, key, config)


def slash(store, key, args, config=FABRIC):
    return slash_host.run(args, store=store, session_key=key, config=config,
                          host_id=lambda name: (True, name if name in FLEET else None),
                          running_on=lambda _key: "mac-studio")


def profile(pin, mode="fabric"):
    return {"placement": {"sessions": {"mode": mode, "host": pin}}}


class Clock:
    def __init__(self):
        self.now = 5000.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        assert seconds > 0
        self.now += seconds


class Allocator:
    """A fake ``/admit``: records every request and answers with ``answer(request, clock time)``."""

    def __init__(self, answer, clock=None):
        self.answer, self.clock, self.requests, self.released = answer, clock, [], []

    def ask(self, request):
        self.requests.append(json.loads(json.dumps(request)))
        got = self.answer(request, self.clock.now if self.clock else 0.0)
        if isinstance(got, Exception):
            raise got
        return got

    def wait(self, pin, clock, request=REQUEST):
        return host_pin.admit(request, pin, self.ask, release=self.released.append, clock=clock, sleep=clock.sleep)


def grant(name):
    return SimpleNamespace(host=name, reservation_id=f"r-{name}", reason="")


REFUSED = SimpleNamespace(host=None, reservation_id=None, reason="no_capacity")


# ---- the command, the three levels and their order -----------------------------------------------------------------

def test_host_sets_shows_and_clears_the_session_pin(tmp_path):
    store = make_store(tmp_path)
    key = key_for(store)
    assert slash(store, key, "") == "No host pin. Running on mac-studio."

    assert slash(store, key, "msa2-3").startswith("Pinned this conversation to msa2-3.")
    assert host(store, key) == host_pin.Pin("msa2-3", host_pin.SESSION)
    assert slash(store, key, "") == "Pinned to msa2-3 (set for this conversation). Running on mac-studio."
    assert host(make_store(tmp_path), key).host == "msa2-3"  # it is on the stored entry: a restart keeps it

    assert slash(store, key, "clear").startswith("Host pin cleared.")
    assert host(store, key).host is None
    assert slash(store, key, "") == "No host pin: cleared for this chat. Running on mac-studio."


def test_chat_flag_pins_the_whole_chat_and_only_that_chat(tmp_path):
    store = make_store(tmp_path)
    key = key_for(store)
    bob = key_for(store, replace(ALICE, user_id="bob", chat_type="channel"))
    elsewhere = key_for(store, replace(ALICE, chat_id="999"))

    assert slash(store, key, "msa2-4 --chat").startswith("Pinned this chat to msa2-4.")
    assert host(store, key) == host_pin.Pin("msa2-4", host_pin.CHAT)
    assert host(store, bob) == host_pin.Pin("msa2-4", host_pin.CHAT)
    assert host(store, elsewhere) == host_pin.Pin(None)
    assert slash(store, bob, "") == "Pinned to msa2-4 (set for this chat). Running on mac-studio."


def test_session_beats_chat_beats_profile(tmp_path):
    store = make_store(tmp_path)
    key = key_for(store)
    bob = key_for(store, replace(ALICE, user_id="bob", chat_type="channel"))
    config = profile("ace-ai")

    assert host(store, key, config) == host_pin.Pin("ace-ai", host_pin.PROFILE)
    slash(store, key, "msa2-4 --chat", config)
    assert host(store, key, config) == host_pin.Pin("msa2-4", host_pin.CHAT)
    slash(store, key, "msa2-3", config)
    assert host(store, key, config) == host_pin.Pin("msa2-3", host_pin.SESSION)
    assert host(store, bob, config) == host_pin.Pin("msa2-4", host_pin.CHAT)  # the session pin is that session's
    # Pinning the chat again does not move a conversation that has its own pin, and the reply says so.
    assert "keeps its own pin, msa2-3" in slash(store, key, "ace-ai --chat", config)
    assert host(store, key, config).host == "msa2-3"
    assert host(store, bob, config).host == "ace-ai"


def test_a_clear_is_remembered_across_a_session_reset(tmp_path):
    store = make_store(tmp_path)
    key = key_for(store)
    config = profile("ace-ai")
    slash(store, key, "msa2-4 --chat", config)
    slash(store, key, "clear", config)
    assert host(store, key, config) == host_pin.Pin(None, host_pin.SESSION, True)

    old = store.entry_for(key).session_id
    assert store.reset_session(key).session_id != old
    # Neither the chat's earlier pin nor the profile's comes back: the chat remembers the clear.
    assert host(store, key, config) == host_pin.Pin(None, host_pin.CHAT, True)
    assert host(make_store(tmp_path), key, config) == host_pin.Pin(None, host_pin.CHAT, True)
    # A session pin ends with its session; a later pin replaces the remembered clear, here too.
    slash(store, key, "msa2-3", config)
    store.reset_session(key)
    assert host(store, key, config).host is None
    slash(store, key, "msa2-4 --chat", config)
    assert host(store, key, config) == host_pin.Pin("msa2-4", host_pin.CHAT)


def test_a_chat_pin_set_after_a_clear_applies_to_the_session_that_cleared(tmp_path):
    store = make_store(tmp_path)
    key = key_for(store)
    slash(store, key, "clear")
    slash(store, key, "msa2-4 --chat")
    assert host(store, key) == host_pin.Pin("msa2-4", host_pin.CHAT)


@pytest.mark.parametrize("args,reply", [
    ("msa2-9", "msa2-9 is not a fleet host. Pin not set."),
    ("../etc", "../etc is not a host name. Pin not set."),
    ("msa2-3 msa2-4", slash_host.USAGE),
    ("--chat", slash_host.USAGE),
    ("msa2-3 --everywhere", slash_host.USAGE),
    ("clear now", slash_host.USAGE),
])
def test_a_refused_command_sets_nothing(tmp_path, args, reply):
    store = make_store(tmp_path)
    key = key_for(store)
    assert slash(store, key, args) == reply
    assert host(store, key) == host_pin.Pin(None)
    assert not (tmp_path / "chat-host-pins.sqlite3").exists()


def test_a_name_is_stored_as_the_fleet_spells_it_and_unchecked_when_the_list_is_unreadable(tmp_path):
    store = make_store(tmp_path)
    key = key_for(store)
    slash(store, key, "MSA2-3")
    assert host(store, key).host == "msa2-3"
    reply = slash_host.run("ACE-AI", store=store, session_key=key, config=FABRIC, host_id=lambda name: (False, None))
    assert "not checked" in reply and host(store, key).host == "ace-ai"


def test_the_reply_says_when_the_switch_is_off(tmp_path):
    store = make_store(tmp_path)
    key = key_for(store)
    assert "so a pin does nothing yet" in slash(store, key, "msa2-3", config={})
    assert "so a pin does nothing yet" in slash(store, key, "", config=profile("ace-ai", mode="local"))
    assert "does nothing yet" not in slash(store, key, "")


# ---- who may pin ---------------------------------------------------------------------------------------------------

class Runner(slash_host.GatewayHostCommandMixin):
    def __init__(self, store, denial):
        self.session_store, self.denial, self.asked = store, denial, []
        self.async_session_store = SimpleNamespace(get_or_create_session=self._materialize)

    async def _materialize(self, source):
        return self.session_store.get_or_create_session(source)

    def _check_slash_access(self, source, command):
        self.asked.append((source.user_id, command))
        return self.denial

    def _session_key_for_source(self, source):
        return self.session_store._generate_session_key(source)


def _event(text):
    return SimpleNamespace(source=ALICE, get_command_args=lambda: text)


def test_host_is_allowed_to_whoever_may_use_model(tmp_path, monkeypatch):
    monkeypatch.setattr("gateway.run._load_gateway_config", lambda: FABRIC)
    monkeypatch.setattr(slash_host, "fleet_host_id", lambda name: (True, name))
    store = make_store(tmp_path)

    denied = Runner(store, "Only admins can run /model.")
    assert asyncio.run(denied._handle_host_command(_event("msa2-3"))) == "Only admins can run /model."
    assert denied.asked == [("alice", "model")]
    assert store.entry_for(denied._session_key_for_source(ALICE)) is None  # refused before anything was touched

    allowed = Runner(store, None)
    # A first-message /host: the session entry is made so the pin has a home.
    assert asyncio.run(allowed._handle_host_command(_event("msa2-3"))).startswith("Pinned this conversation to msa2-3.")
    assert allowed.asked == [("alice", "model")]
    assert host(store, allowed._session_key_for_source(ALICE)).host == "msa2-3"


def test_no_tool_or_agent_module_can_write_a_pin():
    root = Path(__file__).resolve().parents[2]
    writers = ("slash_host", "set_session_pin", "set_chat_pin", "ChatHostPins", "host_pin.clear")
    hits = [str(path.relative_to(root)) for top in ("tools", "agent") for path in (root / top).rglob("*.py")
            if any(word in path.read_text(encoding="utf-8", errors="replace") for word in writers)]
    assert hits == []


# ---- the allocator request -----------------------------------------------------------------------------------------

def test_with_no_pin_the_allocator_request_is_byte_for_byte_the_callers(tmp_path):
    store = make_store(tmp_path)
    key = key_for(store)
    request = json.loads(json.dumps(REQUEST))
    before = json.dumps(request, sort_keys=True).encode()  # alloc_client._call's own serialisation
    allocator = Allocator(lambda _request, _now: grant("msa2-4"))

    answer = host_pin.place(FABRIC, store, key, request, allocator.ask)

    assert answer.host == "msa2-4"  # an unpinned start takes whatever the allocator picks
    assert len(allocator.requests) == 1
    assert json.dumps(allocator.requests[0], sort_keys=True).encode() == before
    assert json.dumps(request, sort_keys=True).encode() == before
    assert host_pin.pinned_request(request, None) is request


def test_the_pin_travels_in_the_request_and_names_the_only_candidate(tmp_path):
    store = make_store(tmp_path)
    key = key_for(store)
    slash(store, key, "msa2-3")
    allocator = Allocator(lambda _request, _now: grant("msa2-3"))

    answer = host_pin.place(FABRIC, store, key, {**REQUEST, "candidates": ["msa2-4", "ace-ai"]}, allocator.ask)

    assert answer.host == "msa2-3"
    assert allocator.requests == [{**REQUEST, "pin": "msa2-3", "candidates": ["msa2-3"]}]


# ---- a pinned computer that is down or full: wait 600 s, fail, never elsewhere ---------------------------------------

@pytest.mark.parametrize("answer,handed_back", [
    (REFUSED, False),                                  # full, excluded or closed
    (ConnectionError("allocd unreachable"), False),    # the allocator itself is down
    (None, False),                                     # a garbled answer
    (grant("msa2-4"), True),                           # an allocator that ignores the pin
], ids=["refused", "unreachable", "garbled", "another-host"])
def test_a_pinned_computer_that_does_not_answer_waits_600_s_and_fails(answer, handed_back):
    clock = Clock()
    allocator = Allocator(lambda _request, _now: answer, clock)
    started = clock.now

    with pytest.raises(host_pin.PinnedHostUnavailable) as failure:
        allocator.wait("msa2-3", clock)

    assert str(failure.value) == ("msa2-3 is pinned for this chat and is not answering. Nothing ran. "
                                  "`/host clear` runs it on any host.")
    assert clock.now - started == 600.0
    assert len(allocator.requests) > 10  # it kept asking for the whole wait
    # The allocator was never asked for another host, and a grant on another host was handed back, not used.
    assert all(r["pin"] == "msa2-3" and r["candidates"] == ["msa2-3"] for r in allocator.requests)
    assert len(allocator.released) == (len(allocator.requests) if handed_back else 0)
    assert all(g.host == "msa2-4" for g in allocator.released)


def test_a_pinned_computer_that_comes_back_inside_the_wait_takes_the_start():
    clock = Clock()
    back_at = clock.now + 240.0
    allocator = Allocator(lambda _request, now: grant("msa2-3") if now >= back_at else REFUSED, clock)

    answer = allocator.wait("msa2-3", clock)

    assert answer.host == "msa2-3"
    assert 240.0 <= clock.now - 5000.0 < 600.0


def test_a_stopped_message_stops_waiting():
    clock = Clock()
    allocator = Allocator(lambda _request, _now: REFUSED, clock)
    with pytest.raises(host_pin.PinWaitCancelled):
        host_pin.admit(REQUEST, "msa2-3", allocator.ask, clock=clock, sleep=clock.sleep,
                       cancelled=lambda: clock.now >= 5100.0)
    assert 100.0 <= clock.now - 5000.0 < 120.0


# ---- unreadable pin state is never "no pin" --------------------------------------------------------------------------

def test_a_pin_that_cannot_be_read_stops_the_start_instead_of_unpinning_it(tmp_path):
    store = make_store(tmp_path)
    key = key_for(store)
    allocator = Allocator(lambda _request, _now: grant("msa2-4"))

    with pytest.raises(ValueError):
        host_pin.place(profile("not a host"), store, key, REQUEST, allocator.ask)

    slash(store, key, "msa2-4 --chat")
    with sqlite3.connect(tmp_path / "chat-host-pins.sqlite3") as conn:
        conn.execute("UPDATE chat_host_pins SET host='msa2 4'")
    with pytest.raises(ValueError):
        host_pin.place(FABRIC, store, key, REQUEST, allocator.ask)

    store.set_session_metadata(key, host_pin.META_KEY, 7)
    with pytest.raises(ValueError):
        host_pin.place(FABRIC, store, key, REQUEST, allocator.ask)

    assert allocator.requests == []
    with pytest.raises(ValueError):
        ChatHostPins(tmp_path).set("main", "discord", "123", "msa2 4")
    # The owner is told, and `/host clear` repairs both levels.
    assert slash(store, key, "") == slash_host.UNREADABLE
    slash(store, key, "clear")
    assert host(store, key) == host_pin.Pin(None, host_pin.SESSION, True)
    store.reset_session(key)
    assert host(store, key) == host_pin.Pin(None, host_pin.CHAT, True)


# ---- the off position ----------------------------------------------------------------------------------------------

class Untouchable:
    """Stands in for the session store: any use fails the test."""

    def __getattr__(self, name):
        raise AssertionError(f"the off path used the session store ({name})")


@pytest.mark.parametrize("config", [None, {}, {"placement": {}}, {"placement": {"sessions": "local"}},
                                    {"placement": {"sessions": {"host": "msa2-3"}}},
                                    {"placement": {"sessions": {"mode": "local", "host": "msa2-3"}}},
                                    {"placement": {"sessions": "Fabric "}}])
def test_switched_off_the_start_makes_no_new_call(config):
    def ask(_request):
        raise AssertionError("the off path asked the allocator")

    assert host_pin.place(config, Untouchable(), "agent:main:discord:group:123", REQUEST, ask) is None


def test_the_switch_reads_the_word_or_the_mapping():
    assert host_pin.sessions_mode({"placement": {"sessions": "fabric"}}) == host_pin.FABRIC
    assert host_pin.sessions_mode(profile("msa2-3")) == host_pin.FABRIC
    assert host_pin.profile_pin(profile("msa2-3")) == "msa2-3"
    assert host_pin.profile_pin({"placement": {"sessions": "fabric"}}) is None
    for off in (True, 1, "on", "pool", "FABRIC", ["fabric"], {"mode": True}):
        assert host_pin.sessions_mode({"placement": {"sessions": off}}) == host_pin.LOCAL
