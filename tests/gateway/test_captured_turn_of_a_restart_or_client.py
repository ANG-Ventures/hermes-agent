"""mem0.json ``attribute_turns``: whose name a stored turn carries when the words did not come as a person's message.

They were an unread steer saved over a gateway restart, a Desktop client's text into an idle chat, a notice handed back at
the correction limit, or came in a turn the gateway opened itself. The rig is ``documents``: a real gateway turn, only the
model call is faked. Names and ids are invented.
"""

import dataclasses
from types import SimpleNamespace

import pytest

from agent.memory_manager import MemoryManager
from agent.turn_author import sender_names, turn_speakers
from gateway import inbound_record
from gateway.config import GatewayConfig, Platform
from gateway.inbound_record import UNKNOWN, mark_merged
from gateway.kanban_watchers import GatewayKanbanWatchersMixin
from gateway.kanban_watchers_notifier import _KanbanNotification
from gateway.platforms.base import MessageEvent, MessageType
from gateway.relay.ws_transport import _event_from_wire
from gateway.run_notifications import GatewayNotificationsMixin
from gateway.session import SessionSource, SessionStore, build_session_key
from gateway.session_contract import SessionActor, SessionRef, Submission
from gateway.session_authority import admission_row
from tests.gateway.test_automation_notification_category import _native_owner
from tests.gateway import test_captured_turn_names_each_sender as rig
from tests.gateway.test_captured_turn_names_each_sender import (
    DANA, GROUP_DM, KEY, LEE, NOTICE_EVENT, ORIGIN, RELAY, _event, _parts)
from tests.gateway.test_buzz_adapter import DM_CHANNEL, OTHER_PUBKEY, AGENT_PUBKEY, SELF_PUBKEY, _make_adapter, _ScriptedCli

documents, make, stores = rig.documents, rig.make, rig.stores   # the rig's fixtures

KIM = ("U3", "Kim", "and gowns", "m3")


def _restart():
    """``during`` and ``after`` of a turn the gateway drains for a restart in: the next start loads what was saved."""
    seen = {}

    def drain(_agent, runner):
        seen["runner"], runner._draining = runner, True

    async def boot(adapter):
        runner = seen["runner"]
        runner._draining = False
        assert await runner._load_restart_followups() == 1
        [adapter._pending_messages[KEY]] = runner._startup_restore_queue
    return {"during": drain, "after": boot, "arrives": True}


@pytest.mark.asyncio
@pytest.mark.parametrize("opener", [DANA, (*DANA, *GROUP_DM)])
@pytest.mark.parametrize("steers, first, user", [
    ([LEE], "Telegram, sender Lee", "user: > {Lee}please order masks"),
    ([RELAY], "Telegram, bot Relay", "user: > {Relay}the parcel is here"),
    (["DESKTOP WORDS"], "Telegram, sender not known", "user: > DESKTOP WORDS"),
    ([LEE, KIM], "Telegram, sender Lee and Kim", "user: Lee: > {Lee}please order masks\n\nKim: > {Kim}and gowns"),
    ([LEE, "DESKTOP WORDS"], "Telegram, sender Lee and an unknown sender",
     "user: Lee: > {Lee}please order masks\n\nan unknown sender: > DESKTOP WORDS"),
])
async def test_an_unread_steer_saved_over_a_restart_is_its_writers(documents, opener, steers, first, user):
    group = opener == DANA   # there the gateway puts the sender's name in front of his message
    said = [s if isinstance(s, str) else _event(*s[:4], s[4:] == (True,), "group" if group else "group dm") for s in steers]
    _, document = await documents("steer", *said, opener=opener, **_restart())
    labels = {name: f"[{name}] " if group else "" for name in ("Lee", "Kim", "Relay")}
    assert _parts(document) == (first, user.format(**labels))


@pytest.mark.asyncio
@pytest.mark.parametrize("said", [LEE, "DESKTOP WORDS"])
async def test_off_a_steer_saved_over_a_restart_is_stored_as_it_was(documents, said):
    said, text = (said, said) if isinstance(said, str) else (_event(*said), "[Lee] please order masks")
    _, document = await documents("steer", said, attribute=False, **_restart())
    assert ORIGIN.sub("", document) == f"user: {text}\n\nassistant: Noted 2."


@pytest.mark.asyncio
async def test_a_dm_steer_saved_over_a_restart_is_the_one_persons(documents):
    _, document = await documents("steer", "DESKTOP WORDS", opener=(*DANA, False, "dm"), **_restart())
    assert _parts(document) == ("Telegram, sender Dana Example", "user: DESKTOP WORDS")


# ---- a Desktop or API client's text into a chat where no turn runs

async def _client_turn(tmp_path, monkeypatch, fields, text="DESKTOP WORDS"):
    """The event the gateway runs for *text*, submitted by a viewer into the chat a native message of Dana's opened."""
    from gateway.session_ingress import execute_admission
    runner, authority, _adapter, _source, metadata = await _native_owner(tmp_path, monkeypatch, "human-1", fields)
    seen = []

    async def handle(event):
        seen.append(event)
    monkeypatch.setattr(runner, "_handle_message", handle)
    try:
        ref = SessionRef("default", authority.logical_owner(metadata["gateway_session_id"]))
        actor = SessionActor("viewer", "default", frozenset({"session:submit"}), "viewer")
        receipt = await authority.submit(actor, Submission(request_id="v", ref=ref, payload={"text": text}, intent="queue"))
        admissions, claim = authority.persistence.admissions, dict(epoch=authority.epoch, session_id=ref.session_id)
        human = admissions.claim(**claim)
        admissions.settle(epoch=authority.epoch, admission_id=human.admission_id, generation=human.generation,
                          outcome="completed")
        assert admissions.claim(**claim).admission_id == receipt.admission_id
        await execute_admission(authority, ref, admission_row(admissions.get(admission_id=receipt.admission_id)))
    finally:
        runner.session_store.close_all_db_handles()
    [event] = seen
    return event


CHAT = dict(chat_id="7", chat_type="group", thread_id="9", user_id="42", user_name="Dana Example")


@pytest.mark.asyncio
@pytest.mark.parametrize("attribute", [True, False])
async def test_client_text_into_an_idle_group_chat_is_not_the_openers(documents, tmp_path, monkeypatch, attribute):
    event = await _client_turn(tmp_path, monkeypatch, CHAT)
    [document] = await documents("steer", opener=event, attribute=attribute, arrives=True)
    if attribute:
        assert _parts(document) == ("Telegram, sender not known", "user: > DESKTOP WORDS")
    else:
        assert document == "user: DESKTOP WORDS\n\nassistant: Noted 1."


@pytest.mark.asyncio
@pytest.mark.parametrize("words", ["DESKTOP WORDS", ""])
async def test_a_clients_file_does_not_bring_the_openers_name(documents, tmp_path, monkeypatch, words):
    """The note about the file stands in front of the gateway's label, which is the last opener's name."""
    event = await _client_turn(tmp_path, monkeypatch, CHAT)
    event.text, event._parts = words, ((UNKNOWN, words),)
    (tmp_path / "list.pdf").write_bytes(b"%PDF-1.4")
    event.message_type, event.media_urls, event.media_types = (
        MessageType.DOCUMENT, [str(tmp_path / "list.pdf")], ["application/pdf"])
    [document] = await documents("steer", opener=event, arrives=True)
    assert _parts(document)[0] == "Telegram, sender not known"
    assert "list.pdf" in document and words in document and "Dana Example" not in document


@pytest.mark.asyncio
async def test_a_client_that_names_its_author_keeps_him(tmp_path, monkeypatch):
    monkeypatch.setattr("gateway.session_ingress.row_turn_author", lambda policy, row: {"id": "U2", "name": "Lee"})
    event = await _client_turn(tmp_path, monkeypatch, CHAT)
    assert getattr(event, "_senders", None) is None and getattr(event, "_parts", None) is None


@pytest.mark.asyncio
async def test_lees_correction_of_a_clients_turn_stands_beside_an_unknown_sender(documents, tmp_path, monkeypatch):
    event = await _client_turn(tmp_path, monkeypatch, CHAT)
    [document] = await documents("interrupt", _event(*LEE), opener=event, arrives=True)
    first, user = _parts(document)
    assert first == "Telegram, sender an unknown sender and Lee"
    assert user.startswith("user: an unknown sender: > DESKTOP WORDS\n\nLee, during the turn: > ")


@pytest.mark.asyncio
async def test_client_text_into_a_dm_is_the_one_persons(documents, tmp_path, monkeypatch):
    event = await _client_turn(tmp_path, monkeypatch, {**CHAT, "chat_id": "42", "chat_type": "dm", "thread_id": None})
    [document] = await documents("steer", opener=event, arrives=True)
    assert _parts(document) == ("Telegram, sender Dana Example", "user: DESKTOP WORDS")


# ---- a notice at the correction limit

@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [(), GROUP_DM])
async def test_a_notice_handed_back_at_the_restart_limit_is_no_persons_words(documents, extra):
    notice = _event("U1", "Dana Example", "job 7 is done", "m4", *extra, internal=True)
    *_, document = await documents("interrupt", notice, rounds=4, opener=(*DANA, *extra))
    first, user = _parts(document)
    assert first == "Telegram, automatic notice, not a person's words" and user.endswith("job 7 is done")


@pytest.mark.asyncio
async def test_a_notice_saved_over_a_restart_does_not_get_a_persons_name(documents):
    _, document = await documents("interrupt", NOTICE_EVENT, rounds=4, **_restart())
    assert _parts(document)[0] == "Telegram, automatic notice, not a person's words"
    assert "Dana Example" not in document


# ---- the gateway's label, read off a text only where the messages say who wrote it

@pytest.mark.parametrize("text, stored", [
    ("[Dana Example] [Kim] yes", "[Kim] yes"),                  # his own bracket stays
    ("[a file]\n\n[Dana Example] [Kim] yes", "[a file]\n\n[Kim] yes"),
    ("[x] see [Kim] yes, [Dana Example] [Kim] yes", "[x] see [Kim] yes, [Kim] yes"),
    ("[Kim] yes", None), ("Dana: [Kim] yes", None), ("[Dana Example] [Kim] yes, but", "[Kim] yes, but"),
])
def test_only_the_label_in_front_of_the_whole_message_goes(text, stored):
    speakers = turn_speakers(None, text, None, parts=((UNKNOWN, "[Kim] yes"),), shared=True)
    assert (speakers and [s["text"] for s in speakers]) == (stored and [stored])


# ---- names that look alike

@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["Dana Example!", "Dana\u200b Example", "Dana Example~", "dana example", "Dana\u034f Example",
                                  "Dana\u3164 Example", "Dana Example\ua4fd"])
async def test_an_account_whose_name_looks_like_danas_gets_its_id(documents, name):
    [document] = await documents("interrupt", _event("U2", name, "I approve the refill", "m2"))
    assert "Dana Example (U1): > I ordered gloves" in document and "(U2), during the turn: > " in document


def test_two_names_the_provider_writes_alike_are_told_apart():
    from plugins.memory.mem0.attribution import _plain
    names = ["Dana", "Dana!", "D:ana", "Dana\u02d0", "\U0001f642Dana", "Dana\u2122", "Dana-", "DANA", "D\u00e4na", "!!", "\u20ac"]
    for one in names:
        for other in names:
            if _plain(one) == _plain(other):
                assert sender_names([[("U1", one), ("U2", other)]]) == [[f"{one} (U1)", f"{other} (U2)"]]
    assert sender_names([[("U1", "Dana"), ("U2", "Lee")]]) == [["Dana", "Lee"]]


# ---- a turn the gateway opens in a group DM

SLACK_GROUP_DM = SessionSource(platform=Platform.SLACK, chat_id="G0MPIM1", chat_type="dm", user_id="U1", user_name="Dana",
                               scope_id="T1", shared_session=True)
SUB = {"platform": "slack", "chat_id": "G0MPIM1", "chat_type": "dm", "user_id": "U1", "scope_id": "T1", "thread_id": None,
       "delivery_metadata": {"scope_id": "T1"}}


@pytest.fixture
def store(tmp_path):
    made = SessionStore(tmp_path / "sessions", GatewayConfig(sessions_dir=tmp_path / "sessions"))
    yield made
    made.close_all_db_handles()


async def _wake_source(way, store, monkeypatch, tmp_path):
    if way == "watcher":
        runner = type("R", (GatewayKanbanWatchersMixin,), {"session_store": store, "_wake_route_profile": lambda *a: None})()
        return runner._build_wake_source(Platform.SLACK, SimpleNamespace(), SUB)[0]
    if way == "process":
        runner = type("R", (GatewayNotificationsMixin,), {"session_store": store})()
        return runner._build_process_event_source({"session_key": "", **SUB})
    woken = []

    async def wake(_adapter, *, source, **_kw):
        woken.append(source)
    monkeypatch.setattr("gateway.wake.deliver_wake", wake)
    runner = SimpleNamespace(session_store=store, _resolve_profile_home_for_source=lambda source: tmp_path)
    unit = _KanbanNotification.__new__(_KanbanNotification)
    vars(unit).update(runner=runner, sub=SUB, plat=Platform.SLACK, platform_str="slack", sub_profile=None, synth="done",
                      adapter=type("A", (), {})(), is_push_adapter=True, session_key="k", wake_diagnostic=False,
                      wake_kinds=["completed"], task_id="t_1")
    await unit.wake()
    return woken[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("way", ["watcher", "notifier", "process"])
@pytest.mark.parametrize("shared", [True, False])
async def test_a_turn_the_gateway_opens_knows_whether_its_dm_is_shared(store, monkeypatch, tmp_path, way, shared):
    human = dataclasses.replace(SLACK_GROUP_DM, shared_session=shared)
    store.get_or_create_session(human)
    source = await _wake_source(way, store, monkeypatch, tmp_path)
    assert build_session_key(source) == build_session_key(human)
    assert inbound_record.shared_chat(source) is shared


@pytest.mark.asyncio
async def test_a_dms_first_shared_message_marks_a_session_a_wake_opened(store, monkeypatch, tmp_path):
    store.get_or_create_session(dataclasses.replace(SLACK_GROUP_DM, shared_session=False), touch_activity=False)
    store.get_or_create_session(SLACK_GROUP_DM)
    assert inbound_record.shared_chat(await _wake_source("watcher", store, monkeypatch, tmp_path))


@pytest.mark.asyncio
async def test_a_failed_lookup_does_not_cost_the_turn(store, monkeypatch, tmp_path):
    monkeypatch.setattr(store, "lookup_by_session_key", lambda key: 1 / 0)
    assert (await _wake_source("watcher", store, monkeypatch, tmp_path)).chat_id == "G0MPIM1"


# ---- adapters that did not say so

@pytest.mark.parametrize("flag, shared", [({"shared_session": True}, True), ({}, False), ({"shared_session": "no"}, False)])
def test_a_relayed_group_dm_is_shared(flag, shared):
    event = _event_from_wire({"text": "x", "source": {"platform": "slack", "chat_id": "G1", "chat_type": "dm", **flag}})
    assert inbound_record.shared_chat(event.source) is shared


def test_a_relayed_group_keeps_its_session_per_person():
    event = _event_from_wire({"text": "x", "source": {"platform": "slack", "chat_id": "G1", "chat_type": "group",
                                                      "shared_session": True}})
    assert event.source.shared_session is False


@pytest.mark.asyncio
@pytest.mark.parametrize("participants, shared", [
    ([SELF_PUBKEY, OTHER_PUBKEY, AGENT_PUBKEY], True), ([SELF_PUBKEY, OTHER_PUBKEY], False), (None, False)])
async def test_a_buzz_dm_of_several_people_is_shared(participants, shared):
    adapter, cli, seen = _make_adapter(), _ScriptedCli(), []
    cli.script("dms", "list", [{"dm_id": DM_CHANNEL, "participants": participants}])
    cli.script("channels", "list", [])
    adapter._run_cli, adapter._message_handler = cli, object()

    async def handle(event):
        seen.append(event.source)
    adapter.handle_message = handle
    await adapter._discover_dms(seed=False)
    await adapter._dispatch_message(text="hi", chat_id=DM_CHANNEL, chat_type="dm", user_id=OTHER_PUBKEY, user_name="Lee",
                                    message_id="e1", created_at=1)
    assert [inbound_record.shared_chat(source) for source in seen] == [shared]


# ---- group_sessions.memory_capture: false in a group DM

@pytest.mark.parametrize("shared, kept", [(True, []), (None, ["turn", "end"])])
def test_capture_off_for_groups_keeps_a_group_dm_out(monkeypatch, shared, kept):
    monkeypatch.setattr("agent.memory_manager.group_memory_capture", lambda: False)
    manager, seen = MemoryManager(), []
    manager._chat_type, manager._providers = "dm", [SimpleNamespace(name="kept")]
    monkeypatch.setattr(manager, "_each_provider", lambda what, *a, **kw: seen.append("end" if "end" in what else "turn"))
    manager.sync_all("words", "reply", session_id="s", turn_shared=shared)
    manager.flush_pending(timeout=10)
    manager.on_session_end([])
    assert seen == kept


# ---- the bot flag is each sender's own

BOT_SOURCE = SessionSource(platform=Platform.TELEGRAM, chat_id="-1001", chat_type="group", user_id="B1", user_name="Relay",
                           is_bot=True)


def _message(source, **fields):
    return MessageEvent(text="x", message_type=MessageType.TEXT, source=source, **fields)


@pytest.mark.asyncio
async def test_a_bot_opener_a_person_corrects_is_still_a_bot(documents):
    [document] = await documents("interrupt", _event(*LEE), opener=RELAY)
    first, user = _parts(document)
    assert first == "Telegram, sender Lee and bot Relay"
    assert user.startswith("user: bot Relay: > the parcel is here\n\nLee, during the turn: > ")


def test_a_batch_of_a_bot_and_a_person_flags_the_bot_only():
    batch = _message(BOT_SOURCE)
    mark_merged(batch, _event(*LEE))
    assert batch._senders == (("B1", "Relay", True), ("U2", "Lee"))


def test_a_person_named_on_a_bots_source_is_no_bot():
    assert inbound_record._senders(_message(BOT_SOURCE, user_id="U2", user_name="Lee")) == (("U2", "Lee"),)


def test_a_sender_known_by_id_gets_the_name_on_his_own_source_only():
    source = _event(*DANA).source
    assert inbound_record._senders(_message(source, user_id="U1")) == (("U1", "Dana Example"),)
    assert inbound_record._senders(_message(source, user_id="U2")) == (("U2", None),)
