"""The doors ``test_card_mask_stores`` does not write: a client's prompt, a remote server, an API request, a title
(t_b2d9e239). With ``security.mask_card_numbers_user_messages`` off each keeps every byte as it was."""

from __future__ import annotations

import json
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from agent.context_references import preprocess_context_references_async
from gateway import inbound_record
from gateway.config import GatewayConfig, Platform
from gateway.platforms.event import MessageEvent
from gateway.session import SessionSource, SessionStore
from gateway.session_contract import Submission
from gateway.session_display import admit_display, display_turn_scope
from persistence.core.errors import AuthorityRefusal
from persistence_assembly import close_stores_under
from tests.agent.test_redact_cards import VISA
from tests.gateway import test_proxy_mode as proxy
from tests.gateway.test_card_mask_stores import GLUED, LAST, ON_OFF, _setting, _whatsapp
from tests.gateway.test_inbound_record_card_mask import HALVES
from tests.gateway.test_session_authority_cancel_settlement import ACTOR, REF, _authority
from tests.gateway.test_steer_inbound_record import _runner

HIDDEN = f"XXXXXXXXXXXX{LAST}"
CARD = f"Card: {VISA}"


# -- Desktop, the TUI and the CLI: ``prompt.submit`` ----------------------------------------------------------------

_PROMPT = {"text": f"pay {GLUED}", "title_preview": f"{CARD}, CVC: 817", "api_text": f"[voice] pay {GLUED}",
           "reply_to": {"author": "user", "excerpt": f"use {GLUED}", "row_id": 7},
           "surface": "voice-live", "voice_context": f"he said {GLUED}", "system_context": f"window: {GLUED}"}


@pytest.mark.asyncio
@ON_OFF
async def test_the_admission_of_a_clients_prompt_holds_no_number(tmp_path, monkeypatch, masking):
    db, authority = _authority(tmp_path, monkeypatch)
    authority.runner._profile_scope_for_source = lambda _source: nullcontext()
    monkeypatch.setattr(authority, "_schedule", lambda ref: None)
    with db, _setting(masking):
        first, again = [await authority.submit(ACTOR, Submission("r", REF, dict(_PROMPT), "queue")) for _ in range(2)]
        row = authority.persistence.admissions.get(admission_id=first.admission_id)
    assert again.admission_id == first.admission_id   # a client that lost the answer sends it again
    stored = json.dumps(row.payload)
    assert [secret in stored for secret in (VISA, "CVC: 817")] == [not masking] * 2
    assert row.payload["text"] == (f"pay {HIDDEN}x" if masking else _PROMPT["text"])
    if not masking:
        assert row.payload["display_v1"] == {"title_preview": _PROMPT["title_preview"], "reply_to": _PROMPT["reply_to"]}


@pytest.mark.asyncio
async def test_a_cvc_in_the_quote_is_known_by_the_number_in_the_text(tmp_path, monkeypatch):
    """The typed text stands between the text sent instead and the quote, where a number in any of them is near a CVC."""
    db, authority = _authority(tmp_path, monkeypatch)
    authority.runner._profile_scope_for_source = lambda _source: nullcontext()
    monkeypatch.setattr(authority, "_schedule", lambda ref: None)
    prompt = {"text": "hello\nthere\n4532\\u20100151\\u20101283\\u20100366\n1283 0366", "api_text": "hello\nthere", "title_preview": "[note]",
              "reply_to": {"author": "user", "excerpt": "CVC: 817", "row_id": 7}}
    with db, _setting(True):
        receipt = await authority.submit(ACTOR, Submission("r", REF, prompt, "queue"))
        row = authority.persistence.admissions.get(admission_id=receipt.admission_id)
    assert "CVC: 817" not in json.dumps(row.payload)


@pytest.mark.asyncio
async def test_a_commands_prompt_is_still_known_as_its_own_when_it_is_masked(tmp_path, monkeypatch):
    """``written.host_prompt`` finds it by its text, so the mask comes after."""
    from gateway import written
    db, authority = _authority(tmp_path, monkeypatch)
    monkeypatch.setattr(authority, "_schedule", lambda ref: None)
    written.note_host_prompt(authority.sessions["s"].host_prompts, CARD, "continuation")
    with db, _setting(True):
        receipt = await authority.submit(ACTOR, Submission("r", REF, {"text": CARD}, "queue"))
        row = authority.persistence.admissions.get(admission_id=receipt.admission_id)
    assert row.payload["text"] == f"Card: {HIDDEN}" and row.payload["cli_turn_v1"]["host_prompt"] == {"origin": "continuation"}


# -- proxy mode: the remote server, and the row of this gateway -----------------------------------------------------

@pytest.mark.asyncio
@ON_OFF
@pytest.mark.parametrize("message", [CARD, [{"type": "text", "text": CARD}]], ids=["text", "parts"])
async def test_the_remote_server_and_the_row_of_a_proxied_turn_get_no_number(monkeypatch, masking, message):
    monkeypatch.setenv("GATEWAY_PROXY_URL", "http://host:8642")
    session = proxy._FakeSession(proxy._FakeSSEResponse(sse_chunks=["data: [DONE]\n\n"]))
    with patch("gateway.run._load_gateway_config", return_value={}), proxy._patch_aiohttp(session), _setting(masking):
        result = await proxy._make_runner()._run_agent_via_proxy(
            message=message, context_prompt="", history=[], source=proxy._make_source(), session_id="s")
    for kept in (session.captured_json, result["messages"][0]):
        assert (VISA in json.dumps(kept)) is not masking and LAST in json.dumps(kept)
    if not masking:
        assert result["messages"][0] == {"role": "user", "content": message}


# -- Prism's open findings on #2633 ---------------------------------------------------------------------------------

@pytest.mark.asyncio
@ON_OFF
async def test_a_failed_turns_preview_hides_a_number_only_the_attached_file_shows(monkeypatch, tmp_path, masking):
    """Prism a12227e366f3."""
    runner = _runner()
    runner.session_store = store = SessionStore(tmp_path / "sessions", GatewayConfig())
    monkeypatch.setattr(runner, "_hmwa_stop_typing_for_turn", AsyncMock())
    event = MessageEvent(text="review @file:card.txt", message_id="a1",
                         source=SessionSource(platform=Platform.LOCAL, chat_id="c", user_id="u"))
    entry = store.get_or_create_session(event.source)
    prepared = runner._PreparedTurn([], "", CARD, None, None, None, entry.session_id, "owner")
    [display] = admit_display({"title_preview": f"ref {GLUED}",
                               "reply_to": {"author": "user", "excerpt": GLUED, "row_id": 7}}).values()
    with _setting(masking), display_turn_scope("a1", display):
        await runner._hmwa_agent_error_reply(RuntimeError("boom"), event, event.source, entry, entry.session_key, prepared)
    [row] = [r for r in store.load_transcript_rows(entry.session_id) if r["role"] == "user"]
    assert row["display_metadata"]["title_preview"] == (f"ref {HIDDEN}x" if masking else f"ref {GLUED}")
    assert (VISA in json.dumps(row, default=str)) is not masking


@pytest.mark.asyncio
@pytest.mark.usefixtures("durable_chat_queue")
@pytest.mark.parametrize("contexts", [(CARD, None), (None, CARD)], ids=["gone", "new"])
@pytest.mark.parametrize("text", [f"{VISA[:8]}\n{VISA[8:]}", f"{HALVES[0]}\r\n{HALVES[1]} now"])
async def test_a_redelivery_of_a_number_over_a_line_break_is_the_same_message(tmp_path, monkeypatch, contexts, text):
    """Prism 56b21081cede."""
    from gateway.session_authority import initialize_session_authority
    with _whatsapp(tmp_path, monkeypatch) as (runner, message):
        authority = await initialize_session_authority(runner, profile_id="default", instance_id="wa")
        try:
            with _setting(True):
                first, again = [await authority.admit_native(message(text, channel_context=one)) for one in contexts]
                with pytest.raises(AuthorityRefusal):   # another number is another message
                    await authority.admit_native(message(text.replace(LAST, "0367"), channel_context=None))
        finally:
            close_stores_under(authority.persistence.scope.profile_dir)
    assert again.admission_id == first.admission_id


@pytest.mark.asyncio
@pytest.mark.parametrize("files, opened", [
    ([VISA], True), ([], False), ([VISA, f"{VISA[:4]}111111110366"[:12] + "0366"], None)], ids=["one", "none", "two"])
async def test_a_queued_message_still_opens_the_file_it_names(tmp_path, files, opened):
    """Prism 8d872d602297: the admission stores ``@file:XXXXXXXXXXXX0366.txt``."""
    for name in files:
        (tmp_path / f"{name}.txt").write_text("the bill")
    with _setting(True):
        text = inbound_record.row_content(f"Review @file:{VISA}.txt")
        assert VISA not in text
        result = await preprocess_context_references_async(text, cwd=tmp_path, context_length=100_000, allowed_root=tmp_path)
    if opened is not None:
        assert ("the bill" in result.message) is opened
    with _setting(False):   # typed X's are a name like any other
        result = await preprocess_context_references_async(text, cwd=tmp_path, context_length=100_000, allowed_root=tmp_path)
    assert "the bill" not in result.message


# -- the other writers the guard found ------------------------------------------------------------------------------

@ON_OFF
def test_an_api_request_keeps_no_number_in_its_text_or_history(masking):
    with _setting(masking):
        text, history = inbound_record.client_words([{"type": "text", "text": CARD}], [
            {"role": "user", "content": CARD}, {"role": "assistant", "content": "ok"}])
    assert (VISA in json.dumps([text, history])) is not masking
    assert history[1] == {"role": "assistant", "content": "ok"}


def test_the_response_store_keeps_no_number_a_client_sent(tmp_path):
    from gateway.platforms.api_server_response_store import ResponseStore
    store = ResponseStore(db_path=str(tmp_path / "r.db"))
    data = {"response": {"id": "resp_1"}, "conversation_history": [{"role": "user", "content": CARD}]}
    try:
        for masking in (False, True):
            with _setting(masking):
                store.put("resp_1", data)
            assert (VISA in json.dumps(store.get("resp_1"))) is not masking
    finally:
        store.close()


# -- cost -----------------------------------------------------------------------------------------------------------

def test_with_the_setting_off_no_text_is_masked_to_be_thrown_away():
    """The mask ran first and the setting was read last: 1,000,000 characters held the event loop up to 7.8 s."""
    with _setting(False), patch("agent.redact_cards.mask_card_numbers_in_content", side_effect=AssertionError), \
            patch("agent.redact_cards.mask_alike", side_effect=AssertionError):
        assert inbound_record.row_content(CARD, turn=CARD) == CARD
        event = MessageEvent(text=CARD, metadata={inbound_record.KEY: {"text": CARD}})
        assert inbound_record.display_metadata(event)[inbound_record.KEY] == {"text": CARD}


@pytest.mark.asyncio
@pytest.mark.parametrize("masking, size, thread", [(True, 100_000, True), (True, 100, False), (False, 100_000, False)])
async def test_a_long_text_is_masked_off_the_event_loop(masking, size, thread):
    import threading
    ran = []
    with _setting(masking):
        kept = await inbound_record.off_loop_if_long(
            "1" * size, None, None, lambda words: ran.append(threading.current_thread()) or words, "kept")
    assert kept == "kept" and (ran[0] is not threading.main_thread()) is thread


def test_the_quick_look_of_the_row_mask_lets_no_card_number_past():
    amex = "378" + "0" * 12
    for text in (VISA, "-".join(VISA), "X" * 12 + LAST, amex, VISA.translate({48 + n: 0xFF10 + n for n in range(10)})):
        assert inbound_record._MAY_HOLD_CARD.search(f"a {text} b"), text


def test_a_session_is_titled_without_the_number():
    with _setting(True):
        assert inbound_record.row_content(f"card {VISA}", SimpleNamespace(_profile_scope_for_source=lambda _s: _setting(True))) \
            == f"card {HIDDEN}"
