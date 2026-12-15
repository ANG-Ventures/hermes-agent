"""t_f8e7776f: a handback whose home session has ENDED is dropped at once, not retried and paged.

Studio 2026-12-15: board sweep t_8462ba81 completed t_a53799f1 after its home, webui session 549ebf08c86e,
had ended (state.db ``ended_at`` set, ``startup_orphan_reap``). The wake failed ``home session not live
here``; its handback (turn + line, both addressed to that session) was retried 14 times and paged #alerts
at 12 tries (inbox b8acc6e37fbd). Now: the parts owed to the ended session go to ``dead_letters`` at once with
the full payload, plus one agent-log row; no page, no #logs line, no card comment. A line for any other chat keeps
its send, and a ``boomerang handled`` line still reaches the chat because the turn failed.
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
    if chat == ENDED_SID:   # the Studio row: the api_server route addressed to the session itself
        row["route"]["platform"] = "api_server"
    row["line"] = f"boomerang-wake failed {tid}: dispatch failed: home session not live here"
    return row


def test_ended_home_handback_is_dead_lettered_with_one_agent_log_row_and_no_page(env, clock, monkeypatch):  # noqa: F811
    tid = _card(env)
    out = _wire(env, monkeypatch)
    sends = Sends(env["adapter"], lambda n: SendResult(success=False, error="API server uses HTTP request/response"))
    state = ah.BoomerangWakeState()
    row = _incident_row(tid)
    row["turn"] = "child read: " + "x" * 2000   # Prism 884f0278e1e1: a read that is on no card
    state.put_handback("del-ended", row)
    _ticks(env, clock, 3 * 3600)   # past NOTICE_AFTER_ATTEMPTS under the backoff
    pending = {d: r.get("attempts") for d, r in state.handbacks().items()}
    assert out["pages"] == [] and pending == {}, (out["pages"], pending)
    dead = state.dead_letters()
    assert set(dead) == {"del-ended"} and dead["del-ended"]["parts"] == ["line", "turn"]
    assert dead["del-ended"]["turn"] == row["turn"] and dead["del-ended"]["line"] == row["line"]
    assert out["logs"] == []
    assert len(out["agent_log"]) == 1, out["agent_log"]
    assert f"home session {ENDED_SID} ended (startup_orphan_reap)" in out["agent_log"][0]
    assert "line+turn" in out["agent_log"][0] and "dead_letters[del-ended]" in out["agent_log"][0]
    assert sends.attempts == 0 and env["adapter"].handled == []
    assert _comments(tid) == []


def test_ended_home_keeps_a_line_for_another_chat(env, clock, monkeypatch):  # noqa: F811
    """Only the turn (and a line into the ended session's own api_server chat) is unreachable; a subscription
    chat's line is still sent."""
    tid = _card(env)
    out = _wire(env, monkeypatch)
    state = ah.BoomerangWakeState()
    state.put_handback("del-chat", _incident_row(tid, chat=CHAT))
    _ticks(env, clock, 30)
    assert state.handbacks() == {} and set(state.dead_letters()) == {"del-chat"}
    assert state.dead_letters()["del-chat"]["parts"] == ["turn"]
    assert any(s.startswith(f"boomerang-wake failed {tid}") for s in env["adapter"].sent), env["adapter"].sent
    assert len(out["agent_log"]) == 1 and "turn not delivered" in out["agent_log"][0]
    assert out["pages"] == [] and env["adapter"].handled == []


def test_a_dead_lettered_line_keeps_the_full_ended_home_turn(env, clock, monkeypatch):  # noqa: F811
    """Prism 3cd1d23c439f: the line's later dead-letter (500-char turn) must not overwrite the full turn the
    ended-home path archived under the same delegation id."""
    tid = _card(env)
    out = _wire(env, monkeypatch)
    Sends(env["adapter"], lambda n: SendResult(success=False, error="gone", error_kind="not_found"))
    state = ah.BoomerangWakeState()
    row = _incident_row(tid, chat=CHAT)
    row["action"], row["kind"] = "superseded_read", "superseded_read"
    row["turn"] = "child read: " + "x" * 2000
    state.put_handback("del-tail", row)
    _ticks(env, clock, 30)
    dead = state.dead_letters()
    assert state.handbacks() == {} and dead["del-tail"]["parts"] == ["line", "turn"], dead
    assert dead["del-tail"]["turn"] == row["turn"], len(dead["del-tail"]["turn"] or "")
    assert set(dead["del-tail"]["reasons"]) == {"line", "turn"}
    assert out["pages"] == []


def test_chat_id_equal_to_the_session_id_on_another_platform_still_sends(env, clock, monkeypatch):  # noqa: F811
    """Prism 25ab7d7ce69b: a chat id is its own platform's namespace; only api_server is session-addressed."""
    tid = _card(env)
    out = _wire(env, monkeypatch)
    state = ah.BoomerangWakeState()
    row = _incident_row(tid, chat=CHAT)
    row["route"]["chat_id"] = ENDED_SID   # discord route whose chat id happens to read like the session id
    state.put_handback("del-same", row)
    _ticks(env, clock, 30)
    assert state.handbacks() == {} and state.dead_letters()["del-same"]["parts"] == ["turn"]
    assert any(s.startswith(f"boomerang-wake failed {tid}") for s in env["adapter"].sent), env["adapter"].sent
    assert out["pages"] == []


def test_handled_line_still_reaches_the_chat_when_the_turn_hits_an_ended_home(env, clock, monkeypatch):  # noqa: F811
    """Prism 61c24e829daa: the ended turn is a FAILED turn, so the ``boomerang handled`` line goes to the
    subscription chat (knob off), on the first try and on a retry after the turn was dead-lettered."""
    tid = _card(env)
    out = _wire(env, monkeypatch)
    sends = Sends(env["adapter"], lambda n: SendResult(success=False, error="transient 503") if n == 1 else None)
    state = ah.BoomerangWakeState()
    row = _row(tid, parts=[ah.PART_TURN, ah.PART_LINE], created_at=T0, home_sid=ENDED_SID, turn="wake text")
    state.put_handback("del-handled", row)
    _ticks(env, clock, 120)
    assert sends.attempts == 2, sends.attempts
    assert any(s.startswith(f"boomerang handled {tid}") for s in env["adapter"].sent), env["adapter"].sent
    assert state.handbacks() == {} and state.dead_letters()["del-handled"]["parts"] == ["turn"]
    assert out["pages"] == [] and env["adapter"].handled == []


def test_warn_on_failure_line_is_owed_when_the_turn_hits_an_ended_home(env, clock, monkeypatch):  # noqa: F811
    """Prism 61c24e829daa: a ``warn_on_failure`` turn owes its warning line even when the home ended."""
    tid = _card(env)
    out = _wire(env, monkeypatch)
    state = ah.BoomerangWakeState()
    row = _incident_row(tid, chat=CHAT)
    row["parts"] = [ah.PART_TURN]
    row["warn_on_failure"] = True
    state.put_handback("del-warn", row)
    _ticks(env, clock, 30)
    assert any(s.startswith(f"boomerang-wake failed {tid}") for s in env["adapter"].sent), env["adapter"].sent
    assert state.handbacks() == {} and out["pages"] == []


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
