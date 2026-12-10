"""A 413 prompt-too-large retry is labelled as compacting, never "unclassified error" (t_fdacd530).

2026-12-10 03:17 PT the gemini bridge refused an oversize request with its 413
``{"error": {"type": "invalid_request_error", "code": "prompt_too_large"}}``. The
harness compacted and retried on the same provider (correct), but the notice read
``⏳ retrying gemini-bridge/gemini-4-neon-high: unclassified error (HTTP 413)``.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent import fallback_cause, fallback_events
from agent import fallback_policy as fp

ROUTE = "gemini-bridge/gemini-4-neon-high"
LABEL = f"⏳ {ROUTE}: prompt too large (HTTP 413), compacting and retrying"
BRIDGE_413 = {"error": {
    "message": "prompt exceeds agy's verified safe limit of 160000 bytes; "
               "retry with another provider or a shorter prompt",
    "type": "invalid_request_error", "code": "prompt_too_large"}}


class _Response:
    def __init__(self, status, headers, body):
        self.status_code = status
        self.headers = headers
        self._body = body

    def json(self):
        return self._body


class APIStatusError(Exception):
    """The OpenAI SDK shape: ``body`` is ``data.get("error", data)``."""

    def __init__(self, status, body, headers=None, message=None):
        super().__init__(message or f"Error code: {status} - {body}")
        self.status_code = status
        self.response = _Response(status, headers or {"content-type": "application/json"}, body)
        self.body = body.get("error", body) if isinstance(body, dict) else body


def _agent():
    return SimpleNamespace(provider="gemini-bridge", model="gemini-4-neon-high",
                           base_url="http://127.0.0.1:8765/v1", session_id="s1",
                           _wall_budget=None, _failover_cause=None, _failover_carry=None,
                           _pending_fallback_error=None)


def _notice(err):
    a = _agent()
    fallback_events.stash_api_error(a, err, err.status_code)
    return a, fallback_cause.wait_notice(a)


def test_bridge_413_prompt_too_large_reads_compacting():
    a, text = _notice(APIStatusError(413, BRIDGE_413))
    assert text == LABEL, text
    assert a._failover_cause.trigger_class == "payload_too_large"
    assert "unclassified" not in text


def test_plain_413_without_the_code_reads_compacting():
    """No body code: the error classifier's payload_too_large verdict picks the class."""
    err = APIStatusError(413, "<html><body>413 Request Entity Too Large</body></html>",
                         headers={"content-type": "text/html"},
                         message="Error code: 413 - Request Entity Too Large")
    a, text = _notice(err)
    assert text == LABEL, text
    assert fallback_events.classify_trigger(
        text=str(err), http_status=413, reason="payload_too_large") == (
        "payload_too_large", "classifier")


def test_classify_trigger_reads_the_body_code():
    assert fallback_events.classify_trigger(
        text="prompt exceeds agy's verified safe limit", http_status=413,
        body=BRIDGE_413["error"]) == ("payload_too_large", "relay_code")
    assert fallback_events.classify_trigger(body=BRIDGE_413, http_status=413) == (
        "payload_too_large", "relay_code")
    # Without the code or the classifier's verdict a bare 413 is unchanged.
    assert fallback_events.classify_trigger(text="weird", http_status=413) == ("unclassified", "text")


def test_body_byte_cap_413_is_not_the_compacting_class():
    """A request-BODY byte cap (``request_too_large``) is not compacted: it keeps its old label."""
    body = {"type": "error", "error": {"type": "request_too_large", "message": "Request exceeds the maximum size"}}
    a, text = _notice(APIStatusError(413, body))
    assert a._failover_cause.trigger_class == "unclassified"
    assert "compacting" not in text


@pytest.mark.parametrize("kwargs,expected", [
    ({"text": "Connection reset by peer"}, "conn"),
    ({"text": "exceeded your account's rate limit", "http_status": 429}, "rate_upstream"),
    ({"text": "OAuth access token has been revoked", "http_status": 401}, "auth"),
    ({"text": "pool at capacity", "http_status": 503}, "pool_pressure"),
    ({"text": "content_policy_blocked"}, "refusal"),
    ({"text": "weird thing", "http_status": 400}, "unclassified"),
    ({"text": "weird thing", "reason": "context_overflow"}, "unclassified"),
])
def test_other_classes_unchanged(kwargs, expected):
    assert fallback_events.classify_trigger(**kwargs)[0] == expected


def test_payload_class_never_arms_a_provider_fallback_policy():
    cls = "payload_too_large"
    assert cls in fp.TRIGGER_CLASSES and cls in fallback_events.TRIGGER_CLASSES
    for gate in (fp.STICKY_CLASSES, fp.QUOTA_GATE_CLASSES, fp.FALLBACK_FAILED_CLASSES,
                 fp.TRANSIENT_CLASSES, fp.UNSEATED_RETURN_CLASSES):
        assert cls not in gate
    assert cls not in fp.COOLDOWN_TABLE


def test_turn_compacts_and_retries_on_the_same_provider_with_no_fallback_event():
    """End to end through the turn loop: the bridge 413 compacts, retries, succeeds on the
    same provider; no failover is attempted and no fallback ledger row is written."""
    from tests.agent.test_413_compression import _mock_response, _new_test_agent

    agent = _new_test_agent()
    agent._fallback_chain = [{"provider": "openrouter", "model": "other/model"}]
    start_provider = agent.provider
    seen = {}

    def _compress(*_a, **_k):
        seen["notice"] = fallback_cause.wait_notice(agent)
        seen["class"] = getattr(agent._failover_cause, "trigger_class", None)
        return [{"role": "user", "content": "hello"}], "compressed prompt"

    agent.client.chat.completions.create.side_effect = [
        APIStatusError(413, BRIDGE_413), _mock_response(content="ok after compaction")]
    rows = []
    with (
        patch.object(agent, "_compress_context", side_effect=_compress) as mock_compress,
        patch.object(agent, "_try_activate_fallback", MagicMock(return_value=False)) as fb,
        patch.object(fallback_events, "write_row", side_effect=rows.append),
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
    ):
        result = agent.run_conversation(
            "hello", conversation_history=[{"role": "user", "content": "q"},
                                           {"role": "assistant", "content": "a"}])

    mock_compress.assert_called_once()
    assert result["completed"] is True and result["final_response"] == "ok after compaction"
    fb.assert_not_called()
    assert [r for r in rows if r.get("kind") == "failover"] == []
    assert agent.provider == start_provider
    assert seen["class"] == "payload_too_large"
    assert seen["notice"].endswith(": prompt too large (HTTP 413), compacting and retrying"), seen
