"""A captured fact names the chat message it came from, and recall can show it (``show_source_message``; t_cc9829a1).

The capture half runs real gateway turns (the ``documents`` rig: only the model call is faked) against a local HTTP store.
"""

import dataclasses
import json
from types import SimpleNamespace

import pytest

from gateway import session_queue_batch
from gateway.config import Platform
from gateway.inbound_record import mark_merged, turn_message
from gateway.platforms.base import MessageEvent
from gateway.session import SessionSource
from gateway.session_context import _SESSION_TURN_EVENT
from gateway.session_envelope import restore_native
from gateway.session_ingress_media import ingress_fingerprint
from persistence.authority.vocabulary import retry_input
from plugins.memory.mem0 import owner_rule, source_message
from tests.gateway import test_captured_turn_names_each_sender as rig
from tests.gateway.test_captured_turn_names_each_sender import DANA, _event
from tests.plugins.memory.test_mem0_owner_rule import UNCITED, _fact, _recall

documents, make, stores = rig.documents, rig.make, rig.stores  # fixtures

DISCORD = "1588219393949704336"
SAID = {"source_platform": "discord", "source_chat_id": "1577704529552605195", "source_message_id": DISCORD,
        "source_message_rule": "only"}


def _dana(text, message_id, **kw):
    return _event("U1", "Dana Example", text, message_id, **kw)


def _source_keys(store):
    return [{k: v for k, v in doc["metadata"].items() if k.startswith(("source_message", "source_platform", "source_chat"))}
            for doc in store.docs.values()]


@pytest.mark.asyncio
async def test_a_captured_turn_names_its_message(documents, stores):
    await documents("steer", opener=_dana("the NAS is in the garage", "501"))
    assert _source_keys(stores[1]) == [{"source_platform": "telegram", "source_chat_id": "-1001",
                                        "source_message_id": "501", "source_message_rule": "only"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("texts, picked, rule", [
    (("", "the NAS is in the garage", ""), "502", "only_with_words"),   # two photos around the one message with text
    (("the NAS is in the garage", "and it is blue"), "501", "first"),
])
async def test_a_batch_says_how_its_message_was_picked(documents, stores, texts, picked, rule):
    first, *more = (_dana(text, str(501 + n)) for n, text in enumerate(texts))
    for event in more:
        mark_merged(first, event)
        first.text = f"{first.text}\n{event.text}".strip()
    first.message_id = str(500 + len(texts))   # a debounced batch takes its last message's id
    await documents("steer", opener=first)
    [keys] = _source_keys(stores[1])
    assert (keys["source_message_id"], keys["source_message_rule"]) == (picked, rule)
    assert keys["source_message_ids"] == ", ".join(str(501 + n) for n in range(len(texts)))


@pytest.mark.asyncio
async def test_a_turn_corrected_while_it_ran_names_its_first_message(documents, stores):
    await documents("interrupt", _dana("no, the shed", "502"), opener=_dana("the NAS is in the garage", "501"))
    [keys] = _source_keys(stores[1])
    assert (keys["source_message_id"], keys["source_message_rule"]) == ("501", "first")


@pytest.mark.asyncio
@pytest.mark.parametrize("opener", [
    _dana("card t_1 is done", "501", internal=True),        # the gateway's own notice
    _dana("typed in the app", "5777b7ead1344c0f"),          # a Desktop client's request id
])
async def test_a_turn_no_chat_message_opened_names_none(documents, stores, opener):
    await documents("steer", opener=opener)
    assert _source_keys(stores[1]) == [{}]


def _turn(event, message_id, api=None):
    token = _SESSION_TURN_EVENT.set(event)
    try:
        return turn_message(api, event.source, message_id)
    finally:
        _SESSION_TURN_EVENT.reset(token)


def test_the_ids_of_a_batch_survive_a_restart_or_are_said_to_be_lost():
    source = SessionSource(platform=Platform.DISCORD, chat_id="1", chat_type="thread", user_id="U1")
    first, second = (MessageEvent(text="words", source=source, message_id=DISCORD[:-1] + n) for n in "67")
    mark_merged(first, second)
    row = {"text": "words", "native_text_v1": json.loads(json.dumps({
        "source": {**source.to_dict(), "is_bot": False}, "timestamp": first.timestamp.isoformat(),
        "event": {"message_id": first.message_id}, "messages": first._messages}))}
    replayed = restore_native(row)
    assert source_message.metadata(_turn(replayed, first.message_id)) == source_message.metadata(_turn(first, first.message_id))
    lost = source_message.metadata(_turn(dataclasses.replace(first, _messages=None), first.message_id))
    assert (lost["source_message_id"], lost["source_message_rule"]) == (first.message_id, "one_of_several")


def _row(text, message_id, **native):
    return {"admission_id": message_id, "request_id": message_id, "seq": int(message_id), "principal_id": "U1",
            "payload": {"text": text, "native_text_v1": {"event": {"message_id": message_id}, "source": {}, **native}}}


def test_the_ids_change_neither_the_retry_identity_nor_the_queue_batch(monkeypatch):
    monkeypatch.setattr("gateway.platforms.base._reply_anchor_for_event", lambda _event: "topic")
    live = SimpleNamespace(source=SessionSource(platform=Platform.TELEGRAM, chat_id="7"))
    plain, joined = _row("a", "501"), _row("a", "501", messages=[["500", True], ["501", True]])
    assert retry_input(plain["payload"]) == retry_input(joined["payload"])
    assert ingress_fingerprint(plain["payload"]) == ingress_fingerprint(joined["payload"])
    assert session_queue_batch._native_key(live, plain) == session_queue_batch._native_key(live, joined) is not None


def test_queued_messages_that_run_as_one_turn_are_all_named():
    rows = [_row("a", "501"), _row("b\nc", "503", messages=[["502", True], ["503", True]])]
    claim = session_queue_batch.compile_claim(rows[0], rows)
    said = claim["payload"]["native_text_v1"]["messages"]
    assert source_message.metadata({"platform": "telegram", "chat_id": "7", "messages": said}) == {
        "source_platform": "telegram", "source_chat_id": "7", "source_message_id": "501",
        "source_message_rule": "first", "source_message_ids": "501, 502, 503"}
    assert "messages" not in rows[0]["payload"]["native_text_v1"]   # the committed row stays as it was


def test_only_this_turns_own_chat_message_counts():
    source = SessionSource(platform=Platform.DISCORD, chat_id="1", chat_type="thread", user_id="U1")
    event = MessageEvent(text="words", source=source, message_id=DISCORD)
    assert _turn(event, DISCORD, api={"requested": True}) is None and _turn(event, None) is None
    assert _turn(event, "1588222964715753493")["messages"] == (("1588222964715753493", True),)   # a follow-up without an event


@pytest.mark.parametrize("platform, message_id, shown", [
    ("discord", DISCORD, f"Discord {DISCORD}"), ("telegram", "34428", "Telegram msg 34428"),
    ("matrix", "$abc:example.org", "matrix:$abc:example.org"), ("matrix", "$a] [source: 1", None), ("slack", "1.2", None)])
def test_a_reference_is_written_as_its_reader_takes_it(platform, message_id, shown):
    meta = source_message.metadata({"platform": platform, "chat_id": "7", "messages": ((message_id, True),)})
    assert bool(meta) == bool(shown)
    assert source_message.field({"metadata": meta}, {"show_source_message": True}) == ({"captured_from": shown} if shown else {})


def test_recall_shows_the_message_only_when_switched_on(stores, make):
    _, hs, _ = stores
    _fact(hs, "said", "The NAS is blue.", **SAID)
    _fact(hs, "batch", "The NAS is loud.", **{**SAID, "source_message_rule": "first"})
    _fact(hs, "rule", UNCITED, **SAID)
    _fact(hs, "bare", "The NAS is old.")
    rows, _, auto = _recall(make("hindsight"))
    assert "captured" not in auto + json.dumps(rows)
    rows, _, auto = _recall(make("hindsight", show_source_message=True))
    ref = f"Discord {DISCORD}"
    assert {r["id"]: r.get("captured_from") for r in rows} == {
        "said": ref, "batch": f"{ref}, one of several messages", "rule": ref, "bare": None}
    lines = auto.split("\n")
    assert f"- The NAS is blue. [captured from {ref}]" in lines and "- The NAS is old." in lines
    # Where it was heard is no proof of a rule: the label stays, and supersedes still finds the stored text.
    [rule] = [line for line in lines if UNCITED in line]
    assert rule == f"- {UNCITED} [{owner_rule.LABEL}] [captured from {ref}]"
    assert owner_rule.unlabelled(rule[2:]) == UNCITED


def test_one_line_per_text_carries_its_latest_message(stores, make):
    _, hs, _ = stores
    for doc, day, message_id in (("a", "2026-11-02", DISCORD), ("b", "2026-12-22", "1588222964715753493")):
        _fact(hs, doc, "The NAS is blue.", **{**SAID, "source_message_id": message_id})
        next(f for f in hs.facts.values() if f["document_id"] == doc)["mentioned_at"] = f"{day}T20:00:00+00:00"
    _, _, auto = _recall(make("hindsight", show_source_message=True, show_learned_date=True))
    assert [line for line in auto.split("\n") if "NAS" in line] == [
        "- (learned 2026-12-22) The NAS is blue. [captured from Discord 1588222964715753493]"]
