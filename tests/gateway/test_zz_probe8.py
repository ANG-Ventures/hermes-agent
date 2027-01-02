"""Reader probe 8 for 3136 (delta 2). Real inbound path (build_source, resolve_identity, _handle_yolo_command) after a
profile rename; a rename made while the gateway was stopped; adoption at the first start; two releases side by side."""
import json
from contextlib import ExitStack
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest

from agent.i18n import t
from approval.gate import clear_session, is_session_yolo_enabled
from approval.yolo import restore_gateway_yolo
from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.base import BasePlatformAdapter
from gateway.platforms.event import MessageEvent
from gateway.profile_routing import parse_profile_routes
from persistence.conversation.sessions import NewSession
from tests.gateway.test_routing_single_store import _file, _row, _routes, _seed_rows, _source, open_store  # noqa: F401
from tests.gateway.test_zz_probe4 import KEY, down, nxt, seed
from tests.gateway.test_zz_probe6 import DISK, _ons, names, new, ok, on, reply, restart, row


class _Stub(BasePlatformAdapter):
    pass


_Stub.__abstractmethods__ = frozenset()


class Rig:
    """*how*: own = the profile has its own bot; route = the default bot's chat is routed to the profile."""

    def __init__(self, tmp_path, open_store, platform, how):
        from gateway.run import GatewayRunner
        self.home, self.open, self.platform, self.how = tmp_path / "hh", open_store, platform, how
        self.runner = object.__new__(GatewayRunner)
        r = self.runner
        r.config = GatewayConfig(multiplex_profiles=True)
        r.config.platforms = {platform: PlatformConfig(enabled=True, extra={})}
        r._primary_profile_name = "default"
        r.pairing_stores = {}
        self.serve("old")
        r.session_store = open_store(multiplex_profiles=True)

    def serve(self, name, route=None):
        r = self.runner
        (self.home / "profiles" / name).mkdir(parents=True, exist_ok=True)
        r.config._runtime_profile_homes = (("default", self.home), (name, self.home / "profiles" / name))
        r._profile_configs = {name: r.config}
        r.config.profile_routes = parse_profile_routes(
            [{"name": "x", "platform": self.platform.value, "profile": route or name, "chat_id": "1"}]) if self.how == "route" else []
        self.main, self.own = self._adapter(None), self._adapter(name)
        r.adapters = {self.platform: self.main}
        r._profile_adapters = {name: {self.platform: self.own} if self.how == "own" else {}}

    def _adapter(self, owner):
        a = _Stub.__new__(_Stub)
        BasePlatformAdapter.__init__(a, PlatformConfig(enabled=True, extra={}), self.platform)
        a.gateway_runner = self.runner
        if owner:
            a.set_owner_profile(owner)
        return a

    def source(self):
        bot = self.own if self.how == "own" else self.main
        src = bot.build_source(chat_id="1", chat_type="dm", user_id="1")
        self.identity = self.runner._canonicalize(src, transport_profile=getattr(bot, "_owner_profile", None))
        return src

    async def say(self, text):
        event = MessageEvent(text=text, source=self.source())
        if self.identity is None:
            return "REFUSED"
        return str(await self.runner._handle_yolo_command(event))

    def key(self):
        return self.runner.session_store._generate_session_key(self.source())

    def restart(self):
        self.runner.session_store.close_all_db_handles()
        for k in list(getattr(self.runner.session_store, "_entries", {})):
            clear_session(k)
        self.runner.session_store = self.open(multiplex_profiles=True)


@pytest.fixture
def rig(tmp_path, open_store, monkeypatch):
    monkeypatch.delenv("HERMES_YOLO_MODE", raising=False)
    home = tmp_path / "hh"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    with ExitStack() as stack:
        stack.enter_context(patch("hermes_cli.profiles.get_profile_dir", side_effect=lambda n: home if n == "default" else home / "profiles" / n))
        stack.enter_context(patch("hermes_cli.profiles.profile_exists", side_effect=lambda n: n == "default" or (home / "profiles" / n).is_dir()))
        yield lambda platform, how: Rig(tmp_path, open_store, platform, how)


PLATFORMS = [p for p in Platform if p.value in (
    "telegram", "discord", "slack", "matrix", "signal", "whatsapp", "bluebubbles", "mattermost", "email", "sms", "teams", "google_chat", "line")]
DB_MOVE = {
    "live": lambda s: s.rekey_profile_routing("old", "new"),
    "live as the verb": lambda s: (s._routing_persistence.profile_identity.rekey_profile("old", "new"), s.rekey_profile_routing("old", "new")),
    "stopped": lambda s: (s.flush(), s._routing_persistence.profile_identity.rekey_profile("old", "new")),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["own", "route"])
@pytest.mark.parametrize("platform", PLATFORMS, ids=lambda p: p.value)
@pytest.mark.parametrize("fault", [None, "unread start", "unread start, file deleted"])
async def test_safe_owner_types_off_in_the_same_chat_after_a_rename(rig, monkeypatch, platform, how, fault):
    r = rig(platform, how)
    k_old = r.key()
    assert k_old.startswith("agent:old:")
    print("ON", await r.say("/yolo on"), r.runner.session_store._entries[k_old].yolo)
    assert r.runner.session_store._entries[k_old].yolo is True
    DB_MOVE["live"](r.runner.session_store)
    r.serve("new")
    k_new = r.key()
    assert k_new.startswith("agent:new:")
    r.restart()
    status = await r.say("/yolo status")
    assert status == t("gateway.yolo.status_on")
    r.restart()
    with ExitStack() as stack:
        if fault:
            stack.enter_context(down(monkeypatch, r.runner.session_store, "full"))
        said = await r.say("/yolo off")
        status = await r.say("/yolo status")
    print("SAID", said, status)
    assert said == t("gateway.yolo.disabled") and status == t("gateway.yolo.status_off")
    f = _file(r.runner.session_store)
    if fault and "deleted" in fault:
        f.unlink(missing_ok=True)
    for _ in range(2):
        r.restart()
        _routes(r.runner.session_store)
        assert await r.say("/yolo status") == t("gateway.yolo.status_off")
        assert not any(e.yolo for e in r.runner.session_store._entries.values())


@pytest.mark.asyncio
async def test_info_route_still_names_the_old_profile(rig):
    """The config was not changed with the rename: is the chat answered at all?"""
    r = rig(Platform.TELEGRAM, "route")
    await r.say("/yolo on")
    DB_MOVE["live"](r.runner.session_store)
    r.serve("new", route="old")
    assert await r.say("/yolo off") == "REFUSED"


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["own", "route"])
@pytest.mark.parametrize("mirror", [False, True])
@pytest.mark.parametrize("move", list(DB_MOVE))
@pytest.mark.parametrize("act", ["/yolo off", "/yolo", "new"])
@pytest.mark.parametrize("fault", [None, "disk", "unread start", "unread start, file deleted", "unread start, full disk", "writes, file deleted"])
async def test_safe_renamed_live_or_stopped(rig, monkeypatch, how, mirror, move, act, fault):
    r = rig(Platform.TELEGRAM, how)
    r.open = lambda _o=r.open, **c: _o(write_sessions_json=mirror, **c)
    r.restart()
    await r.say("/yolo on")
    DB_MOVE[move](r.runner.session_store)
    r.serve("new")
    r.restart()
    s, k = r.runner.session_store, r.key()
    kind = {None: None, "disk": DISK, "writes, file deleted": "writes", "unread start, full disk": "full+file"}.get(fault, "full")
    with ExitStack() as stack:
        if kind:
            stack.enter_context(down(monkeypatch, s, kind))
        if act == "new":
            try:
                s.get_or_create_session(r.source())
            except OSError as exc:
                print("no route", exc)
            said = new(s, k)
        else:
            before = await r.say("/yolo status")
            if act == "/yolo" and before != t("gateway.yolo.status_on"):
                pytest.skip("a bare toggle would switch it on: the owner is told so")
            said = await r.say(act)
            print("STATUS BEFORE", before, "SAID", said)
    if fault and "deleted" in fault:
        _file(s).unlink(missing_ok=True)
    got = []
    for _ in range(2):
        r.restart()
        _routes(r.runner.session_store)
        got.append(any(e.yolo for e in r.runner.session_store._entries.values()))
    print("AFTER", got, "FILES", names(r.runner.session_store))
    if said == t("gateway.yolo.disabled_unsaved"):
        return
    assert True not in got, ("WRONGLY ON", said)


# --- two releases over one folder
def _stale(s, **change):
    """What the older release writes: no record name."""
    return json.dumps({**{k: v for k, v in s._entries[KEY].to_dict().items() if k != "yolo_grant"}, **change})


def _put(s, raw):
    s._routing_persistence.routing.upsert_routing_entry(KEY, raw, routing_scope=s._routing_scope())


@pytest.mark.parametrize("act", ["off", "new"])
@pytest.mark.parametrize("times", [1, 3])
@pytest.mark.parametrize("live", [False, True])
def test_safe_old_writes_on_after_the_new_one_wrote_off(open_store, act, times, live):
    s = on(open_store)
    raw = _stale(s)
    reply(s, False) if act == "off" else new(s)
    s.flush()
    for _ in range(times):
        _put(s, raw)
        if live:
            assert nxt(s) is not True
            _put(s, raw)
    ok(restart(open_store, s))


@pytest.mark.parametrize("new_writes_again", [False, True])
def test_safe_new_on_then_off_said_to_the_old_one(open_store, new_writes_again):
    s = on(open_store)
    _put(s, _stale(s, yolo=False, yolo_toggle=False))
    if new_writes_again:
        nxt(s); s._save_index() if hasattr(s, "_save_index") else None; s.flush()
    ok(restart(open_store, s))


def test_safe_off_said_to_the_old_one_then_its_other_copy_writes_on(open_store):
    """Record still there (the old OFF leaves it), and a row without a name says ON."""
    s = on(open_store)
    stale = _stale(s)
    _put(s, _stale(s, yolo=False, yolo_toggle=False))
    s.close_all_db_handles(); s = open_store(); assert nxt(s) is False
    s.close_all_db_handles(); s = open_store(); _routes(s)
    _put(s, stale)
    ok(restart(open_store, s))


# --- adoption
def _old_on(open_store, days, chat="1", ended=False):
    s = open_store()
    key = f"agent:main:telegram:dm:{chat}"
    s.persistence.sessions.create(NewSession(session_id=f"s{chat}", source="telegram", session_key=key))
    if ended:
        s.persistence.sessions.end(f"s{chat}", "idle")
    when = datetime.now() - timedelta(days=days)
    r = json.loads(json.dumps(_row(key, _source(chat), f"s{chat}", when, yolo=True)))
    r.pop("yolo_grant", None)
    _seed_rows(s, {}, {key: r})
    s.close_all_db_handles()
    return key


@pytest.mark.parametrize("days", [0, 120])
@pytest.mark.parametrize("ended", [False, True])
def test_info_adoption_of_an_old_on(open_store, caplog, days, ended):
    caplog.set_level("INFO")
    key = _old_on(open_store, days, ended=ended)
    s = open_store(); _routes(s)
    print("ADOPTED", key in s._entries and s._entries[key].yolo, "NEXT TURN", nxt(s), "MARK", s._yolo_grants.settled_mark.exists())
    print([r.getMessage() for r in caplog.records if "older release" in r.getMessage()])


def test_safe_no_second_adoption(open_store):
    s = open_store(); _routes(s); s.flush()
    assert s._yolo_grants.settled_mark.exists()
    s.close_all_db_handles()
    _old_on(open_store, 1, "7")
    s = open_store(); _routes(s)
    assert nxt(s, _source("7")) is False


@pytest.mark.parametrize("act", ["off", "new"])
def test_safe_state_db_from_before_the_upgrade_put_back(open_store, tmp_path, act):
    """state.db alone from a backup of the older release; the records and the mark are of today."""
    import sqlite3
    from tests.fixtures.storage_holder import raw_holder
    _old_on(open_store, 0)
    s = open_store()
    path = raw_holder(s._routing_persistence).db_path
    copy = sqlite3.connect(tmp_path / "copy.db")
    with sqlite3.connect(path) as c:
        c.backup(copy)
    _routes(s); assert nxt(s) is True
    reply(s, False) if act == "off" else new(s)
    s.flush(); s.close_all_db_handles()
    with sqlite3.connect(path) as c:
        copy.backup(c)
    s = open_store(); _routes(s)
    ok(restart(open_store, s))


@pytest.mark.parametrize("act", ["off", "new"])
def test_safe_first_start_is_an_outage_and_the_file_is_deleted(open_store, monkeypatch, act):
    _old_on(open_store, 0)
    s = open_store()
    with down(monkeypatch, s, "full"):
        s.get_or_create_session(_source("1"))
        said = reply(s, False) if act == "off" else new(s)
    _file(s).unlink(missing_ok=True)
    ok(restart(open_store, s), said)
