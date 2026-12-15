"""t_14b87c5d: a request the harness refused LOCALLY, before any HTTP call, is named.

2026-12-15: the model-providers plugin raised ``PinHeaderMissing`` while building a
pinned provider's request (nothing was sent). The banner read "unclassified error
(relay sent no headers)": no relay was involved, and the cause stayed hidden for six
minutes. The exception classes live in a hermes-home plugin, so they are matched here
by class NAME through the MRO (``PinRouteWithdrawn(PinHeaderMissing)`` is covered),
never imported.
"""

from __future__ import annotations

import pytest

from agent import fallback_events as fbe
from agent import fallback_policy as fp
from agent.error_classifier import FailoverReason
from tests.agent.test_fallback_banner_truth_all_subs import _ledger_failover
from tests.agent.test_fallback_events_ledger import _home, _rows  # noqa: F401

PROVIDER = "claude-bpr"   # the ledger test agent's provider


class PinHeaderMissing(RuntimeError):
    """Same name and base as plugins/model-providers/_apx_transport_patches.py."""


class PinRouteWithdrawn(PinHeaderMissing):
    """hermes-home PR 17721's subclass."""


MISSING_MSG = (f"{PROVIDER}: request built without x-hermes-pin-sub: s3 (got None); "
               "refusing to send a pin as a pooled call")
WITHDRAWN_MSG = (f"{PROVIDER}: registry row changed under a running gateway: pin s3 was "
                 "withdrawn. Restart the gateway to load the new route.")


@pytest.mark.parametrize("err, said", [
    (PinHeaderMissing(MISSING_MSG),
     "request built without x-hermes-pin-sub: s3 (got None); refusing to send a pin as a pooled call"),
    (PinRouteWithdrawn(WITHDRAWN_MSG),
     "registry row changed under a running gateway: pin s3 was withdrawn, "),
])
def test_local_refusal_banner_names_provider_and_says_nothing_was_sent(_home, monkeypatch, err, said):
    _ledger_failover(monkeypatch, err, FailoverReason.unknown)
    row = _rows(_home)[0]
    text = row["notice_text"]
    assert f"(refused locally): {PROVIDER}/" in text, text
    assert f"{PROVIDER}: request refused locally before sending: {said}" in text, text
    assert "relay sent no headers" not in text, text
    assert fp.UNCLASSIFIED_CAUSE not in text, text
    assert "Restart the gateway" not in text, text   # first sentence only
    # Routing reads the class: it stays what it was, so fallback is unchanged.
    assert row["trigger_class"] == "unclassified", row


def test_local_refusal_reason_is_truncated():
    err = PinHeaderMissing(f"{PROVIDER}: " + "x" * 400)
    said = fbe.local_refusal(err)
    assert said is not None and len(said) <= fbe.LOCAL_REFUSAL_MAX and said.endswith("…")


def test_unrelated_runtime_error_is_still_unclassified(_home, monkeypatch):
    _ledger_failover(monkeypatch, RuntimeError("something odd happened"), FailoverReason.unknown)
    row = _rows(_home)[0]
    assert row["trigger_class"] == "unclassified"
    text = row["notice_text"]
    assert fp.UNCLASSIFIED_CAUSE in text and "refused locally" not in text, text
    assert fbe.local_refusal(RuntimeError("x")) is None
