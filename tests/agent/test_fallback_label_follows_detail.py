"""t_ee4cff33: the banner label follows the detail class by one rule.

Four review rounds on #996 each found one more reason missing from a head-override
allowlist (``_STATUS_CAUSE_REASONS``). The allowlist is gone: when the detail line falls
to the unclassified floor, the label is ``unclassified error`` too, whatever the reason.

Holes reproduced at e9737944 (independent read deleg_50293f71), gateway path
``classify_api_error`` -> ``stash_api_error`` -> ``try_activate_fallback``:

1. statusless ``httpx.DecodingError("Error -3 while decompressing data: incorrect header
   check")`` on claude-apr -> "(corrupt response) — unclassified error (relay sent no headers)".
2. statusless ``RuntimeError("9f86d081...")`` on claude-apr -> "(connection issue) —
   unclassified error (relay sent no headers)".
"""

from __future__ import annotations

import types

import pytest

from agent import fallback_events as fbe
from agent import fallback_policy as fp
from agent.chat_completion_helpers import _emit_fallback_announce
from agent.error_classifier import FailoverReason
from tests.agent.test_fallback_events_ledger import _home, _rows  # noqa: F401
from tests.agent.test_fallback_label_detail_one_class import _cls, _label_detail

STATUSES = (None, 400, 401, 402, 403, 404, 408, 409, 413, 422, 429, 500, 502, 503, 504, 529)


def _apr_agent():
    import agent.auxiliary_client as ac
    from tests.agent.test_route_change_sink_e2e import _fake_agent

    ac.set_runtime_main("claude-apr", "claude-opus-5-5",
                        base_url="http://127.0.0.1:18801/anthropic",
                        api_key="primary-key", api_mode="anthropic_messages")
    a = _fake_agent(model="claude-opus-5-5", provider="claude-apr",
                    base_url="http://127.0.0.1:18801/anthropic",
                    api_mode="anthropic_messages")
    a._fallback_chain = [{"provider": "claude-alr", "model": "claude-opus-5-5"}]
    a.fallback_model = list(a._fallback_chain)
    a.session_id = "20261214_101300_ee4cff33"
    a._current_turn_id = f"{a.session_id}:{a.session_id}:t1"
    return a


def _gateway_banner(monkeypatch, err):
    from agent.chat_completion_helpers import try_activate_fallback
    from agent.error_classifier import classify_api_error
    from tests.agent.test_fallback_events_ledger import _patch_resolver

    _patch_resolver(monkeypatch)
    classified = classify_api_error(err, provider="claude-apr")
    a = _apr_agent()
    fbe.stash_api_error(a, err, getattr(err, "status_code", None))
    assert try_activate_fallback(a, reason=classified.reason,
                                 display_reason=classified.display_reason) is True
    return classified, a


def _decoding_error():
    import httpx

    return httpx.DecodingError("Error -3 while decompressing data: incorrect header check")


def test_statusless_sha1_runtime_error_label_is_the_detail_class(_home, monkeypatch):
    """Hole 2: hash-only text confirms no class, so label and detail both read
    ``unclassified error`` (was "(connection issue) — unclassified error")."""
    classified, _ = _gateway_banner(
        monkeypatch, RuntimeError("9f86d081884c7d659a2feaa0c55ad015a3bf4f1b"))
    assert classified.reason.value == "unknown"
    text = _rows(_home)[0]["notice_text"]
    label, detail = _label_detail(text)
    assert detail.startswith("unclassified error (relay sent no headers)"), text
    assert label == fp.UNCLASSIFIED_CAUSE, text
    a, b = _cls(label, detail)
    assert a == b == "format", (a, b, text)


def test_statusless_decoding_error_detail_carries_the_confirmed_class(_home, monkeypatch):
    """Hole 1: the exception type confirms a decode error, so the detail says
    "corrupt response" too (was "(corrupt response) — unclassified error")."""
    classified, _ = _gateway_banner(monkeypatch, _decoding_error())
    assert classified.reason.value == "decode_error"
    text = _rows(_home)[0]["notice_text"]
    label, detail = _label_detail(text)
    assert label == "the provider sent an unreadable reply", text
    assert detail.startswith("the provider sent an unreadable reply"), text
    assert fp.UNCLASSIFIED_CAUSE not in text, text


def test_express_404_endpoint_not_found_in_label_and_detail(_home, monkeypatch):
    """Prism 7e069e2c6566: Express's "Cannot POST /chat/completions" 404 is
    classed endpoint_not_found from the body; label and detail both keep it."""
    import httpx
    import openai

    body = ('<!DOCTYPE html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
            "<title>Error</title>\n</head>\n<body>\n"
            "<pre>Cannot POST /chat/completions</pre>\n</body>\n</html>\n")
    req = httpx.Request("POST", "http://relay.example:3556/chat/completions")
    err = openai.NotFoundError(f"Error code: 404 - {body!r}",
                               response=httpx.Response(404, request=req, text=body), body=body)
    classified, _ = _gateway_banner(monkeypatch, err)
    assert classified.reason.value == "endpoint_not_found"
    text = _rows(_home)[0]["notice_text"]
    label, detail = _label_detail(text)
    assert label == "nothing answers at the provider's configured address (base URL)", text
    assert detail.startswith("nothing answers at the provider's configured address (base URL)"), text
    assert fp.UNCLASSIFIED_CAUSE not in text, text


def _announce(row, reason):
    emitted = []
    agent = types.SimpleNamespace(
        provider="claude-apr", session_id="s1", _current_turn_id="s1:t1",
        _pending_fallback_error=None, _emit_status=emitted.append)
    _emit_fallback_announce(agent, "claude-opus-5-5", "claude-opus-5-5", "claude-alr",
                            old_provider="claude-apr", reason=reason, ledger_row=row)
    assert len(emitted) == 1
    return emitted[0]


@pytest.mark.parametrize("status", STATUSES, ids=lambda s: f"status-{s}")
@pytest.mark.parametrize("reason", list(FailoverReason), ids=lambda r: r.value)
def test_every_reason_label_class_equals_detail_class(reason, status):
    """Property: an unclassified row with error evidence the table cannot class, under
    every reason the classifier returns, statusless and with each status."""
    row = {"trigger_class": "unclassified", "class_source": "text", "reason": reason.value,
           "from_provider": "claude-apr", "from_model": "claude-opus-5-5",
           "to_provider": "claude-alr", "to_model": "claude-opus-5-5", "kind": "failover",
           "hop": None, "seat": None, "seat_absent": fbe.SEAT_ABSENT_NO_HEADERS,
           "http_status": status, "exc_name": "RuntimeError",
           "err_hash": "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b"}
    if status is not None:
        row["err_head"] = f"Error code: {status} - {{'error': 'zzz'}}"
    text = _announce(row, reason)
    label, detail = _label_detail(text)
    if detail.startswith(fp.UNCLASSIFIED_CAUSE):
        assert label == fp.UNCLASSIFIED_CAUSE, text
    a, b = _cls(label, detail)
    assert a is None or a == b, (a, b, text)


@pytest.mark.parametrize("reason", list(FailoverReason), ids=lambda r: r.value)
def test_no_evidence_row_label_class_equals_detail_class(reason):
    """No text, no status: the reason is the only class; label and detail agree."""
    row = {"trigger_class": "unclassified", "class_source": "text", "reason": reason.value,
           "from_provider": "claude-apr", "hop": None, "seat": None,
           "seat_absent": fbe.SEAT_ABSENT_NO_HEADERS}
    text = _announce(row, reason)
    label, detail = _label_detail(text)
    if detail.startswith(fp.UNCLASSIFIED_CAUSE):
        assert label == fp.UNCLASSIFIED_CAUSE, text
    a, b = _cls(label, detail)
    assert a is None or a == b, (a, b, text)


def test_allowlist_is_gone():
    assert not hasattr(fp, "_STATUS_CAUSE_REASONS")
