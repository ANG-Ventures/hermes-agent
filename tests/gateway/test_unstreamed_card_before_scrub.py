"""A reply that is not streamed: the card mask sees it before the general scrub does (t_060fd625).

``+<15-digit card>`` is also an E.164 phone number and ``password: <card>`` a secret. Scrubbed first, the card is
gone when the card mask runs at the send, and the CVC and expiry beside it go out readable. Numbers are made up.
"""

import asyncio
from types import SimpleNamespace

import pytest

from agent.chat_completion_helpers import _assistant_content_for_storage
from agent.history_commentary import visible_commentary
from agent.redact_cards import luhn
from gateway.platforms.base_delivery_ledger import send_ledgered_final
from gateway.run import _sanitize_gateway_final_response
from gateway.run_turn_runner import TurnRunner
from gateway.run_turn_runner_clarify_delivery import clarify_context_sink
from gateway.stream_consumer import GatewayStreamConsumer, StreamConsumerConfig

_AMEX = next(n for n in (f"34123456789234{d}" for d in range(10)) if luhn(n))
_VISA = next(n for n in (f"453201511283036{d}" for d in range(10)) if luhn(n))
_REPLIES = {
    "phone_shaped": f"Card: +{_AMEX}\nCVC: 417\nExpiry: 08/29\nthanks",
    "password": f"password: {_VISA}\nCVC: 417\nExpiry: 08/29\nthanks",
    "plain": f"Card: {_VISA}\nCVC: 417\nExpiry: 08/29\nthanks",
}
_each_reply = pytest.mark.parametrize("reply", _REPLIES.values(), ids=_REPLIES)


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))


def _stored(reply: str) -> str:
    agent = SimpleNamespace(_strip_think_blocks=lambda text: text)
    return _assistant_content_for_storage(agent, SimpleNamespace(content=reply))


def _assert_masked(sent: list) -> None:
    shown = "\n".join(sent)
    assert "CVC: XXX\nExpiry: XX/XX\nthanks" in shown
    assert _AMEX not in shown and _VISA not in shown


def _adapter(sent: list):
    async def send(chat_id=None, content=None, **_kw):
        sent.append(content)
        return SimpleNamespace(success=True, message_id="m1")

    async def no_ledger(*_a, **_kw):
        return None

    adapter = SimpleNamespace(
        name="chat", send=send, _send_with_retry=send, _record_delivery_obligation=no_ledger,
        _final_delivery_metadata=lambda _source, metadata: metadata, _typing_paused=set())
    adapter._final_delivery_adapter = lambda *_a, **_kw: adapter
    return adapter


@_each_reply
@pytest.mark.parametrize("stored", [True, False], ids=["stored_row", "raw_final"])
def test_the_final_send_masks_the_cvc_and_expiry(reply, stored, monkeypatch):
    from gateway.platforms import base_delivery_ledger
    sent = []

    async def bracket(adapter, event, session_key, text, send, **_kw):
        return await send(adapter, None, {}), adapter

    monkeypatch.setattr(base_delivery_ledger, "ledger_bracket", bracket)
    final = _sanitize_gateway_final_response("telegram", _stored(reply) if stored else reply)
    event = SimpleNamespace(source=SimpleNamespace(chat_id="chat"))
    asyncio.run(send_ledgered_final(_adapter(sent), event, "key", final, {}, reply_to=None,
                                    is_ephemeral_response=False))
    _assert_masked(sent)


@_each_reply
@pytest.mark.parametrize("scrubbed", [_stored, visible_commentary, str], ids=["content", "codex", "raw"])
def test_commentary_through_the_consumer_masks_the_cvc_and_expiry(reply, scrubbed):
    sent = []
    consumer = GatewayStreamConsumer(_adapter(sent), "chat", StreamConsumerConfig())
    assert asyncio.run(consumer._send_commentary(scrubbed(reply)))
    _assert_masked(sent)


def _runner(sent: list):
    runner = TurnRunner.__new__(TurnRunner)
    source = SimpleNamespace(platform=SimpleNamespace(value="telegram"))
    adapter = _adapter(sent)
    runner._ctx = SimpleNamespace(source=source, _status_chat_id="chat", _status_thread_metadata={},
                                  _status_adapter=adapter, _run_still_current=lambda: True)
    runner._status_adapter_now = lambda: adapter

    def schedule(coro, _message):
        asyncio.run(coro)

    runner._schedule = schedule
    return runner


@_each_reply
def test_clarify_context_masks_the_cvc_and_expiry(reply, monkeypatch):
    from gateway import run_turn_progress, run_turn_runner_clarify_delivery as delivery
    sent = []
    monkeypatch.setattr(run_turn_progress, "local_viewer_turn", lambda _runner: False)
    monkeypatch.setattr(delivery, "nobody_can_answer", lambda _runner: False)
    clarify_context_sink(_runner(sent))(_stored(reply))
    _assert_masked(sent)


@_each_reply
def test_commentary_without_a_consumer_masks_the_cvc_and_expiry(reply, monkeypatch):
    """The consumer could not be set up: commentary goes straight to the adapter."""
    from gateway import run_config_loaders
    sent = []
    runner = _runner(sent)

    def no_consumer(*_a, **_kw):
        raise RuntimeError("no stream consumer")

    monkeypatch.setattr(run_config_loaders, "streaming_config_for_source",
                        lambda *_a: SimpleNamespace(enabled_for=lambda _platform: False))
    runner._runner = SimpleNamespace(_delivery_adapter_for=lambda _source: runner._ctx._status_adapter,
                                     _build_stream_consumer_config=no_consumer)
    runner._approval_owner = None
    vars(runner._ctx).update(
        mute_notification_reply=False, streaming_tts_consumer_holder=[None], user_config={},
        resolve_display_setting=lambda *_a: None, scheduled_heartbeat=False, mute_interim_messages=False,
        interim_assistant_messages_enabled=True)
    consumer, _delta, commentary, _want = runner._setup_stream_consumer("telegram")
    assert consumer is None
    commentary(visible_commentary(reply))
    _assert_masked(sent)


def test_the_stored_row_changes_only_when_the_scrub_would_hide_the_card():
    """The replies mask belongs to the send: a card it can still find stays as written in the transcript."""
    assert _stored(_REPLIES["plain"]) == _REPLIES["plain"]
    assert "417" not in _stored(_REPLIES["phone_shaped"])


def test_replies_switch_off_leaves_the_scrub_alone(tmp_path):
    (tmp_path / "config.yaml").write_text("security:\n  mask_card_numbers_replies: false\n", encoding="utf-8")
    assert _stored(_REPLIES["phone_shaped"]) == f"Card: +341****{_AMEX[-4:]}\nCVC: 417\nExpiry: 08/29\nthanks"
