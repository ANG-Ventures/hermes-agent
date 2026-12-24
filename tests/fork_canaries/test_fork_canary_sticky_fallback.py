"""Fork canary (A05): when a session leaves its fallback, and when it must not.

A session that fell back stays on the warm fallback (``agent/fallback_sticky_store.py`` +
``agent/fallback_wiring.py``, fork-only) until the return gate opens. Four callers sit in files upstream rewrites:

* ``gateway/slash_commands.py::_clear_fallback_for_user_route``: ``/model`` beats the automatic fallback.
* ``agent/turn_overflow.py::_return_to_pinned_route``: a rung that refuses the context hands the turn back to
  the pinned route, unless that route is rate-limited or its relay says it has no capacity.
* ``agent/conversation_compression.py::compress_context`` and
  ``agent/codex_runtime.py::_record_codex_app_server_compaction``: a compaction made both prompt caches cold, so
  the next turn goes back to the primary.

Each test names the edit that turns it red.
"""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from agent import fallback_policy as fp
from agent import fallback_sticky_store as fss
from agent import fallback_wiring as fw
from agent.conversation_compression import compress_context
from agent.transports.codex_app_server_session import TurnResult
from persistence_assembly import open_persistence, profile_scope
from tests.agent.test_codex_app_server_compaction import DummyAgent
from tests.agent.test_compaction_failed_summary_donepath import _build_real_agent
from tests.fixtures.storage_seed import seed_session
from tests.gateway.test_model_switch_reply_first import _drained, _ev, _Harness, _switched, _wait_for
from tests.run_agent.test_same_pool_fallback import (  # noqa: F401  (the two underscore names are autouse fixtures)
    FakeClock, StubPool, _fresh_ceilings, _make_agent, _relay_listener_down, _run,
)
from hermes_state import SessionDB

pytestmark = pytest.mark.usefixtures("no_endpoint_probes")

FALLBACK = ("claude-bpr", "claude-opus-5-5")


def _arm(agent, *, until_ago):
    """A stored episode for ``agent``: its primary failed on quota and the fallback served one minute ago."""
    key, now = fw.key_for(agent), time.time()
    store = fss.default_store()
    fp.arm_sticky(store, key, cls="quota_model", now=now - 120, failing=(key.primary_provider, key.primary_model),
                  fallback=FALLBACK, stated_reset_s=3600, jitter=1.0)
    fp.note_fallback_success(store, key, now - 60, agent.session_id)
    state = store.get(key)
    state.until_epoch = now - until_ago
    store.put(key, state, now)
    assert store.get(key).active
    return key


# ── /model beats the automatic fallback ──────────────────────────────────────


@pytest.fixture
def chat(tmp_path, monkeypatch):
    """A gateway chat whose resident agent runs on a compression child of the session that fell back."""
    h = _Harness(tmp_path, monkeypatch)
    h.db.release.set()
    entry = h.runner.session_store.get_or_create_session(_ev("x").source)
    db = open_persistence(profile_scope(home=tmp_path / "lineage"))
    seed_session(db, "root-sid", "telegram", end_reason="compression")
    seed_session(db, entry.session_id, "telegram", parent_session_id="root-sid")
    agent = SimpleNamespace(
        provider=FALLBACK[0], model=FALLBACK[1], session_id=entry.session_id, _session_db=db, persistence=db,
        _primary_runtime={"provider": "openrouter", "model": "old-model"},
        _provider_fallback_active=False, _fallback_activated=False,
        switch_model=lambda **kw: None, context_compressor=None, reasoning_config=None,
    )
    assert fss.lineage_root_for_agent(agent) == "root-sid"
    h.runner._agent_cache_lock = threading.Lock()
    h.runner._agent_cache = {h.key(): (agent, time.monotonic())}
    yield h, agent
    db.close()


# RED: _clear_fallback_for_user_route: ``closed = _fw.close_episodes_for_user_route(root)`` -> ``closed = 0``, or
# ``root = _fss.lineage_root_for_agent(agent)`` -> ``""`` (then it closes the child id and finds nothing).
@pytest.mark.asyncio
async def test_model_reset_closes_the_fallback_of_the_whole_lineage_and_says_so(chat):
    h, agent = chat
    key = _arm(agent, until_ago=-3600)
    reply = await h.runner._handle_model_command(_ev("/model reset"))
    assert "Fallback cleared; next turn runs on `openrouter/old-model`." in reply
    assert not fss.get(key).active, "the rebuilt agent would resume the fallback the user just left"


# RED: _clear_fallback_for_user_route: ``was_live = _fw.live_fallback_active(agent)`` -> ``was_live = False``.
@pytest.mark.asyncio
async def test_model_reset_reports_a_live_fallback_that_has_no_stored_episode(chat):
    h, agent = chat
    agent._fallback_activated = True
    reply = await h.runner._handle_model_command(_ev("/model reset"))
    assert "Fallback cleared; next turn runs on" in reply


# RED: _clear_fallback_for_user_route: the lineage-root read (nothing, or the wrong session, is closed after delivery).
# This checks that the episode is closed, not that the reply went first. The order is held by
# tests/gateway/test_model_switch_reply_first.py::test_cached_agent_real_sqlite_has_no_write_before_confirmation[fallback].
@pytest.mark.asyncio
async def test_a_typed_model_switch_closes_the_fallback_after_the_reply(chat):
    h, agent = chat
    key = _arm(agent, until_ago=-3600)
    await h.adapter.handle_message(_ev("/model model-A"))
    await _wait_for(lambda: h.sent_with(_switched("model-A")), "the /model confirmation")
    await _drained(h)
    assert not fss.get(key).active


# ── a fallback rung refused the context ──────────────────────────────────────


def _turn_after_the_rung_rejects(agent):
    """The pinned lane drops two connections, claude-dtlr refuses the context; the pinned lane is up again."""
    clock = FakeClock()
    pool = StubPool(clock, conn_errors=2, context_ceiling={("claude-dtlr", "claude-fable-5-2"): 1})
    result, _compress = _run(agent, pool, clock)
    rejected_at = pool.calls.index(("claude-dtlr", "claude-fable-5-2"))
    return result, pool.calls[rejected_at + 1:]


# RED: _return_to_pinned_route: delete the ``if not gate.allowed and gate.reason == "cooldown": return False`` gate.
def test_a_rate_limited_pinned_route_is_not_called_when_a_rung_refuses_the_context():
    agent = _make_agent()
    agent._rate_limited_until = time.monotonic() + 600
    result, after = _turn_after_the_rung_rejects(agent)
    assert result["final_response"] == "served by claude-btpr/claude-fable-5-2", after
    assert ("claude-alr", "claude-fable-5-2") not in after


# RED: _return_to_pinned_route: delete the ``if _primary_capacity_hold(agent): return False`` gate.
def test_a_pinned_route_without_capacity_is_not_called_when_a_rung_refuses_the_context(monkeypatch):
    from agent.fork_ext import relay_capacity

    agent = _make_agent()
    monkeypatch.setattr(relay_capacity, "fetch_json", lambda url, timeout: (
        {"model": "claude-fable-5-2", "eligible_count": 0, "model_eligible": False}
        if "eligibility" in url and ":18818" in url else None))
    result, after = _turn_after_the_rung_rejects(agent)
    assert result["completed"] is True, result.get("error")
    assert ("claude-alr", "claude-fable-5-2") not in after, after


# ── a compaction makes the fallback's cache cold ─────────────────────────────


# RED: compress_context: delete the ``_fb_note_compaction(agent)`` call.
def test_an_in_place_compaction_lets_the_session_return_to_its_primary(tmp_path):
    db = SessionDB(db_path=tmp_path / "state.db")
    db.create_session("sid-1", source="discord")
    agent = _build_real_agent(db, "sid-1")
    try:
        agent.provider = agent._primary_runtime["provider"] = "openrouter"
        agent.compression_in_place = True
        agent.context_compressor._generate_summary = lambda *a, **k: "summary of the older turns"
        _arm(agent, until_ago=30)
        assert not fw.restore_allowed(agent, probe=False).allowed, "precondition: the warm fallback is kept"
        messages = [{"role": r, "content": f"{r} {i} " + "word " * 400}
                    for i in range(30) for r in ("user", "assistant")]
        compressed, _prompt = agent._compress_context(messages, "system prompt", approx_tokens=50_000, force=True)
        assert len(compressed) < len(messages) and agent.session_id == "sid-1", "precondition: compacted in place"
        decision = fw.restore_allowed(agent, probe=False)
        assert (decision.allowed, decision.branch) == (True, "compaction")
    finally:
        agent.close()
        db.close()


# RED: _record_codex_app_server_compaction: delete the ``_fb_note_compaction(agent)`` call.
def test_a_codex_native_compaction_lets_the_session_return_to_its_primary():
    agent = DummyAgent(TurnResult(thread_id="thread-1", turn_id="compact-turn-1"))
    agent._primary_runtime = {"provider": "openai-codex", "model": "gpt-6.1-sol"}
    _arm(agent, until_ago=30)
    assert not fw.restore_allowed(agent, probe=False).allowed, "precondition: the warm fallback is kept"
    compress_context(agent, [{"role": "user", "content": "hi"}], "system", approx_tokens=100_000, task_id="t", force=True)
    assert agent._codex_session.calls == 1
    decision = fw.restore_allowed(agent, probe=False)
    assert (decision.allowed, decision.branch) == (True, "compaction")
