"""t_b163e2e6: the banner's label and its detail come from ONE classification.

Live row (blackbox/turns.db fallback_events 68431, 2026-12-05 06:58:48 PST, session
20261205_065827_3e09b2): claude-dtlx-7 answered 503
``{'error': 'pinned sub unavailable: quota_seat; a pinned request is never re-routed'}``
with no error-class-v2 headers. The runtime classifier called the 503 ``overloaded`` and
the ledger text table matched nothing, so the banner read
``(provider overloaded): ... — unclassified error (hop unknown, relay sent no seat)``:
a capacity label over an unclassified detail (fallback-banner-truth-audit label_detail).

Two fixes: the relay's pinned refusal names its own class (the relay classes it the same
way under v2, claude-pool t_f03e39fc), and an unclassified detail never gets a capacity
label from the status-derived reason.
"""

from __future__ import annotations

import anthropic  # noqa: F401  (first import outside the home I/O guard, as in the sibling tests)
import pytest

from agent import fallback_events as fbe
from agent import fallback_policy as fp
from tests.agent.test_fallback_events_ledger import _home, _rows  # noqa: F401
from tests.agent.test_fallback_relay_quota_banner import _failover

PIN_QUOTA_SEAT = "pinned sub unavailable: quota_seat; a pinned request is never re-routed"


def _cls(label: str, detail: str):
    # The audit's own rule (hermes-home scripts/fallback-banner-truth-audit.py CLASS_WORDS):
    # the class of the earliest keyword hit wins.
    import re

    words = (
        ("billing", r"credit|billing|payment"),
        ("auth", r"auth|oauth|revoked|\b401\b|\b403\b|permission"),
        ("quota", r"rate limit|usage|limit\b|capped|drained|exhausted|allowance|quota"),
        ("capacity", r"busy|capacity|overloaded|at capacity"),
        ("connection", r"connection|timed out|timeout|dropped|did not answer|stalled"
                       r"|no first byte|unreachable"),
        ("content", r"refusal|safety|content policy"),
        ("format", r"bad request|unclassified|\b400\b|format"),
    )

    def one(t):
        best = None
        for c, p in words:
            m = re.search(p, t, re.I)
            if m and (best is None or m.start() < best[0]):
                best = (m.start(), c)
        return best[1] if best else None

    return one(label), one(detail)


def _label_detail(text: str):
    import re

    m = re.search(r"Model fallback \((.*?)\):", text)
    return (m.group(1) if m else ""), (text.split(" — ", 1)[1] if " — " in text else "")


def test_live_065848_pinned_quota_refusal_label_and_detail_agree(_home, monkeypatch):
    from agent.error_classifier import FailoverReason
    from tests.agent.test_fallback_rider_truth import _Err

    _failover(monkeypatch, _Err({"error": PIN_QUOTA_SEAT}, 503, {}), FailoverReason.overloaded)
    row = _rows(_home)[0]
    text = row["notice_text"]
    assert row["reason"] == "overloaded" and row["trigger_class"] == "quota_seat", row
    label, detail = _label_detail(text)
    assert "provider overloaded" not in text, text
    assert "unclassified" not in text, text
    assert label == "seat quota", text
    a, b = _cls(label, detail)
    assert a == b == "quota", (a, b, text)


def test_pinned_refusal_classes_match_the_relay():
    assert fbe.classify_text(PIN_QUOTA_SEAT, http_status=503) == "quota_seat"
    assert fbe.classify_text(
        "pinned sub unavailable: quota_model; a pinned request is never re-routed",
        http_status=503) == "quota_model"
    # Any other pin reason is not a quota claim (the relay classes it by status / text).
    assert fbe.classify_text(
        "pinned sub unavailable: unknown_sub; a pinned request is never re-routed",
        http_status=503) == "unclassified"


def test_unclassified_503_never_gets_a_capacity_label(_home, monkeypatch):
    from agent.error_classifier import FailoverReason
    from tests.agent.test_fallback_rider_truth import _Err

    _failover(monkeypatch, _Err({"error": "something the table has never seen"}, 503, {}),
              FailoverReason.overloaded)
    row = _rows(_home)[0]
    text = row["notice_text"]
    assert row["trigger_class"] == "unclassified", row
    assert "provider overloaded" not in text, text
    label, detail = _label_detail(text)
    a, b = _cls(label, detail)
    assert a == b == "format", (a, b, text)


@pytest.mark.parametrize("reason", ["overloaded", "server_error", "pool_stalled",
                                    "session_busy", "pool_pressure"])
def test_head_label_for_unclassified_row_is_the_detail_class(reason):
    row = {"trigger_class": "unclassified", "class_source": "text", "reason": reason,
           "http_status": 503, "err_head": "Error code: 503 - {'error': 'zzz'}"}
    assert fp.head_label_override(row) == fp.UNCLASSIFIED_CAUSE


def test_unclassified_row_with_its_own_cause_keeps_it():
    # An unclassified class whose detail names a real cause (credit text) is not relabelled
    # here; its existing path decides.
    row = {"trigger_class": "unclassified", "class_source": "text", "reason": "billing",
           "err_head": "insufficient credits"}
    assert fp._cause_phrase(row) != fp.UNCLASSIFIED_CAUSE
    assert fp.head_label_override(row) is None


def test_no_error_evidence_keeps_the_reason_label():
    # Nothing was stashed (no text, no status): the runtime reason is the only class
    # there is, so the override stays out (test_fallback_reason_threading pins the label).
    row = {"trigger_class": "unclassified", "class_source": "text", "reason": "overloaded"}
    assert fp.head_label_override(row) is None


# ── Prism round 1 on #697 ────────────────────────────────────────────────────

PIN_QUOTA_MODEL = "pinned sub unavailable: quota_model; a pinned request is never re-routed"


def _pin_row(cls, body):
    return {"trigger_class": cls, "class_source": "text", "reason": "overloaded",
            "http_status": 503, "err_head": f"Error code: 503 - {{'error': '{body}'}}",
            "from_provider": "claude-dtlx-7", "seat": None, "hop": None}


@pytest.mark.parametrize("cls,body", [("quota_model", PIN_QUOTA_MODEL),
                                      ("quota_seat", PIN_QUOTA_SEAT)])
def test_pin_refusal_never_claims_all_subs(cls, body):
    # 1ba2bb169bd8: the relay did not re-route the pinned request, so its refusal says
    # nothing about the rest of the pool.
    row = _pin_row(cls, body)
    assert fp._seat_token(row, True) == "claude-dtlx-7"
    rider = fp.format_cause_rider(row)
    assert "all subs" not in rider, rider


def test_pooled_seatless_quota_model_is_still_pool_wide():
    row = {**_pin_row("quota_model", "x"), "from_provider": "claude-alr"}
    assert fp._seat_token(row, True) == "all subs"


def _pin_state(cls, now, **kw):
    from agent.fallback_sticky_store import StickyState

    return StickyState(primary_provider="claude-dtlx-7", primary_model="claude-opus-5-5",
                       fallback_provider="claude-dtlr", fallback_model="claude-opus-5-5",
                       cls=cls, active=True, entered_at=now - 600,
                       last_fallback_call_epoch=now - 30, **kw)


@pytest.mark.parametrize("cls", ["quota_seat", "quota_model"])
def test_pin_quota_episode_returns_after_cooldown(cls):
    # 45c2619ec882: no /eligibility and no direct-pin bench exist for a relay pin, so
    # without this an active uncompacted session never retries the recovered pin.
    now = 1_800_000_000.0
    held = fp.restore_allowed(_pin_state(cls, now, until_epoch=now + 60), now, probe=True)
    assert not held.allowed
    d = fp.restore_allowed(_pin_state(cls, now, until_epoch=now - 1), now, probe=True)
    assert d.allowed and d.branch == fp.PIN_COOLDOWN_BRANCH, d
    assert "retrying primary" in fp.format_recovery_rider(
        {"return_branch": fp.PIN_COOLDOWN_BRANCH, "trigger_class": cls})


def test_codex_safety_500_keeps_its_display_label():
    # 3379550860e8: the safety text is a classification (error_classifier.display_reason).
    row = {"trigger_class": "unclassified", "class_source": "text", "reason": "server_error",
           "http_status": 500,
           "err_head": "Error code: 500 - This request was blocked by our safety systems."}
    assert fp.head_label_override(row) is None
