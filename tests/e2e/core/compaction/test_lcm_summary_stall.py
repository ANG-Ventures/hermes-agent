"""A summary the LCM engine's model streams for longer than the idle limit is kept.

Real agent, real LCM store and real HTTP.
"""

from __future__ import annotations

import agent.auxiliary_client as aux
from tests.e2e.core.compaction._helpers import SEEDS, generate_transcript, good_summary
from tests.fakes.fake_llm_provider import Text

IDLE_SECONDS = 2.0


def test_summary_that_streams_past_the_idle_limit_is_kept(make_scenario, provider, monkeypatch, tmp_path):
    _server, dispatch = provider
    monkeypatch.setattr(aux, "_COMPRESSION_TIMEOUT_FLOOR_SECONDS", IDLE_SECONDS)
    monkeypatch.setenv("LCM_FRESH_TAIL_COUNT", "4")
    monkeypatch.setenv("LCM_LEAF_CHUNK_TOKENS", "2000")
    sc = make_scenario("good", extra=f"  context_timeout_seconds: {IDLE_SECONDS}\n")
    config = sc.home / "config.yaml"
    config.write_text(
        config.read_text(encoding="utf-8")
        + "context:\n  engine: lcm\nlcm:\n  fresh_tail_token_budget_enabled: false\n",
        encoding="utf-8",
    )
    text, chunks = good_summary(1), 10
    asked = []

    def answer(_rec):
        asked.append(True)
        return Text(text, chunk_chars=len(text) // chunks + 1, delay_per_chunk=IDLE_SECONDS * 2 / chunks)

    install = sc.install

    def install_with_answer():
        install()
        dispatch.aux = answer

    sc.install = install_with_answer
    for spec in generate_transcript(SEEDS[0], 10, tmp_path / "work", kinds=("tools", "parallel")):
        sc.run_turn(spec)
        if asked:
            break
    engine = sc.agent.context_compressor
    assert type(engine).__name__ == "LCMEngine"
    assert sc.committed_compactions() >= 1
    assert any("SUMMARY-OK" in node.summary for node in engine._dag.get_session_nodes(sc.session_id))
