"""Every store the gateway itself writes a person's words to holds no card number, CVC or expiry with
``security.mask_card_numbers_user_messages`` on (t_ed967b30). Each test writes the real store and reads it back: the
durable admission, a pool computer's waiting file and row, a stopped voice note's row, a failed Desktop turn's row and
the restart spool.
"""

import asyncio
import json
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from agent.redact_cards import mask_user_message_content, same_but_masked
from gateway import fabric_turn, inbound_record, written
from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.fork_ext import restart_followups
from gateway.platforms.event import MessageEvent
from gateway.run import GatewayRunner
from gateway.session import SessionSource, SessionStore
from gateway.session_authority import SessionAuthority, initialize_session_authority
from gateway.session_display import admit_display, display_turn_scope, worker_display_kwargs
from gateway.session_envelope import restore_native, snapshot_native
from persistence.core.errors import AuthorityRefusal
from persistence_assembly import close_stores_under
from tests.agent.test_redact_cards import VISA, _cfg
from tests.fabric.test_placed_turn_record import chat, sent_to
from tests.gateway import test_voice_stt_cancelled_by_stop as voice
from tests.gateway.fixtures.storage_handles import close_storage_handles, storage_handle  # noqa: F401
from tests.gateway.test_inbound_record_card_mask import HALVES, KNOB, MASKED, SAID, _CARD_TEXT, _spool
from tests.gateway.test_steer_inbound_record import _runner
from tests.waiting import async_wait_until
from hermes_cli.config import FailedConfigRead

LAST = VISA[-4:]
GLUED = f"{VISA}x"
WHATSAPP = "15551234567@s.whatsapp.net"
ON_OFF = pytest.mark.parametrize("masking", [True, False, "unreadable"])


def _setting(masking):
    """The owner's config: the setting on, off, or a file nobody can read (which masks)."""
    if masking == "unreadable":
        served = FailedConfigRead({"security": {KNOB: False}}, error=OSError("EIO"), fallback="defaults")
        return patch("hermes_cli.config.load_config_readonly", return_value=served)
    return _cfg(**{KNOB: masking})


@contextmanager
def _whatsapp(tmp_path, monkeypatch):
    """``(runner, message)``: a runner with a real WhatsApp adapter, and its events."""
    from plugins.platforms.whatsapp.adapter import WhatsAppAdapter
    monkeypatch.setenv("WHATSAPP_ALLOWED_USERS", "15551234567")
    monkeypatch.setattr(SessionAuthority, "_schedule", lambda self, ref: None)
    runner = GatewayRunner(GatewayConfig(sessions_dir=tmp_path / "sessions"))
    adapter = WhatsAppAdapter(PlatformConfig(enabled=True, extra={"session_path": str(tmp_path / "wa")}))
    adapter.gateway_runner, runner.adapters = runner, {Platform.WHATSAPP: adapter}

    def message(text, message_id="m1", **fields):
        return MessageEvent(text=text, message_id=message_id, **fields,
                            source=adapter.build_source(chat_id=WHATSAPP, user_id=WHATSAPP, chat_type="dm"))
    yield runner, message


# -- the durable admission of a queued chat message ---------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.usefixtures("durable_chat_queue")
@ON_OFF
async def test_the_admission_of_a_queued_message_holds_no_number(tmp_path, monkeypatch, masking):
    with _whatsapp(tmp_path, monkeypatch) as (runner, message):
        authority = await initialize_session_authority(runner, profile_id="default", instance_id="wa")
        event = message(SAID, reply_to_text="CVC: 817", channel_context=f"[Kim] {GLUED}",
                        metadata={"whatsapp_native": {"poll": {"question": SAID, "options": ["a"]}}},
                        _written=(written.Part("human", None, SAID),))
        try:
            with _setting(masking):
                receipt = await authority.admit_native(event)
                again = await authority.admit_native(event)   # the platform delivers it a second time
            [row] = authority.persistence.admissions.list(session_id=receipt.ref.session_id, pending_only=False)
        finally:
            close_stores_under(authority.persistence.scope.profile_dir)
    stored = json.dumps(row.payload)
    assert [secret in stored for secret in (VISA, "CVC: 817")] == [not masking] * 2
    assert row.payload["text"] == (MASKED if masking else SAID)
    assert again.admission_id == receipt.admission_id
    turn = restore_native(row.payload)
    assert written.fitted(turn) == ("human", None)
    assert event.text == SAID and event.metadata["whatsapp_native"]["poll"]["question"] == SAID


@pytest.mark.asyncio
async def test_an_admission_without_a_number_is_the_same_with_the_setting_on(tmp_path, monkeypatch):
    with _whatsapp(tmp_path, monkeypatch) as (runner, message):
        event = message("order 1234567890123456, CVC: 817", reply_to_text="exp 09/29", media_filenames=[])
        with _setting(True):
            on = snapshot_native(runner, event)
        with _setting(False):
            assert snapshot_native(runner, event) == on


@pytest.mark.asyncio
@pytest.mark.usefixtures("durable_chat_queue")
async def test_the_copy_an_admission_keeps_of_a_file_has_no_number_in_its_name(tmp_path, monkeypatch):
    """Prism 8908058c354e: the adapter's cached file has the document's name, and the retained copy took it."""
    from gateway.platforms.base import cache_document_from_bytes
    with _whatsapp(tmp_path, monkeypatch) as (runner, message):
        authority = await initialize_session_authority(runner, profile_id="default", instance_id="wa")

        def document():   # each delivery downloads it anew
            return message("the bill", media_urls=[cache_document_from_bytes(b"%PDF-1.4", f"{VISA}.pdf")],
                           media_types=["application/pdf"], media_filenames=[f"{VISA}.pdf"])
        try:
            with _setting(True):
                receipt = await authority.admit_native(document())
                again = await authority.admit_native(document())
            [row] = authority.persistence.admissions.list(session_id=receipt.ref.session_id, pending_only=False)
            [kept] = restore_native(row.payload).media_urls
        finally:
            close_stores_under(authority.persistence.scope.profile_dir)
    assert VISA not in json.dumps(row.payload) and kept.endswith(f"XXXXXXXXXXXX{LAST}.pdf")
    assert Path(kept).read_bytes() == b"%PDF-1.4"
    assert again.admission_id == receipt.admission_id


@pytest.mark.asyncio
@pytest.mark.usefixtures("durable_chat_queue")
@pytest.mark.parametrize("text", ["CVC: 817", f"ref {GLUED}", '{"cvc":817}'])
@pytest.mark.parametrize("contexts", [(f"Card: {VISA}", None), (None, f"Card: {VISA}")], ids=["gone", "new"])
async def test_a_redelivery_with_another_thread_context_is_the_same_message(tmp_path, monkeypatch, text, contexts):
    """Prism 8d872d602297: Slack fetches a thread's history anew, and the mask reads it."""
    with _whatsapp(tmp_path, monkeypatch) as (runner, message):
        authority = await initialize_session_authority(runner, profile_id="default", instance_id="wa")
        try:
            with _setting(True):
                first, again = [await authority.admit_native(message(text, channel_context=one)) for one in contexts]
                with pytest.raises(AuthorityRefusal):   # other words are another message
                    await authority.admit_native(message(f"{text} now", channel_context=contexts[1]))
        finally:
            close_stores_under(authority.persistence.scope.profile_dir)
    assert again.admission_id == first.admission_id


@pytest.mark.asyncio
@pytest.mark.usefixtures("durable_chat_queue")
async def test_with_the_setting_off_a_changed_cvc_is_another_message(tmp_path, monkeypatch):
    with _whatsapp(tmp_path, monkeypatch) as (runner, message):
        authority = await initialize_session_authority(runner, profile_id="default", instance_id="wa")
        try:
            with _setting(False):
                await authority.admit_native(message(f"{VISA}, CVC: 817"))
                with pytest.raises(AuthorityRefusal):
                    await authority.admit_native(message(f"{VISA}, CVC: 818"))
        finally:
            close_stores_under(authority.persistence.scope.profile_dir)


@pytest.mark.asyncio
@pytest.mark.usefixtures("durable_chat_queue")
async def test_with_the_setting_off_typed_mask_characters_are_words(tmp_path, monkeypatch):
    """Prism 1165523750d8: a changed request is no redelivery because the first one was typed with X's."""
    with _whatsapp(tmp_path, monkeypatch) as (runner, message):
        authority = await initialize_session_authority(runner, profile_id="default", instance_id="wa")
        try:
            with _setting(False):
                await authority.admit_native(message(f"pay XXXX XXXX XXXX {LAST}"))
                with pytest.raises(AuthorityRefusal):
                    await authority.admit_native(message(f"pay {HALVES[0]} {HALVES[1]}"))
        finally:
            close_stores_under(authority.persistence.scope.profile_dir)


OTHER = "5425233430109903"


@pytest.mark.asyncio
@pytest.mark.usefixtures("durable_chat_queue")
@pytest.mark.parametrize("contexts", [(VISA, None), (None, VISA), (VISA, OTHER)], ids=["gone", "new", "another"])
async def test_a_redelivery_is_the_same_message_when_the_context_marked_one_of_its_two_numbers(
        tmp_path, monkeypatch, contexts):
    """Prism 56b21081cede."""
    text = f"ref {GLUED} and {OTHER}x"
    with _whatsapp(tmp_path, monkeypatch) as (runner, message):
        authority = await initialize_session_authority(runner, profile_id="default", instance_id="wa")
        try:
            with _setting(True):
                first, again = [await authority.admit_native(message(text, channel_context=one)) for one in contexts]
        finally:
            close_stores_under(authority.persistence.scope.profile_dir)
    assert again.admission_id == first.admission_id


@pytest.mark.parametrize("one, other, same", [
    (f"{GLUED} {OTHER}x", f"XXXXXXXXXXXX{LAST}x {OTHER}x", True),
    ('{"cvc":817}', '{"cvc":"XXX"}', True),
    (f"{GLUED} CVC: 817", f"XXXXXXXXXXXX{LAST}x CVC: 818", False),
    ("size X", "size L", False),
    ("size X", "size 5", False),
])
def test_two_texts_are_the_same_only_when_the_mask_made_every_difference(one, other, same):
    assert same_but_masked(one, other) is same_but_masked(other, one) is same


@pytest.mark.asyncio
@pytest.mark.usefixtures("durable_chat_queue")
@pytest.mark.parametrize("fields", [
    {"text": f"pay XXXX XXXX XXXX {LAST}\nCVC: 817"},
    {"text": "CVC: 817", "reply_to_text": f"Card: XXXXXXXXXXXX{LAST}"},
], ids=["5ed4a4879681", "masked in the quote"])
async def test_the_admission_hides_a_cvc_beside_an_already_masked_card(tmp_path, monkeypatch, fields):
    with _whatsapp(tmp_path, monkeypatch) as (runner, message):
        authority = await initialize_session_authority(runner, profile_id="default", instance_id="wa")
        try:
            with _setting(True):
                receipt = await authority.admit_native(message(**fields))
            [row] = authority.persistence.admissions.list(session_id=receipt.ref.session_id, pending_only=False)
        finally:
            close_stores_under(authority.persistence.scope.profile_dir)
    assert "817" not in row.payload["text"] and "CVC: XXX" in row.payload["text"]


@pytest.mark.parametrize("text", [SAID, MASKED, "-".join("X" * 12 + LAST), "378" + "0" * 12])
def test_the_quick_look_lets_no_card_number_past(text):
    assert inbound_record.may_hold_card(MessageEvent(text=text))
    assert not inbound_record.may_hold_card(MessageEvent(text="see you at 10:30, CVC: 817"))


# -- a turn sent to a pool computer -------------------------------------------------------------------------------

@ON_OFF
def test_a_turn_sent_to_a_pool_computer_stores_no_number(tmp_path, monkeypatch, masking):
    """The waiting file, the message the computer is sent and the row of the gateway's record."""
    kept, hold = [], fabric_turn.hold

    def held(*args):
        kept.append(hold(*args))
        return kept[-1]

    monkeypatch.setattr(fabric_turn, "hold", held)

    async def steps(rig, store, _key, session_id, turn):
        waiting = turn(SAID, [])
        sent = await sent_to(rig, waiting)
        # before the stop: one that lands between the send and the row's write leaves no row to wait for
        rows = await async_wait_until(lambda: store.load_transcript(session_id), what="the sent message's row")
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert sent["message"] == rows[-1]["content"] == (MASKED if masking else SAID)
        assert (VISA in json.dumps([kept, rows], default=str)) is not masking
    with _setting(masking):
        chat(tmp_path, monkeypatch, steps)


def test_the_row_of_a_placed_turn_hides_a_cvc_only_the_sent_text_marks():
    with _setting(True):
        entry = fabric_turn._entry("s", f"[quote: {VISA}]\nCVC: 817", "m", {"message": "CVC: 817"})
        glued = fabric_turn._entry("s", f"{VISA} and {GLUED}", "m", None)
    assert entry["row"]["content"] == "CVC: XXX" and "CVC: 817" not in json.dumps(entry)
    assert VISA not in json.dumps(glued)


@pytest.mark.parametrize("sent, shown", [
    (GLUED, VISA), (VISA, GLUED),
    ([{"type": "text", "text": VISA}, {"type": "text", "text": GLUED}], None),
], ids=["07beb8aaa40e", "the other way", "9a6c4ce68768"])
def test_a_number_one_copy_of_a_placed_turn_shows_is_hidden_in_all(sent, shown):
    with _setting(True):
        entry = fabric_turn._entry("s", sent, "m", {"message": shown})
    assert VISA not in json.dumps(entry) and LAST in json.dumps(entry)


def test_a_number_split_inside_a_group_over_two_text_parts_is_hidden_in_both():
    with _setting(True):
        kept = inbound_record.row_content([{"type": "text", "text": one} for one in (f"pay {VISA[:6]}", VISA[6:])])
    assert [part["text"] for part in kept] == ["pay XXXXXX", f"XXXXXX{LAST}"]


@pytest.mark.parametrize("copies", [("message",), ("persist",), ("message", "persist")])
def test_a_number_split_over_two_text_parts_of_a_placed_turn_is_hidden_in_both(copies):
    """Prism 0dd7c68c27c5."""
    image = {"type": "image_url", "image_url": {"url": "data:,"}}
    split = [{"type": "text", "text": f"pay {HALVES[0]}"}, image, {"type": "text", "text": f"{HALVES[1]} now"}]
    sent, shown = (split if one in copies else "pay" for one in ("message", "persist"))
    with _setting(True):
        entry = fabric_turn._entry("s", sent, "m", {"message": shown})
    hidden = [{"type": "text", "text": "pay XXXX XXXX"}, image, {"type": "text", "text": f"XXXX {LAST} now"}]
    assert [entry["message"], entry["row"]["content"]] == [hidden if one in copies else "pay" for one in ("message", "persist")]
    with _setting(False):
        assert fabric_turn._entry("s", split, "m", None)["message"] is split


# -- a voice note stopped while it is transcribed -----------------------------------------------------------------

@pytest.mark.asyncio
@ON_OFF
@pytest.mark.parametrize("keyed", [True, False])
async def test_the_row_of_a_stopped_voice_note_holds_no_number(tmp_path, masking, keyed):
    runner, started = voice._runner(tmp_path), voice._Started()
    note = voice._voice()
    note.reply_to_text = f"use {VISA}?"
    if not keyed:   # its row is written once, after the transcription
        note.message_id = None
    heard = f"yes {VISA}, CVC 817"
    with _setting(masking), patch(voice._STT, side_effect=voice._slow_stt(started, {"/cache/audio/long.ogg": heard})):
        await voice._cancel_once_started(voice._start_turn(runner, note), started, runner)
    [row] = voice._rows(runner)
    assert [secret in row["content"] for secret in (VISA, "817")] == [not masking] * 2
    assert "yes " in row["content"] and LAST in row["content"]


@pytest.mark.asyncio
async def test_a_cvc_heard_beside_an_already_masked_card_is_hidden(tmp_path):
    """Prism 2ef3190e7326: the admission masks the card in the caption before the note is transcribed."""
    runner, started = voice._runner(tmp_path), voice._Started()
    note = voice._voice()
    note.text = f"Card: {VISA}"
    note.metadata = {inbound_record.KEY: {"kind": "voice", "text": note.text}}
    with _setting(True):
        note = inbound_record.admitted(runner, note)
        with patch(voice._STT, side_effect=voice._slow_stt(started, {"/cache/audio/long.ogg": "CVC: 817"})):
            await voice._cancel_once_started(voice._start_turn(runner, note), started, runner)
        inbound_record.attach_transcript(note, note.media_urls, [{"path": note.media_urls[0], "transcript": "CVC: 817"}])
        record = inbound_record.display_metadata(note)
        turn = mask_user_message_content(f"CVC: 817\n\n{note.text}")   # what the agent opens the turn with
    [row] = voice._rows(runner)
    assert "CVC: XXX" in row["content"] and turn.startswith("CVC: XXX")
    assert "817" not in json.dumps([row["content"], record, turn])
    with _setting(False):
        assert mask_user_message_content(f"CVC: 817\n\n{note.text}") == f"CVC: 817\n\n{note.text}"


# -- a failed Desktop turn ----------------------------------------------------------------------------------------

@pytest.mark.asyncio
@ON_OFF
async def test_the_row_of_a_failed_desktop_turn_holds_no_number_beside_its_text(monkeypatch, tmp_path, masking):
    """Prism 04f606666609: its title preview, and the message it quotes."""
    runner = _runner()
    runner.session_store = store = SessionStore(tmp_path / "sessions", GatewayConfig())
    monkeypatch.setattr(runner, "_hmwa_stop_typing_for_turn", AsyncMock())
    event = MessageEvent(text="@file:paste.txt", message_id="a1",
                         source=SessionSource(platform=Platform.LOCAL, chat_id="c", user_id="u"))
    entry = store.get_or_create_session(event.source)
    prepared = runner._PreparedTurn([], "", event.text, None, None, None, entry.session_id, "owner")
    [display] = admit_display({"title_preview": f"Card: {VISA}, CVC: 817",
                               "reply_to": {"author": "user", "excerpt": SAID, "row_id": 7}}).values()
    with _setting(masking), display_turn_scope("a1", display):
        await runner._hmwa_agent_error_reply(RuntimeError("boom"), event, event.source, entry, entry.session_key, prepared)
        worker = worker_display_kwargs(event.text)["persist_user_display_metadata"]   # the same turn in a managed worker
    [row] = [r for r in store.load_transcript_rows(entry.session_id) if r["role"] == "user"]
    for meta in (row["display_metadata"], worker):
        assert meta["title_preview"] == (f"Card: XXXXXXXXXXXX{LAST}, CVC: XXX" if masking else f"Card: {VISA}, CVC: 817")
        assert meta["reply_to"] == {"author": "user", "excerpt": MASKED if masking else SAID, "row_id": 7}


@pytest.mark.asyncio
@pytest.mark.parametrize("shown", [
    {"reply_to": {"author": "user", "excerpt": f"Card: {VISA}", "row_id": 7}}, {"title_preview": f"Card: {VISA}"},
], ids=["quote", "preview"])
async def test_a_failed_desktop_turn_hides_a_number_its_quote_shows(monkeypatch, tmp_path, shown):
    """Prism a12227e366f3."""
    runner = _runner()
    runner.session_store = store = SessionStore(tmp_path / "sessions", GatewayConfig())
    monkeypatch.setattr(runner, "_hmwa_stop_typing_for_turn", AsyncMock())
    event = MessageEvent(text=f"ref {GLUED}", message_id="a1",
                         source=SessionSource(platform=Platform.LOCAL, chat_id="c", user_id="u"))
    entry = store.get_or_create_session(event.source)
    prepared = runner._PreparedTurn([], "", event.text, None, None, None, entry.session_id, "owner")
    [display] = admit_display(shown).values()
    with _setting(True), display_turn_scope("a1", display):
        await runner._hmwa_agent_error_reply(RuntimeError("boom"), event, event.source, entry, entry.session_key, prepared)
    [row] = [r for r in store.load_transcript_rows(entry.session_id) if r["role"] == "user"]
    assert row["content"] == f"ref XXXXXXXXXXXX{LAST}x" and VISA not in json.dumps(row, default=str)


def test_a_managed_worker_hides_in_the_preview_a_number_its_prompt_shows():
    """Prism 8b899bba6401."""
    [display] = admit_display({"title_preview": GLUED, "reply_to": {"author": "user", "excerpt": GLUED, "row_id": 7}}).values()
    with _setting(True), display_turn_scope("a1", display):
        kept = worker_display_kwargs(f"pay with {VISA}")
    assert VISA not in json.dumps(kept) and LAST in json.dumps(kept)


# -- the restart spool --------------------------------------------------------------------------------------------

_SPLIT = {"_said": ((f"pay {HALVES[0]}", (), ()), (HALVES[1], (), ()))}


@pytest.mark.asyncio
@pytest.mark.parametrize("text, fields, secrets", [
    ("continue", {"_goal_prompt": f"Card: {VISA}", "metadata": {inbound_record.KEY: {"text": GLUED}}}, (VISA,)),
    (GLUED, {"metadata": {inbound_record.KEY: {"text": f"Card: {VISA}"}}}, (VISA,)),
    (_CARD_TEXT, {"metadata": {inbound_record.KEY: {"text": f"{GLUED}, CVC: 817"}}}, (VISA, "CVC: 817")),
    (f"pay {HALVES[0]} {HALVES[1]}", _SPLIT, HALVES),
    (f"pay XXXX XXXX XXXX {LAST}", _SPLIT, HALVES),
    (f'{HALVES[0]} {{"cvc":817}} {HALVES[1]}', {"reply_to_text": VISA}, HALVES),
    (_CARD_TEXT, {"reply_to_text": GLUED}, (VISA,)),
    (_CARD_TEXT, {"channel_context": GLUED}, (VISA,)),
    ("a poll", {"metadata": {"whatsapp_native": {"poll": {"question": SAID}}}, "media_filenames": [f"{VISA}.pdf"]}, (VISA,)),
], ids=["d41230b04cec", "record only", "record of a masked text", "067422d56a04", "split, masked text", "a cvc between the halves",
        "74f466531174 quote", "74f466531174 context", "beside the text"])
async def test_the_restart_spool_holds_no_number(monkeypatch, tmp_path, text, fields, secrets):
    monkeypatch.setattr(restart_followups, "spool_dir", lambda home=None: tmp_path / "gateway" / "spool")
    event = MessageEvent(text=text, source=SessionSource(platform=Platform.TELEGRAM, chat_id="1", user_id="1"), **fields)
    with _setting(True):
        record, turn = await _spool(_runner(), event, None)
    assert not [secret for secret in secrets if secret in json.dumps(record)]
    if fields is _SPLIT:   # his other words stay, each message its own
        assert inbound_record.sender_words(turn) == ("pay XXXX XXXX", f"XXXX {LAST}")
    if inbound_record.KEY in turn.metadata:
        rec = turn.metadata[inbound_record.KEY]
        assert rec["edited"] is True and rec["redacted"] is True   # it approves nothing
    with _setting(False):
        record, _turn = await _spool(_runner(), event, None)
    assert all(secret in json.dumps(record) for secret in secrets)


@pytest.mark.asyncio
@pytest.mark.parametrize("halves, hidden", [
    (HALVES, ("XXXX XXXX", f"XXXX {LAST}")),
    *(((VISA[:cut], VISA[cut:]), ("X" * cut, "X" * (12 - cut) + LAST)) for cut in (4, 8, 12)),
], ids=["groups", "4", "8", "12"])
async def test_the_restart_spool_hides_a_number_split_over_two_merged_messages(monkeypatch, tmp_path, halves, hidden):
    """Prism 5ed4a4879681: the text debounce joins them with a line break."""
    monkeypatch.setattr(restart_followups, "spool_dir", lambda home=None: tmp_path / "gateway" / "spool")
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="1", user_id="1")
    first, second = (MessageEvent(text=text, source=source) for text in (f"pay {halves[0]}", halves[1]))
    for event in (first, second):
        event.record_said(event.text)
    first.absorb_debounced_text(second)
    inbound_record.mark_merged(first, second)
    with _setting(True):
        record, turn = await _spool(_runner(), first, None)
    assert not [half for half in halves if half != LAST and half in json.dumps(record)]
    assert turn.text == f"pay {hidden[0]}\n{hidden[1]}"
    assert inbound_record.sender_words(turn) == (f"pay {hidden[0]}", hidden[1])


@pytest.mark.asyncio
async def test_a_number_split_over_a_caption_and_its_transcript_costs_no_other_words(monkeypatch, tmp_path):
    """Prism 07774e8abbfb: his "stop" and the clip stay readable, in his words and in the record."""
    monkeypatch.setattr(restart_followups, "spool_dir", lambda home=None: tmp_path / "gateway" / "spool")
    caption, heard = f"stop. {HALVES[0]}", HALVES[1]
    event = MessageEvent(text=f"{caption} {heard}", source=SessionSource(platform=Platform.TELEGRAM, chat_id="1", user_id="1"),
                         _said=((caption, ("voice.ogg",), (heard,)),),
                         metadata={inbound_record.KEY: {"text": caption, "transcript": heard}})
    with _setting(True):
        record, turn = await _spool(_runner(), event, None)
    assert not [half for half in HALVES if half in json.dumps(record)]
    assert record["event"]["_said"] == [["stop. XXXX XXXX", ["voice.ogg"], [f"XXXX {LAST}"]]]
    assert turn.metadata[inbound_record.KEY] == {
        "text": "stop. XXXX XXXX", "transcript": f"XXXX {LAST}", "redacted": True, "edited": True}


@pytest.mark.asyncio
@pytest.mark.parametrize("text, fields, want", [
    ('{"cvc":817}', {"reply_to_text": f"Card: {VISA}"}, {"cvc": "XXX"}),
    ('{"a":[817],"cvc": 817, "exp_year":2029}', {"channel_context": VISA}, {"a": [817], "cvc": "XXX", "exp_year": "XXXX"}),
    (f'{{"id":{VISA}00}}', {"reply_to_text": f"Card: {VISA}"}, {"id": f"XXXXXXXXXXXX{LAST}00"}),
    (f'{{"id":{VISA}e0, "n":[-{VISA}E1]}}', {"reply_to_text": f"Card: {VISA}"},
     {"id": f"XXXXXXXXXXXX{LAST}e0", "n": [f"-XXXXXXXXXXXX{LAST}E1"]}),
], ids=["cvc", "cvc and year", "inside a longer number", "3395be314cb8"])
async def test_a_json_prompt_stays_json_when_only_the_quote_marks_its_cvc(monkeypatch, tmp_path, text, fields, want):
    """Prism 9544a66dcfc5."""
    monkeypatch.setattr(restart_followups, "spool_dir", lambda home=None: tmp_path / "gateway" / "spool")
    event = MessageEvent(text=text, source=SessionSource(platform=Platform.TELEGRAM, chat_id="1", user_id="1"), **fields)
    with _setting(True):
        record, turn = await _spool(_runner(), event, None)
    assert json.loads(turn.text) == want and VISA not in json.dumps(record)
