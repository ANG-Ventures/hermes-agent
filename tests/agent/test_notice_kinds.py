"""Status lines say what kind they are: the kind reaches ``status_callback`` and the text does not change."""
import copy
import pickle
from types import SimpleNamespace

import pytest

from agent import conversation_compression as compression
from agent.chat_completion_helpers import _emit_fallback_announce, _emit_switch_announce, format_chat_pin_notice
from agent.context_engine import CompactionProgressText
from agent.error_classifier import FailoverReason
from agent.fallback_cause import flush_banner
from agent.notice_text import NoticeKind, NoticeText, notice_kind
from agent.status_output import StatusOutputMixin
from agent.turn_recovery import compute_error_backoff
from gateway.warning_notifications import DiagnosticText, TerminalFailureText, WaitNoticeText


class Agent(StatusOutputMixin):
    log_prefix = ""
    platform = "cli"
    provider, model, base_url = "lane-b", "model-b", "http://127.0.0.1:9"
    _executing_tools = False
    _edge_page_fast_retry_used = False
    _last_feasibility_notice = None

    def __init__(self):
        self.seen = []
        self._print_fn = lambda *a, **k: None
        self.status_callback = lambda event, message: self.seen.append((event, message))
        self.context_compressor = SimpleNamespace()

    def _has_stream_consumers(self):
        return False

    def _touch_activity(self, *a, **k):
        pass

    def _client_log_context(self):
        return ""

    def only(self):
        [(event, message)] = self.seen
        return event, str(message), notice_kind(message)


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))


def _fallback(agent, old="a", new="b", **kwargs):
    _emit_fallback_announce(agent, old_model=f"model-{old}", new_model=f"model-{new}", old_provider=f"lane-{old}",
                            new_provider=f"lane-{new}", **kwargs)


@pytest.mark.parametrize("kwargs, text", [
    ({"reason": FailoverReason.overloaded}, "🔄 Model fallback (provider overloaded): lane-a/model-a → lane-b/model-b"),
    ({"kind": "recovery", "recovery_via": "new turn"},
     "🔄 Model recovery (new turn): lane-a/model-a → lane-b/model-b"),
])
def test_route_change_reaches_the_callback_with_its_kind(kwargs, text):
    agent = Agent()
    _fallback(agent, **kwargs)
    assert agent.only() == ("lifecycle", text, NoticeKind.ROUTE_CHANGE)


@pytest.mark.parametrize("hops", [1, 2])
def test_held_route_banner_keeps_its_kind(monkeypatch, hops):
    monkeypatch.setattr("agent.fallback_cause.collapse_key", lambda *a: "pool")
    agent = Agent()
    for old, new in [("a", "b"), ("b", "c")][:hops]:
        _fallback(agent, old, new, reason=FailoverReason.overloaded, ledger_row={})
    assert agent.seen == []
    flush_banner(agent)
    _, text, kind = agent.only()
    assert kind is NoticeKind.ROUTE_CHANGE
    assert ("fell back through 2 lanes to lane-c/model-c (from lane-a/model-a)" in text) is (hops == 2)


def test_model_switch_reaches_the_callback_with_its_kind():
    agent = Agent()
    _emit_switch_announce(agent, "model-a", "model-b", "lane-b", old_provider="lane-a", old_window=200_000,
                          new_window=1_000_000)
    event, text, kind = agent.only()
    assert (event, kind) == ("lifecycle", NoticeKind.ROUTE_CHANGE)
    assert text == "🔀 Model switched: lane-a/model-a → lane-b/model-b · context window 200K→1M"


@pytest.mark.parametrize("kwargs, tail", [
    ({}, "— this chat is pinned to lane-a/model-a; emitting session uses a different route"),
    ({"own_fallback": True}, "— on fallback from pinned lane-a/model-a"),
    ({"own_fallback": True, "fallback_label": "relay busy"}, "(fallback: relay busy) — pinned route lane-a/model-a"),
])
def test_chat_pin_notice_has_its_kind(kwargs, tail):
    notice = format_chat_pin_notice("model-b", "lane-b", {"model": "model-a", "provider": "lane-a"}, **kwargs)
    assert notice == f"⚠️ replying on lane-b/model-b {tail}"
    assert notice_kind(notice) is NoticeKind.ROUTE_CHANGE


@pytest.mark.parametrize("after, text", [
    ((34, 20_000), "🗜️ Context compacted: 286→34 messages · ~164K→~20K tokens · engine: lcm\n"
                   "↩ nothing lost — raw turns preserved in lcm.db · recover with lcm_grep / lcm_expand"),
    ((286, 164_000), "🗜️ lcm: nothing to compact this pass   (286 messages unchanged)\n"
                     "   The pass ran and found no eligible backlog to fold, so context is unchanged. "
                     "No summary was generated and nothing was removed."),
])
def test_compaction_announce_reaches_the_callback_with_its_kind(after, text):
    agent = Agent()
    compression._emit_compaction_announce(
        agent, dedupe_key=("lcm", 1), engine_name="lcm", status="compacted", old_session_id="s", new_session_id="s",
        old_messages=286, new_messages=after[0], pre_tokens=164_000, post_tokens=after[1], model=None, provider=None)
    assert agent.only() == ("lifecycle", text, NoticeKind.COMPACTION)


@pytest.mark.parametrize("state, text", [
    ({"_last_summary_error": "boom"}, "⚠️ Compression summary failed: boom. Inserted a fallback context marker."),
    ({"_last_aux_model_failure_model": "tiny"},
     "ℹ Configured compression model 'tiny' failed, so Hermes summarised with your main model instead. "
     "Check auxiliary.compression.model in your config."),
])
def test_helper_model_failure_reaches_the_callback_with_its_kind(state, text):
    agent = Agent()
    agent.context_compressor = SimpleNamespace(**state)
    compression._warn_summary_or_aux_fallback(agent)
    assert agent.only() == ("warn", text, NoticeKind.AUXILIARY_FAILURE)


def test_replayed_feasibility_warning_keeps_its_kind_and_stays_a_diagnostic(monkeypatch):
    monkeypatch.setattr("agent.auxiliary_client.get_text_auxiliary_client", lambda *a, **k: (None, None))
    agent = Agent()
    agent.compression_enabled = True
    agent._current_main_runtime = dict
    compression.check_compression_model_feasibility(agent)
    compression.replay_compression_warning(agent)
    [(first, live), (second, replayed)] = agent.seen
    assert (first, second) == ("warn", "lifecycle")
    assert live == replayed and live.startswith("⚠️ No auxiliary LLM provider configured: ")
    assert notice_kind(live) is notice_kind(replayed) is NoticeKind.AUXILIARY_FAILURE
    assert isinstance(replayed, DiagnosticText)


class _RateLimit(Exception):
    def __init__(self, body=None):
        super().__init__("429")
        self.body = body


@pytest.mark.parametrize("rate_limited, body, text, kind", [
    (False, None, "⏳ Retrying in 5.0s (attempt 1/3)...", NoticeKind.RETRY),
    (True, None, "⏱️ Rate limited. Waiting 5.0s (attempt 2/3)...", NoticeKind.RETRY),
    # Chats show this one, so it is no retry chatter.
    (True, "later", "⏱️ Rate limited. Resets in ~13m. Waiting 5.0s (attempt 2/3)...", NoticeKind.DIAGNOSTIC),
])
def test_buffered_retry_line_keeps_its_kind_until_it_is_flushed(monkeypatch, rate_limited, body, text, kind):
    monkeypatch.setattr("agent.retry_utils.jittered_backoff", lambda *a, **k: 5.0)
    monkeypatch.setattr("agent.retry_utils.adaptive_rate_limit_backoff", lambda *a, **k: (5.0, None))
    monkeypatch.setattr("agent.turn_recovery.reset_hint", lambda exc: "~13m" if exc.body else "")
    agent = Agent()
    compute_error_backoff(agent, _RateLimit(body), retry_count=1, max_retries=3, is_rate_limited=rate_limited,
                          is_zai_coding_overload=False, base_url=agent.base_url, model=agent.model)
    assert agent.seen == []
    agent._flush_status_buffer()
    assert agent.only() == ("lifecycle", text, kind)
    assert isinstance(agent.seen[0][1], DiagnosticText)


@pytest.mark.parametrize("send", ["_emit_diagnostic_status", "_buffer_diagnostic_status"])
def test_the_diagnostic_wrap_keeps_the_kind(send):
    agent = Agent()
    getattr(agent, send)(NoticeText("line", NoticeKind.RETRY))
    agent._flush_status_buffer()
    assert agent.only() == ("lifecycle", "line", NoticeKind.RETRY)
    assert isinstance(agent.seen[0][1], DiagnosticText)
    assert notice_kind(DiagnosticText("other line")) is NoticeKind.DIAGNOSTIC


@pytest.mark.parametrize("message, kind", [
    (DiagnosticText("x"), NoticeKind.DIAGNOSTIC),
    (WaitNoticeText("x"), NoticeKind.WAIT),
    (TerminalFailureText("x"), NoticeKind.TERMINAL_FAILURE),
    (CompactionProgressText("x"), NoticeKind.COMPACTION_PROGRESS),
    ("🔄 Model fallback: a → b", NoticeKind.OTHER),
    (f"{NoticeText('x', NoticeKind.RETRY)}", NoticeKind.OTHER),
    (None, NoticeKind.OTHER),
    (SimpleNamespace(kind=NoticeKind.RETRY), NoticeKind.OTHER),
])
def test_notice_kind_reads_the_mark_never_the_words(message, kind):
    assert notice_kind(message) is kind


@pytest.mark.parametrize("clone", [copy.copy, copy.deepcopy, lambda m: pickle.loads(pickle.dumps(m))])
def test_a_copied_notice_keeps_its_kind(clone):
    assert notice_kind(clone(NoticeText("x", NoticeKind.RETRY))) is NoticeKind.RETRY
