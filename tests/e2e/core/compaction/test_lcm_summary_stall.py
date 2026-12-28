"""The LCM engine's summary call follows the host's stall fallback, and the session's model is the last hop.

Real agent, real LCM store and real HTTP; the ``model`` field of each summary request says which route it took.
"""

from __future__ import annotations

import pytest

from tests.e2e.core.compaction._helpers import MODEL_ID, SEEDS, good_summary, generate_transcript
from tests.fakes.fake_llm_provider import Hang, Text

PRIMARY, BACKUP, BACKUP_2 = "primary-summarizer", "backup-summarizer", "backup-summarizer-2"
IDLE_SECONDS = 2.0


@pytest.fixture
def lcm_scenario(make_scenario, provider, monkeypatch):
    """``make(answers, chain)``: an LCM session whose summary requests are answered per model."""
    import agent.auxiliary_client as aux

    server, dispatch = provider
    monkeypatch.setattr(aux, "_COMPRESSION_TIMEOUT_FLOOR_SECONDS", IDLE_SECONDS)
    monkeypatch.setenv("LCM_FRESH_TAIL_COUNT", "4")
    monkeypatch.setenv("LCM_LEAF_CHUNK_TOKENS", "2000")

    def make(answers, chain=(BACKUP,)):
        sc = make_scenario("good", extra=f"  context_timeout_seconds: {IDLE_SECONDS}\n")
        config = sc.home / "config.yaml"
        route = f"provider: custom, base_url: '{server.base_url}', api_key: sk-fake-e2e, timeout: {IDLE_SECONDS}"
        config.write_text(
            config.read_text(encoding="utf-8")
            + "  compression:\n"
            + f"    provider: custom\n    model: {PRIMARY}\n    base_url: {server.base_url}\n"
            + f"    api_key: sk-fake-e2e\n    timeout: {IDLE_SECONDS}\n    fallback_chain:\n"
            + "".join(f"      - {{{route}, model: {name}}}\n" for name in chain)
            + "context:\n  engine: lcm\nlcm:\n  fresh_tail_token_budget_enabled: false\n",
            encoding="utf-8",
        )
        asked: list[str] = []

        def answer(rec):
            asked.append(rec["body"]["model"])
            return answers[rec["body"]["model"]]

        install = sc.install

        def install_with_answers():
            install()
            dispatch.aux = answer

        sc.install = install_with_answers
        return sc, asked

    return make


def _until_compacted(sc, asked, workdir):
    """Run seeded turns until one asks for a summary; the models it asked, in order."""
    for spec in generate_transcript(SEEDS[0], 10, workdir, kinds=("tools", "parallel")):
        sc.run_turn(spec)
        if asked:
            assert type(sc.agent.context_compressor).__name__ == "LCMEngine"
            return list(asked)
    raise AssertionError("the session never crossed the compaction trigger")


def _summaries(sc):
    return [node.summary for node in sc.agent.context_compressor._dag.get_session_nodes(sc.session_id)]


GOOD = Text(good_summary(1), chunk_chars=64)
REFUSED = Text("", finish_reason="content_filter")


def test_stalled_primary_is_retried_on_the_fallback_route_and_commits(lcm_scenario, tmp_path):
    sc, asked = lcm_scenario({PRIMARY: Hang(60), BACKUP: GOOD})
    models = _until_compacted(sc, asked, tmp_path / "work")
    assert models[:2] == [PRIMARY, BACKUP]
    assert PRIMARY not in models[1:], "the retry went back to the route that stalled"
    assert sc.committed_compactions() >= 1
    assert any("SUMMARY-OK" in text for text in _summaries(sc))


def test_every_stalled_route_is_left_before_the_session_model_answers(lcm_scenario, tmp_path):
    sc, asked = lcm_scenario({PRIMARY: Hang(60), BACKUP: Hang(60), BACKUP_2: Hang(60), MODEL_ID: GOOD},
                             chain=(BACKUP, BACKUP_2))
    models = _until_compacted(sc, asked, tmp_path / "work")
    assert models[:4] == [PRIMARY, BACKUP, BACKUP_2, MODEL_ID]
    assert sc.committed_compactions() >= 1


def test_retry_that_is_refused_does_not_go_back_to_a_stalled_route(lcm_scenario, tmp_path):
    sc, asked = lcm_scenario({PRIMARY: Hang(60), BACKUP: Hang(60), BACKUP_2: REFUSED, MODEL_ID: GOOD},
                             chain=(BACKUP, BACKUP_2))
    models = _until_compacted(sc, asked, tmp_path / "work")
    assert models[:4] == [PRIMARY, BACKUP, BACKUP_2, MODEL_ID]
    assert sc.committed_compactions() >= 1


def test_manual_compaction_between_turns_reaches_the_session_model(lcm_scenario, tmp_path):
    sc, asked = lcm_scenario({PRIMARY: Hang(60), MODEL_ID: GOOD}, chain=())
    [spec] = generate_transcript(SEEDS[0], 1, tmp_path / "work", kinds=("tools",))
    sc.run_turn(spec)
    assert asked == [], "the session compacted before the manual request"
    result, _prompt = sc.agent._compress_context(sc.history, sc.base_system, force=True, trigger="manual")
    assert asked[:2] == [PRIMARY, MODEL_ID]
    assert len(result) < len(sc.history)


def test_session_model_summarizes_what_the_summary_routes_refuse(lcm_scenario, tmp_path):
    sc, asked = lcm_scenario({PRIMARY: REFUSED, BACKUP: REFUSED, MODEL_ID: GOOD})
    models = _until_compacted(sc, asked, tmp_path / "work")
    assert models[:3] == [PRIMARY, BACKUP, MODEL_ID]
    assert sc.committed_compactions() >= 1
    assert any("SUMMARY-OK" in text for text in _summaries(sc))


def test_summary_that_streams_past_the_idle_limit_is_kept(lcm_scenario, tmp_path):
    text = good_summary(1)
    chunks = 10
    slow = Text(text, chunk_chars=len(text) // chunks + 1, delay_per_chunk=IDLE_SECONDS * 2 / chunks)
    sc, asked = lcm_scenario({PRIMARY: slow})
    assert set(_until_compacted(sc, asked, tmp_path / "work")) == {PRIMARY}
    assert sc.committed_compactions() >= 1
