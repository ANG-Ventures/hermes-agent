"""mem0.json ``attribute_turns``: whose name a stored turn carries when the words did not come as a person's message.

They were an unread steer saved over a gateway restart, a Desktop client's text into an idle chat, a notice handed back at
the correction limit, or came in a turn the gateway opened itself. The rig is ``documents``: a real gateway turn, only the
model call is faked. Names and ids are invented.
"""

import dataclasses
import json
from types import SimpleNamespace

import pytest

from agent.memory_manager import MemoryManager
from agent.turn_author import sender_names, turn_speakers
from gateway import session_queued_controls
from gateway import inbound_record
from gateway.config import GatewayConfig, Platform
from gateway.inbound_record import UNKNOWN, mark_merged
from gateway.kanban_watchers import GatewayKanbanWatchersMixin
from gateway.kanban_watchers_notifier import _KanbanNotification
from gateway.platforms.base import MessageEvent, MessageType
from gateway.queue_mgmt import merge_user_events
from gateway.relay.ws_transport import _event_from_wire
from gateway.run_busy import steer_with_provenance
from gateway.run_notifications import GatewayNotificationsMixin
from gateway.session import (SessionSource, SessionStore, build_session_context, build_session_context_prompt,
                             build_session_key)
from gateway.session_identity import replace_source
from gateway.session_contract import SessionActor, SessionRef, Submission
from gateway.session_authority import admission_row
from tests.gateway.test_automation_notification_category import _authority, _native_owner
from tests.gateway import test_captured_turn_names_each_sender as rig
from tests.gateway.test_captured_turn_names_each_sender import (
    DANA, GROUP_DM, KEY, LEE, NOTICE_EVENT, ORIGIN, RELAY, _event, _parts)
from tests.gateway.test_steer_inbound_record import _agent
from tests.plugins.platforms.matrix.test_multi_member_dm_shared import ROOM, _adapter as _matrix_adapter
from tests.gateway.test_buzz_adapter import DM_CHANNEL, OTHER_PUBKEY, AGENT_PUBKEY, SELF_PUBKEY, _make_adapter, _ScriptedCli

documents, make, stores = rig.documents, rig.make, rig.stores   # the rig's fixtures

COUNTED_MATRIX = SessionSource(platform=Platform.MATRIX, chat_id=ROOM, chat_type="dm", user_id="@dana:example.org", message_id="$2")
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
    kind = "group" if opener == DANA else "group dm"
    said = [s if isinstance(s, str) else _event(*s[:4], s[4:] == (True,), kind) for s in steers]
    _, document = await documents("steer", *said, opener=opener, **_restart())
    labels = {name: f"[{name}] " for name in ("Lee", "Kim", "Relay")}   # the gateway's, in front of his message
    assert _parts(document) == (first, user.format(**labels))


@pytest.mark.asyncio
@pytest.mark.parametrize("said", [LEE, "DESKTOP WORDS"])
async def test_off_a_steer_saved_over_a_restart_is_stored_as_it_was(documents, said):
    said, text = (said, said) if isinstance(said, str) else (_event(*said), "[Lee] please order masks")
    _, document = await documents("steer", said, attribute=False, **_restart())
    assert ORIGIN.sub("", document) == f"user: {text}\n\nassistant: Noted 2."


@pytest.mark.asyncio
async def test_the_openers_own_interrupt_saved_over_a_restart_stays_his(documents):
    """No steer: the text that stopped his turn. Nobody else wrote it, so it is no unknown sender's."""
    restart = _restart()

    def interrupt(agent, runner):
        restart["during"](agent, runner)
        agent._drain_pending_steer()   # the rig's first writer: read
        agent.interrupt("large ones")
        raise InterruptedError("Agent interrupted during API call")
    *_, document = await documents("steer", _event("U1", "Dana Example", "x", "m2", internal=True),
                                   during=interrupt, after=restart["after"], arrives=True)
    assert _parts(document) == ("Telegram, sender Dana Example", "user: > large ones")


@pytest.mark.asyncio
async def test_a_dm_steer_saved_over_a_restart_is_the_one_persons(documents):
    _, document = await documents("steer", "DESKTOP WORDS", opener=(*DANA, False, "dm"), **_restart())
    assert _parts(document) == ("Telegram, sender Dana Example", "user: DESKTOP WORDS")


# ---- a Desktop or API client's text into a chat where no turn runs

async def _client_turn(tmp_path, monkeypatch, fields, text="DESKTOP WORDS", before=lambda authority, ref: None):
    """The event the gateway runs for *text*, submitted by a viewer into the chat a native message of Dana's opened.
    *before* it ``(authority, ref)`` runs."""
    runner, authority, _adapter, _source, metadata = await _native_owner(tmp_path, monkeypatch, "human-1", fields)
    try:
        ref = SessionRef("default", authority.logical_owner(metadata["gateway_session_id"]))
        if (waits := before(authority, ref)) is not None:
            await waits
        return await _viewer_writes(authority, monkeypatch, ref, text)
    finally:
        runner.session_store.close_all_db_handles()


async def _viewer_writes(authority, monkeypatch, ref, text="DESKTOP WORDS", request_id="v"):
    from gateway.session_ingress import execute_admission
    seen = []

    async def handle(event):
        seen.append(event)
    monkeypatch.setattr(authority.runner, "_handle_message", handle)
    actor = SessionActor("viewer", "default", frozenset({"session:submit"}), "viewer")
    receipt = await authority.submit(actor, Submission(request_id=request_id, ref=ref, payload={"text": text}, intent="queue"))
    admissions, claim = authority.persistence.admissions, dict(epoch=authority.epoch, session_id=ref.session_id)
    while (claimed := admissions.claim(**claim)).admission_id != receipt.admission_id:   # the people's messages
        admissions.settle(epoch=authority.epoch, admission_id=claimed.admission_id, generation=claimed.generation,
                          outcome="completed")
    await execute_admission(authority, ref, admission_row(admissions.get(admission_id=receipt.admission_id)))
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
    if not words:   # a file alone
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


@pytest.mark.asyncio
@pytest.mark.parametrize("first, then, stored", [
    (False, True, ("Telegram, sender not known", "user: > DESKTOP WORDS")),
    (False, False, ("Telegram, sender Dana Example", "user: DESKTOP WORDS"))])
async def test_client_text_after_a_dm_became_a_group_dm(documents, tmp_path, monkeypatch, first, then, stored):
    """The live session opened with Dana's DM (or a wake); then Lee joined and wrote."""
    from plugins.platforms.discord.adapter import DiscordAdapter
    real = DiscordAdapter.build_source

    def build(self, *a, **kw):
        source = real(self, *a, **kw)
        source.shared_session = first
        return source
    monkeypatch.setattr(DiscordAdapter, "build_source", build)

    def lee_writes(authority, ref):
        opened = authority.sessions[ref.session_id].source
        assert authority.register(dataclasses.replace(opened, shared_session=then, user_id="U2", user_name="Lee")) == ref
    dm = dict(chat_id="7", chat_type="dm", user_id="42", user_name="Dana Example")
    event = await _client_turn(tmp_path, monkeypatch, dm, before=lee_writes)
    [document] = await documents("steer", opener=event, arrives=True)
    assert _parts(document) == stored


@pytest.mark.asyncio
@pytest.mark.parametrize("members_then", ["two", "three", "not counted", "not asked"])
async def test_client_text_after_an_uncounted_opener_goes_by_the_next_count(tmp_path, monkeypatch, members_then):
    """The live session opened with a Matrix message whose member count failed. Only a person's message brings a new count."""
    from gateway.session_ingress_context import native_callback
    from plugins.platforms.discord.adapter import DiscordAdapter
    real = DiscordAdapter.build_source

    def build(self, *a, **kw):
        source = real(self, *a, **kw)
        source.shared_session = source.shared_unproven = True
        return source
    monkeypatch.setattr(DiscordAdapter, "build_source", build)
    shared, unproven = {"two": (False, False), "three": (True, False)}.get(members_then, (True, True))

    async def next_message(authority, ref):
        opened = authority.sessions[ref.session_id].source
        assert opened.shared_unproven
        if members_then == "not asked":   # a wake: its source says nothing about the members
            assert authority.register(dataclasses.replace(opened, shared_session=False, shared_unproven=False)) == ref
            return
        human = MessageEvent(text="again", message_id="human-2", source=replace_source(
            opened, message_id="human-2", shared_session=shared, shared_unproven=unproven,
            members_counted_at=None if unproven else 1.0))
        with native_callback(authority.runner, human, tmp_path):
            await authority.admit_native(human)
    dm = dict(chat_id="7", chat_type="dm", user_id="42", user_name="Dana Example")
    event = await _client_turn(tmp_path, monkeypatch, dm, before=next_message)
    assert (event.source.shared_session, event.source.shared_unproven) == (shared, unproven)


@pytest.mark.asyncio
@pytest.mark.parametrize("way", ["evicted", "exhausted", "parked", "claimed"])
@pytest.mark.parametrize("capture, counted, count_after, flags", [
    (False, False, None, (True, True)), (False, False, 2, (False, False)), (False, True, None, (False, False)),
    (True, False, None, (False, False))], ids=["uncounted", "uncounted, then counted", "counted", "capture on"])
async def test_a_client_sends_an_uncounted_steer_it_got_back(tmp_path, monkeypatch, way, capture, counted, count_after, flags):
    """A client's turn ends before it reads a chat message that joined it. No adapter drains a queue behind that turn, so
    the steer goes back on the client's receipt, as text, and the client sends it as its next turn."""
    from gateway.run_busy import leftover_steer_display_metadata
    from gateway.run_turn import GatewayTurnMixin
    from gateway.session_ingress import executing_admission
    from gateway.session_results import execution_result
    monkeypatch.setattr("agent.memory_manager.group_memory_capture", lambda: capture)
    receipt = {}

    def hand_back(authority, ref):
        runner, live = authority.runner, authority.sessions[ref.session_id]
        key, source = live.route, live.source
        assert not source.shared_session
        agent, joined = _agent(), replace_source(source, shared_session=not counted, shared_unproven=not counted)
        assert steer_with_provenance(agent, agent.steer, "BRAVO", internal=False, event=MessageEvent(text="BRAVO", source=joined))
        tokens = executing_admission.set(True), execution_result.set({"result": receipt})
        try:
            if way == "evicted":
                runner._agent_cache = {key: (agent, "sig")}
                assert runner._take_steer_before_eviction(key, source) is None
            else:
                text = agent._drain_pending_steer()
                meta = leftover_steer_display_metadata(agent, text)
                result = {"compression_exhausted": True, "pending_steer": text, inbound_record.LEFTOVER_STEER_META: meta}
                adapter = runner._delivery_adapter_for(source)
                if way == "exhausted":
                    assert runner._defer_past_failed_settlement(result, adapter, source, key, None)
                else:
                    event = None if way == "parked" else GatewayTurnMixin._leftover_steer_event(text, meta, source, None)
                    if event is not None:
                        from gateway import queue_mgmt
                        queue_mgmt.mark_inflight(runner, key, event)
                    assert runner._park_past_failed_settlement(
                        result, adapter, source, key, event, None, steer_queued=event is not None)
        finally:
            execution_result.reset(tokens[1])
            executing_admission.reset(tokens[0])
        assert receipt == {"pending_steer": "BRAVO"}
        if count_after:
            inbound_record.recounted(live, dataclasses.replace(COUNTED_MATRIX, members_counted_at=9.0))
    dm = dict(chat_id="7", chat_type="dm", user_id="42", user_name="Dana Example")
    event = await _client_turn(tmp_path, monkeypatch, dm, "BRAVO", before=hand_back)
    assert (event.source.shared_session, event.source.shared_unproven) == flags
    assert getattr(event, "_senders", None) == (UNKNOWN if flags[0] else None)


@pytest.mark.parametrize("ticketed", ["steer", "redirect"])
def test_a_clients_queued_steer_after_a_chat_steer_is_delivered(monkeypatch, ticketed):
    agent = _agent()
    assert steer_with_provenance(agent, agent.steer, "please order masks", internal=False, event=_event(*LEE))
    monkeypatch.setattr(session_queued_controls, "_receiving_agent", lambda *a: agent)
    authority = SimpleNamespace(steer_transfers={"s": (1, {"adm": False})})
    assert session_queued_controls._deliver(authority, "s", 1, agent, "adm", "DESKTOP WORDS", ticketed == "redirect") == (True, True)
    assert agent._drain_pending_steer() == "please order masks\nDESKTOP WORDS"
    assert [part.ticket for part in agent._steer_last_drain[1]] == [None, "adm"]


@pytest.mark.asyncio
@pytest.mark.parametrize("opener", [DANA, (*DANA, *GROUP_DM)])
async def test_the_label_of_a_queued_follow_up_is_not_stored(documents, opener):
    """Lee's message waited for Dana's turn and runs right behind it, in the same call."""
    def queue(_agent, runner):
        [adapter] = runner.adapters.values()
        adapter._pending_messages[KEY] = _event(*LEE, *opener[4:])
    _first, followed = await documents("steer", opener=opener, during=queue, arrives=True)
    assert _parts(followed) == ("Telegram, sender Lee", "user: > please order masks")


# ---- a bracket the user typed himself

MILK = "[ ] buy milk"


@pytest.mark.asyncio
@pytest.mark.parametrize("attribute", [True, False])
@pytest.mark.parametrize("kind", ["group", "group dm", "dm"])
@pytest.mark.parametrize("writer", ["chat", "client", "unread client steer"])
async def test_a_bracket_the_user_typed_stays(documents, writer, kind, attribute):
    opener = _event("U1", "Dana Example", MILK, "m1", False, kind)
    if writer == "client":
        vars(opener).update(inbound_record.client_writers(opener.source, MILK))
    if writer == "unread client steer":
        _, document = await documents("steer", MILK, opener=(*DANA, False, kind), attribute=attribute, arrives=True)
    else:
        [document] = await documents("steer", opener=opener, attribute=attribute, arrives=True)
    user = _parts(document)[1] if attribute else document.partition("\n\n")[0]
    assert user == ("user: > " if attribute and kind != "dm" else "user: ") + MILK


@pytest.mark.asyncio
async def test_a_bracket_stays_in_a_turn_of_several(documents):
    [document] = await documents("interrupt", _event(*LEE), MILK, opener=("U1", "Dana Example", MILK, "m1"), arrives=True)
    user = _parts(document)[1]
    assert user.startswith(f"user: Dana Example: > {MILK}\n\nLee, during the turn: > ")
    assert user.endswith(f"an unknown sender, during the turn: > {MILK}")


@pytest.mark.asyncio
@pytest.mark.parametrize("attribute", [True, False])
async def test_a_long_label_of_a_merged_turn_is_not_stored(documents, attribute):
    """The names of a batch's senders have no length limit; a bracket one of them typed stays."""
    people = [_event(f"U{n}", f"{name} of the northern warehouse team", MILK, f"m{n}", *GROUP_DM)
              for n, name in enumerate(("Dana", "Lee", "Kim"), 1)]
    [document] = await documents("steer", opener=merge_user_events(people), attribute=attribute, arrives=True)
    user = _parts(document)[1] if attribute else document.partition("\n\nassistant: ")[0]
    assert user.count(MILK) == 3 and "warehouse team and" not in user
    assert attribute or ORIGIN.sub("", user).startswith(f"user: {MILK}")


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
                                  "Dana\u3164 Example", "Dana Example\ua4fd", "\uff24\uff41\uff4e\uff41 Example"])
async def test_an_account_whose_name_looks_like_danas_gets_its_id(documents, name):
    [document] = await documents("interrupt", _event("U2", name, "I approve the refill", "m2"))
    assert "Dana Example (U1): > I ordered gloves" in document and "(U2), during the turn: > " in document


def test_two_names_the_provider_writes_alike_are_told_apart():
    from plugins.memory.mem0.attribution import _plain
    names = ["Dana", "Dana!", "D:ana", "Dana\u02d0", "\U0001f642Dana", "Dana\u2122", "Dana-", "DANA", "D\u00e4na", "!!", "\u20ac",
             "Dana\u20a8", "Da\u0308na", "Da\u0903\u0308na"]
    for one in names:
        for other in names:
            if _plain(one) == _plain(other):
                assert sender_names([[("U1", one), ("U2", other)]]) == [[f"{one} (U1)", f"{other} (U2)"]]
    assert sender_names([[("U1", "Dana"), ("U2", "Lee")]]) == [["Dana", "Lee"]]


@pytest.mark.parametrize("one, other", [("Zo\u00eb", "Zoe\u0308"), ("Lee", "\uff2c\uff45\uff45"), ("\u30ac", "\uff76\uff9e")])
def test_one_name_in_two_encodings_is_told_apart(one, other):
    """An accent as a character of its own; full-width letters; half-width kana."""
    assert sender_names([[("U1", one), ("U2", other)]]) == [[f"{one} (U1)", f"{other} (U2)"]]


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


def _stored(tmp_path):
    """The shared flag of the one session, as the next start reads it."""
    again = SessionStore(tmp_path / "sessions", GatewayConfig(sessions_dir=tmp_path / "sessions"))
    again._ensure_loaded()
    [entry] = again._entries.values()
    again.close_all_db_handles()
    return entry.origin.shared_session, entry.origin.shared_unproven


def test_a_dm_that_became_a_group_dm_is_still_one_after_a_restart(store, tmp_path):
    store._write_sessions_json = True   # gateway.write_sessions_json: the mirror says it too
    store.get_or_create_session(dataclasses.replace(SLACK_GROUP_DM, shared_session=False))
    assert _stored(tmp_path) == (False, False)
    store.get_or_create_session(SLACK_GROUP_DM, touch_activity=False)   # only a person's message says so
    assert _stored(tmp_path) == (False, False)
    store.get_or_create_session(SLACK_GROUP_DM)
    assert _stored(tmp_path) == (True, False)
    store.drain_sessions_json_writes()
    mirror = json.loads((tmp_path / "sessions" / "sessions.json").read_text())
    assert [e["origin"]["shared_session"] for e in mirror.values() if isinstance(e, dict) and "origin" in e] == [True]


UNCOUNTED = SessionSource(platform=Platform.MATRIX, chat_id="!r:example.org", chat_type="dm", user_id="@dana:example.org",
                          user_name="Dana", shared_session=True, shared_unproven=True)


@pytest.mark.parametrize("opened", [True, False])
def test_a_failed_member_count_is_not_stored(store, tmp_path, opened):
    """Matrix calls a DM shared when it cannot count the members: true for that message only."""
    counted = dataclasses.replace(UNCOUNTED, shared_session=False, shared_unproven=False)
    if opened:
        store.get_or_create_session(counted)
    store.get_or_create_session(UNCOUNTED)
    assert UNCOUNTED.shared_session   # /yolo still reads it off the message
    assert _stored(tmp_path) == (False, False)
    assert inbound_record.share_as_stored(SimpleNamespace(session_store=store), counted).shared_session is False


def test_a_failed_member_count_does_not_unshare_a_group_dm(store, tmp_path):
    store.get_or_create_session(dataclasses.replace(UNCOUNTED, shared_unproven=False))
    store.get_or_create_session(UNCOUNTED)
    assert _stored(tmp_path) == (True, False)
    source = inbound_record.share_as_stored(SimpleNamespace(session_store=store), dataclasses.replace(UNCOUNTED))
    assert (source.shared_session, source.shared_unproven) == (True, False)


async def _matrix_dm(tmp_path, monkeypatch, *counts, flagged=False):
    """Dana writes once per member count into a Matrix direct room, then a Desktop client does. The client's event, what
    the model is shown (label, session prompt) of her last message and of the client's, and the stored flag.
    *flagged*: an older build had stored the room as shared."""
    from gateway.session_ingress_context import native_callback, register_transport_home
    runner, authority = await _authority(tmp_path, monkeypatch)
    adapter = _matrix_adapter(None)
    runner.adapters = {Platform.MATRIX: adapter}
    runner._wire_adapter_handlers(adapter)
    register_transport_home(runner, None, tmp_path)
    monkeypatch.setenv("MATRIX_ALLOWED_USERS", "@dana:example.org")
    try:
        for number, members in enumerate(counts):
            async def count(_room, members=members):
                return members
            monkeypatch.setattr(adapter, "_get_room_member_count", count)
            adapter._invalidate_room_identities()   # as a join, a leave or the cache's age does
            source = (await adapter._resolve_message_context(
                ROOM, "@dana:example.org", f"$e{number}", "hi", {"msgtype": "m.text", "body": "hi"}, {}))[5]
            if flagged and not number:
                runner.session_store.get_or_create_session(
                    dataclasses.replace(source, shared_session=True, shared_unproven=False, members_counted_at=None))
            human = MessageEvent(text="hi", source=source, message_id=f"$e{number}")
            with native_callback(runner, human, tmp_path):
                await authority.admit_native(human)
        entry = runner.session_store.lookup_by_session_key(runner.session_store._generate_session_key(source))
        event = await _viewer_writes(authority, monkeypatch, SessionRef("default", authority.logical_owner(entry.session_id)))
        return event, _shown(source), _shown(event.source), entry.origin.shared_session
    finally:
        runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize("counts, flagged", [((3, 2), False), ((2, 3, 2), False), ((2,), True), ((None, 2), True)])
async def test_a_matrix_dm_counted_at_two_is_one_persons_again(tmp_path, monkeypatch, counts, flagged):
    """Somebody left, or the flag came from a failed count: the client's turn has the prompt of a DM never shared, so
    the prompt cache holds between the two."""
    event, hers, clients, stored = await _matrix_dm(tmp_path / "a", monkeypatch, *counts, flagged=flagged)
    _event, (label, prompt), _clients, _stored = await _matrix_dm(tmp_path / "b", monkeypatch, 2)
    never = label, prompt.replace(str(tmp_path / "b"), str(tmp_path / "a"))   # the prompt names the home's cron folder
    assert clients == hers == never and "Multi-user" not in never[1]
    assert stored is False and getattr(event, "_senders", None) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("counts, flagged", [((None,), True), ((3, None), False), ((3, 3), False), ((2, 3), False)])
async def test_a_shared_matrix_dm_not_counted_at_two_stays_shared(tmp_path, monkeypatch, counts, flagged):
    event, hers, clients, stored = await _matrix_dm(tmp_path, monkeypatch, *counts, flagged=flagged)
    assert stored is True and event._senders == UNKNOWN and "Multi-user" in clients[1]
    if counts[-1]:
        assert hers == ("[Admin] hi", clients[1])


@pytest.mark.asyncio
@pytest.mark.parametrize("hers", ["ends", "is admitted late", "is still looked up live"])
async def test_an_older_count_of_two_does_not_unshare_a_matrix_dm(tmp_path, monkeypatch, hers):
    """Dana's message was counted before Lee joined and sent a command. Whatever resolves her session for that message
    afterwards (the hooks after her turn, a slow admission) brings no news about the room; her next message does."""
    from gateway.session_ingress_context import native_callback, register_transport_home
    runner, authority = await _authority(tmp_path, monkeypatch)
    adapter = _matrix_adapter(None)
    runner.adapters = {Platform.MATRIX: adapter}
    runner._wire_adapter_handlers(adapter)
    register_transport_home(runner, None, tmp_path)
    monkeypatch.setenv("MATRIX_ALLOWED_USERS", "@dana:example.org")
    store = runner.session_store

    async def arrives(who, members, number):
        async def count(_room):
            return members
        monkeypatch.setattr(adapter, "_get_room_member_count", count)
        adapter._invalidate_room_identities()
        source = (await adapter._resolve_message_context(
            ROOM, who, number, "hi", {"msgtype": "m.text", "body": "hi"}, {}))[5]
        return MessageEvent(text="hi", source=source, message_id=number)

    async def admit(event):
        with native_callback(runner, event, tmp_path):
            await authority.admit_native(event)

    def shared():
        return store.lookup_by_session_key(key).origin.shared_session
    try:
        await admit(first := await arrives("@dana:example.org", 2, "$1"))
        key = store._generate_session_key(first.source)
        dana = await arrives("@dana:example.org", 2, "$2") if hers == "is admitted late" else first
        await runner._handle_status_command(await arrives("@lee:example.org", 3, "$3"))
        assert shared() is True
        if hers == "ends":
            source = SessionSource.from_dict(dana.source.to_dict())   # a turn runs on the source its queue row restored
            await runner._run_post_turn_hooks(
                agent_result={"final_response": "done", "completed": True}, source=source, is_internal=False, event=dana)
        elif hers == "is admitted late":
            await admit(dana)
        else:
            store.get_or_create_session(dana.source)
        assert shared() is True
        wake = runner._build_process_event_source(
            {"session_key": key, "platform": "matrix", "chat_id": ROOM, "chat_type": "dm"})
        assert inbound_record.turn_writers(wake)[1]   # memory_capture: false keeps this turn out
        ref = SessionRef("default", authority.logical_owner(store.lookup_by_session_key(key).session_id))
        event = await _viewer_writes(authority, monkeypatch, ref)
        assert event._senders == UNKNOWN and "Multi-user" in _shown(event.source)[1]
        await admit(await arrives("@dana:example.org", 2, "$4"))   # Lee left
        assert shared() is False
    finally:
        store.close_all_db_handles()


@pytest.mark.parametrize("uncounted", [
    dict(message_id=None), dict(platform=Platform.SLACK, message_id="m1")], ids=["rebuilt source", "another platform"])
def test_only_a_counted_matrix_message_unshares_a_dm(store, tmp_path, uncounted):
    """A hand-off or a cron delivery into the room rebuilds its source and counts nobody."""
    source = dataclasses.replace(UNCOUNTED, shared_unproven=False, **uncounted)
    store.get_or_create_session(source)
    store.get_or_create_session(dataclasses.replace(source, shared_session=False))
    assert _stored(tmp_path) == (True, False)


def test_a_failed_member_count_survives_the_admission_queue():
    assert SessionSource.from_dict(UNCOUNTED.to_dict()) == UNCOUNTED
    assert "shared_unproven" not in SLACK_GROUP_DM.to_dict()


# ---- the model is shown who writes in a group DM

def _shown(source):
    return (inbound_record.label_sender(GatewayConfig(), _message(source), source, "hi"), build_session_context_prompt(build_session_context(source, GatewayConfig())))


def test_the_model_is_shown_who_writes_in_a_group_dm():
    dana, lee = _shown(SLACK_GROUP_DM), _shown(dataclasses.replace(SLACK_GROUP_DM, user_id="U2", user_name="Lee"))
    assert (dana[0], lee[0]) == ("[Dana | Slack user <@U1>] hi", "[Lee | Slack user <@U2>] hi")
    assert dana[1] == lee[1]   # the prompt names nobody: it would change with every sender
    assert "messages are prefixed with [sender name]" in dana[1] and "group DM: G0MPIM1" in dana[1]


@pytest.mark.parametrize("source", [dataclasses.replace(SLACK_GROUP_DM, shared_session=False), UNCOUNTED])
def test_a_dm_of_one_person_or_an_uncounted_one_shows_no_labels(source):
    label, prompt = _shown(source)
    assert label == "hi" and "DM with Dana" in prompt and "**User:**" in prompt and "[sender name]" not in prompt


@pytest.mark.parametrize("client", [True, False])
def test_the_model_is_not_told_the_opener_wrote_a_clients_text(client):
    from gateway.run_inbound import GatewayInboundMixin
    runner = type("R", (GatewayInboundMixin,), {"config": GatewayConfig()})()
    event = _message(SLACK_GROUP_DM, **(inbound_record.client_writers(SLACK_GROUP_DM, "x") if client else {}))
    shown = runner._prefix_inbound_sender_context(event, event.source, "x")
    assert (shown, event._sender_labelled) == (("x", False) if client else ("[Dana | Slack user <@U1>] x", True))


@pytest.mark.parametrize("others, label", [
    ([("U2", "Lee")], "Dana | Slack user <@U1> and Lee | Slack user <@U2>"),
    ([("U1", "Dana")], "Dana | Slack user <@U1>"),
    ([("U2", "Lee] [x"), ("U1", "Dana R")], "Dana R | Slack user <@U1> and Lee x | Slack user <@U2>")])
def test_the_model_is_shown_everyone_who_wrote_in_a_merged_turn(others, label):
    batch = merge_user_events([_message(dataclasses.replace(SLACK_GROUP_DM, user_id=i, user_name=n))
                               for i, n in [("U1", "Dana"), *others]])
    shown = inbound_record.label_sender(GatewayConfig(), batch, batch.source, batch.text)
    assert shown == f"[{label}] {batch.text}"
    assert MemoryManager._strip_harness_metadata(shown) == batch.text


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


def test_capture_off_drops_only_the_turn_whose_members_could_not_be_counted(monkeypatch):
    monkeypatch.setattr("agent.memory_manager.group_memory_capture", lambda: False)
    manager, kept = MemoryManager(), []
    manager._chat_type = "dm"
    manager._providers = [SimpleNamespace(name="kept", sync_turn=lambda user, reply, *, session_id: kept.append(user))]
    for text, shared in (("one", None), ("two", True), ("three", None), ("four", None)):
        manager.sync_all(text, "reply", session_id="s", turn_shared=shared)
    manager.flush_pending(timeout=10)
    assert kept == ["one", "three", "four"]


COUNTED = dataclasses.replace(UNCOUNTED, shared_session=False, shared_unproven=False)
PROVEN = dataclasses.replace(UNCOUNTED, shared_unproven=False)


@pytest.mark.parametrize("sources, flags", [
    ((COUNTED, UNCOUNTED), (True, True)), ((UNCOUNTED, COUNTED), (True, True)), ((COUNTED, COUNTED), (False, False)),
    ((COUNTED, PROVEN), (True, False)), ((UNCOUNTED, PROVEN), (True, False)), ((COUNTED, UNCOUNTED, PROVEN), (True, False))])
def test_a_merged_turn_is_shared_when_one_of_its_messages_is(sources, flags):
    """display.queue_release_mode: merged. The queued messages keep what their own count said."""
    events = [_message(source) for source in sources]
    merged = merge_user_events(events)
    assert (merged.source.shared_session, merged.source.shared_unproven) == flags
    assert [e.source for e in events] == list(sources) and (COUNTED.shared_session, UNCOUNTED.shared_unproven) == (False, True)


def test_a_merged_turn_is_as_new_as_its_newest_count():
    """Else a count between the two could take the flag back that the batch raised."""
    dana, lee = (dataclasses.replace(source, members_counted_at=at) for source, at in ((COUNTED, 1.0), (PROVEN, 3.0)))
    assert merge_user_events([_message(dana), _message(lee)]).source.members_counted_at == 3.0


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
