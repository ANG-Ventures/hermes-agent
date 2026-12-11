"""The fresh tail may drop below the fresh_tail_count floor when the tail alone is over threshold.

With large tool results, 32 recent messages can by themselves exceed
``threshold_tokens``. Before this change the tail was floored at
``fresh_tail_count`` regardless, so compaction freed nothing ("insufficient
progress") and the turn grew until the provider refused it (t_f90db912, arm c60).
"""
from __future__ import annotations

import json
import textwrap
from pathlib import Path

from plugins.context_engine.lcm.config import LCMConfig
from plugins.context_engine.lcm import engine as _engine_mod
from plugins.context_engine.lcm.engine import LCMEngine
from plugins.context_engine.lcm.tokens import count_messages_tokens

_tail_pressure_tokens = getattr(_engine_mod, "_tail_pressure_tokens", count_messages_tokens)

# getattr: on a tree without the shrink the tests fail on behaviour, not at import.
_FRESH_TAIL_SHRINK_MIN_MESSAGES = getattr(_engine_mod, "_FRESH_TAIL_SHRINK_MIN_MESSAGES", 4)


def _engine(tmp_path: Path, *, shrink: bool = True) -> LCMEngine:
    cfg = LCMConfig()
    cfg.fresh_tail_count = 32
    cfg.leaf_chunk_tokens = 200
    cfg.fresh_tail_shrink_over_threshold = shrink
    eng = LCMEngine(config=cfg, hermes_home=str(tmp_path))
    eng.update_model(model="test-model", context_length=200_000)
    return eng


def _round(i: int, chars: int, calls: int = 1) -> list[dict]:
    ids = [f"call_{i}_{k}" for k in range(calls)]
    assistant = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": cid,
                "type": "function",
                "function": {"name": "read_file", "arguments": json.dumps({"path": f"f{i}_{k}"})},
            }
            for k, cid in enumerate(ids)
        ],
    }
    results = [
        {"role": "tool", "tool_call_id": cid, "content": f"r{i}_{k} " + ("lorem ipsum " * (chars // 12))}
        for k, cid in enumerate(ids)
    ]
    return [assistant] + results


def _session(rounds: int, chars: int, calls: int = 1) -> list[dict]:
    msgs = [
        {"role": "system", "content": "system prompt"},
        {"role": "user", "content": "READMORE: read the next batch of files."},
    ]
    for i in range(rounds):
        msgs.extend(_round(i, chars, calls))
    return msgs


def _assert_tool_pairs_intact(msgs: list[dict]) -> None:
    open_ids: set[str] = set()
    for m in msgs:
        if m.get("role") == "assistant":
            open_ids |= {tc["id"] for tc in (m.get("tool_calls") or [])}
        if m.get("role") == "tool":
            assert m["tool_call_id"] in open_ids, f"orphan tool result {m['tool_call_id']}"


def test_large_tail_over_threshold_now_compacts(tmp_path: Path) -> None:
    eng = _engine(tmp_path)
    threshold = eng.threshold_tokens
    msgs = _session(rounds=60, chars=40_000)  # ~10K tokens per tool result
    assert count_messages_tokens(msgs[-32:]) > threshold  # the 32-message floor alone is over

    k = eng._dynamic_fresh_tail_count(msgs)
    assert _FRESH_TAIL_SHRINK_MIN_MESSAGES <= k < 32

    eng.on_session_start("shrink_over_threshold")
    out = eng.compress(msgs)
    assert eng._last_compression_status == "compacted"
    assert eng._last_fresh_tail_count == k
    assert count_messages_tokens(out) < threshold, "compaction must get the request under threshold"
    _assert_tool_pairs_intact(out)
    # The newest message (the open tool round's result) is still verbatim.
    assert out[-1]["content"] == msgs[-1]["content"]


def test_request_overhead_counts_toward_the_tail(tmp_path: Path) -> None:
    # The request also carries the system prompt and tool schemas: the part of the
    # caller's request estimate that is not in ``messages`` counts toward the tail.
    eng = _engine(tmp_path)
    threshold = eng.threshold_tokens
    msgs = _session(rounds=60, chars=12_000)
    tail_tokens = _tail_pressure_tokens(msgs[-32:])
    assert tail_tokens < threshold
    whole = _tail_pressure_tokens(msgs)
    assert eng._dynamic_fresh_tail_count(msgs) >= 32  # no request estimate: unchanged
    over = whole + (threshold - tail_tokens) + 5_000
    k = eng._dynamic_fresh_tail_count(msgs, observed_tokens=over)
    assert _FRESH_TAIL_SHRINK_MIN_MESSAGES <= k < 32
    small = whole + 1_000  # little overhead: still fits
    assert eng._dynamic_fresh_tail_count(msgs, observed_tokens=small) >= 32


def test_host_pricing_decides_when_it_is_higher(tmp_path: Path) -> None:
    # Arm c60 at 300K: LCM priced the 32-message tail at ~167K (under 195K) but the
    # host's rough estimate, which its preflight gate compares, was over it; the
    # compaction was judged "insufficient progress" and preflight stopped for the turn.
    from agent.model_metadata import estimate_messages_tokens_rough

    eng = _engine(tmp_path)
    threshold = eng.threshold_tokens
    msgs = _session(rounds=60, chars=16_000)
    assert count_messages_tokens(msgs[-32:]) < threshold < estimate_messages_tokens_rough(msgs[-32:])
    assert eng._dynamic_fresh_tail_count(msgs) < 32


def test_tail_that_is_nearly_the_whole_request_is_shrunk(tmp_path: Path) -> None:
    # t_9704b1f2, arm e150 at 725K: the request was over threshold (480,253 vs 471,250) but
    # the 32-message tail plus the request overhead fit under it by 554 tokens, so the tail
    # was kept whole. Compacting the 3 rows outside it could not cut the request by the
    # host's 5% progress margin: the compaction was a no-op, preflight stopped for the
    # turn and the next requests grew until the provider refused one.
    eng = _engine(tmp_path)
    threshold = eng.threshold_tokens
    msgs = _session(rounds=16, chars=int(threshold * 0.8 * 3 / 16))  # tail just under threshold
    tail_tokens = _tail_pressure_tokens(msgs[-32:])
    whole = _tail_pressure_tokens(msgs)
    observed = threshold + 1  # over threshold; the rest is system prompt and tool schemas
    assert tail_tokens < threshold and whole <= observed
    overhead = observed - whole
    assert tail_tokens + overhead <= threshold  # "fits" by the PR 882 rule
    assert tail_tokens + overhead >= 0.95 * observed  # yet no compaction can cut 5%

    k = eng._dynamic_fresh_tail_count(msgs, observed_tokens=observed)
    assert _FRESH_TAIL_SHRINK_MIN_MESSAGES <= k < 32
    _assert_tool_pairs_intact(msgs[len(msgs) - k:])

    eng.on_session_start("futile_tail")
    out = eng.compress(msgs, current_tokens=observed)
    assert eng._last_compression_status == "compacted"
    assert _tail_pressure_tokens(out) + overhead < 0.95 * observed, "the compaction must make progress"
    assert out[-1]["content"] == msgs[-1]["content"]

    # Same tail, request under threshold (no pressure): unchanged.
    assert eng._dynamic_fresh_tail_count(msgs, observed_tokens=threshold - 1) >= 32


def test_tail_that_fits_is_untouched(tmp_path: Path) -> None:
    on = _engine(tmp_path / "on")
    off = _engine(tmp_path / "off", shrink=False)
    msgs = _session(rounds=60, chars=4_000)  # ~1K tokens per result: 32-tail far under threshold
    assert count_messages_tokens(msgs[-32:]) < on.threshold_tokens
    assert on._dynamic_fresh_tail_count(msgs) == off._dynamic_fresh_tail_count(msgs)
    assert on._dynamic_fresh_tail_count(msgs) >= 32


def test_switch_off_keeps_the_floor(tmp_path: Path) -> None:
    off = _engine(tmp_path, shrink=False)
    msgs = _session(rounds=60, chars=40_000)
    assert off._dynamic_fresh_tail_count(msgs) == 32


def test_tool_call_and_result_stay_together(tmp_path: Path) -> None:
    eng = _engine(tmp_path)
    # Rounds of 3 parallel calls: the hard minimum of 4 messages would start on a
    # tool result; the tail must retreat to the assistant that opened the round.
    msgs = _session(rounds=20, chars=40_000, calls=3)
    k = eng._dynamic_fresh_tail_count(msgs)
    assert k < 32
    tail = msgs[len(msgs) - k:]
    assert tail[0]["role"] == "assistant" and tail[0].get("tool_calls")
    _assert_tool_pairs_intact(tail)
    assert len(tail) >= _FRESH_TAIL_SHRINK_MIN_MESSAGES


def test_config_key_and_env_switch(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("LCM_FRESH_TAIL_SHRINK_OVER_THRESHOLD", raising=False)
    assert LCMConfig.from_env().fresh_tail_shrink_over_threshold is True
    (tmp_path / "config.yaml").write_text(
        textwrap.dedent(
            """
            lcm:
              fresh_tail_shrink_over_threshold: false
            """
        ),
        encoding="utf-8",
    )
    cfg = LCMConfig.from_env()
    assert cfg.fresh_tail_shrink_over_threshold is False
    assert "fresh_tail_shrink_over_threshold" not in cfg.ignored_config_yaml_lcm_keys
    monkeypatch.setenv("LCM_FRESH_TAIL_SHRINK_OVER_THRESHOLD", "1")
    assert LCMConfig.from_env().fresh_tail_shrink_over_threshold is True
