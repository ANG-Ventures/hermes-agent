"""The gateway posts, mutes or hides a status line by the kind its producer stamped, not by its wording.

``LINES`` is every kind of status line a chat gets or does not get, made by the real producers. The parity
test drives it through ``_status_callback_sync`` and through a copy of the filter that read the words.
"""

import asyncio
import re
from types import SimpleNamespace

import pytest

import gateway.run as gateway_run
from agent import conversation_compression as cc
from agent.chat_completion_helpers import _emit_fallback_announce, _emit_switch_announce, format_chat_pin_notice
from agent.context_compressor_refill import RAPID_REFILL_WARNING_TEMPLATE
from agent.context_engine import automatic_compaction_status_message
from agent.error_classifier import FailoverReason
from agent.fallback_cause import away_line, flush_banner
from agent.fork_ext.compaction_ext import _format_compaction_announce
from agent.notice_text import NoticeKind, NoticeText, notice_kind
from agent.status_output import StatusOutputMixin
from agent.turn_recovery import compute_error_backoff
from gateway import route_notice_outbox as rno
from gateway.config import Platform
from gateway.response_filters import lifecycle_notice_muted, route_notice_muted
from gateway.run import TurnRunner
from gateway.run_status_filter import hidden_outside_dm
from gateway.turn_context import TurnContext
from gateway.warning_notifications import DiagnosticText, TerminalFailureText, WaitNoticeText
from run_agent import AIAgent

CHATS = {
    "dm": ("111", "dm"),
    "group": ("222", "group"),
    "alerts": ("1480528231286181948", "group"),
    "logs": ("1480525090331561984", "group"),
}
SECRET = "sk-ant-api03-" + "a1B2" * 12


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.delenv("DISCORD_ALERTS_CHANNEL", raising=False)
    monkeypatch.delenv("DISCORD_LOGS_CHANNEL", raising=False)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(gateway_run, "_load_gateway_config", dict)


# ── the lines, from their producers ─────────────────────────────────────────────────────────

class _Agent(StatusOutputMixin):
    log_prefix = ""
    platform = "cli"
    provider, model, base_url = "lane-b", "model-b", "http://127.0.0.1:9"
    _executing_tools = _edge_page_fast_retry_used = False
    _last_feasibility_notice = None

    def __init__(self, **compressor):
        self.seen = []
        self._print_fn = lambda *a, **k: None
        self.status_callback = lambda event, message: self.seen.append((event, message))
        self.context_compressor = SimpleNamespace(**compressor)

    def _has_stream_consumers(self):
        return False

    def _touch_activity(self, *a, **k):
        pass

    def _client_log_context(self):
        return ""


def _emitted(emit, **compressor):
    """The (event, message) pairs *emit(agent)* hands to ``status_callback``, buffered ones included."""
    agent = _Agent(**compressor)
    emit(agent)
    agent._flush_status_buffer()
    return agent.seen


def _fallback(agent, old="a", new="b", **kwargs):
    _emit_fallback_announce(agent, old_model=f"model-{old}", new_model=f"model-{new}", old_provider=f"lane-{old}",
                            new_provider=f"lane-{new}", **kwargs)


def _held_fallback(agent):
    row = {"door_cause": "relay-busy"}
    _fallback(agent, "a", "b", reason=FailoverReason.overloaded, ledger_row=dict(row))
    _fallback(agent, "b", "c", reason=FailoverReason.overloaded, ledger_row=dict(row))
    flush_banner(agent)


def _switch(agent):
    _emit_switch_announce(agent, "model-a", "model-b", "lane-b", old_provider="lane-a")


def _away(still=False):
    return NoticeText(away_line("lane-b/model-b", "lane-a/model-a", {"why": "relay busy"}, 0.0, still=still),
                      NoticeKind.ROUTE_CHANGE)


def _pin(**kwargs):
    return format_chat_pin_notice("model-b", "lane-b", {"model": "model-a", "provider": "lane-a"}, **kwargs)


def _announce(after, **kwargs):
    return _format_compaction_announce(
        engine_name="lcm", status="compacted", old_session_id="s", new_session_id="s", old_messages=286,
        new_messages=after[0], pre_tokens=164_000, post_tokens=after[1], model=None, provider=None, **kwargs)


def _backoff(rate_limited):
    return lambda agent: compute_error_backoff(
        agent, Exception("x"), retry_count=1, max_retries=3, is_rate_limited=rate_limited,
        is_zai_coding_overload=False, base_url=agent.base_url, model=agent.model)


def _summary_failed(agent):
    cc._warn_summary_or_aux_fallback(agent)


def _progress(template, phase="preflight", **values):
    return automatic_compaction_status_message(object(), phase=phase, default_message=template.format(**values))


def _feasibility(text):
    def emit(agent):
        cc._emit_feasibility_notice(agent, text)
        cc.replay_compression_warning(agent)
    return emit


# name, chats that show the line ("" = hidden everywhere), its (event, message) pairs
def _lines():
    everywhere, nowhere = "dm group alerts logs", ""
    not_page, not_alerts = "dm group", "dm group logs"

    def status(message):
        return [("lifecycle", message)]

    def warn(message):
        return [("warn", message)]

    def diagnostic(message):
        return [("lifecycle", DiagnosticText(message))]

    overflow = dict(tokens=85_000, threshold=72_000, reason="cooldown:30")
    refill = {name: 3 for name in re.findall(r"{(\w+)", RAPID_REFILL_WARNING_TEMPLATE)}
    return [
        # stamped by G1-05
        ("route: fallback", not_page, _emitted(lambda a: _fallback(a, reason=FailoverReason.overloaded))),
        ("route: recovery", not_page, _emitted(lambda a: _fallback(a, kind="recovery", recovery_via="new turn"))),
        ("route: held hops", not_page, _emitted(_held_fallback)),
        ("route: model switched", not_page, _emitted(_switch)),
        ("route: pinned elsewhere", not_page, [("info", _pin())]),
        ("route: away", not_page, [("info", _away())]),
        ("route: still away", not_page, [("info", _away(still=True))]),
        ("compaction: done", not_alerts, status(_announce((34, 20_000)))),
        ("compaction: after fallback", not_alerts, status(_announce((34, 20_000), after_fallback=True))),
        ("compaction: nothing to do", not_alerts, status(_announce((286, 164_000)))),
        ("retry: error", nowhere, _emitted(_backoff(False))),
        ("retry: rate limited", nowhere, _emitted(_backoff(True))),
        ("helper: summary failed", nowhere, _emitted(_summary_failed, _last_summary_error="boom")),
        ("helper: model failed", nowhere, _emitted(_summary_failed, _last_aux_model_failure_model="tiny")),
        ("helper: none configured", nowhere, _emitted(_feasibility(
            "⚠️ No auxiliary LLM provider configured: Hermes has no helper model for summarising"))),
        ("helper: provider down", nowhere, _emitted(_feasibility(
            "⚠️ Configured auxiliary compression provider 'x' is unavailable, so older messages are cut"))),
        ("helper: small window", nowhere, _emitted(_feasibility(
            "⚠️ Compression model tiny context is 64,000 tokens. Auto-lowered this session's threshold to 64,000"))),
        ("wait: wall budget", not_alerts, status(WaitNoticeText("⏳ still waiting for a first reply: 240s"))),
        ("terminal failure", nowhere, status(TerminalFailureText("❌ API failed after 3 retries — boom"))),
        # compaction in progress: the words decide
        ("progress: start", nowhere, status(cc.COMPACTION_STATUS)),
        ("progress: heartbeat", nowhere, status(cc.COMPACTION_HEARTBEAT_STATUS)),
        ("progress: preflight", nowhere, status(_progress(
            cc.PREFLIGHT_COMPRESSION_STATUS_TEMPLATE, tokens=120_000, threshold=100_000))),
        ("progress: pre-API", nowhere, status(_progress(cc.PRE_API_COMPRESSION_STATUS_TEMPLATE, tokens=120_000))),
        ("progress: idle", nowhere, status(_progress(
            cc.IDLE_COMPACTION_STATUS_TEMPLATE, tokens=120_000, idle_seconds=3600))),
        ("progress: below threshold", everywhere, status(_progress(
            cc.ENGINE_PREFLIGHT_MAINTENANCE_STATUS_TEMPLATE, "engine_preflight_maintenance",
            engine="lcm", tokens=80_000, threshold=100_000))),
        ("progress: below, reason", everywhere, status(_progress(
            cc.ENGINE_PREFLIGHT_MAINTENANCE_REASON_STATUS_TEMPLATE, "engine_preflight_maintenance",
            engine="lcm", tokens=80_000, threshold=100_000, reason="backlog"))),
        # no kind, hidden by wording
        ("plain: helper failed", nowhere, _emitted(
            lambda a: AIAgent._emit_auxiliary_failure(a, "title generation", ValueError("HTTP 400")))),
        ("plain: compaction done edge", nowhere, [("compacted", cc.COMPACTION_DONE_STATUS)]),
        ("plain: would grow", nowhere, warn(cc.COMPRESSION_REFUSED_WOULD_GROW_WARNING)),
        ("plain: concurrent", nowhere, warn("⚠️ Skipping concurrent compression — another path is compressing")),
        ("plain: compressed N times", nowhere, warn("⚠️  Session compressed 3 times — accuracy may degrade.")),
        ("plain: too large", nowhere, diagnostic(
            cc.COMPRESSION_RETRY_TOO_LARGE_STATUS_TEMPLATE.format(tokens=250_000, attempt=1, cap=3))),
        ("plain: compressed messages", nowhere, diagnostic(
            cc.COMPRESSION_RETRY_MESSAGES_STATUS_TEMPLATE.format(before=30, after=12))),
        ("plain: compressed tokens", nowhere, diagnostic(
            cc.COMPRESSION_RETRY_TOKENS_STATUS_TEMPLATE.format(before=250_000, after=120_000))),
        ("plain: context reduced", nowhere, diagnostic(
            cc.COMPRESSION_RETRY_CONTEXT_REDUCED_STATUS_TEMPLATE.format(new_ctx=120_000, old_ctx=250_000))),
        ("plain: max retries", nowhere, diagnostic("⚠️ Max retries (3) exhausted — trying fallback...")),
        ("plain: invalid responses", nowhere, diagnostic(
            "⚠️ Max retries (3) for invalid responses — trying fallback...")),
        ("plain: empty, retrying", nowhere, diagnostic("⚠️ Empty response from model — retrying (1/3) in 6s")),
        ("plain: empty, fallback", nowhere, diagnostic(
            "⚠️ Model returning empty responses — switching to fallback provider...")),
        ("plain: empty, no retry", nowhere, diagnostic(
            "⚠️ Model is repeatedly returning empty content — skipping further retries to avoid repeat charges")),
        ("plain: provider error", nowhere, diagnostic("❌ HTTP 502: bad gateway")),
        # no kind, shown in a DM only
        ("plain: overflow blocked", "dm", warn(cc.CONTEXT_OVERFLOW_BLOCKED_WARNING_TEMPLATE.format(**overflow))),
        ("plain: rapid refill", "dm", warn(RAPID_REFILL_WARNING_TEMPLATE.format(**refill))),
        # no kind, shown
        ("plain: rate limit with reset", everywhere, diagnostic("⏱️ Rate limited. Resets in ~13m. Waiting 5.0s")),
        ("plain: pool capped", everywhere, diagnostic("⏱️ Sub pool capped — waiting 5.0s for a seat")),
        ("plain: pre-turn fallback", everywhere, [("fallback", DiagnosticText(
            "⚠️ Provider fallback: a/x unavailable; using b/y for this response."))]),
        ("plain: compaction failed", everywhere, warn("⚠️ Codex app-server compaction failed: boom")),
        ("plain: ordinary", everywhere, status("Session is free; loading the latest transcript...")),
    ]


# ── what a chat gets ────────────────────────────────────────────────────────────────────────

class _Adapter:
    """Records each send; a route line goes out as a fresh message, any other as a status bubble."""

    def __init__(self):
        self.sent = []

    async def send(self, chat_id, content, metadata=None):
        self.sent.append(("message", content))
        return SimpleNamespace(success=True, message_id="1", error=None)

    async def send_or_update_status(self, chat_id, status_key, content, *, metadata=None):
        self.sent.append(("bubble", content))
        return SimpleNamespace(success=True, message_id="1", error=None)


def _drive(chat, event, message):
    """(what ``_status_callback_sync`` returned, what the chat got)."""
    adapter, (chat_id, chat_type) = _Adapter(), CHATS[chat]

    async def scenario():
        loop = asyncio.get_running_loop()
        ctx = TurnContext(
            source=SimpleNamespace(platform=Platform.DISCORD, chat_id=chat_id, chat_type=chat_type), user_config={},
            _run_still_current=lambda: True, _loop_for_step=loop, _status_adapter_pinned=adapter,
            _status_adapter_resolver=lambda: adapter, _status_chat_id=chat_id, _status_thread_metadata=None)
        turn = TurnRunner(SimpleNamespace(), ctx)  # type: ignore[arg-type]

        def emit():
            result = turn._status_callback_sync(event, message)
            asyncio.run_coroutine_threadsafe(asyncio.sleep(0), loop).result(timeout=5)  # the send ran
            return result
        return await asyncio.to_thread(emit)

    return asyncio.run(scenario()), adapter.sent


def _by_wording(chat, message):
    """The filter before this change: the same answer as ``_drive``, read from the words."""
    (chat_id, chat_type), text = CHATS[chat], str(message).strip()
    source = SimpleNamespace(platform=Platform.DISCORD, chat_id=chat_id)
    route = text.startswith(("🔄 Model fallback", "🔄 Model recovery", "🔀 Model switched",
                             "⚠️ replying on ", "⚠ replying on "))
    announce = message.startswith("🗜️ Context compacted") or re.match(
        r"^🗜️ [^\n:]+: nothing to compact this pass", message)
    if route and route_notice_muted(source, {}):
        return False, []
    if not route and (announce or isinstance(message, WaitNoticeText)) and lifecycle_notice_muted(
            Platform.DISCORD, chat_id, {}):
        return None, []
    redacted = gateway_run._redact_gateway_user_facing_secrets(text)
    progress = gateway_run._gateway_compression_progress_notices_enabled() \
        and gateway_run._COMPRESSION_PROGRESS_STATUS_RE.search(redacted)
    if (hidden_outside_dm(chat_type, str(message)) or isinstance(message, TerminalFailureText)
            or (gateway_run._TELEGRAM_NOISY_STATUS_RE.search(redacted) and not progress)
            or gateway_run._looks_like_gateway_provider_error(redacted)):
        return (False if route else None), []
    return (True, [("message", redacted)]) if route else (None, [("bubble", redacted)])


@pytest.mark.parametrize("progress_notices", [False, True])
def test_every_line_reaches_the_same_chats_as_before(monkeypatch, progress_notices):
    monkeypatch.setattr(gateway_run, "_load_gateway_config",
                        lambda: {"compression": {"progress_notices": progress_notices}})
    kinds = set()
    for name, shown_in, pairs in _lines():
        assert pairs, name
        for event, message in pairs:
            kinds.add(notice_kind(message))
            got = {chat: _drive(chat, event, message) for chat in CHATS}
            assert got == {chat: _by_wording(chat, message) for chat in CHATS}, (name, message)
            if not progress_notices:
                assert " ".join(chat for chat in CHATS if got[chat][1]) == shown_in, (name, message)
    assert kinds == set(NoticeKind)


# ── the wording no longer decides ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("kind, text", [
    (NoticeKind.ROUTE_CHANGE, "Now answering with lane-b/model-b"),
    (NoticeKind.ROUTE_CHANGE, "\u26a0 replying on lane-b/model-b"),  # the bare glyph, once lost by a prefix match
    (NoticeKind.COMPACTION, "Shortened the conversation: 286 → 34 messages"),
])
def test_a_reworded_line_is_still_muted_in_a_page_channel(kind, text):
    route = kind is NoticeKind.ROUTE_CHANGE
    assert _drive("alerts", "lifecycle", NoticeText(text, kind)) == (False if route else None, [])
    assert _drive("group", "lifecycle", NoticeText(text, kind)) == (
        (True, [("message", text)]) if route else (None, [("bubble", text)]))


@pytest.mark.parametrize("kind", [NoticeKind.RETRY, NoticeKind.AUXILIARY_FAILURE])
def test_a_reworded_noise_line_is_still_hidden(kind):
    assert _drive("dm", "lifecycle", NoticeText("One moment, trying that again", kind)) == (None, [])


@pytest.mark.parametrize("kind, sent_as", [(NoticeKind.ROUTE_CHANGE, "message"), (NoticeKind.COMPACTION, "bubble")])
def test_a_shown_kind_is_not_hidden_by_words_it_quotes(kind, sent_as):
    text = "lane-a → lane-b — last error: Rate limited. Waiting 5s"
    assert _drive("dm", "lifecycle", NoticeText(text, kind))[1] == [(sent_as, text)]


@pytest.mark.parametrize("text", ["🔄 Model fallback is what I would call it", "🗜️ Context compacted, said the log"])
def test_plain_text_with_the_old_opening_words_is_an_ordinary_line(text):
    for chat in CHATS:
        assert _drive(chat, "lifecycle", text) == (None, [("bubble", text)])


def test_a_route_line_is_still_redacted():
    [(_, sent)] = _drive("dm", "lifecycle", NoticeText(f"lane-a → lane-b: key {SECRET}", NoticeKind.ROUTE_CHANGE))[1]
    assert sent.startswith("lane-a → lane-b") and SECRET not in sent


def test_a_reworded_route_line_that_was_not_delivered_is_queued_and_sent_again(monkeypatch):
    async def fail(self, chat_id, content, metadata=None):
        return SimpleNamespace(success=False, message_id=None, error="network down")

    with monkeypatch.context() as down:
        down.setattr(_Adapter, "send", fail)
        _drive("group", "lifecycle", NoticeText("Now answering with b", NoticeKind.ROUTE_CHANGE))
    [entry] = rno.default_outbox().pending(rno.chat_key(Platform.DISCORD, CHATS["group"][0]))
    assert entry["message"] == "Now answering with b"
    # The next delivered route line in this chat brings it along, although the stored text has no kind.
    sent = _drive("group", "lifecycle", NoticeText("Now answering with c", NoticeKind.ROUTE_CHANGE))[1]
    assert sent[0] == ("message", "Now answering with c")
    assert sent[1][1].startswith("Now answering with b (delayed:")
