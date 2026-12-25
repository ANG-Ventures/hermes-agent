"""Ask another session (t_ca2719f5): a read-only fork of the target answers, both sessions are told.

Real: the ``ask`` coroutine, session store and state.db, the boomerang parent resolver and child watcher, the
wake delivery and the note row. The child itself is the ``run_child`` seam; the fork's tool fence is driven
through the real fork build and tool round in ``tests/tools/test_session_ask_fork_tools.py``.
"""
from __future__ import annotations

import asyncio
import threading
import time
from types import SimpleNamespace

import pytest
import run_agent  # Bootstrap recovery before the per-test home-I/O guard.

from gateway import kanban_boomerang_wake as ah
from gateway import session_ask as sa
from gateway.config import GatewayConfig, Platform
from gateway.run import GatewayRunner
from gateway.session import SessionSource, SessionStore
from persistence.conversation.messages import NewMessage
from tools.delegate_tool_fork import FORK_TOOL_ALLOWLIST, LiveParentForkRefused
from hermes_cli import kanban_db as kb

ANSWER = "ANSWER: about 40 min, from context, not checked live.\nREAD LIVE: nothing\nFROM CONTEXT: the run plan\nPROPOSALS: none"


class Adapter:
    def __init__(self):
        self.turns, self.refuse, self.fences = [], 0, []

    async def handle_message(self, event):
        if self.refuse:
            self.refuse -= 1
            return
        event._gateway_accepted = True
        self.fences.append(FORK_TOOL_ALLOWLIST.get())   # what a turn started from this delivery would inherit
        self.turns.append((str(event.source.chat_id), event.text))


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "kanban.db"))
    store = SessionStore(sessions_dir=home / "sessions", config=GatewayConfig())
    asker, target = (store.get_or_create_session(SessionSource(
        platform=Platform.DISCORD, chat_id=chat, chat_type="group", user_id="7")) for chat in ("100", "200"))
    messages = store.persistence.messages
    messages.append(target.session_id, NewMessage(role="user", content="start the lab run"))
    messages.append(target.session_id, NewMessage(role="assistant", content="running"))
    adapter = Adapter()
    runner = GatewayRunner.__new__(GatewayRunner)
    runner.config = GatewayConfig()
    runner.adapters = {Platform.DISCORD: adapter}
    runner.session_store = store
    runner._active_profile_name = lambda: "default"
    runner._running_agents = {}
    runner._agent_cache_lock = threading.Lock()
    agent = SimpleNamespace(session_id=target.session_id, provider="p", model="m")
    count = store.persistence.sessions.get(target.session_id).message_count
    runner._agent_cache = {target.session_key: (agent, "sig", count, target.session_id)}
    monkeypatch.setattr("gateway.kanban_watchers_common._wake_downgrade_reason", lambda *a: None)
    calls: list = []

    def child(parent, goal, mode):
        calls.append(SimpleNamespace(parent=parent, goal=goal, mode=mode, allowed=FORK_TOOL_ALLOWLIST.get()))
        return "completed", ANSWER

    monkeypatch.setattr(ah, "run_child", child)
    monkeypatch.setattr(sa, "_LIVE", set())
    return SimpleNamespace(runner=runner, store=store, adapter=adapter, asker=asker, target=target, agent=agent,
                           calls=calls, state=sa.new_state(), mp=monkeypatch)


def _ask(env, question="how long will the lab run take?", settle=True, **kw):
    async def go():
        out = await sa.ask(env.runner, {"asker": env.asker.session_id, "target": env.target.session_id,
                                        "question": question, **kw}, env.state)
        while settle and env.runner.__dict__.get("_background_tasks"):
            await asyncio.gather(*env.runner._background_tasks)
            await asyncio.sleep(0)
        return out
    return asyncio.run(go())


def _tick(env):
    asyncio.run(sa.tick(env.runner, env.state))


def _rows(env):
    return env.store.persistence.messages.read_transcript(env.target.session_id)


def _claim(env, out):
    return env.state.get_claim(out["ask_id"])


def test_answer_goes_to_the_asker_and_a_note_to_the_target(env):
    out = _ask(env)
    [call] = env.calls
    assert call.parent is env.agent and call.mode == "fork" and call.allowed == sa.FORK_TOOLS
    assert ah.CHILD_GOALS[1] in call.goal and out["ask_id"] in call.goal and "how long will the lab run" in call.goal

    [(chat, text)] = env.adapter.turns
    first = text.splitlines()[0]
    assert chat == "100" and ANSWER in text
    assert env.adapter.fences == [None]   # the asker's turn (and its own forks) keep their tools
    assert out["ask_id"] in first and f"target={env.target.session_id}" in first and "kind=fork-answer" in first
    assert "cut=" in first and "cut=unknown" not in first

    note = _rows(env)[-1]
    assert note.role == "user" and note.content.startswith(f"[session ask handled] {out['ask_id']}")
    assert "how long will the lab run take?" in note.content and ANSWER in note.content
    # Without the re-baseline the target's next turn would rebuild its cached agent (rig red arm).
    cached = env.runner._agent_cache[env.target.session_key]
    assert cached[0] is env.agent
    assert cached[2] == env.store.persistence.sessions.get(env.target.session_id).message_count
    assert env.state.handbacks() == {} and _claim(env, out)["outcome"] == "answered"
    n = len(_rows(env))
    _tick(env)
    assert len(env.adapter.turns) == 1 and len(_rows(env)) == n   # delivered once


def _refused(*_a):
    raise LiveParentForkRefused("warm")


@pytest.mark.parametrize("why, arrange", [
    ("fork refused: warm", lambda env: env.mp.setattr(ah, "run_child", _refused)),
    ("no live agent", lambda env: env.runner._agent_cache.clear()),
    ("the fork ended failed", lambda env: env.mp.setattr(ah, "run_child", lambda *a: ("failed", "boom"))),
])
def test_unforkable_target_gets_the_queued_wake_and_the_asker_one_line(env, why, arrange):
    arrange(env)
    before = len(_rows(env))
    out = _ask(env)
    assert [chat for chat, _ in env.adapter.turns] == ["200", "100"]   # the wake first, then "sent"
    wake, told = (text for _, text in env.adapter.turns)
    assert "how long will the lab run take?" in wake and "discord:100" in wake and why in wake
    assert "kind=fallback-queued-wake" in told.splitlines()[0]
    assert why in told.splitlines()[1] and "sent as a queued wake" in told.splitlines()[1]
    assert len(_rows(env)) == before and _claim(env, out)["outcome"] == "fallback"


def test_a_safety_refusal_never_enters_the_target(env):
    env.mp.setattr(ah, "run_child", lambda *a: ("refused", "no"))
    _ask(env)
    [(chat, text)] = env.adapter.turns
    assert chat == "100" and "kind=no-answer" in text.splitlines()[0]


def test_second_ask_of_the_pair_is_refused_with_the_first_id(env):
    release = threading.Event()
    env.mp.setattr(ah, "run_child", lambda *a: (release.wait(10), ("completed", ANSWER))[1])

    async def go():
        params = {"asker": env.asker.session_id, "target": env.target.session_id, "question": "q"}
        # Either may claim first; exactly one wins.
        first, second = sorted(await asyncio.gather(*(sa.ask(env.runner, params, env.state) for _ in range(2))),
                               key=lambda out: "refused" in out)
        back = await sa.ask(env.runner, {**params, "asker": params["target"], "target": params["asker"]}, env.state)
        release.set()
        await asyncio.gather(*env.runner._background_tasks)
        return first, second, back

    first, second, back = asyncio.run(go())
    assert "refused" not in first and second["refused"] == "in_flight" and second["ask_id"] == first["ask_id"]
    assert "refused" not in back   # the other direction is another pair


def test_repeated_idempotency_key_returns_the_first_ask(env):
    one, two = _ask(env, idempotency_key="k"), _ask(env, idempotency_key="k")
    assert two["ask_id"] == one["ask_id"] and two["duplicate"] is True
    assert len(env.calls) == 1 and len(env.adapter.turns) == 1


def test_restart_mid_ask_falls_back_at_the_next_boot_and_never_forks_twice(env):
    forks = []

    def stopped(*_a):
        forks.append(1)
        env.runner._draining = True
        return "interrupted", "shutdown"

    env.mp.setattr(ah, "run_child", stopped)
    out = _ask(env)
    _tick(env)   # a draining gateway leaves it to the next boot
    assert env.adapter.turns == [] and _claim(env, out)["state"] in ah.OPEN_STATES

    env.runner._draining = False
    _tick(env)
    assert [chat for chat, _ in env.adapter.turns] == ["200", "100"] and forks == [1]
    assert "the gateway restarted during the ask" in env.adapter.turns[1][1]


def test_note_waits_for_the_target_to_be_between_turns_then_lands_once(env):
    env.mp.setattr(ah, "_live_agent", lambda r, k, real=ah._live_agent: (real(r, k)[0], env.busy))
    env.busy = False
    env.mp.setattr(ah, "run_child", lambda *a: (setattr(env, "busy", True), ("completed", ANSWER))[1])
    before = len(_rows(env))
    out = _ask(env)
    assert [chat for chat, _ in env.adapter.turns] == ["100"] and len(_rows(env)) == before
    _tick(env)
    assert len(_rows(env)) == before
    env.busy = False
    _tick(env)
    _tick(env)
    assert len(_rows(env)) == before + 1 and env.state.handbacks() == {}

    # A target that is never between turns gets it as a queued turn after the bound.
    env.state.put_handback("ask-late", {"claim_key": out["ask_id"], "parts": ["note"], "note_text": "late note",
                                        "created_at": time.time() - sa.NOTE_WAIT_S - 1,
                                        "target_key": env.target.session_key, "asker_key": env.asker.session_key})
    env.busy = True
    _tick(env)
    assert env.adapter.turns[-1] == ("200", "late note") and env.state.handbacks() == {}


def test_refused_answer_turn_is_retried_until_admitted(env):
    env.adapter.refuse = 1
    env.mp.setattr(ah, "retry_delay", lambda n: 0.0)
    _ask(env)
    assert env.adapter.turns == []
    _tick(env)
    _tick(env)
    assert [chat for chat, _ in env.adapter.turns] == ["100"] and env.state.handbacks() == {}


def test_asker_is_told_at_once_when_the_fallback_wake_is_refused(env):
    env.runner._agent_cache.clear()
    env.adapter.refuse = 1   # the target's queue takes nothing yet
    env.mp.setattr(ah, "retry_delay", lambda n: 0.0)
    _ask(env)
    [(chat, text)] = env.adapter.turns
    assert chat == "100" and "not accepted yet" in text
    _tick(env)
    assert [chat for chat, _ in env.adapter.turns] == ["100", "200"] and env.state.handbacks() == {}


def test_timeout_cancels_the_fork_and_falls_back(env):
    release = threading.Event()
    env.mp.setattr(sa, "MAX_SECONDS", 0.0)
    env.mp.setattr(ah, "run_child", lambda *a: (release.wait(10), ("interrupted", "stopped"))[1])
    env.mp.setattr(ah, "cancel_child", lambda entry: release.set())
    _ask(env)
    assert release.is_set() and "was cancelled; sent as a queued wake" in env.adapter.turns[1][1]


@pytest.mark.parametrize("named", [True, False])
def test_one_card_comment_and_only_on_a_card_the_question_names(env, named):
    kb.init_db()
    with kb.connect() as conn:
        tid = kb.create_task(conn, title="lab run", assignee="x")
    block = f"<<<CARD-COMMENT {tid}>>>\nestimate 40 min\n<<<END-COMMENT>>>\n"
    env.mp.setattr(ah, "run_child", lambda *a: ("completed", ANSWER + "\n" + block + block))
    _ask(env, question=f"status of {tid}?" if named else "status?")
    with kb.connect() as conn:
        comments = [c for c in kb.list_comments(conn, tid) if "estimate 40 min" in c.body]
    text = env.adapter.turns[0][1]
    assert "CARD-COMMENT" not in text
    if named:
        [comment] = comments
        assert comment.author == ah.AUTHOR and f"posted on {tid} (1 more dropped" in text
    else:
        assert comments == [] and f"the question does not name {tid}" in text


@pytest.mark.parametrize("params, kind", [
    ({"asker": "nobody"}, "no_asker"), ({"target": "nobody"}, "no_target"), ({"question": " "}, "usage"),
    ({"question": "x" * (sa.QUESTION_MAX + 1)}, "usage"),
])
def test_bad_ask_is_refused_with_nothing_sent(env, params, kind):
    assert _ask(env, **params)["refused"] == kind
    assert env.adapter.turns == [] and env.calls == []


def test_capped_lane_refuses(env):
    env.mp.setattr("gateway.kanban_watchers_common._wake_downgrade_reason", lambda *a: "lane capped")
    assert _ask(env)["refused"] == "gate" and env.calls == []


@pytest.mark.parametrize("value, on", [(None, True), (True, True), (False, False), ("off", False)])
def test_switch_is_read_on_each_call(env, value, on):
    env.mp.setattr("agent.subagents.config._load_config",
                   lambda: {} if value is None else {"boomerang": {"ask_session": value}})
    assert sa.enabled() is on


def test_idle_delivery_loop_does_not_keep_the_gateway_awake(env):
    async def go():
        sa.verb(env.runner, asyncio.get_running_loop())
        await asyncio.sleep(0)
        [task] = env.runner._background_tasks
        live = env.runner._scale_to_zero_has_live_background_work()
        task.cancel()
        return live

    assert asyncio.run(go()) is False


def test_fork_tools_hold_no_verb_that_changes_anything():
    bad = ("write", "patch", "terminal", "execute", "send", "comment", "complete", "block", "create", "manage",
           "tool_call", "delegate", "navigate", "click", "attach_url", "call_service", "doctor")
    assert not [t for t in sa.FORK_TOOLS if any(b in t for b in bad)]
