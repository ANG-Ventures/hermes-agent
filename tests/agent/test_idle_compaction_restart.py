"""The idle-compaction growth guard survives a rebuilt agent.

``_should_idle_compact`` raises its floor by what the last pass produced. That figure lived only on the
in-memory compressor, so after a gateway restart (or an agent-cache eviction) the guard fell back to the bare
floor and the next idle resume re-ran a pass over a transcript that had not grown: no reduction, a rewritten
history and a cold prompt cache.

Every arm uses the engine the production config selects (``context.engine`` -> ``init_agent`` -> the real
loader), a real ``state.db`` and the real ``_compress_context``. Only the summary model's transport is faked.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent.turn_context_compaction import idle_compaction_admission
from tests.fixtures.storage_seed import seed_session
from tests.gateway.fixtures.storage_handles import close_storage_handles, storage_handle  # noqa: F401

SID = "IDLE_RESTART"
SYSTEM = "You are testing idle compaction."
IDLE_GAP = 4747.0
ENGINES = {"lcm": "LCMEngine", "compressor": "ContextCompressor"}


@pytest.fixture(params=sorted(ENGINES))
def engine_name(request):
    return request.param


@pytest.fixture()
def home(tmp_path, monkeypatch, engine_name):
    import agent.auxiliary_client as aux

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setenv("LCM_FRESH_TAIL_COUNT", "8")
    monkeypatch.setenv("LCM_LEAF_CHUNK_TOKENS", "2000")
    (tmp_path / "config.yaml").write_text(
        "model:\n  context_length: 200000\n"
        f"context:\n  engine: {engine_name}\n"
        "compression:\n  enabled: true\n  in_place: true\n  threshold: 0.5\n  target_ratio: 0.2\n"
        "  protect_last_n: 8\n  tail_mode: legacy\n  idle_compact_after_seconds: 3600\n", encoding="utf-8")

    def transport(**_kwargs):
        return SimpleNamespace(
            model="summary", choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(
                content="Compacted earlier turns: kept the key facts.", tool_calls=None))],
            usage=SimpleNamespace(prompt_tokens=1000, completion_tokens=100, total_tokens=1100))

    monkeypatch.setattr(aux, "_call_llm_impl", transport)
    return tmp_path


def _build(home, engine_name, *, model="test/model", provider=None):
    """An agent for the session as a fresh gateway process builds one: its own store handle and engine."""
    from run_agent import AIAgent

    agent = AIAgent(
        api_key="test-key", base_url="https://openrouter.ai/api/v1", model=model, provider=provider,
        quiet_mode=True, persistence=storage_handle(home), session_id=SID, platform="discord",
        skip_context_files=True, skip_memory=True)
    agent._blackbox_compaction = {"idle_compaction_fired": False}
    assert type(agent.context_compressor).__name__ == ENGINES[engine_name]
    return agent


def _transcript(turns=20):
    blob = "context payload sentence number " * 500  # ~4k tokens a row
    return [{"role": role, "content": f"{role} turn {i} {blob}"}
            for i in range(turns) for role in ("user", "assistant")]


def _compact(agent, messages):
    from agent.model_metadata import estimate_request_tokens_rough

    before = estimate_request_tokens_rough(messages, system_prompt=SYSTEM, tools=agent.tools or None)
    compacted, _ = agent._compress_context(messages, SYSTEM, approx_tokens=before, trigger="idle",
                                           trigger_reason="idle_resume")
    produced = agent.context_compressor.last_compression_rough_tokens
    floor = int(agent.context_compressor.threshold_tokens * 0.2)
    assert len(compacted) < len(messages), "premise: the first pass really compacted"
    assert floor < produced < before, "premise: a real pass ends above the bare floor"
    return compacted, produced


def _grown(messages):
    return messages + [{"role": "user", "content": "a little more " * 400},
                       {"role": "assistant", "content": "noted " * 400}]


def _restart(agent, messages):
    """What gateway shutdown does to a cached agent."""
    agent.shutdown_memory_provider(messages)
    agent.close()


def _evict(agent, _messages):
    """What an agent-cache eviction does: the process, and the session, live on."""
    agent.release_clients()


@pytest.fixture()
def compacted(home, engine_name):
    """(agent, transcript, produced size) right after one real pass on a stored session."""
    seed_session(storage_handle(home), SID, "discord")
    agent = _build(home, engine_name)
    messages, produced = _compact(agent, _transcript())
    return agent, messages, produced


@pytest.mark.parametrize("drop", [_restart, _evict])
def test_rebuilt_agent_does_not_recompact_a_session_that_barely_grew(compacted, home, engine_name, drop):
    agent, messages, produced = compacted
    drop(agent, messages)

    rebuilt = _build(home, engine_name)

    assert rebuilt.context_compressor is not agent.context_compressor
    admitted = idle_compaction_admission(rebuilt, _grown(messages), SYSTEM, IDLE_GAP)
    assert admitted is None, f"re-admitted after a pass that produced {produced}: {admitted}"


def test_rebuilt_agent_still_compacts_once_a_floor_of_new_content_arrived(compacted, home, engine_name):
    """The seeded figure delays the next pass; it never turns idle compaction off."""
    agent, messages, produced = compacted
    _restart(agent, messages)

    rebuilt = _build(home, engine_name)

    admitted = idle_compaction_admission(rebuilt, messages + _transcript(turns=6), SYSTEM, IDLE_GAP)
    assert admitted is not None and admitted.last_compaction_tokens == produced


def test_written_figure_is_the_one_the_next_agent_reads(compacted, home, engine_name):
    agent, messages, produced = compacted
    _restart(agent, messages)

    assert _build(home, engine_name).context_compressor.last_compression_rough_tokens == produced


@pytest.mark.parametrize("route", [{"model": "other/model"}, {"provider": "openrouter"}])
def test_agent_rebuilt_on_another_route_starts_without_the_figure(compacted, home, engine_name, route):
    agent, messages, _ = compacted
    _restart(agent, messages)

    assert _build(home, engine_name, **route).context_compressor.last_compression_rough_tokens == 0


def test_switch_after_the_rebuild_drops_the_seeded_figure(compacted, home, engine_name):
    agent, messages, produced = compacted
    _restart(agent, messages)
    engine = _build(home, engine_name).context_compressor
    assert engine.last_compression_rough_tokens == produced

    engine.update_model("other/model", 100_000)

    assert engine.last_compression_rough_tokens == 0


def test_new_session_on_the_same_agent_does_not_inherit_the_figure(compacted, home, engine_name):
    engine = compacted[0].context_compressor

    engine.on_session_reset()

    assert engine.last_compression_rough_tokens == 0


@pytest.mark.parametrize("stored", [
    None, "138466", 138_466, {}, {"tokens": 138_466},
    {"tokens": "138466", "provider": "", "model": "test/model"},
    {"tokens": True, "provider": "", "model": "test/model"},
    {"tokens": -5, "provider": "", "model": "test/model"},
])
def test_malformed_row_leaves_the_old_behaviour(compacted, home, engine_name, stored):
    from persistence.workers.vocabulary import LAST_COMPACTION_SIZE_MODEL_CONFIG_KEY

    agent, messages, _ = compacted
    _restart(agent, messages)
    storage_handle(home).sessions.patch_model_config(SID, {LAST_COMPACTION_SIZE_MODEL_CONFIG_KEY: stored})

    rebuilt = _build(home, engine_name)

    assert rebuilt.context_compressor.last_compression_rough_tokens == 0
    assert idle_compaction_admission(rebuilt, _grown(messages), SYSTEM, IDLE_GAP) is not None


def test_store_failures_reach_neither_the_pass_nor_the_rebuild(home, engine_name, monkeypatch):
    from agent.context_engine import ContextEngine

    def broken(*_args):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(ContextEngine, "_session_row_verb", lambda self, method: broken)
    seed_session(storage_handle(home), SID, "discord")
    agent = _build(home, engine_name)
    messages, _ = _compact(agent, _transcript())
    _restart(agent, messages)

    rebuilt = _build(home, engine_name)

    assert rebuilt.context_compressor.last_compression_rough_tokens == 0
    assert idle_compaction_admission(rebuilt, _grown(messages), SYSTEM, IDLE_GAP) is not None


@pytest.mark.parametrize("engine_name", ["lcm"])
def test_a_pass_that_folds_nothing_still_moves_the_baseline(compacted, home, engine_name):
    """The incident's own pass, unpatched: LCM commits N -> N rows. Its size is what the transcript cannot get below."""
    agent, messages, produced = compacted
    _restart(agent, messages)
    agent = _build(home, engine_name)

    after, _ = agent._compress_context(messages, SYSTEM, approx_tokens=produced, trigger="idle")

    size = agent.context_compressor.last_compression_rough_tokens
    assert len(after) == len(messages), "premise: nothing was folded"
    assert size not in (0, produced), "premise: the pass was committed, not rejected"
    _restart(agent, after)
    assert _build(home, engine_name).context_compressor.last_compression_rough_tokens == size


def test_cache_edge_growth_guard_reads_the_restored_figure(compacted, home, engine_name):
    """The figure's second reader: a rebuilt agent's cache-edge compaction waits for growth too."""
    from agent.prompt_cache_lifecycle import edge

    agent, messages, produced = compacted
    _restart(agent, messages)
    rebuilt = _build(home, engine_name)
    rebuilt._session_messages = messages

    assert edge._compaction_baseline(rebuilt) == produced
    assert not edge._grew_enough(rebuilt)
