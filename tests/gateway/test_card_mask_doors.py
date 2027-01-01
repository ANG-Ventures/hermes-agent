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



def _holds(payload, sent):
    from gateway.session_hosted_attachments import committed_as
    return committed_as(payload, sent) is not None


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


@pytest.mark.asyncio
@ON_OFF
async def test_the_remote_server_gets_no_number_out_of_the_history(monkeypatch, masking):
    """Prism bb695690e83a: rows stored while the setting was off."""
    monkeypatch.setenv("GATEWAY_PROXY_URL", "http://host:8642")
    session = proxy._FakeSession(proxy._FakeSSEResponse(sse_chunks=["data: [DONE]\n\n"]))
    history = [{"role": "user", "content": CARD, "api_content": f"{CARD}, sent"}, {"role": "assistant", "content": "ok"}]
    before = json.dumps(history)
    with patch("gateway.run._load_gateway_config", return_value={}), proxy._patch_aiohttp(session), _setting(masking):
        await proxy._make_runner()._run_agent_via_proxy(
            message="continue", context_prompt="", history=history, source=proxy._make_source(), session_id="s")
    shown = HIDDEN if masking else VISA
    assert session.captured_json["messages"] == [
        {"role": "user", "content": f"Card: {shown}, sent"}, {"role": "assistant", "content": "ok"}, {"role": "user", "content": "continue"}]
    assert json.dumps(history) == before


# -- the shutdown flush: the profile the message is for --------------------------------------------------------------

@pytest.mark.parametrize("owner_masks", [True, False])
@pytest.mark.parametrize("kind", ["event", "text"])
def test_a_flushed_message_is_masked_as_its_own_profile_says(tmp_path, monkeypatch, owner_masks, kind):
    """Prism 0de47263f9b7: one shutdown flushes the messages of every served profile, and one start recovers them."""
    from gateway import shutdown_flush
    launch = tmp_path / ".hermes"
    named = launch / "profiles" / "work"
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(launch))
    for home, masks in ((launch, not owner_masks), (named, owner_masks)):
        home.mkdir(parents=True, exist_ok=True)
        (home / "config.yaml").write_text(f"security:\n  mask_card_numbers_user_messages: {str(masks).lower()}\n")
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="1", user_id="1", profile="work")
    value = MessageEvent(text=CARD, source=source) if kind == "event" else CARD
    shown = HIDDEN if owner_masks else VISA
    assert shutdown_flush.flush_overflow_to_file({"agent:work:telegram:dm:1": [value]}) == 1
    [path] = (launch / "pending_messages").glob("*.json")
    payload = json.loads(path.read_text())
    assert payload["data"]["text"] == f"Card: {shown}"

    payload["data"]["text"] = CARD   # as an earlier build flushed it
    path.write_text(json.dumps(payload))
    rows = []
    monkeypatch.setattr(shutdown_flush.host_pin, "append_outside_a_turn", lambda _store, _sid, row: rows.append(row.content))
    target = SimpleNamespace(scope=SimpleNamespace(profile_dir=named))
    assert shutdown_flush.recover_pending_to_db(SimpleNamespace(), session_resolver=lambda _key, not_after=None: ("s", target)) == 1
    assert rows == [f"Card: {shown}"]


@pytest.mark.asyncio
@pytest.mark.parametrize("masks", [(), ("default",), ("work",)])
async def test_what_he_says_on_a_call_is_masked_as_its_readers_profiles_say(tmp_path, monkeypatch, masks):
    """#2721: the wakes of all the asks a call read out carry the same words of his. He reads a number out in two lines."""
    from gateway import owner_reach
    root = tmp_path / ".hermes"
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(root))
    for name, home in (("default", root), ("work", root / "profiles" / "work")):
        home.mkdir(parents=True, exist_ok=True)
        (home / "config.yaml").write_text(f"security:\n  mask_card_numbers_user_messages: {str(name in masks).lower()}\n")
    reach = owner_reach.OwnerReach(root, root, {}, inbox=True)
    reach.dir.mkdir(parents=True)
    monkeypatch.setattr(reach, "_wake_agent", AsyncMock())
    asks = [owner_reach._Question(f"inbox-{i}", "Which?", "", "", 0.0, 0.0, ask_id=i, ask={
        "id": i, "class": "decision", "problem": "Which?", "profile": profile, "options": [{"key": "A", "text": "this"}]})
        for i, profile in (("A1", "default"), ("A2", "work"))]
    said = f"HE SAID: {CARD}, CVC: 817\nHE SAID: again {VISA[:8]}\nHE SAID: {VISA[8:]}"
    await reach._wake_askers(asks, "DL1f", f"dialled\n{said}\nRESULT: ANSWERED Echo call DL1f")
    wakes = [call.args[2] for call in reach._wake_agent.await_args_list]
    assert len(wakes) == 2
    for text in wakes:
        assert [secret in text for secret in (VISA, "817", VISA[:8])] == [not masks] * 3
        assert (said in text) is not bool(masks) and text.count("HE SAID: ") == 3


# -- a file shared in a hosted room -----------------------------------------------------------------------------------

@pytest.mark.parametrize("masking", [True, False])
@pytest.mark.parametrize("prompt, name", [("read", f"{VISA}.txt"), (CARD, "note.txt"), (CARD, f"a{VISA}.txt")])
def test_a_masked_hosted_input_is_still_the_one_its_room_sent(tmp_path, monkeypatch, masking, prompt, name):
    """Prism a8f0b0c61cd4: the claim compares the admission with the room's prompt and files, and the member opens them."""
    from pathlib import Path
    from gateway import session_hosted_attachments as hosted
    from tests.gateway.test_session_hosted_transport import _SourceTask
    task = _SourceTask(tmp_path, monkeypatch, b"the bill", name=name, prompt=prompt)
    rpc = SimpleNamespace(authority=task.authority, room_id="room", member_id="two")
    with task.db, _setting(masking):
        kept = inbound_record.submitted(hosted.submission_payload(rpc, prompt, task.bound))
        digests = [task.store.read(room_id="room", attachment_id=task.bound[0]["attachment_id"], event_id="event",
                                   recipient_member_id="two").attachment["sha256"]]
        assert (VISA in kept["text"]) is not masking
        assert Path(kept["text"].split("file: ")[1].split("\n")[0]).read_bytes() == b"the bill"
        assert _holds(kept, lambda: hosted.committed_submission_payload(rpc, prompt, task.bound))
        assert _holds(kept, lambda: hosted.attested_submission_payload(prompt, task.bound, digests))
        assert not _holds(kept, lambda: hosted.attested_submission_payload(f"{prompt}, twice", task.bound, digests))
        hosted.verify_attested_documents(prompt, task.bound, digests)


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
            {"role": "user", "content": CARD, "api_content": CARD}, {"role": "assistant", "content": "ok"}])
    assert (VISA in json.dumps([text, history])) is not masking
    assert history[1] == {"role": "assistant", "content": "ok"}


@pytest.mark.parametrize("masking", [True, False])
def test_an_api_admission_keeps_no_number_of_the_system_message(api, owner, masking):
    """Prism 4ea1a6cc2428: neither the admission nor the settings the session keeps for its later turns."""
    from gateway.session_api_turn import admit_api_turn, api_settings
    with _setting(masking):
        _, ref, row = admit_api_turn(api, session_id="s", request_id="r", user_message="Continue", conversation_history=[],
                                     ephemeral_system_prompt=CARD)
    shown = f"Card: {HIDDEN if masking else VISA}"
    assert row["payload"]["api_turn_v1"]["settings"]["ephemeral_system_prompt"] == shown
    assert api_settings(owner, ref)["ephemeral_system_prompt"] == shown


def test_the_response_store_keeps_no_number_a_client_sent(tmp_path):
    from gateway.platforms.api_server_response_store import ResponseStore
    store = ResponseStore(db_path=str(tmp_path / "r.db"))
    data = {"response": {"id": "resp_1"}, "conversation_history": [{"role": "user", "content": CARD}], "instructions": CARD}
    try:
        for masking in (False, True):
            with _setting(masking):
                store.put("resp_1", data)
            assert (VISA in json.dumps(store.get("resp_1"))) is not masking
    finally:
        store.close()


# -- one number, however it was typed: every door, every author (t_867b410c) ------------------------------------------

_FOUR = [VISA[at:at + 4] for at in range(0, 16, 4)]
#: How a number is typed that the mask of tool results and replies leaves alone.
SHAPES = {
    "against a letter": f"receipt{VISA}", "before a letter": f"{VISA}x", "groups on lines": "\n".join(_FOUR),
    "halves on lines": f"{' '.join(_FOUR[:2])}\r\n{' '.join(_FOUR[2:])}", "a group cut": f"{VISA[:5]}\n{VISA[5:]}",
    "a dash at the line's end": f"{'-'.join(_FOUR[:2])}-\n{'-'.join(_FOUR[2:])}", "blank lines": "\n\n".join(_FOUR),
    "no-break spaces": "\u00a0".join(_FOUR), "dots": ".".join(_FOUR), "zero-width": "\u200b".join(_FOUR),
    "grouped, against letters": f"no{' '.join(_FOUR)}x",
}


def _digits(value):
    """The digits of every text in *value* (JSON), in the order they are read: a number split over two parts shows."""
    if isinstance(value, str):
        return "".join(ch for ch in value if ch.isdecimal())
    return "".join(_digits(one) for one in (value.values() if isinstance(value, dict) else value or ()))


_SHAPED = pytest.mark.parametrize("words", [
    *SHAPES.values(), [{"type": "text", "text": f"pay {VISA[:9]}"}, {"type": "text", "text": f"{VISA[9:]} now"}],
    [{"type": "text", "text": group} for group in _FOUR]], ids=[*SHAPES, "two parts", "four parts"])


@_SHAPED
def test_no_shape_of_a_number_gets_past_the_mask_of_a_persons_words(words):
    from agent.redact_cards import mask_user_message_content
    with _setting(True):
        for kept in (mask_user_message_content(words), inbound_record.row_content(words)):
            assert VISA not in _digits(kept) and _digits(kept).endswith(LAST)
            assert mask_user_message_content(kept) == kept   # a second mask on the way changes nothing
    with _setting(False):
        assert mask_user_message_content(words) is words and inbound_record.row_content(words) is words


def test_a_number_typed_again_and_again_on_lines_is_no_column_of_figures():
    """Found by the fuzz: three times the same number, a group a line, is more lines than a column has."""
    for text in ("\n".join(_FOUR * 3), "\n".join([*_FOUR, f"{_FOUR[0]} {_FOUR[1]}\r\n{_FOUR[2]} {_FOUR[3]}", *_FOUR])):
        with _setting(True):
            assert _digits(inbound_record.row_content(text)) == LAST * 3


def test_only_a_block_of_bare_figures_is_a_column():
    """Prism 6d3958d02fc6, 65719b230786."""
    rows = "\n".join([*_FOUR, *"123456"])
    with _setting(True):
        for words in (f"Card number: {rows}", f"pay 7 {rows}", "\n".join([*"123456", *_FOUR]) + " 7 is mine"):
            assert VISA not in _digits(inbound_record.row_content(words))


def test_two_copies_of_a_column_of_figures_are_no_repeated_number():
    """Prism a40057dda512: the copies of a message are looked at together."""
    from agent.redact_cards import mask_user_message_content
    column = "\n".join(["1200"] * 5 + _FOUR + ["1200"] * 5)
    with _setting(True):
        assert mask_user_message_content(column, inbound_record.said_words(column, column, column)) == column
        assert inbound_record.submitted({"text": column})["text"] == column


@pytest.mark.parametrize("text", [
    "\n".join(["1200"] * 5 + _FOUR + ["1200"] * 5), f"commit {'a' * 12}{VISA}{'b' * 12}", f"12{VISA}", ", ".join(_FOUR)],
    ids=["a column of figures", "a hash", "a longer number", "a list"])
def test_figures_that_are_no_card_number_stay(text):
    with _setting(True):
        assert inbound_record.row_content(text) == text


@_SHAPED
@pytest.mark.parametrize("role", ["user", "system", "developer", "assistant", "instructions", "message"])
def test_an_api_admission_and_the_response_store_keep_no_shape_of_a_number(api, owner, tmp_path, role, words):
    """Prism 7373df56a5b6, 4ea1a6cc2428."""
    from gateway.platforms.api_server import _normalize_chat_content
    from gateway.platforms.api_server_response_store import ResponseStore
    from gateway.session_api_turn import admit_api_turn, api_settings
    history = [{"role": role, "content": _normalize_chat_content(words)}] if role not in ("instructions", "message") else []
    system = _normalize_chat_content(words) if role == "instructions" else None
    message = _normalize_chat_content(words) if role == "message" else "Continue"
    store = ResponseStore(db_path=str(tmp_path / "r.db"))
    try:
        with _setting(True):
            _, ref, row = admit_api_turn(api, session_id="s", request_id="r", user_message=message,
                                         conversation_history=history, ephemeral_system_prompt=system)
            store.put("resp_1", {"response": {}, "conversation_history": history, "instructions": system})
            for kept in ([row["payload"]["text"], row["payload"]["api_turn_v1"]["history"]],
                         api_settings(owner, ref)["ephemeral_system_prompt"], store.get("resp_1")):
                assert VISA not in _digits(kept)
    finally:
        store.close()


def test_a_number_one_message_of_a_request_shows_is_hidden_in_all():
    split = f"{_FOUR[0]} @bot {' '.join(_FOUR[1:])}"
    calls = [{"id": "c", "function": {"name": "pay", "arguments": json.dumps({"card": VISA})}}]
    with _setting(True):
        text, history, system = inbound_record.client_request(
            CARD, [{"role": "assistant", "content": None, "tool_calls": calls}, {"role": "tool", "content": split}], split)
        assert VISA not in _digits([text, history, system])
        assert json.loads(history[0]["tool_calls"][0]["function"]["arguments"]) == {"card": HIDDEN}
        assert inbound_record.client_request("a", None, None) == ("a", None, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("sidecar", [*SHAPES.values(), f"{_FOUR[0]} @bot {' '.join(_FOUR[1:])}"], ids=[*SHAPES, "a mention"])
async def test_the_remote_server_gets_no_shape_of_a_number_out_of_a_sidecar(monkeypatch, sidecar):
    """Prism bb695690e83a: the text sent earlier shows it otherwise than the stored one. The context's row is masked too."""
    monkeypatch.setenv("GATEWAY_PROXY_URL", "http://host:8642")
    session = proxy._FakeSession(proxy._FakeSSEResponse(sse_chunks=["data: [DONE]\n\n"]))
    history = [{"role": "user", "content": CARD, "api_content": sidecar}, {"role": "assistant", "content": f"used {sidecar}"}]
    with patch("gateway.run._load_gateway_config", return_value={}), proxy._patch_aiohttp(session), _setting(True):
        await proxy._make_runner()._run_agent_via_proxy(
            message="continue", context_prompt=f"topic: {sidecar}", history=history, source=proxy._make_source(), session_id="s")
    assert [m["role"] for m in session.captured_json["messages"]] == ["system", "user", "assistant", "user"]
    assert VISA not in _digits([m["content"] for m in session.captured_json["messages"]])


@pytest.mark.asyncio
async def test_a_cancel_while_a_proxied_message_is_masked_keeps_the_notes_owed(monkeypatch):
    """Prism 06e1dacca915."""
    import asyncio
    monkeypatch.setenv("GATEWAY_PROXY_URL", "http://host:8642")
    runner, taken = proxy._make_runner(), []
    monkeypatch.setattr(runner, "_consume_pending_turn_sidecar_notes", lambda key: taken.append(key) or ["note"])
    monkeypatch.setattr(inbound_record, "sent_history", AsyncMock(side_effect=asyncio.CancelledError))
    with patch("gateway.run._load_gateway_config", return_value={}), _setting(True), pytest.raises(asyncio.CancelledError):
        await runner._run_agent_via_proxy(message=CARD, context_prompt="", history=[], source=proxy._make_source(),
                                          session_id="s", session_key="k")
    assert not taken


@pytest.mark.parametrize("masking", [True, False])
@pytest.mark.parametrize("prepared", [CARD, " ".join(_FOUR)], ids=["whole", "groups"])
@pytest.mark.parametrize("raw", [f"Reference: x{VISA}", f"{_FOUR[0]} @bot {' '.join(_FOUR[1:])}"], ids=["glued", "mention"])
def test_the_record_of_a_row_hides_a_number_only_the_prepared_turn_shows(masking, prepared, raw):
    """Prism 85fed48a127a."""
    runner = _runner()
    runner._profile_scope_for_source = lambda _source: nullcontext()
    event = MessageEvent(text=raw, message_id="a1", source=SessionSource(platform=Platform.TELEGRAM, chat_id="1", user_id="1"),
                         metadata={inbound_record.KEY: {"platform": "telegram", "text": raw}})
    turn = runner._PreparedTurn([], "", prepared, None, None, None, "s", "owner")
    with _setting(masking):
        row = runner._hmwa_user_transcript_entry(event, turn, 1.0, runner)
    kept = row["display_metadata"][inbound_record.KEY]
    assert (VISA in _digits([row["content"], kept.get("text")])) is not masking
    assert bool(kept.get("redacted") and kept.get("edited")) is masking


@pytest.mark.asyncio
@pytest.mark.parametrize("masking", [True, False])
@pytest.mark.parametrize("typed", [*SHAPES.values(), "      ".join(_FOUR)], ids=[*SHAPES, "wide gaps"])
async def test_a_title_is_masked_as_it_is_stored(tmp_path, monkeypatch, masking, typed):
    """Prism 38005118cdb2, 95671e4e3073: the store joins the lines of a title. ``/title``, ``/new``; the doors of clients."""
    from gateway.session_local_title import validate_title
    from agent.redact_cards import mask_title
    from persistence.conversation.sessions import sanitize_title
    runner = _runner()
    scopes = []
    runner._profile_scope_for_source = lambda source: scopes.append(source) or nullcontext()
    stored = AsyncMock(return_value=True)
    sessions = SimpleNamespace(set_title=stored, get_title=AsyncMock(return_value="t"))
    monkeypatch.setattr(type(runner), "persistence", SimpleNamespace(aio=SimpleNamespace(sessions=sessions)))
    chats = SimpleNamespace(get_or_create_session=AsyncMock(return_value=SimpleNamespace(session_id="s")))
    monkeypatch.setattr(type(runner), "async_session_store", chats)
    monkeypatch.setattr(runner, "_schedule_telegram_topic_title_rename", lambda *_a: None, raising=False)
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="1", user_id="1")
    with _setting(masking):
        await runner._reset_titled_header("h", "s", f"Invoice {typed}", source)
        await runner._handle_title_command(MessageEvent(text=f"/title Invoice {typed}", source=source))
        titles = [call.args[1] for call in stored.await_args_list]
        titles += [validate_title(f"Invoice {typed}"), sanitize_title(mask_title(f"Invoice {typed}"))]
    assert len(titles) == 4 and scopes.count(source) >= 2 * masking
    for title in titles:
        assert (VISA in _digits(title)) is not masking
        assert masking or title == sanitize_title(f"Invoice {typed}")


@_SHAPED
def test_no_log_line_shows_a_number(words):
    """The ``inbound message:`` line and the queue's: gateway.log kept the first 80 characters of every message."""
    from gateway import queue_mgmt
    text = inbound_record.said_words(words)
    event = SimpleNamespace(text=text, media_urls=[])
    with _setting(True):
        assert not [line for line in (inbound_record.log_preview(text), queue_mgmt.preview(event)) if VISA in _digits(line)]
        assert VISA[:9] not in _digits(inbound_record.log_preview("x" * 68 + text))   # nor the part before the cut
    with _setting(False):
        assert inbound_record.log_preview(text) == text[:80].replace("\n", " ") and inbound_record.log_preview(None) == ""


# -- whose setting, which file, which admission -------------------------------------------------------------------------

@pytest.mark.parametrize("default_masks", [True, False])
def test_the_words_of_a_call_are_masked_when_the_default_profile_asked(tmp_path, monkeypatch, default_masks):
    """Prism 6708ba263709: the gateway is another profile's."""
    from gateway import owner_reach, shutdown_flush
    root = tmp_path / ".hermes"
    named = root / "profiles" / "work"
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(named))
    for home, masks in ((root, default_masks), (named, not default_masks)):
        home.mkdir(parents=True, exist_ok=True)
        (home / "config.yaml").write_text(f"security:\n  mask_card_numbers_user_messages: {str(masks).lower()}\n")
    assert VISA not in owner_reach._call_words_masked(f"HE SAID: {CARD}", ["default"])
    assert inbound_record.masking_on(shutdown_flush.owner_named("default")) is default_masks
    # ``agent:main:`` is the key of whichever profile runs the gateway, so it says nothing of the default one.
    assert shutdown_flush._owner_of("agent:main:telegram:dm:1", "text") is None


def test_a_spooled_file_that_is_gone_is_not_replaced_by_another(tmp_path):
    """Prism d793d37aa33d: both ways another file can have the masked name."""
    from pathlib import Path
    hide = inbound_record.row_content
    other = f"{VISA[:4]}111111110366"[:12] + LAST
    with _setting(True):
        one = tmp_path / f"{VISA}.pdf"
        one.write_bytes(b"one")
        kept = inbound_record._renamed(str(one), hide)
        assert Path(kept).read_bytes() == b"one" and VISA not in kept
        assert inbound_record._renamed(str(one), hide) == kept   # the same file again is the same copy
        one.unlink()
        lost = inbound_record._renamed(str(one), hide)
        assert VISA not in lost and not Path(inbound_record.spooled_file(lost)).exists()

        folder = tmp_path / "full"
        folder.mkdir()
        first = folder / f"{VISA}.pdf"
        first.write_bytes(b"first")
        with patch.object(inbound_record.shutil, "copy2", side_effect=OSError("no space")):
            failed = inbound_record._renamed(str(first), hide)
        assert VISA not in failed and inbound_record.spooled_file(failed) == str(first)
        first.unlink()
        (folder / f"{other}.pdf").write_bytes(b"another")
        assert inbound_record.spooled_file(failed) == failed and not Path(failed).exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("masking", [True, False])
async def test_a_queued_file_reference_never_opens_another_file(tmp_path, masking):
    """Prism bd0a31d1e1ab: another file already has the name the mask gives the one he meant."""
    from agent.context_references import preprocess_context_references_async as expand
    (tmp_path / f"{VISA}.txt").write_text("the one he meant")
    (tmp_path / f"{HIDDEN}.txt").write_text("another")
    with _setting(masking):
        queued = inbound_record.row_content(f"read @file:{VISA}.txt")
        seen = (await expand(queued, cwd=tmp_path, context_length=100_000)).message
        assert "another" not in seen.replace("another file has", "") and ("the one he meant" in seen) is not masking
        assert not masking or "rename one of them" in seen
        (tmp_path / f"{HIDDEN}.txt").write_text("the one he meant")   # a masked copy of it
        assert "the one he meant" in (await expand(queued, cwd=tmp_path, context_length=100_000)).message


def test_a_failed_copy_is_found_among_two_files_of_one_masked_name(tmp_path):
    """Prism ff41891ffc47."""
    other = f"45023{VISA[5:]}"
    (tmp_path / f"{VISA}.pdf").write_bytes(b"one")
    (tmp_path / f"{other}.pdf").write_bytes(b"two")
    with _setting(True), patch.object(inbound_record.shutil, "copy2", side_effect=OSError("no space")):
        for name, data in ((VISA, b"one"), (other, b"two")):
            kept = inbound_record._renamed(str(tmp_path / f"{name}.pdf"), inbound_record.row_content)
            with open(inbound_record.spooled_file(kept), "rb") as fh:
                assert name not in kept and fh.read() == data


@pytest.mark.parametrize("same", [True, False])
def test_a_file_outside_the_workspace_is_not_read_to_compare(tmp_path, monkeypatch, same):
    """Prism 7822b35e2856, 24c944e2f352: nor does the answer tell whether it holds the same."""
    from agent import context_references
    room = tmp_path / "room"
    room.mkdir()
    (room / f"{HIDDEN}.txt").write_text("words")
    (tmp_path / "outside.txt").write_text("words" if same else "other")
    (room / f"{VISA}.txt").symlink_to(tmp_path / "outside.txt")
    monkeypatch.setattr(context_references.filecmp, "cmp", lambda *_a, **_k: pytest.fail("read it"))
    with _setting(True), pytest.raises(ValueError, match="rename one of them"):
        context_references._resolve_path(room, f"{HIDDEN}.txt", allowed_root=room)


@pytest.mark.parametrize("same", [True, False])
def test_a_file_of_another_profile_is_not_read_to_compare(tmp_path, monkeypatch, same):
    """Prism 566c0b129888."""
    from agent import context_references
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    own, other = (tmp_path / ".hermes" / "profiles" / name for name in ("own", "other"))
    for home in (own, other):
        (home / "work").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(own))
    (own / "work" / f"{HIDDEN}.txt").write_text("words")
    (other / "work" / "theirs.txt").write_text("words" if same else "other")
    (own / "work" / f"{VISA}.txt").symlink_to(other / "work" / "theirs.txt")
    monkeypatch.setattr(context_references.filecmp, "cmp", lambda *_a, **_k: pytest.fail("read it"))
    with _setting(True), pytest.raises(ValueError, match="rename one of them"):
        context_references._resolve_path(own / "work", f"{HIDDEN}.txt", allowed_root=tmp_path, own_home=own)


def test_a_link_of_the_masked_name_is_not_taken_for_the_file(tmp_path):
    """Prism 24c944e2f352, third round."""
    from agent import context_references
    (tmp_path / f"{VISA}.txt").write_text("the one he meant")
    (tmp_path / "other.txt").write_text("another")
    (tmp_path / f"{HIDDEN}.txt").symlink_to(tmp_path / "other.txt")
    with _setting(True), pytest.raises(ValueError, match="rename one of them"):
        context_references._resolve_path(tmp_path, f"{HIDDEN}.txt", allowed_root=tmp_path)


def test_a_tool_result_keeps_the_id_of_its_call():
    """Prism 97813226331b."""
    history = [{"role": "assistant", "content": "", "tool_calls": [{"id": f"call_{VISA}", "function": {"arguments": "{}"}}]},
               {"role": "tool", "tool_call_id": f"call_{VISA}", "content": "done"}]
    with _setting(True):
        _, (call, result) = inbound_record.client_words("", history)
    assert call["tool_calls"][0]["id"] == result["tool_call_id"] and VISA not in json.dumps([call, result])


@pytest.mark.asyncio
async def test_a_cvc_whose_number_only_the_stored_copy_shows_is_not_sent():
    """Prism aa76001ac6fc."""
    with _setting(True):
        _, [row] = await inbound_record.sent_history(
            "", [{"role": "user", "content": "CVC: 817"}], None, None, [f"CVC: 817\n{VISA}"])
    assert row["content"] == "CVC: XXX"


@pytest.mark.asyncio
@pytest.mark.parametrize("masking", [True, False])
async def test_the_notes_of_a_proxied_turn_are_masked(monkeypatch, masking):
    """Prism c1b02da8a95a: a thread is named by a person."""
    monkeypatch.setenv("GATEWAY_PROXY_URL", "http://host:8642")
    session = proxy._FakeSession(proxy._FakeSSEResponse(sse_chunks=["data: [DONE]\n\n"]))
    runner = proxy._make_runner()
    monkeypatch.setattr(runner, "_consume_pending_turn_sidecar_notes", lambda _key: [f"[Thread Invoice{VISA}]"])
    with patch("gateway.run._load_gateway_config", return_value={}), proxy._patch_aiohttp(session), _setting(masking):
        result = await runner._run_agent_via_proxy(message="continue", context_prompt="", history=[],
                                                   source=proxy._make_source(), session_id="s", session_key="k")
    for kept in (session.captured_json, result["messages"]):
        assert "Thread Invoice" in json.dumps(kept) and (VISA in json.dumps(kept)) is not masking


@pytest.mark.asyncio
@pytest.mark.parametrize("masking", [True, False])
@pytest.mark.parametrize("gap", ["\u200e", "\u202e", "\x07", "\n"], ids=ascii)
async def test_a_renamed_session_is_masked_as_the_store_keeps_its_title(monkeypatch, masking, gap):
    """Prism 7dfbde116b4a: the store drops characters nobody sees."""
    from gateway import session_mutations
    from persistence.conversation.sessions import sanitize_title
    title, seen = f"Invoice {VISA[:8]}{gap}{VISA[8:]}", []

    def stop(_authority, _actor, _ref, params, _owner):
        seen.append(params["payload"]["title"])
        raise RuntimeError("seen")
    monkeypatch.setattr(session_mutations, "_authorize_control", stop)
    params = dict.fromkeys(session_mutations._FIELDS) | {
        "session_id": "s", "operation": "rename", "payload": {"title": title}, "expected_generation": 1}
    with _setting(masking), pytest.raises(RuntimeError, match="seen"):
        await session_mutations._mutate_session(None, None, SimpleNamespace(session_id="s"), params)
    assert (VISA in _digits(sanitize_title(seen[0]))) is not masking and (masking or seen == [title])


def test_a_sidecar_of_only_a_cvc_is_masked_beside_its_row():
    """Prism 0c2c8349b3c4."""
    with _setting(True):
        _, [row] = inbound_record.client_words("", [
            {"role": "user", "content": f"Use {VISA}, CVC: 817", "api_content": "CVC: 817"}])
    assert row["api_content"] == "CVC: XXX" and "817" not in row["content"]


@pytest.mark.parametrize("gap", [" " * 4, "\t \t \t ", " \n      \n "], ids=ascii)
def test_a_preview_is_masked_as_it_is_shown(gap):
    """Prism 6d0fccb71547: the queue's preview puts one blank where many were."""
    from gateway import queue_mgmt
    with _setting(True):
        assert VISA not in _digits(queue_mgmt.preview(SimpleNamespace(text=gap.join(_FOUR), media_urls=[])))


@pytest.mark.asyncio
@pytest.mark.parametrize("masking", [True, False])
async def test_an_api_session_is_created_under_a_masked_title(api, owner, masking):
    """Prism 46ec17b3ae6c."""
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer
    app = web.Application()
    app.router.add_post("/api/sessions", api._handle_create_session)
    async with TestClient(TestServer(app)) as client:
        with _setting(masking):
            answer = await client.post("/api/sessions", json={
                "id": "invoice-test", "title": f"Invoice {VISA}", "system_prompt": f"receipt{VISA}"})
            body = await answer.text()
    assert answer.status == 201, body
    assert (VISA in body) is not masking
    assert (VISA in owner.persistence.sessions.get_title("invoice-test")) is not masking
    assert (VISA in owner.persistence.sessions.get("invoice-test").system_prompt) is not masking


@pytest.mark.parametrize("typed", [*SHAPES.values()], ids=[*SHAPES])
def test_a_masked_caption_of_any_shape_still_marks_a_cvc(typed):
    """Prism 1eec105c76ad: the caption is masked at the admission, the voice note is written out later."""
    with _setting(True):
        caption = inbound_record.row_content(f"Card: {typed}")
        assert VISA not in _digits(caption) and inbound_record.row_content("CVC: 817", turn=caption) == "CVC: XXX"


def test_the_cvc_of_one_card_hides_no_digits_the_other_is_known_by():
    """Prism 2299dfd40ddf: a cell beside the CVV of the first card is the first group of the second, split one."""
    amex = "3412567890" + "12347"
    split = f"{_FOUR[0]} @accounts {' '.join(_FOUR[1:])}"
    with _setting(True):
        kept = inbound_record.row_content(f"Card: {amex}\na\nb\nc\n| CVV | 123 | {split} |\nCVC: 817", numbers={VISA})
    assert kept == f"Card: {'X' * 11}2347\na\nb\nc\n| CVV | XXX | XXXX @accounts XXXX XXXX {LAST} |\nCVC: XXX"


def test_the_cvc_of_one_card_hides_no_digits_of_another_split_over_two_texts():
    """Prism 56953dd4eae1: two text parts, two messages of a queued turn, a record's text and transcript."""
    first = f"Card: {'3412567890' + '12347'}\na\nb\nc\n| CVV | 123 | {_FOUR[0]} @accounts"
    rest, hidden = f"{' '.join(_FOUR[1:])} |\nCVC: 817", f"XXXX XXXX {LAST} |"
    numbers, whole = {VISA}, f"{first}\n\n{rest}"
    with _setting(True):
        parts = inbound_record.row_content([{"type": "text", "text": one} for one in (first, rest)], numbers=numbers)
        said = inbound_record._masked_said([inbound_record.Said(first), inbound_record.Said(rest)], whole, numbers, True)
        rec = inbound_record._masked({"text": first, "transcript": rest}, whole, numbers, True)
    for kept in (parts[1]["text"], said[1].typed, rec["transcript"]):
        assert kept == f"{hidden}\nCVC: XXX"


def test_an_order_number_that_ends_a_known_card_is_hidden():
    """Prism d6ba70073d79, answered: with the CVC before it, it spells the whole card, so it stays hidden."""
    with _setting(True):
        kept = inbound_record.row_content(f"Card: {'3412567890' + '12347'}\nCVC: {_FOUR[0]}\nOrder: {VISA[4:]}\nVisa: {VISA}")
    assert kept == f"Card: {'X' * 11}2347\nCVC: XXXX\nOrder: XXXXXXXX{LAST}\nVisa: {HIDDEN}"


def test_a_number_of_15_digits_before_a_line_of_one_digit():
    """Prism b5c813a9474c."""
    amex = "3412567890" + "12347"
    with _setting(True):
        for words in (f"Card: {amex}\n1", f"Amex: {amex[:4]}\n{amex[4:8]}\n{amex[8:12]}\n{amex[12:]}\n1 item", [{"type": "text", "text": f"Card: {amex}"}, {"type": "text", "text": "1"}]):
            assert amex not in _digits(inbound_record.row_content(words))


@pytest.mark.parametrize("masking", [True, False])
@pytest.mark.parametrize("more", ["", " " + "x" * 100], ids=["stored", "too long"])
def test_a_typed_title_is_masked_as_the_store_keeps_it_or_refuses_it(masking, more):
    """Prism 56d4883f29d5, 59f7fa86235f: the chat shows also one the store refuses, which must still refuse it."""
    from agent.redact_cards import mask_title
    from persistence.conversation.sessions import sanitize_title
    title = f"Invoice {VISA[:8]}\u200e{VISA[8:]}{more}"
    with _setting(masking):
        for kept in (inbound_record.typed_title(title), mask_title(title)):
            assert (VISA in _digits(kept)) is not masking and (masking or kept == title)
            with pytest.raises(ValueError, match="too long") if more else nullcontext():
                sanitize_title(kept)


@pytest.mark.parametrize("cut", range(1, 16))
@pytest.mark.parametrize("gap", ["\n", "\r\n", "\\n", " \n "], ids=ascii)
def test_a_masked_number_with_a_line_break_anywhere_still_marks_a_cvc(cut, gap):
    """Prism ee7bd38e2051."""
    with _setting(True):
        caption = inbound_record.row_content(f"Card: {VISA[:cut]}{gap}{VISA[cut:]}")
        assert VISA not in _digits(caption) and inbound_record.row_content("CVC: 817", turn=caption) == "CVC: XXX"


@pytest.mark.parametrize("before, masked", [("\U0001f4b3 ", True), ("Card ", True), ("", False), ("$ ", False), ("- ", False)], ids=ascii)
def test_a_card_emoji_in_its_line_is_a_word(before, masked):
    """Prism f929ba7084eb: a number typed once down a long column of figures is read only beside a word."""
    with _setting(True):
        kept = inbound_record.row_content(before + "\n".join([*_FOUR, *"123456"]))
    assert (VISA not in _digits(kept)) is masked


@pytest.mark.parametrize("masking, same", [(True, False), (True, True), (False, False)])
def test_a_link_with_a_plain_name_is_judged_by_the_file_it_leads_to(tmp_path, masking, same):
    """Prism 70a0f7ae2ac9."""
    from agent import context_references
    (tmp_path / f"{VISA}.txt").write_text("original")
    (tmp_path / f"{HIDDEN}.txt").write_text("original" if same else "different")
    (tmp_path / "latest.txt").symlink_to(tmp_path / f"{HIDDEN}.txt")
    refused = masking and not same
    with _setting(masking), pytest.raises(ValueError, match="rename one of them") if refused else nullcontext():
        found = context_references._resolve_path(tmp_path, "latest.txt", allowed_root=tmp_path)
        assert not refused and found.name == f"{HIDDEN}.txt"


def test_a_link_through_a_folder_that_is_gone_is_judged_by_the_file_it_leads_to(tmp_path):
    """Prism cd3f9ed9dd04, round 2: ``resolve`` reads past the missing folder, the operating system does not."""
    from agent import context_references
    (tmp_path / f"{VISA}.txt").write_text("original")
    (tmp_path / f"{HIDDEN}.txt").write_text("different")
    (tmp_path / "latest.txt").symlink_to(f"staging/../{HIDDEN}.txt")
    with _setting(True), pytest.raises(ValueError, match="rename one of them"):
        context_references._resolve_path(tmp_path, "latest.txt", allowed_root=tmp_path)


def test_a_link_with_a_plain_name_is_judged_by_every_name_on_its_way(tmp_path):
    """Prism cd3f9ed9dd04."""
    from agent import context_references
    (tmp_path / f"{VISA}.txt").write_text("original")
    (tmp_path / "report.txt").write_text("different")
    (tmp_path / f"{HIDDEN}.txt").symlink_to("report.txt")
    (tmp_path / "latest.txt").symlink_to(f"{HIDDEN}.txt")
    for name in ("latest.txt", f"{HIDDEN}.txt"):
        with _setting(True), pytest.raises(ValueError, match="rename one of them"):
            context_references._resolve_path(tmp_path, name, allowed_root=tmp_path)


def test_a_link_with_a_plain_name_whose_file_is_gone_leads_to_no_other(tmp_path):
    """Prism fd42a2ad21b3."""
    from agent import context_references
    (tmp_path / f"{VISA}.txt").write_text("unrelated")
    (tmp_path / "latest.txt").symlink_to(f"{HIDDEN}.txt")
    with _setting(True):
        assert not context_references._resolve_path(tmp_path, "latest.txt", allowed_root=tmp_path).exists()


def test_with_the_mask_off_no_other_name_is_looked_for(tmp_path):
    """Prism ffedc81e92fb."""
    from agent import context_references
    (tmp_path / f"{HIDDEN}.txt").write_text("mine")
    (tmp_path / "latest.txt").symlink_to(f"{HIDDEN}.txt")
    with _setting(False), patch("agent.redact_cards.all_behind_card_mask", side_effect=AssertionError):
        assert context_references._resolve_path(tmp_path, "latest.txt", allowed_root=tmp_path).read_text() == "mine"


@pytest.mark.asyncio
@pytest.mark.parametrize("masking", [True, False])
async def test_a_used_id_is_a_conflict_whatever_the_title(api, owner, masking):
    """Prism a6df1ddc35d2: the title was judged first, and the refusal came out as a 500."""
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer
    app = web.Application()
    app.router.add_post("/api/sessions", api._handle_create_session)
    async with TestClient(TestServer(app)) as client:
        with _setting(masking):
            answers = [(await client.post("/api/sessions", json={"id": "used", **more})).status
                       for more in ({}, {"title": "x" * 101})]
    assert answers == [201, 409]


@pytest.mark.asyncio
@pytest.mark.parametrize("message", ["{} CVC: 817", "{} CVC: 817\n1\n2\n3\n4\nand " + VISA, [{"type": "text", "text": "{}"}, {"type": "text", "text": "CVC: 817"}]],
                         ids=["text", "whole further on", "parts"])
async def test_a_proxied_message_hides_the_cvc_beside_a_number_only_its_history_shows(monkeypatch, message):
    """Prism dd3b13af6e55."""
    split = f"{_FOUR[0]} @accounts {' '.join(_FOUR[1:])},"
    message = json.loads(json.dumps(message).replace("{}", split))
    monkeypatch.setenv("GATEWAY_PROXY_URL", "http://host:8642")
    session = proxy._FakeSession(proxy._FakeSSEResponse(sse_chunks=["data: [DONE]\n\n"]))
    with patch("gateway.run._load_gateway_config", return_value={}), proxy._patch_aiohttp(session), _setting(True):
        result = await proxy._make_runner()._run_agent_via_proxy(
            message=message, context_prompt="", history=[{"role": "user", "content": CARD}],
            source=proxy._make_source(), session_id="s")
    for kept in (session.captured_json["messages"], result["messages"]):
        assert "817" not in json.dumps(kept) and VISA not in _digits(json.dumps([m["content"] for m in kept]))


@pytest.mark.asyncio
async def test_a_proxied_message_hides_the_number_its_history_shows(monkeypatch):
    """Prism c1b02da8a95a, second round."""
    monkeypatch.setenv("GATEWAY_PROXY_URL", "http://host:8642")
    session = proxy._FakeSession(proxy._FakeSSEResponse(sse_chunks=["data: [DONE]\n\n"]))
    with patch("gateway.run._load_gateway_config", return_value={}), proxy._patch_aiohttp(session), _setting(True):
        result = await proxy._make_runner()._run_agent_via_proxy(
            message=f"{_FOUR[0]} @accounts {' '.join(_FOUR[1:])}", context_prompt="",
            history=[{"role": "user", "content": CARD}], source=proxy._make_source(), session_id="s")
    for kept in (session.captured_json["messages"], result["messages"]):
        assert VISA not in _digits([m["content"] for m in kept])


@pytest.mark.parametrize("launch, work", [(False, True), (True, False)])
def test_a_desktop_title_is_masked_as_its_own_profile_says(tmp_path, monkeypatch, launch, work):
    """Prism 24c3f47f23d3."""
    from tui_gateway import server
    home = tmp_path / "profiles" / "work"
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    for folder, masks in ((tmp_path, launch), (home, work)):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "config.yaml").write_text(f"security:\n  mask_card_numbers_user_messages: {str(masks).lower()}\n")
    assert (VISA in server._typed_title(f"Invoice{VISA}", home)) is not work
    assert (VISA in server._typed_title(f"Invoice{VISA}")) is not launch


@pytest.mark.parametrize("then, now", [(True, False), (False, True), (True, True), (False, False)])
@pytest.mark.parametrize("prompt, name, mime", [
    (CARD, "note.txt", "text/plain"), ("read", f"{VISA}.txt", "text/plain"), ("see", f"receipt.{VISA}", "image/png")],
    ids=["prompt", "document", "image"])
def test_a_hosted_turn_is_claimed_whatever_the_setting_was(tmp_path, monkeypatch, then, now, prompt, name, mime):
    """Prism 487bd51dc8e7, be1f70e240d5: also with an image whose ending holds the number."""
    from gateway import session_hosted_attachments as hosted
    from tests.gateway.test_session_hosted_transport import _SourceTask
    data = b"\x89PNG\r\n\x1a\n" + b"\0" * 32 if mime == "image/png" else b"the bill"
    task = _SourceTask(tmp_path, monkeypatch, data, name=name, mime=mime, prompt=prompt,
                       kind="image" if mime == "image/png" else "file")
    rpc = SimpleNamespace(authority=task.authority, room_id="room", member_id="two")
    with task.db:
        with _setting(then):
            kept = inbound_record.submitted(hosted.committed_submission_payload(rpc, prompt, task.bound))
            digests = [task.store.read(room_id="room", attachment_id=task.bound[0]["attachment_id"], event_id="event",
                                       recipient_member_id="two").attachment["sha256"]]
        assert (VISA in json.dumps(kept)) is not then
        assert not then or not [path for path in tmp_path.rglob(f"*{VISA}*")]
        with _setting(now):
            for sent in (lambda: hosted.committed_submission_payload(rpc, prompt, task.bound),
                         lambda: hosted.attested_submission_payload(prompt, task.bound, digests)):
                masked = hosted.committed_as(kept, sent)
                assert masked is not None
                with inbound_record.masked_as(masked):
                    hosted.verify_attested_documents(prompt, task.bound, digests)
            assert hosted.committed_as(kept, lambda: hosted.attested_submission_payload("other", task.bound, digests)) is None
            assert hosted.committed_as(kept, lambda: hosted.attested_submission_payload(prompt, task.bound, ["0" * 64])) is None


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


def test_an_uploaded_room_file_is_named_without_the_number():
    from gateway import session_hosted_attachments as hosted
    names = []
    store = SimpleNamespace(put=lambda **kw: names.append(kw["name"]))
    with patch.object(hosted, "_room_attachments", lambda _service: nullcontext(store)):
        for masking in (True, False):
            with _setting(masking):
                hosted.store_upload(None, "room", {"data_base64": "QQ==", "name": f"{VISA}.txt"})
    assert names == [f"{HIDDEN}.txt", f"{VISA}.txt"]


def test_a_session_is_titled_without_the_number():
    with _setting(True):
        assert inbound_record.row_content(f"card {VISA}", SimpleNamespace(_profile_scope_for_source=lambda _s: _setting(True))) \
            == f"card {HIDDEN}"
