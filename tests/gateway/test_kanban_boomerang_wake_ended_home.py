"""t_f8e7776f: a handback whose home session has ENDED is dropped at once, not retried and paged.

Studio 2026-12-15: board sweep t_8462ba81 completed t_a53799f1 after its home, webui session 549ebf08c86e,
had ended (state.db ``ended_at`` set, ``startup_orphan_reap``). The wake failed ``home session not live
here``; its handback (turn + line, both addressed to that session) was retried 14 times and paged #alerts
at 12 tries (inbox b8acc6e37fbd). Now: one agent-log row, no page, no #logs line, no card comment.
"""
from __future__ import annotations

from gateway import kanban_boomerang_wake as ah
from gateway import kanban_home_route as hr
from gateway.platforms.base import SendResult
from tests.gateway.test_kanban_boomerang_wake_backoff import T0, Sends, _comments, _row, _ticks, clock  # noqa: F401
from tests.gateway.test_kanban_boomerang_wake_dispatch import CHAT, _card, env  # noqa: F401 (fixture)

ENDED_SID = "549ebf08c86e"
ENDED_ROW = {"id": ENDED_SID, "source": "api_server", "session_key": f"webui:{ENDED_SID}",
             "ended_at": T0 - 9 * 86400, "end_reason": "startup_orphan_reap"}


def _wire(env, monkeypatch):  # noqa: F811
    real = hr.read_session_row
    monkeypatch.setattr(hr, "read_session_row", lambda sid: dict(ENDED_ROW) if sid == ENDED_SID else real(sid))
    monkeypatch.setattr(ah, "_stale_refusal", lambda *_a, **_k: None)
    out = {"pages": [], "logs": [], "agent_log": []}
    monkeypatch.setattr(ah, "post_alerts", out["pages"].append)
    monkeypatch.setattr(ah, "post_logs", out["logs"].append)
    monkeypatch.setattr(ah, "write_agent_log_line", lambda entry, text: out["agent_log"].append(text) or True)
    return out


def _incident_row(tid: str, chat: str = ENDED_SID) -> dict:
    row = _row(tid, parts=[ah.PART_TURN, ah.PART_LINE], created_at=T0, home_sid=ENDED_SID, turn="wake text")
    row["route"]["chat_id"] = chat
    row["line"] = f"boomerang-wake failed {tid}: dispatch failed: home session not live here"
    return row


def test_ended_home_handback_is_dropped_with_one_agent_log_row_and_no_page(env, clock, monkeypatch):  # noqa: F811
    tid = _card(env)
    out = _wire(env, monkeypatch)
    # The api_server adapter cannot send(): every line attempt fails, as on the Studio.
    sends = Sends(env["adapter"], lambda n: SendResult(success=False, error="API server uses HTTP request/response"))
    state = ah.BoomerangWakeState()
    state.put_handback("del-ended", _incident_row(tid))
    _ticks(env, clock, 3 * 3600)   # past NOTICE_AFTER_ATTEMPTS under the backoff
    pending = {d: r.get("attempts") for d, r in state.handbacks().items()}
    assert out["pages"] == [] and pending == {}, (out["pages"], pending)
    assert state.dead_letters() == {} and out["logs"] == []
    assert len(out["agent_log"]) == 1, out["agent_log"]
    assert f"home session {ENDED_SID} ended (startup_orphan_reap)" in out["agent_log"][0]
    assert "turn+line" in out["agent_log"][0] and "del-ended" in out["agent_log"][0]
    assert sends.attempts == 0 and env["adapter"].handled == []
    assert _comments(tid) == []


def test_ended_home_keeps_a_line_for_another_chat(env, clock, monkeypatch):  # noqa: F811
    """Only the turn (and a line into the ended session's own chat) is unreachable; a subscription chat's
    line is still sent."""
    tid = _card(env)
    out = _wire(env, monkeypatch)
    state = ah.BoomerangWakeState()
    state.put_handback("del-chat", _incident_row(tid, chat=CHAT))
    _ticks(env, clock, 30)
    assert state.handbacks() == {} and state.dead_letters() == {}
    assert len(out["agent_log"]) == 1 and "turn not delivered" in out["agent_log"][0]
    assert out["pages"] == [] and env["adapter"].handled == []


def test_unknown_or_unended_home_still_retries(env, clock, monkeypatch):  # noqa: F811
    """Not provably ended (no state.db row, or a row with no ended_at): the existing retry is unchanged."""
    tid = _card(env)
    out = _wire(env, monkeypatch)
    monkeypatch.setattr(hr, "read_session_row",
                        lambda sid: {**ENDED_ROW, "ended_at": None} if sid == ENDED_SID else None)
    state = ah.BoomerangWakeState()
    state.put_handback("del-open", _incident_row(tid))
    gone = _incident_row(tid)
    gone["home_sid"] = "20261019_999999_gone"
    state.put_handback("del-gone", gone)
    _ticks(env, clock, 30)
    assert set(state.handbacks()) == {"del-open", "del-gone"}
    assert out["agent_log"] == []
