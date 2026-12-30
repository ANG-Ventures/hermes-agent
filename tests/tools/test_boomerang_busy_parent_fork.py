"""t_8e5ac5a5: a boomerang wake child of a BUSY (mid-turn) parent is a real fork, not a summary fold.

The wake resolver cuts the live parent at its last completed request (``_busy_fork_parent``); the
child built from that view is an eligible fork: the parent's exact request prefix, the first-request
seat pin, and the ``fork`` route stamped for blackbox. There is no fold (t_cbd87e59): a live wake
parent that cannot fork gets no child; any other child that cannot fork runs fresh (``none``).
"""
from __future__ import annotations

import asyncio
import copy
import json
import re
import time
from types import SimpleNamespace

import pytest

from agent.fork_ext.relay_headers import note_main_turn_served_by
from gateway import kanban_boomerang_wake as ah
from tools import delegate_tool_fork as fork
from agent.subagents.child_run import DETACHED_FROM_PARENT_TURN
from tests.tools.test_delegate_tool_fork_mode import (
    _PIN, _SEAT, _build, _child_first_request, _prefix_digest, _run, _warm_parent,
)

pytestmark = pytest.mark.usefixtures("no_endpoint_probes")  # AIAgent init probes its lane-door base_url (t_cb24c786)

_IN_FLIGHT = [
    {"role": "user", "content": "IN_FLIGHT_MARKER do the next thing"},
    {"role": "assistant", "content": "", "tool_calls": [
        {"id": "c9", "type": "function", "function": {"name": "terminal", "arguments": "{}"}}]},
]


def _busy_parent():
    """A parent mid-turn: one completed turn, then an in-flight user row and an open tool call."""
    parent = _warm_parent()
    completed = list(parent._session_messages)
    parent._session_messages = completed + [dict(m) for m in _IN_FLIGHT]
    return parent, completed


def _wake_build(view, **kw):
    token = DETACHED_FROM_PARENT_TURN.set(view)
    try:
        return _build(view, **kw)
    finally:
        DETACHED_FROM_PARENT_TURN.reset(token)


def test_busy_parent_wake_child_is_a_pinned_fork_of_the_last_completed_request():
    parent, completed = _busy_parent()
    view = ah._busy_fork_parent(parent)
    assert view is not None and view is not parent
    assert view._session_messages == completed
    assert view._session_messages is not parent._session_messages
    parent._session_messages.append({"role": "tool", "tool_call_id": "c9", "content": "later"})
    assert view._session_messages == completed   # frozen: the live turn moving on does not reach it
    child = _wake_build(view)
    try:
        assert child._inherit_mode == "fork" and child._context_inherited == "fork"
        assert child._inherit_route == "fork"
        assert child._first_request_extra_headers[_PIN] == _SEAT   # first-request seat pin armed
        child_req = _child_first_request(child)
        assert "IN_FLIGHT_MARKER" not in json.dumps(child_req["messages"], default=str)
        _, parent_next = _run(parent, "and the next thing", completed)
        assert _prefix_digest(child_req) == _prefix_digest(parent_next[0])
        assert child_req["extra_headers"][_PIN] == _SEAT
    finally:
        child.close()
        parent.close()


def test_busy_parent_without_a_completed_turn_is_not_cut():
    parent, _ = _busy_parent()
    parent._session_messages = [dict(m) for m in _IN_FLIGHT]
    try:
        assert ah._busy_fork_parent(parent) is None   # resolve_parent queues; it never folds
    finally:
        parent.close()


def test_busy_parent_is_not_cut_until_an_answer_names_its_seat(monkeypatch):
    """t_86917191: a parent with no answer since the boot has no seat, and a copy frozen then never gets one:
    its fork was refused ``seat_known``. The wake polls again and cuts after the first answer."""
    parent, completed = _busy_parent()
    parent.last_served_by = parent.last_served_at = None
    home = SimpleNamespace(session_key="k", session_id=parent.session_id)
    monkeypatch.setattr(ah, "resolve_home", lambda *_a: home)
    monkeypatch.setattr(ah, "_live_agent", lambda *_a: (parent, True))
    polls = []

    async def first_answer(_s):
        polls.append(1)
        note_main_turn_served_by(parent, parent.provider, {"x-pool-served-by": _SEAT})

    try:
        assert ah._busy_fork_parent(parent) is None
        monkeypatch.setattr(ah.asyncio, "sleep", first_answer)
        view, mode = asyncio.run(ah.resolve_parent(SimpleNamespace(), {}, wait_s=30))
        assert (len(polls), mode, view.last_served_by) == (1, "fork", _SEAT)
        assert view._session_messages == completed
        rt = {k: getattr(view, k) for k in ("provider", "model", "base_url", "api_mode", "api_key")}
        assert fork.fork_eligible(view, rt, {}) == (True, "")
    finally:
        parent.close()


@pytest.mark.parametrize("provider,url,mode", [
    ("cpa", "https://example.invalid/v1", "codex_responses"),               # OpenAI seat: the session id binds it
    ("refuseless", "https://example.invalid/v1", "chat_completions"),       # direct lane: one key, one account
    ("openrouter", "https://openrouter.ai/api/v1", "chat_completions"),     # no forks: refused at once, not waited on
])
def test_busy_parent_on_a_lane_that_reports_no_seat_is_cut_without_one(provider, url, mode):
    parent, completed = _busy_parent()
    parent.provider, parent.base_url, parent.api_mode = provider, url, mode
    parent.last_served_by = parent.last_served_at = None
    try:
        view = ah._busy_fork_parent(parent)
        assert view is not None and view._session_messages == completed
    finally:
        parent.close()


@pytest.mark.parametrize("why", ["warm"])
def test_refused_fork_of_a_live_wake_parent_builds_no_child(why, caplog):
    """r1 (P1 11bc4f1260ca): a refused fork of a live wake parent is never a fold. No child is built;
    the refusal is a counted WARNING and is recorded for the wake runner (which sends a notice)."""
    parent, _ = _busy_parent()
    view = ah._busy_fork_parent(parent)
    cfg = None
    view.last_served_at = time.time() - 7200   # a cold seat: a fork would rewrite the whole context
    before = fork.live_parent_no_fork_count()
    holder: list = []
    token = fork.FORK_REFUSAL.set(holder)
    try:
        with caplog.at_level("WARNING", logger="agent.subagents.spawn"), \
                pytest.raises(fork.LiveParentForkRefused) as exc:
            _wake_build(view, cfg=cfg)
    finally:
        fork.FORK_REFUSAL.reset(token)
        parent.close()
    assert exc.value.reason == why and holder == [why]
    assert fork.live_parent_no_fork_count() == before + 1
    lines = [r for r in caplog.records if fork.LIVE_PARENT_NO_FORK_TOKEN in r.getMessage()]
    assert [r.levelname for r in lines] == ["WARNING"]
    assert lines[0].getMessage().startswith(f"{fork.LIVE_PARENT_NO_FORK_TOKEN} count={before + 1} ")
    assert f"reason={why}" in lines[0].getMessage()


def test_empty_transcript_fork_is_refused():
    """t_cbd87e59 r3: a parent whose transcript is empty cannot fork; the request is refused, no child."""
    parent = _warm_parent()
    parent._session_messages = []
    try:
        with pytest.raises(fork.ForkRefused) as exc:
            _build(parent)
        assert exc.value.reason == "turn_complete"
    finally:
        parent.close()


def test_route_lock_timeout_waits_instead_of_failing(monkeypatch):
    """r1 (P2 c7e8215d1dec): snapshot_parent's route-lock timeout is one more reason to wait."""
    import agent.route_snapshot as rs

    parent, _ = _busy_parent()

    def locked(_parent, *, timeout=2.0):
        raise RuntimeError("boomerang routing-unavailable: parent route activation is still in progress")

    monkeypatch.setattr(rs, "snapshot_parent", locked)
    try:
        assert ah._busy_fork_parent(parent) is None   # resolve_parent polls again until its deadline
    finally:
        parent.close()


@pytest.mark.parametrize("case", ["no_live_parent", "not_a_wake_child"])
def test_cold_fork_without_a_live_wake_parent_is_refused(case, caplog):
    """t_cbd87e59 r3: no fold and no fresh child. A requested fork that cannot run, with no live wake
    parent, is refused with one line (ForkRefused); the wake's no-fork notice is not involved."""
    parent = _warm_parent()
    parent.last_served_at = time.time() - 7200
    if case == "no_live_parent":
        parent._boomerang_route_source = "session-rehydrated"   # _db_parent's mark
    try:
        with caplog.at_level("WARNING", logger="agent.subagents.spawn"), pytest.raises(fork.ForkRefused) as exc:
            _wake_build(parent) if case == "no_live_parent" else _build(parent)
        assert not isinstance(exc.value, fork.LiveParentForkRefused) and exc.value.reason == "warm"
        assert fork.LIVE_PARENT_NO_FORK_TOKEN not in caplog.text
    finally:
        parent.close()


def test_cut_skips_an_interim_continuation_row():
    """t_8e5ac5a5 r2 #2 (F54 #4, the reader's probe): an assistant row with finish_reason "incomplete" is a
    continuation in flight, not a completed turn; the cut goes before it and its user message (RED at
    25f3aa9db867: the interim row and the in-flight user message were in the fork)."""
    history = [{"role": "user", "content": "old user"}, {"role": "assistant", "content": "complete"},
               {"role": "user", "content": "current user"},
               {"role": "assistant", "content": "working ...", "finish_reason": "incomplete"},
               {"role": "user", "content": "internal retry nudge"}]
    assert fork.fork_prefix_messages(history) == history[:2]
    assert fork.fork_prefix_messages(history[2:]) is None
    done = history[:2] + [{"role": "user", "content": "q"}, {"role": "assistant", "content": "a", "finish_reason": "stop"}]
    assert fork.fork_prefix_messages(done) == done


@pytest.mark.parametrize("a,b,same", [
    ("https://example.invalid/v1/", "https://example.invalid/v1", True),
    ("https://one.invalid/v1", "https://two.invalid/v1", False),
    ("https://example.invalid/v1?lane=x/", "https://example.invalid/v1?lane=x", False),
    ("https://example.invalid/v1#f/", "https://example.invalid/v1#f", False),
    ("https://example.invalid/v1/?lane=x", "https://example.invalid/v1?lane=x", True),
])
def test_base_url_fingerprint_strips_a_trailing_slash_from_the_path_only(a, b, same):
    """t_8e5ac5a5 r2 #4 (F54 #6): query and fragment compare as written (RED at 25f3aa9db867 on the
    ``?lane=x/`` and ``#f/`` rows)."""
    from types import SimpleNamespace

    fp = lambda u: fork.request_fingerprint(SimpleNamespace(base_url=u))["base_url"]   # noqa: E731
    assert (fp(a) == fp(b)) is same


# Apollo 12-09 00:06: a child of a LIVE parent (idle or busy cut) never receives a high-risk
# confirmation the parent's replay cleanup expired (hermes-agent#794), in any content shape.
_CONFIRM = "confirm shutdown"
_SHAPES = {
    "str": _CONFIRM,
    "text_block": [{"type": "text", "text": _CONFIRM}],
    "input_text": [{"type": "input_text", "text": _CONFIRM}],
    "mixed": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}},
              {"type": "text", "text": "Confirm Shutdown."}],
}


# t_cbd87e59: the fold (no expiry) is deleted; ``override`` is the wake-model / wake-effort child of a
# live parent, which now runs fresh (no parent history at all) instead of folding it.
@pytest.mark.parametrize("parent_state", ["idle", "busy", "override"])
@pytest.mark.parametrize("shape", sorted(_SHAPES))
def test_child_of_a_live_parent_never_receives_a_stale_confirmation(shape, parent_state):
    parent = _warm_parent()
    rows = parent._session_messages
    first_user = next(m for m in rows if m.get("role") == "user")
    first_user["content"] = copy.deepcopy(_SHAPES[shape])
    first_user["timestamp"] = time.time() - 3600   # well past the 60 s expiry
    first_user.pop("api_content", None)
    if parent_state == "busy":
        rows.append({"role": "user", "content": "next thing", "timestamp": time.time()})
        view = ah._busy_fork_parent(parent)
        child = _wake_build(view)
    elif parent_state == "override":
        child = _wake_build(parent, mode=None)
    else:
        child = _wake_build(parent)
    try:
        req = _child_first_request(child)
        body = json.dumps(req["messages"], default=str)
        assert _CONFIRM not in body.lower()
        if parent_state == "override":
            assert child._inherit_route == "none" and "Kestrel" not in body
        else:
            assert child._inherit_route == "fork" and "has EXPIRED" in body
    finally:
        child.close()
        parent.close()


# t_b32a173f: the fork frame of a child cut from a mid-turn parent says the turn in flight is not
# visible to it; an idle parent's frame is byte-identical to the frame before this change.
_IN_FLIGHT_SENTENCE = "A turn is in flight in the parent and its content is not visible to you."


def _strip_cap(frame):
    """The frame minus the fork's iteration-cap line (t_b4763089), so the oracle stays the pre-change frame."""
    return re.sub(r"You have up to \d+ tool-calling iterations per turn\.[^\n]*\n", "", frame, count=1)


def _frame_before(goal, parent_session_id, delegation_id):
    """build_fork_frame as it was on main before t_b32a173f, kept literally as the idle oracle."""
    return (
        "[BOOMERANG FORK — you are a forked continuation of this same conversation, running in the\n"
        f"background. The turns above are yours. Parent session: {parent_session_id or '-'}. "
        f"Delegation ID: {delegation_id or '-'}.\n"
        f"Your task now: {goal} Execute\n"
        "autonomously: make reasonable assumptions, do NOT stop to ask questions. If you hit a genuine\n"
        "blocker, complete what you can and report the blocker in your summary.\n"
        "End with the structured handoff: Outcome / Changed / Commands-validation / Blockers.]"
    )


def test_idle_parent_fork_frame_is_unchanged():
    parent = _warm_parent()
    child = _build(parent)
    try:
        assert child._inherit_mode == "fork"
        frame, _ = fork.fork_run_inputs(child, "verify the canary")
        assert _strip_cap(frame) == _frame_before("verify the canary", child._fork_parent_session_id, getattr(child, "_delegation_id", None))
        assert _IN_FLIGHT_SENTENCE not in frame
    finally:
        child.close()
        parent.close()


def test_busy_parent_fork_frame_says_the_turn_in_flight_is_not_visible():
    parent, completed = _busy_parent()
    view = ah._busy_fork_parent(parent)
    child = _wake_build(view)
    try:
        assert child._inherit_mode == "fork"
        frame, history = fork.fork_run_inputs(child, "verify the canary")
        before = _frame_before("verify the canary", child._fork_parent_session_id, getattr(child, "_delegation_id", None))
        assert frame.count(_IN_FLIGHT_SENTENCE) == 1
        assert _strip_cap(frame).replace(_IN_FLIGHT_SENTENCE + "\n", "", 1) == before   # one sentence, nothing else
        # The sentence is in the frame (the trailing user row), never in the cached prefix.
        assert _IN_FLIGHT_SENTENCE not in json.dumps(history, default=str)
        child_req = _child_first_request(child)
        assert _IN_FLIGHT_SENTENCE in json.dumps(child_req["messages"][-1], default=str)
        assert _IN_FLIGHT_SENTENCE not in json.dumps(child_req["messages"][:-1], default=str)
        _, parent_next = _run(parent, "and the next thing", completed)
        assert _prefix_digest(child_req) == _prefix_digest(parent_next[0])
    finally:
        child.close()
        parent.close()


def test_turn_tail_busy_parent_fork_frame_is_unchanged():
    """r1 (F78 2a): in the turn tail the final answer is already the last row while the slot is
    still held. Nothing is cut, so the child is not told a turn is hidden."""
    parent = _warm_parent()
    whole = list(parent._session_messages)
    assert whole[-1]["role"] == "assistant" and not whole[-1].get("tool_calls")
    view = ah._busy_fork_parent(parent)
    child = _wake_build(view)
    try:
        assert view._session_messages == whole and view._fork_turn_in_flight is False
        assert child._inherit_mode == "fork"
        frame, _ = fork.fork_run_inputs(child, "verify the canary")
        assert _strip_cap(frame) == _frame_before("verify the canary", child._fork_parent_session_id, getattr(child, "_delegation_id", None))
        assert _IN_FLIGHT_SENTENCE not in frame
    finally:
        child.close()
        parent.close()
