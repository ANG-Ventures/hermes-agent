"""A captured fact names the chat message, or messages, it came from, and memory_search can show it (``show_source_message``).

The capture half runs real gateway turns (the ``documents`` rig: only the model call is faked) against a local HTTP store.
"""

import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from agent.agent_runtime_helpers import note_steer_injected
from agent.interrupt_control import take_back_undispatched_steers
from agent.turn_author import joined_messages
from agent.voice_turn_route import spoken_steer_row
from fabric.connector.core import encode_frame, event_to_wire
from gateway import session_queue_batch
from gateway.config import Platform
from gateway.fork_ext.restart_followups import event_fields, event_kwargs
from gateway.inbound_record import KEY, mark_edited, mark_merged, one_message, turn_message
from gateway.platforms.base import MessageEvent
from gateway.relay.ws_transport import _event_from_wire
from gateway.run import GatewayRunner
from gateway.run_busy import leftover_steer_display_metadata, steer_with_provenance
from gateway.session import SessionSource
from gateway.session_context import _SESSION_TURN_EVENT
from gateway.session_envelope import _snapshot_native, restore_native
from gateway.session_ingress_media import ingress_fingerprint
from persistence.authority.vocabulary import retry_input
from plugins.memory.mem0 import source_message
from plugins.platforms.telegram.adapter import TelegramAdapter
from tests.gateway import test_captured_turn_names_each_sender as rig
from tests.gateway.test_captured_turn_names_each_sender import _event
from tests.gateway.test_steer_inbound_record import _agent
from tests.plugins.memory.test_mem0_hindsight_backend import _call, _save
from tests.plugins.memory.test_mem0_owner_rule import UNCITED, _fact, _recall

documents, make, stores = rig.documents, rig.make, rig.stores  # fixtures

DISCORD = "1588219393949704336"
NAMED = {"platform": "discord", "chat_id": "1577704529552605195", "message_id": DISCORD}
SAID = {f"source_{key}": value for key, value in NAMED.items()}
ON = {"capture_provenance": True}


def _dana(text, message_id, **kw):
    return _event("U1", "Dana Example", text, message_id, **kw)


def _named(message_id, *more):
    return {"source_platform": "telegram", "source_chat_id": "-1001", "source_message_id": message_id,
            **({"source_message_ids": " ".join((message_id, *more))} if more else {})}


def _source_keys(store):
    """What each stored turn says of its message, by the turn's order."""
    return [{k: v for k, v in doc["metadata"].items() if k.startswith(("source_message", "source_platform", "source_chat"))}
            for doc in sorted(store.docs.values(), key=lambda doc: "Noted 1." not in doc["content"])]


def _album(first, second):
    """Telegram's own merge: photos of one album, and a burst of single photos."""
    adapter, pending = SimpleNamespace(_merge_caption=TelegramAdapter._merge_caption, _event_session_key=lambda _e: "s"), {}
    for event in (first, second):
        TelegramAdapter._merge_into_pending(adapter, pending, "k", event)
    return pending["k"]


def _pair(comment, photo):
    """Telegram's own join of a comment and the file sent right after it."""
    photo.join_message(comment, leads=True)
    photo.text = f"{comment.text}\n{photo.text}"
    return photo


@pytest.mark.asyncio
async def test_a_captured_turn_names_its_message(documents, stores):
    await documents("steer", opener=_dana("the NAS is in the garage", "501"), **ON)
    assert _source_keys(stores[1]) == [_named("501")]


@pytest.mark.asyncio
@pytest.mark.parametrize("joined, named", [
    (lambda: _album(_dana("", "501"), _dana("the NAS is in the garage", "502")), ("501", "502")),   # the only caption is the second's
    (lambda: _pair(_dana("where is it?", "501"), _dana("the NAS is in the garage", "502")), ("502", "501")),   # the row's id leads
])
async def test_a_turn_of_several_messages_names_them_all(documents, stores, monkeypatch, joined, named):
    monkeypatch.setattr("plugins.platforms.telegram.telegram_batching.resolve_routing", lambda *_a, **_k: None)
    await documents("steer", opener=joined(), **ON)
    assert _source_keys(stores[1]) == [_named(*named)]


@pytest.mark.asyncio
@pytest.mark.parametrize("correction, named", [
    (_dana("no, the shed", "502"), _named("501", "502")),
    ("no, the shed", {}),   # typed in a Desktop client: no message to name
])
async def test_a_turn_corrected_while_it_ran_names_the_correction_too(documents, stores, correction, named):
    await documents("interrupt", correction, opener=_dana("the NAS is in the garage", "501"), **ON)
    assert _source_keys(stores[1]) == [named]


@pytest.mark.asyncio
async def test_a_turn_names_the_steer_its_model_read(documents, stores, monkeypatch):
    """The model calls a tool, so the steer goes in behind the result and the next request carries it."""
    answer = rig._reply

    def tool_call_first(text):
        reply = answer(text)
        if text == "Noted 1.":
            reply.choices[0].finish_reason = "tool_calls"
            reply.choices[0].message.tool_calls = [SimpleNamespace(
                id="c1", type="function", function=SimpleNamespace(name="no_such_tool", arguments="{}"))]
        return reply
    monkeypatch.setattr(rig, "_reply", tool_call_first)
    await documents("steer", _dana("no, the shed", "502"), _dana("the red one", "503"),
                    opener=_dana("the NAS is in the garage", "501"), **ON)
    assert _source_keys(stores[1]) == [_named("501", "502", "503")]


@pytest.mark.asyncio
async def test_a_steer_nobody_read_is_a_turn_with_its_own_message(documents, stores):
    steer = _dana("no, the shed", "502")
    steer.metadata = {KEY: {"message_id": "502"}}   # Telegram's own note of it
    await documents("steer", steer, opener=_dana("the NAS is in the garage", "501"), **ON)
    assert _source_keys(stores[1]) == [_named("501"), _named("502")]


@pytest.mark.asyncio
async def test_steers_nobody_read_are_a_turn_with_their_own_messages(documents, stores):
    """Nothing but ``_made_of`` names them: the turn has no message id, and neither has a single steer on Discord."""
    await documents("steer", _dana("no, the shed", "502"), _dana("the red one", "503"),
                    opener=_dana("the NAS is in the garage", "501"), **ON)
    assert _source_keys(stores[1]) == [_named("501"), _named("502", "503")]


@pytest.mark.asyncio
@pytest.mark.parametrize("record", [{}, {KEY: {"message_id": "502"}}])   # Discord's steer has none, Telegram's has one
async def test_a_connectors_batch_nobody_read_is_a_turn_that_names_none(documents, stores, record):
    """The connector sends the first message's id and does not say it joined others: no id says what the text is."""
    batch = _dana("no, the shed\nthe red one", "502")
    batch._one_message, batch.metadata = False, record
    await documents("steer", batch, opener=_dana("the NAS is in the garage", "501"), **ON)
    assert _source_keys(stores[1]) == [_named("501"), {}]


@pytest.mark.asyncio
@pytest.mark.parametrize("one_message, named", [(True, _named("502")), (False, {})])
async def test_an_unread_steer_that_runs_without_an_event_names_what_it_did(documents, stores, monkeypatch, one_message, named):
    """It is not queued: the turn's own result hands it on, and its row has the record's id."""
    monkeypatch.setattr(GatewayRunner, "_insert_leftover_steer", lambda *_a, **_k: False)
    steer = _dana("no, the shed", "502")
    steer._one_message, steer.metadata = one_message, {KEY: {"message_id": "502"}}
    await documents("steer", steer, opener=_dana("the NAS is in the garage", "501"), **ON)
    assert _source_keys(stores[1]) == [_named("501"), named]


@pytest.mark.asyncio
@pytest.mark.parametrize("answer, writer, named", [
    ("accepted", _dana("no, the shed", "502"), _named("501", "502")), ("accepted", None, {}),
    ("no answer", _dana("no, the shed", "502"), {})])
async def test_a_turn_codex_took_a_correction_into(documents, stores, monkeypatch, answer, writer, named):
    """Codex gets the words itself (``turn/steer``); without an answer nobody knows whether the turn read them."""
    sent = []

    def request_steer(text):
        sent.append(text)
        if answer == "no answer":
            raise TimeoutError
        return True

    def correct(agent, _runner):
        monkeypatch.setattr("agent.interrupt_control._ic_codex_method", lambda *_a: request_steer)
        assert steer_with_provenance(agent, agent.redirect, "no, the shed", internal=False, event=writer)
    await documents("steer", opener=_dana("the NAS is in the garage", "501"), during=correct, **ON)
    assert sent == ["no, the shed"] and _source_keys(stores[1]) == [named]


def _steered(*events, internal=False):
    """``(agent, messages)``: a turn that ``NAMED`` opened, with *events* steered in and put behind its tool result."""
    agent, messages = _agent(), []
    agent._turn_messages = [(None, NAMED)]
    for event in events:
        assert steer_with_provenance(agent, agent.steer, "no, the shed", internal=internal, event=event)
    text = agent._drain_pending_steer()
    messages.append(spoken_steer_row(agent, text))
    note_steer_injected(agent, text)
    return agent, messages


def _names(agent):
    return joined_messages(said for _part, said in agent._turn_messages)


STEERED = ["1588222964715753493", "1588222964715753494"]


def test_a_steer_the_model_reads_joins_the_turns_messages():
    agent, _ = _steered(*map(_discord, STEERED))
    assert _names(agent) == {**NAMED, "message_ids": [DISCORD, *STEERED]}


def _unread(*events):
    """The turn that *events* become when they were steered in and nobody read them."""
    agent, source = _agent(), _discord().source
    for event in events:
        assert steer_with_provenance(agent, agent.steer, "no, the shed", internal=False, event=event)
    meta = leftover_steer_display_metadata(agent, text := agent._drain_pending_steer())
    runner = object.__new__(GatewayRunner)
    runner._pinned_channel_inputs = lambda _key, prompt, source, internal: (prompt, source)
    runner._session_state = lambda _key: SimpleNamespace(turn=SimpleNamespace(running_event=lambda: None))
    return [GatewayRunner._leftover_steer_event(text, meta, source, None), runner._carry_over_event("k", source, text, meta)]


def _same(event, _monkeypatch):
    return event


def _from_spool(event, _monkeypatch):
    return _spooled(event)


def _from_row(event, monkeypatch):
    return restore_native(_stored(event, monkeypatch))


@pytest.mark.parametrize("kept", [_same, _from_spool, _from_row])
def test_an_unread_steer_keeps_what_was_known_of_its_message(monkeypatch, kept):
    batch, other_chat = _discord(STEERED[0], _one_message=False), _discord(STEERED[1])
    other_chat.source.chat_id = "700"
    for events, named in (([_discord(STEERED[0])], {**NAMED, "message_id": STEERED[0]}),
                          (map(_discord, STEERED), {**NAMED, "message_id": STEERED[0], "message_ids": STEERED}),
                          ([batch], None), ([_discord(STEERED[1]), batch], None), ([None], None),
                          ([_discord(STEERED[0]), other_chat], None)):
        event, carried_over = _unread(*events)
        assert _turn(kept(event, monkeypatch), None) == named
        # A row keeps no more of a carried-over steer than that it cannot tell.
        assert _turn(kept(carried_over, monkeypatch), None) == (None if kept is _from_row else named)


def test_an_unread_steer_joined_with_a_message_keeps_what_was_known():
    batch = _discord(STEERED[0], _one_message=False)
    for steer, named in ((_discord(STEERED[0]), {**NAMED, "message_ids": [DISCORD, STEERED[0]]}), (batch, None)):
        for unread in _unread(steer):
            assert _turn(_joined(unread), DISCORD) == named


def test_an_unread_steer_of_before_a_restart_joins_the_next_turn():
    """It comes back from the restart's spool without a message id of its own, and is steered into the next turn."""
    for unread in _unread(_discord(STEERED[0])):
        assert _names(_steered(_spooled(unread), _discord(STEERED[1]))[0]) == {**NAMED, "message_ids": [DISCORD, *STEERED]}


def test_a_follow_up_an_earlier_build_spooled_names_none():
    """It does not say whether a steer became it, and of which messages."""
    fields, _ = event_fields(_discord(STEERED[0]))
    del fields["_contributions"]
    assert _turn(MessageEvent(text="words", source=_discord().source, **event_kwargs(fields)), STEERED[0]) is None


@pytest.mark.parametrize("events", [
    ["said"], [None], ["batch"], ["other chat"], ["said", None], ["the opener again"]])
def test_steers_taken_back_unread_leave_the_turn_as_it_was(events):
    """Whatever they were: the model never got them."""
    other = _discord(STEERED[1])
    other.source.chat_id = "700"
    steers = {"said": _discord(STEERED[0]), "batch": _discord(STEERED[0], _one_message=False), "other chat": other,
              "the opener again": _discord(), None: None}
    agent, messages = _steered(*(steers[event] for event in events))
    assert take_back_undispatched_steers(agent, messages) == 1 and _names(agent) == NAMED


def test_a_steer_from_another_chat_ends_the_turns_messages():
    other = _discord(STEERED[0])
    other.source.chat_id = "700"
    for events in ([other], [other, _discord(STEERED[1])], [None]):   # None: words without a message
        assert _names(_steered(*events)[0]) is None


def test_a_notice_that_arrives_mid_turn_leaves_the_turns_message():
    assert _names(_steered(_discord(None, internal=True), internal=True)[0]) == NAMED


@pytest.mark.asyncio
@pytest.mark.parametrize("opener, config", [
    (_dana("card t_1 is done", "501", internal=True), ON),        # the gateway's own notice
    (_dana("typed in the app", "5777b7ead1344c0f"), ON),          # a Desktop client's request id
    (_dana("the NAS is in the garage", "501"), {}),               # capture_provenance off: Hindsight gets the date alone
])
async def test_a_turn_without_a_chat_message_or_the_switch_names_none(documents, stores, opener, config):
    await documents("steer", opener=opener, **config)
    assert _source_keys(stores[1]) == [{}]
    assert all("source_turn_at" in doc["metadata"] for doc in stores[1].docs.values())


def _turn(event, message_id, api=None):
    token = _SESSION_TURN_EVENT.set(event)
    try:
        return turn_message(api, message_id)
    finally:
        _SESSION_TURN_EVENT.reset(token)


def _discord(message_id=DISCORD, **kw):
    source = SessionSource(platform=Platform.DISCORD, chat_id=NAMED["chat_id"], chat_type="thread", user_id="U1")
    return MessageEvent(text="words", source=source, message_id=message_id, timestamp=datetime(2026, 12, 31), **kw)


def test_only_this_turns_own_chat_message_counts():
    assert _turn(_discord(), DISCORD) == NAMED
    assert _turn(_discord(), DISCORD, api={"requested": True}) is None and _turn(_discord(), None) is None
    for other in (_discord("1588222964715753493"), _discord(None, internal=True), None):   # the bound event is another turn's
        assert _turn(other, DISCORD) is None


def test_a_thread_opened_for_an_earlier_message_is_where_a_later_one_stands():
    """A leftover steer runs on the source of the turn it was written into."""
    event = _discord()
    event.source.auto_thread_created, event.source.parent_chat_id, event.source.message_id = True, "700", "1588222964715753493"
    assert _turn(event, DISCORD) == NAMED


def _stored(event, monkeypatch):
    """The admission row's payload, as the gateway writes it."""
    monkeypatch.setattr("gateway.session_envelope.reply_is_private", lambda *_a: False)
    runner = SimpleNamespace(session_store=SimpleNamespace(_generate_session_key=lambda _s: "k"), _adapter_for_source=lambda _s: None)
    return json.loads(json.dumps(_snapshot_native(runner, event, None, encoded_source={**event.source.to_dict(), "is_bot": False})))


def _spooled(event):
    """*event* as it comes back after a restart."""
    fields, refused = event_fields(event)
    assert refused is None
    return MessageEvent(text=event.text, source=event.source, **event_kwargs(json.loads(json.dumps(fields))))


def _joined(*others):
    event = _discord()
    mark_merged(event, *others)
    return event


@pytest.mark.parametrize("kept", [
    lambda event, _mp: event, lambda event, _mp: _spooled(event), lambda event, mp: restore_native(_stored(event, mp))])
def test_a_join_names_its_messages_only_in_one_chat_and_as_they_were_sent(monkeypatch, kept):
    other_chat, edited = _discord(STEERED[1]), _discord(STEERED[1])
    other_chat.source.chat_id = "700"
    mark_edited(edited)
    for last, named in ((_discord(STEERED[1]), {**NAMED, "message_ids": [DISCORD, *STEERED]}),
                        (other_chat, None), (edited, None), (_discord(None), None)):
        assert _turn(kept(_joined(_discord(STEERED[0]), last), monkeypatch), DISCORD) == named


def test_a_stored_row_says_whether_it_is_one_message(monkeypatch):
    joined = _discord()
    mark_merged(joined, _discord("1588222964715753493"))
    plain, batch = _stored(_discord(), monkeypatch), _stored(joined, monkeypatch)
    assert _turn(restore_native(plain), DISCORD) == NAMED
    assert _turn(restore_native(batch), DISCORD) == {**NAMED, "message_ids": [DISCORD, "1588222964715753493"]}
    earlier = json.loads(json.dumps(batch))
    del earlier["native_text_v1"]["one_message"]   # a row an earlier build wrote does not say
    assert _turn(restore_native(earlier), DISCORD) is None
    assert retry_input(plain) == retry_input(batch) and ingress_fingerprint(plain) == ingress_fingerprint(batch)


def _crossed(event):
    """*event* as the session host gets it from a connector."""
    return json.loads(encode_frame(event_to_wire(event, str)))


def test_a_connector_says_whether_it_sends_one_message():
    batch = _discord()
    mark_merged(batch, _discord("1588222964715753493"))
    one = _crossed(_discord())
    assert _turn(_event_from_wire(one), DISCORD) == NAMED
    assert _turn(_event_from_wire(_crossed(batch)), DISCORD) is None
    del one["one_message"]   # a connector of an earlier build does not say
    unknown = _event_from_wire(one)
    assert _turn(unknown, DISCORD) is None
    assert _turn(GatewayRunner._queued_turn_event(unknown, "words", False), DISCORD) is None   # its /queue


def test_queued_messages_that_run_as_one_turn_are_all_named(monkeypatch):
    monkeypatch.setattr("gateway.platforms.base._reply_anchor_for_event", lambda _event: "topic")
    joined = _discord("1588222964715753493")
    mark_merged(joined, _discord("1588222964715753494"))
    rows = [{"admission_id": e.message_id, "request_id": e.message_id, "seq": n, "principal_id": "U1",
             "payload": _stored(e, monkeypatch)} for n, e in enumerate((_discord(), joined))]
    live = SimpleNamespace(source=_discord().source)
    assert session_queue_batch._native_key(live, rows[0]) == session_queue_batch._native_key(live, rows[1]) is not None
    claim = session_queue_batch.compile_claim(rows[0], rows)
    event = restore_native(claim["payload"])
    assert _turn(event, DISCORD) == {**NAMED, "message_ids": [DISCORD, "1588222964715753493", "1588222964715753494"]}
    assert not one_message(event)
    del rows[1]["payload"]["native_text_v1"]["one_message"]   # its text was replaced in the queue
    assert _turn(restore_native(session_queue_batch.compile_claim(rows[0], rows)["payload"]), DISCORD) is None
    assert rows[0]["payload"]["native_text_v1"]["one_message"] is True   # the committed row stays as it was


@pytest.mark.parametrize("platform, chat_id, message_id, known", [
    ("discord", "7", DISCORD, True), ("telegram", "-1001", "42", True), ("telegram", "7", "42", True),
    ("matrix", "!r:example.org", "$abc:example.org", True), ("matrix", "!r:example.org", "$a b", False),
    ("telegram", None, "42", False), ("slack", "C1", "1.2", False)])
def test_search_shows_a_message_with_its_chat(platform, chat_id, message_id, known):
    """Telegram counts messages per chat: 42 of a group is not 42 of another chat."""
    named = {"platform": platform, "chat_id": chat_id, "message_id": message_id}
    row = {"metadata": source_message.metadata(named)}
    assert source_message.field(row, {"show_source_message": True}) == ({"captured_from": named} if known else {})


def test_search_shows_the_opener_and_the_turns_other_messages():
    metadata = source_message.metadata({**NAMED, "message_ids": [DISCORD, *STEERED]})
    assert metadata == {**SAID, "source_message_ids": " ".join([DISCORD, *STEERED])}   # a reader of SAID alone still works
    assert source_message.field({"metadata": metadata}, {"show_source_message": True}) == {
        "captured_from": {**NAMED, "more_messages": 2, "more_message_ids": STEERED}}
    assert source_message.metadata({**NAMED, "message_ids": [DISCORD, "5777b7ead1344c0f"]}) == {}   # one is no message


def test_a_list_of_the_opener_alone_is_a_turn_of_one_message():
    assert source_message.metadata({**NAMED, "message_ids": [DISCORD]}) == SAID
    row = {"metadata": {**SAID, "source_message_ids": DISCORD}}
    assert source_message.field(row, {"show_source_message": True}) == {"captured_from": NAMED}


def test_only_search_shows_the_message_and_only_when_switched_on(stores, make):
    _, hs, _ = stores
    _fact(hs, "said", "The NAS is blue.", **SAID)
    _fact(hs, "rule", UNCITED, **SAID)
    _fact(hs, "bare", "The NAS is old.")
    off, _, plain = _recall(make("hindsight"))
    rows, _, auto = _recall(make("hindsight", show_source_message=True))
    assert not any("captured_from" in row for row in off)
    assert {r["id"]: r.get("captured_from") for r in rows} == {"said": NAMED, "rule": NAMED, "bare": None}
    assert auto == plain   # no recalled line carries the id, so none can be saved back as the proof of a rule
    line = next(line for line in auto.split("\n") if UNCITED in line)
    assert "Nothing was stored" in _call(make("hindsight", show_source_message=True), "memory_conclude", conclusion=line)["error"]


def test_supersedes_retires_the_fact_it_names_to_the_letter(stores, make):
    _, hs, _ = stores
    _save(hs, "plain", "The NAS is blue.")
    _save(hs, "noted", "The NAS is blue. [captured from the rack log]")
    out = make("hindsight", supersedes_retires=True, show_source_message=True).remember(
        "The NAS is green.", supersedes="The NAS is blue. [captured from the rack log]")
    assert out["old_save"]["id"] == "whole:noted"
