"""Per-session safeguard-refusal breaker (t_fd224746).

Drives the real turn loop (``AIAgent.run_conversation``) with a mocked provider client that
raises the claude-bpx bridge's safeguard_refusal 400, and counts upstream calls.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent import refusal_breaker
from tests.run_agent._run_agent_helpers import _mock_response

TUI_BODY = {"error": {
    "type": "invalid_request_error",
    "code": "safeguard_refusal",
    "message": "the model safeguards flagged this turn; nothing was sent to another model. Rephrase it, or switch model on purpose",
}}

HISTORY = [
    {"role": "user", "content": "earlier question"},
    {"role": "assistant", "content": "earlier answer"},
]


class _APIError(Exception):
    def __init__(self, message, status_code=None, body=None):
        super().__init__(message)
        self.status_code = status_code
        self.body = body or {}
        self.response = SimpleNamespace(headers={})


def _refusal():
    return _APIError(TUI_BODY["error"]["message"], status_code=400, body=TUI_BODY)


@pytest.fixture(autouse=True)
def _clean_breaker():
    refusal_breaker.reset()
    yield
    refusal_breaker.reset()


def _cfg(value=None):
    cfg = {} if value is None else {"fallback": {"refusal_breaker": value}}
    return patch("hermes_cli.config.read_raw_config", return_value=cfg)


def _setup(agent, *, session="sess-A", provider="claude-dtlr", model="claude-fable"):
    agent._cached_system_prompt = "You are helpful."
    agent._use_prompt_caching = False
    agent.tool_delay = 0
    agent.compression_enabled = False
    agent.save_trajectories = False
    agent.session_id = session
    agent.provider = provider
    agent.model = model
    agent._fallback_chain = []


def _turn(agent, msg, history, side_effect):
    agent.client.chat.completions.create.reset_mock()
    agent.client.chat.completions.create.side_effect = side_effect
    with (
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
    ):
        result = agent.run_conversation(msg, conversation_history=list(history))
    return result, agent.client.chat.completions.create.call_count


def test_two_refusals_then_third_turn_makes_no_upstream_call(agent):
    _setup(agent)
    with _cfg():
        r1, c1 = _turn(agent, "one", HISTORY, [_refusal()])
        r2, c2 = _turn(agent, "two", HISTORY, [_refusal()])
        r3, c3 = _turn(agent, "three", HISTORY, [_refusal()])
    assert (c1, c2, c3) == (1, 1, 0)
    assert r1.get("error_code") == r2.get("error_code") == "safeguard_refusal"
    assert not r1.get("refusal_breaker") and not r2.get("refusal_breaker")
    assert r3["final_response"] == refusal_breaker.NOTICE
    assert r3["failed"] is True and r3["refusal_breaker"] is True
    # Own code: no request was sent, so no client shows the provider-declined copy.
    assert r3["error_code"] == r3["failure_reason"] == refusal_breaker.ERROR_CODE == "refusal_breaker_open"
    assert r3["error"] == refusal_breaker.NOTICE


def test_history_extending_the_refused_prefix_stays_blocked(agent):
    # The refused content stays in the history: later turns append to it and stay blocked.
    _setup(agent)
    grown = HISTORY + [{"role": "user", "content": "two"}, {"role": "assistant", "content": "x"}]
    with _cfg():
        _turn(agent, "one", HISTORY, [_refusal()])
        _turn(agent, "two", HISTORY, [_refusal()])
        _, c3 = _turn(agent, "three", grown, [_refusal()])
    assert c3 == 0


@pytest.mark.parametrize("changed", [
    [],                                                       # /new-style empty history
    HISTORY[:1],                                              # /undo: shorter than the prefix
    [{"role": "user", "content": "[compressed summary]"}],    # /compress: rewritten prefix
], ids=["new", "undo", "compress"])
def test_history_change_reopens(agent, changed):
    _setup(agent)
    with _cfg():
        _turn(agent, "one", HISTORY, [_refusal()])
        _turn(agent, "two", HISTORY, [_refusal()])
        r3, c3 = _turn(agent, "three", changed, [_mock_response(content="ok", finish_reason="stop")])
    assert c3 == 1
    assert r3["final_response"] == "ok"


def test_other_model_on_same_session_unaffected(agent):
    _setup(agent)
    with _cfg():
        _turn(agent, "one", HISTORY, [_refusal()])
        _turn(agent, "two", HISTORY, [_refusal()])
        agent.provider, agent.model = "claude-alx-0", "claude-opus-5-5"
        r3, c3 = _turn(agent, "three", HISTORY, [_mock_response(content="ok", finish_reason="stop")])
    assert c3 == 1 and r3["final_response"] == "ok"


def test_other_session_same_model_unaffected(agent):
    _setup(agent)
    with _cfg():
        _turn(agent, "one", HISTORY, [_refusal()])
        _turn(agent, "two", HISTORY, [_refusal()])
        agent.session_id = "sess-B"
        _, c3 = _turn(agent, "three", HISTORY, [_mock_response(content="ok", finish_reason="stop")])
    assert c3 == 1


def test_upstream_answer_between_refusals_resets_count(agent):
    # Not consecutive: refusal, answer, refusal -> still one free retry left.
    _setup(agent)
    with _cfg():
        _turn(agent, "one", HISTORY, [_refusal()])
        _turn(agent, "ok", HISTORY, [_mock_response(content="ok", finish_reason="stop")])
        _turn(agent, "two", HISTORY, [_refusal()])
        _, c4 = _turn(agent, "three", HISTORY, [_refusal()])
    assert c4 == 1


def test_entry_with_no_refusal_for_six_hours_is_dropped(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(refusal_breaker, "_clock", lambda: now[0])
    with _cfg():
        refusal_breaker.record_refusal("s", "p", "m", HISTORY, HISTORY + [{"role": "user", "content": "a"}])
        refusal_breaker.record_refusal("s", "p", "m", HISTORY, HISTORY + [{"role": "user", "content": "b"}])
        assert refusal_breaker.blocked("s", "p", "m", HISTORY)
        now[0] += refusal_breaker.EXPIRY_S
        assert not refusal_breaker.blocked("s", "p", "m", HISTORY)
    assert not refusal_breaker._entries


def test_empty_history_refusals_never_arm(agent):
    # Ruling 1 (Prism d1d96d9088ed): with nothing before it the refused content is the message.
    _setup(agent)
    with _cfg():
        _turn(agent, "one", [], [_refusal()])
        _turn(agent, "two", [], [_refusal()])
        r3, c3 = _turn(agent, "three", [], [_mock_response(content="ok", finish_reason="stop")])
        _, c4 = _turn(agent, "four", [{"role": "user", "content": "Unrelated question"}],
                      [_mock_response(content="ok", finish_reason="stop")])
    assert (c3, c4) == (1, 1) and r3["final_response"] == "ok"
    assert not refusal_breaker._entries


def test_identical_resend_does_not_count_twice(agent):
    # Ruling 2a: the same refused message sent again is not a second, different refusal.
    _setup(agent)
    with _cfg():
        _turn(agent, "one", HISTORY, [_refusal()])
        _turn(agent, "one", HISTORY, [_refusal()])
        _, c3 = _turn(agent, "one", HISTORY, [_refusal()])
        _, c4 = _turn(agent, "two", HISTORY, [_refusal()])
        _, c5 = _turn(agent, "three", HISTORY, [_refusal()])
    assert (c3, c4, c5) == (1, 1, 0)



def test_identical_resend_with_per_turn_wire_prefix_does_not_count_twice(agent):
    # Prism c28760041849: the gateway prefixes each Discord turn with a fresh message id (and
    # optionally a send timestamp) but passes the clean text as persist_user_message. The resend
    # identity is the clean text, so two refusals of one message never arm.
    _setup(agent)
    with _cfg():
        for mid in ("101", "102"):
            agent.client.chat.completions.create.reset_mock()
            agent.client.chat.completions.create.side_effect = [_refusal()]
            with (
                patch.object(agent, "_persist_session"),
                patch.object(agent, "_save_trajectory"),
                patch.object(agent, "_cleanup_task_resources"),
            ):
                agent.run_conversation(f"[Discord message id {mid}]\n\none", conversation_history=list(HISTORY),
                                       persist_user_message="one")
        _, c3 = _turn(agent, "unrelated", HISTORY, [_mock_response(content="ok", finish_reason="stop")])
    assert c3 == 1

def _arm(agent, now):
    _turn(agent, "one", HISTORY, [_refusal()])
    _turn(agent, "two", HISTORY, [_refusal()])
    _, c = _turn(agent, "blocked", HISTORY, [_refusal()])
    assert c == 0
    now[0] += refusal_breaker.HALF_OPEN_S


def test_half_open_call_refused_rearms_for_30_min(agent, monkeypatch):
    _setup(agent)
    now = [1000.0]
    monkeypatch.setattr(refusal_breaker, "_clock", lambda: now[0])
    with _cfg():
        _arm(agent, now)
        _, probe = _turn(agent, "probe", HISTORY, [_refusal()])
        _, after = _turn(agent, "after", HISTORY, [_refusal()])
        now[0] += refusal_breaker.HALF_OPEN_S - 1
        _, still = _turn(agent, "still", HISTORY, [_refusal()])
        now[0] += 1
        _, probe2 = _turn(agent, "probe2", HISTORY, [_refusal()])
    assert (probe, after, still, probe2) == (1, 0, 0, 1)


def test_half_open_call_answered_clears(agent, monkeypatch):
    _setup(agent)
    now = [1000.0]
    monkeypatch.setattr(refusal_breaker, "_clock", lambda: now[0])
    with _cfg():
        _arm(agent, now)
        r, probe = _turn(agent, "probe", HISTORY, [_mock_response(content="ok", finish_reason="stop")])
        _, after = _turn(agent, "after", HISTORY, [_mock_response(content="ok2", finish_reason="stop")])
    assert (probe, after) == (1, 1) and r["final_response"] == "ok"
    assert not refusal_breaker._entries


def test_half_open_lets_exactly_one_of_concurrent_turns_through(monkeypatch):
    import threading

    now = [1000.0]
    monkeypatch.setattr(refusal_breaker, "_clock", lambda: now[0])
    with _cfg():
        refusal_breaker.record_refusal("s", "p", "m", HISTORY, HISTORY + [{"role": "user", "content": "a"}])
        refusal_breaker.record_refusal("s", "p", "m", HISTORY, HISTORY + [{"role": "user", "content": "b"}])
        now[0] += refusal_breaker.HALF_OPEN_S
        barrier = threading.Barrier(8)
        out = []

        def _call():
            barrier.wait()
            out.append(refusal_breaker.blocked("s", "p", "m", HISTORY))

        threads = [threading.Thread(target=_call) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    assert sorted(out) == [False] + [True] * 7


def test_invalid_primary_response_does_not_reset_fallback_count(agent):
    # Ruling 3 (Prism 979c09bea7a6): the primary returns choices=[] every turn and the fallback
    # refuses. Only a validated answer from the keyed route resets: fallback called twice, not 3x.
    _setup(agent, provider="primary-p", model="primary-m")
    agent._fallback_chain = [{"provider": "fb-p", "model": "fb-m"}]
    bad = SimpleNamespace(choices=[], model="m", usage=None)
    fb_calls = []

    def _activate(*a, **k):
        if agent.provider == "fb-p":
            return False
        agent.provider, agent.model = "fb-p", "fb-m"
        return True

    def _side_effect(*a, **k):
        if agent.provider == "fb-p":
            fb_calls.append(1)
            raise _refusal()
        return bad

    with _cfg(), patch.object(agent, "_try_activate_fallback", side_effect=_activate):
        for msg in ("one", "two", "three"):
            agent.provider, agent.model = "primary-p", "primary-m"
            _turn(agent, msg, HISTORY, _side_effect)
    assert len(fb_calls) == 2


def test_answer_from_another_route_leaves_entry(agent):
    _setup(agent)
    with _cfg():
        _turn(agent, "one", HISTORY, [_refusal()])
        _turn(agent, "two", HISTORY, [_refusal()])
        agent.provider, agent.model = "claude-alx-0", "claude-opus-5-5"
        _, c = _turn(agent, "other", HISTORY, [_mock_response(content="ok", finish_reason="stop")])
        agent.provider, agent.model = "claude-dtlr", "claude-fable"
        _, back = _turn(agent, "back", HISTORY, [_refusal()])
    assert (c, back) == (1, 0)


def test_gateway_frame_carries_breaker_code_and_notice(monkeypatch):
    # Ruling 4 (Prism 06cc59241f2c): the frame a Desktop client reads names the breaker's own
    # code and carries the notice in ``error`` (Desktop card for the code: follow-up).
    import contextlib

    import tui_gateway.server as srv

    monkeypatch.setattr(srv, "_get_usage", lambda _agent: {})
    monkeypatch.setattr(srv, "render_message", lambda _text, _cols: None)
    monkeypatch.setattr(srv, "_fail_inflight_turn", lambda *a, **k: None)
    agent = SimpleNamespace(_session_title_hint="Scratch", provider="claude-dtlr", model="claude-fable")
    session = {"pending_title": None, "session_key": "k", "history_lock": contextlib.nullcontext(),
               "agent": agent}
    monkeypatch.setattr(srv, "_session_live_title", lambda _s, _k: "Scratch")
    from agent.turn_api_call import refusal_breaker_guard

    refusal_breaker.record_refusal("s", "claude-dtlr", "claude-fable", HISTORY,
                                   HISTORY + [{"role": "user", "content": "a"}])
    refusal_breaker.record_refusal("s", "claude-dtlr", "claude-fable", HISTORY,
                                   HISTORY + [{"role": "user", "content": "b"}])
    guard_agent = SimpleNamespace(session_id="s", provider="claude-dtlr", model="claude-fable", log_prefix="")
    with _cfg():
        v = refusal_breaker_guard(guard_agent, conversation_history=HISTORY, messages=[], api_call_count=0)
    assert v.action == "return"
    st = SimpleNamespace(
        result=v.result, agent=agent, terminal_callback=None, receipt_committed=True,
        receipt_attempted=False, marker_key="", error_retained=False, error_detail="", prompt_text="c", history=[],
        compression_count=None,
    )
    payload, _, status = srv._complete_turn_payload(session, st, None, 80)
    assert status == "error"
    assert payload["error"] == refusal_breaker.NOTICE
    assert payload["text"] == refusal_breaker.NOTICE
    assert payload["error_surface"]["code"] == "refusal_breaker_open"


def test_switch_off_matches_today(agent):
    _setup(agent)
    with _cfg(False):
        results = [_turn(agent, m, HISTORY, [_refusal()]) for m in ("one", "two", "three", "four")]
    assert [c for _, c in results] == [1, 1, 1, 1]
    assert all(r.get("error_code") == "safeguard_refusal" and "refusal_breaker" not in r for r, _ in results)
    assert not refusal_breaker._entries


def test_switch_off_result_identical_to_breaker_free_refusal(agent):
    # Off: the third turn's result is the same dict a first refusal produces (today's shape).
    _setup(agent)
    with _cfg(False):
        _turn(agent, "one", HISTORY, [_refusal()])
        _turn(agent, "two", HISTORY, [_refusal()])
        r_off, _ = _turn(agent, "three", HISTORY, [_refusal()])
    refusal_breaker.reset()
    with _cfg():
        r_first, _ = _turn(agent, "three", HISTORY, [_refusal()])
    per_turn = ("messages", "turn_id", "current_turn_message_uid", "current_turn_message_uids")
    strip = lambda r: {k: v for k, v in r.items() if k not in per_turn}  # noqa: E731
    assert strip(r_off) == strip(r_first)


def test_non_refusal_400_never_arms(agent):
    _setup(agent)
    body = {"error": {"message": "bad request: something else", "type": "invalid_request_error"}}

    def _plain():
        return _APIError(body["error"]["message"], status_code=400, body=body)

    with _cfg():
        counts = [_turn(agent, m, HISTORY, [_plain()] * 5)[1] for m in ("one", "two", "three")]
    assert all(c >= 1 for c in counts)
    assert not refusal_breaker._entries


def _server_error():
    body = {"error": {"message": "upstream overloaded", "type": "server_error"}}
    return _APIError("upstream overloaded", status_code=503, body=body)


def test_half_open_turn_is_never_told_it_was_not_sent(agent, monkeypatch):
    # Prism a3e314f25b5a (Apollo 13:10 ruling 1): the half-open pass is per TURN. The let-through
    # turn's first call fails retryably; its retry still goes upstream and the turn returns the
    # real provider error, not the "not sent" notice. A new turn a minute later is blocked.
    _setup(agent)
    now = [1000.0]
    monkeypatch.setattr(refusal_breaker, "_clock", lambda: now[0])
    monkeypatch.setattr("time.sleep", lambda *_a, **_k: None)
    with _cfg():
        _arm(agent, now)
        r, probe = _turn(agent, "probe", HISTORY, [_server_error()] * 10)
        now[0] += 60
        r2, c2 = _turn(agent, "next", HISTORY, [_refusal()])
    assert probe >= 2  # the retries of the let-through turn reached upstream (before the fix: 1)
    assert r.get("error_code") != refusal_breaker.ERROR_CODE and not r.get("refusal_breaker")
    assert refusal_breaker.NOTICE not in str(r.get("final_response") or "")
    assert refusal_breaker.NOTICE not in str(r.get("error") or "")
    assert "didn't answer after 3 attempts" in r["final_response"]  # the real retries-exhausted error
    assert c2 == 0 and r2["final_response"] == refusal_breaker.NOTICE


def _img(tag):
    return {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{tag}"}}


def _image_turn(agent, caption, image, side_effect):
    agent.client.chat.completions.create.reset_mock()
    agent.client.chat.completions.create.side_effect = side_effect
    with (
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
    ):
        agent.run_conversation([{"type": "text", "text": caption}, image],
                               conversation_history=list(HISTORY), persist_user_message=caption)
    return agent.client.chat.completions.create.call_count


def test_same_caption_different_images_arms(agent):
    # Prism 948beca229b7 (Apollo 13:10 ruling 2): resend identity = clean text + a digest of the
    # message's non-text parts, so two different images under one caption are two messages.
    _setup(agent)
    with _cfg():
        _image_turn(agent, "what is this", _img("AAAA"), [_refusal()])
        _image_turn(agent, "what is this", _img("BBBB"), [_refusal()])
        _, c3 = _turn(agent, "three", HISTORY, [_refusal()])
    assert c3 == 0


def test_same_caption_same_image_twice_does_not_arm(agent):
    _setup(agent)
    with _cfg():
        _image_turn(agent, "what is this", _img("AAAA"), [_refusal()])
        _image_turn(agent, "what is this", _img("AAAA"), [_refusal()])
        _, c3 = _turn(agent, "three", HISTORY, [_mock_response(content="ok", finish_reason="stop")])
    assert c3 == 1


def test_identity_without_non_text_parts_is_unchanged():
    # No image/file parts: the identity is exactly the clean-text digest it was before.
    msgs = HISTORY + [{"role": "user", "content": [{"type": "text", "text": "[id 1]\n\none"}]}]
    assert refusal_breaker._resend_identity(msgs, len(HISTORY), "one") == refusal_breaker._digest(
        [{"role": "user", "content": "one"}], 1)
