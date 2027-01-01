"""t_11b1ba0e: fallback-banner-truth-audit 7dbf81ceceef, 12-07..12-14 (28 findings).

Rows from blackbox/turns.db fallback_events, rendered through the real announce:

* unknown_seat: "(model quota): claude-dtlr/claude-fable-5-2 → claude-alr/claude-opus-5-5
  — model quota exhausted on all subs (hop unknown), 01:50:22" (row 78197). An all-subs
  claim spans every seat the relay tried, so it has no single hop to be unknown.
* label_detail + unknown_seat: "(connection dropped): claude-apr/claude-opus-5-5 →
  claude-alr/claude-opus-5-5 — unclassified error (hop unknown, relay sent no headers),
  18:33:20" (row 88216). No error text, no status: the reason is the one class, so the
  detail reads it too; "relay sent no headers" already says why no hop is named.
* label_detail: gemini-bridge "(rate limit) ... — unclassified error; gemini-bridge 429
  said "Google answered 429 RESOURCE_EXHAUSTED ..."" (row 85136): classed rate_upstream
  since #901; pinned here through the renderer.

Each banner is checked with the audit's own label_detail rule (``_cls``) and its
unknown_seat trigger (the word "unknown" in a seatless banner).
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


def _agent(provider):
    emitted = []
    return types.SimpleNamespace(
        provider=provider, session_id="s1", _current_turn_id="s1:t1",
        _pending_fallback_error=None, _emit_status=emitted.append), emitted


def _announce(row, reason, old, new):
    agent, emitted = _agent(old[0])
    _emit_fallback_announce(agent, old[1], new[1], new[0], old_provider=old[0],
                            reason=reason, ledger_row=row)
    assert len(emitted) == 1 and row["notice_text"] == emitted[0]
    return emitted[0]


def _audit_clean(text):
    label, detail = _label_detail(text)
    a, b = _cls(label, detail)
    assert a is None or b is None or a == b, (a, b, text)
    assert "unknown" not in text, text


# row 78197, 2026-12-08 01:50:22 PST
ALL_SUBS_ROW = {
    "ts": 1796723422.86, "from_provider": "claude-dtlr", "from_model": "claude-fable-5-2",
    "to_provider": "claude-alr", "to_model": "claude-opus-5-5", "kind": "failover",
    "reason": "pool_stalled", "trigger_class": "quota_model", "class_source": "relay_probe",
    "relay_synthetic": 0, "route_id": "273d931d456447d5bb17d73b619a7747",
    "exc_name": "RelayModelExhausted", "hop": None, "seat": None, "attempts": 1,
    "first_err_ts": 1796723422.86,
}


def test_all_subs_quota_banner_claims_no_unknown_hop():
    text = _announce(dict(ALL_SUBS_ROW), FailoverReason.pool_stalled,
                     ("claude-dtlr", "claude-fable-5-2"), ("claude-alr", "claude-opus-5-5"))
    label, detail = _label_detail(text)
    assert label == "model out of quota", text
    assert detail.startswith("model quota exhausted on all subs, "), text
    _audit_clean(text)


@pytest.mark.parametrize("cls", ["quota_model", "quota_seat"])
def test_all_subs_keeps_a_known_hop(cls):
    row = {**ALL_SUBS_ROW, "trigger_class": cls, "hop": "relay", "pool_eligible": 0}
    assert "at the relay on all subs, " in fp.format_cause_rider(row)


def test_named_seat_with_unknown_hop_still_says_so():
    row = {**ALL_SUBS_ROW, "trigger_class": "quota_seat", "seat": "sub-vps-13"}
    assert "on sub-vps-13 (hop unknown)" in fp.format_cause_rider(row)


# row 88216, 2026-12-13 18:33:20 PST
APR_DROP_ROW = {
    "ts": 1797215600.75, "from_provider": "claude-apr", "from_model": "claude-opus-5-5",
    "to_provider": "claude-alr", "to_model": "claude-opus-5-5", "kind": "failover",
    "reason": "timeout", "trigger_class": "unclassified", "class_source": "text",
    "relay_synthetic": 0, "exc_name": "RuntimeError", "hop": None, "seat": None,
    "attempts": 1, "first_err_ts": 1797215600.75,
    "seat_absent": fbe.SEAT_ABSENT_NO_HEADERS,
}


def test_no_evidence_drop_label_and_detail_are_one_class():
    text = _announce(dict(APR_DROP_ROW), FailoverReason.timeout,
                     ("claude-apr", "claude-opus-5-5"), ("claude-alr", "claude-opus-5-5"))
    label, detail = _label_detail(text)
    assert label == "connection dropped", text
    assert detail.startswith("connection dropped (relay sent no headers), "), text
    assert "unclassified" not in text, text
    _audit_clean(text)


def test_no_evidence_row_without_a_reason_label_keeps_the_floor():
    row = {**APR_DROP_ROW, "reason": "some_unmapped_reason"}
    assert fp._cause_phrase(row) == fp.UNCLASSIFIED_CAUSE
    floors = []
    fp.format_cause_rider(row, floors=floors)
    assert fp.FLOOR_CAUSE in floors


def test_unclassified_row_with_evidence_keeps_unclassified():
    # Error text the table cannot class: the label follows the detail (t_b163e2e6), not
    # the reason.
    row = {**APR_DROP_ROW, "reason": "overloaded", "http_status": 503,
           "err_head": "Error code: 503 - {'error': 'zzz'}"}
    assert fp._cause_phrase(row) == fp.UNCLASSIFIED_CAUSE
    assert fp.head_label_override(row) == fp.UNCLASSIFIED_CAUSE


def test_relay_sent_no_seat_keeps_hop_unknown():
    # The relay answered without a seat header: its hop header was absent too, say so.
    row = {**APR_DROP_ROW, "seat_absent": fbe.SEAT_ABSENT_NO_SEAT}
    assert "(hop unknown, relay sent no seat)" in fp.format_cause_rider(row)


# row 85136, 2026-12-11 05:26:27 PST
GEMINI_HEAD = ("Google answered 429 RESOURCE_EXHAUSTED to the model call (Gemini 4 Neon (High)); "
               "worker killed at the first one, retry after 60 s")


def test_gemini_resource_exhausted_label_and_detail_agree():
    cls = fbe.classify_text(GEMINI_HEAD, http_status=429)
    assert cls == "rate_upstream"
    row = {"ts": 1796995587.29, "from_provider": "gemini-bridge", "from_model": "gemini-4-neon-high",
           "to_provider": "claude-dtlr", "to_model": "claude-fable-5-2", "kind": "failover",
           "reason": "rate_limit", "trigger_class": cls, "class_source": "text",
           "http_status": 429, "err_head": GEMINI_HEAD, "provider_message": GEMINI_HEAD,
           "attempts": 1, "first_err_ts": 1796995587.29}
    text = _announce(row, FailoverReason.rate_limit, ("gemini-bridge", "gemini-4-neon-high"),
                     ("claude-dtlr", "claude-fable-5-2"))
    label, detail = _label_detail(text)
    assert label == "rate limit", text
    assert detail.startswith("rate limit; gemini-bridge 429 said"), text
    _audit_clean(text)


# Prism #996 6dbcf5534935: the rows are built through the ledger (build_row), so a
# statusless exception with text carries err_hash, as the live row 88216 did.

def _ledger_failover(monkeypatch, err, reason):
    from agent.chat_completion_helpers import try_activate_fallback
    from tests.agent.test_fallback_events_ledger import _agent, _patch_resolver

    _patch_resolver(monkeypatch)
    a = _agent()
    fbe.stash_api_error(a, err, None, {"message": str(err)}, elapsed_s=2175.09)
    assert try_activate_fallback(a, reason=reason) is True


def _stale_giveup_error():
    from agent.chat_completion_helpers import _check_stale_giveup

    try:
        _check_stale_giveup(types.SimpleNamespace(_consecutive_stale_streams=6))
    except RuntimeError as e:
        return e
    raise AssertionError("stale give-up did not raise")


def test_stale_giveup_text_reads_the_runtime_class(_home, monkeypatch):
    from agent.error_classifier import classify_api_error
    from tests.agent.test_fallback_unclassified_dead_letter import _dead

    err = _stale_giveup_error()
    # The runtime classifier and the ledger agree it is the stall give-up, not unknown.
    assert classify_api_error(err).reason is FailoverReason.timeout
    _ledger_failover(monkeypatch, err, FailoverReason.timeout)
    row = _rows(_home)[0]
    assert row["err_hash"] and row["trigger_class"] == "unclassified" and row["http_status"] is None
    text = row["notice_text"]
    label, detail = _label_detail(text)
    assert label == "connection dropped", text
    assert detail.startswith("connection dropped"), text
    assert "unclassified" not in text, text
    a, b = _cls(label, detail)
    assert a == b, (a, b, text)
    # No cause floor: the text is known. (The missing-header floor still files, as before.)
    assert all(fp.FLOOR_CAUSE not in d["floors"] for d in _dead(_home)), _dead(_home)


def test_statusless_decode_error_detail_carries_confirmed_class(_home, monkeypatch):
    # t_ee4cff33: the exception type confirms a decode error, so the detail
    # says "the provider sent an unreadable reply" like the label, not the unclassified floor; a
    # classified row writes no unclassified_cause dead letter.
    import httpx

    from tests.agent.test_decode_error_classification import LIVE_DECODE_MSG
    from tests.agent.test_fallback_unclassified_dead_letter import _dead

    _ledger_failover(monkeypatch, httpx.DecodingError(LIVE_DECODE_MSG),
                     FailoverReason.decode_error)
    row = _rows(_home)[0]
    assert row["err_hash"] and row["trigger_class"] == "unclassified" and row["http_status"] is None
    label, detail = _label_detail(row["notice_text"])
    assert label == "the provider sent an unreadable reply" and detail.startswith(label), row["notice_text"]
    assert fp.UNCLASSIFIED_CAUSE not in row["notice_text"], row["notice_text"]
    assert all(fp.FLOOR_CAUSE not in d["floors"] for d in _dead(_home)), _dead(_home)


def test_statusless_hash_only_timeout_head_and_detail_agree(_home, monkeypatch):
    # Prism #996 round 2 (6dbcf5534935): a statusless timeout whose text the
    # ledger cannot class carries only err_hash. The head must read the same
    # evidence as the detail, so both say "unclassified error" instead of
    # "(connection dropped)" over "unclassified error".
    _ledger_failover(monkeypatch, RuntimeError("getaddrinfo failed"), FailoverReason.timeout)
    row = _rows(_home)[0]
    assert row["err_hash"] and not row.get("err_head") and row["http_status"] is None
    assert row["trigger_class"] == "unclassified"
    text = row["notice_text"]
    label, detail = _label_detail(text)
    assert label == fp.UNCLASSIFIED_CAUSE, text
    assert detail.startswith(fp.UNCLASSIFIED_CAUSE), text
    a, b = _cls(label, detail)
    assert a == b, (a, b, text)


# Prism #996 98bf8fcdc839: a 429 whose body names no cause stays unclassified in the
# ledger; the runtime's status-derived "rate limit" label must not sit over it.

def test_opaque_429_head_and_detail_agree():
    row = {"ts": 1796995587.29, "from_provider": "gemini-bridge", "from_model": "gemini-4-neon-high",
           "to_provider": "claude-dtlr", "to_model": "claude-fable-5-2", "kind": "failover",
           "reason": "rate_limit", "trigger_class": "unclassified", "class_source": "text",
           "http_status": 429, "err_head": "Opaque failure", "attempts": 1,
           "first_err_ts": 1796995587.29}
    text = _announce(row, FailoverReason.rate_limit, ("gemini-bridge", "gemini-4-neon-high"),
                     ("claude-dtlr", "claude-fable-5-2"))
    label, detail = _label_detail(text)
    assert label == "unclassified error", text
    assert detail.startswith("unclassified error"), text
    a, b = _cls(label, detail)
    assert a is None or b is None or a == b, (a, b, text)
