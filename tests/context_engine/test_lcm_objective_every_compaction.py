"""The turn's user request is carried as the preserved objective on EVERY compaction of a tool turn.

Measured on t_fd22802c (arm c60, 300K window): in a 200-read tool turn the request was carried
in 1 of 18 compactions. The first compaction wrapped it in the objective scaffold; the next one
reached that scaffold first and carried nothing; the one after promoted the role=user summary
message as the "objective". From then on the model worked from summaries with no copy of the
request (t_4fe02f89).
"""
from __future__ import annotations

import json
from pathlib import Path

from plugins.context_engine.lcm.config import LCMConfig
from plugins.context_engine.lcm.engine import LCMEngine
from plugins.context_engine.lcm.reconcile import _PRESERVED_OBJECTIVE_CONTEXT_PREFIX
from plugins.context_engine.lcm.tokens import count_messages_tokens

REQUEST = "READMORE: read the next batch of files."


def _engine(tmp_path: Path) -> LCMEngine:
    cfg = LCMConfig()
    cfg.fresh_tail_count = 32
    cfg.leaf_chunk_tokens = 200
    eng = LCMEngine(config=cfg, hermes_home=str(tmp_path))
    eng.update_model(model="test-model", context_length=200_000)
    return eng


def _round(i: int, chars: int) -> list[dict]:
    cid = f"call_{i}"
    return [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": cid, "type": "function",
                 "function": {"name": "read_file", "arguments": json.dumps({"path": f"f{i}"})}}
            ],
        },
        {"role": "tool", "tool_call_id": cid, "content": f"r{i} " + ("lorem ipsum " * (chars // 12))},
    ]


def _text(m: dict) -> str:
    c = m.get("content")
    return c if isinstance(c, str) else json.dumps(c)


def _objectives(out: list[dict]) -> list[str]:
    """Bodies of every preserved-objective part in the active context."""
    found = []
    for m in out:
        for part in _text(m).split("\n\n---\n\n"):
            if part.lstrip().startswith(_PRESERVED_OBJECTIVE_CONTEXT_PREFIX):
                found.append(part.split("\n", 1)[1] if "\n" in part else "")
    return found


def _run_turn(tmp_path: Path, *, rounds_between: int, compactions: int, chars: int) -> list[list[dict]]:
    eng = _engine(tmp_path)
    eng.on_session_start("objective_every_compaction")
    msgs = [{"role": "system", "content": "system prompt"}, {"role": "user", "content": REQUEST}]
    n = 0
    outs = []
    while len(outs) < compactions:
        for _ in range(rounds_between):
            msgs.extend(_round(n, chars))
            n += 1
        out = eng.compress(msgs)
        if eng._last_compression_status != "compacted":
            continue
        outs.append(out)
        msgs = [dict(m) for m in out]
        for m in msgs:
            m.pop("_src_idx", None)
    return outs


def test_request_is_the_objective_after_every_compaction(tmp_path: Path) -> None:
    # Big reads: the 32-message tail alone is over threshold, so the tail shrinks and the
    # request is never a raw tail row (the c60 shape).
    outs = _run_turn(tmp_path, rounds_between=6, compactions=8, chars=40_000)
    for i, out in enumerate(outs):
        raw_user = [m for m in out if m.get("role") == "user" and _text(m) == REQUEST]
        objectives = _objectives(out)
        assert raw_user or objectives == [REQUEST], (
            f"compaction {i + 1}: request missing (objectives={[o[:60] for o in objectives]})"
        )


def test_objective_is_never_a_summary(tmp_path: Path) -> None:
    outs = _run_turn(tmp_path, rounds_between=6, compactions=8, chars=40_000)
    for i, out in enumerate(outs):
        for body in _objectives(out):
            assert "Summary (d" not in body and _PRESERVED_OBJECTIVE_CONTEXT_PREFIX not in body, (
                f"compaction {i + 1}: a summary/scaffold was promoted as the objective"
            )


def test_a_new_user_turn_replaces_the_objective(tmp_path: Path) -> None:
    eng = _engine(tmp_path)
    eng.on_session_start("objective_new_turn")
    msgs = [{"role": "system", "content": "system prompt"}, {"role": "user", "content": REQUEST}]
    for i in range(12):
        msgs.extend(_round(i, 40_000))
    out = [dict(m) for m in eng.compress(msgs)]
    assert _objectives(out) == [REQUEST]
    for m in out:
        m.pop("_src_idx", None)
    second = "SECOND: now summarise what you read."
    out.append({"role": "assistant", "content": "done"})
    out.append({"role": "user", "content": second})
    for i in range(100, 112):
        out.extend(_round(i, 40_000))
    out2 = eng.compress(out)
    assert eng._last_compression_status == "compacted"
    assert _objectives(out2) == [second]
    assert count_messages_tokens(out2) < count_messages_tokens(out)
