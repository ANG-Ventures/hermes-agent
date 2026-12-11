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
# Bound the grow-and-compress loops: a regression that stops compaction fails, never hangs.
_MAX_ATTEMPTS_PER_COMPACTION = 4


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
    status = None
    for _attempt in range(compactions * _MAX_ATTEMPTS_PER_COMPACTION):
        if len(outs) >= compactions:
            break
        for _ in range(rounds_between):
            msgs.extend(_round(n, chars))
            n += 1
        out = eng.compress(msgs)
        status = eng._last_compression_status
        if status != "compacted":
            continue
        outs.append(out)
        msgs = [dict(m) for m in out]
        for m in msgs:
            m.pop("_src_idx", None)
    assert len(outs) == compactions, f"{len(outs)}/{compactions} compactions; last status {status!r}"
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


# --- Operator round 2 (Prism f25681bc7d4f, d70eccd0612a, 9dc708faefbe) ---------------------------

_B64 = "iVBORw0KGgo" + ("QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVo0123456789" * 400)
PAYLOAD_REQUEST = f"READMORE with screenshot: data:image/png;base64,{_B64} then read the files."
PART_REQUEST = [
    {"type": "text", "text": "READMORE with image part: read the next batch."},
    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{_B64}"}},
]


def _run(tmp_path: Path, request, *, compactions: int = 4, rotate: bool = False) -> list[list[dict]]:
    eng = _engine(tmp_path)
    sid = "objective_payload"
    eng.on_session_start(sid)
    msgs = [{"role": "system", "content": "system prompt"}, {"role": "user", "content": request}]
    n = 0
    outs = []
    status = None
    for _attempt in range(compactions * _MAX_ATTEMPTS_PER_COMPACTION):
        if len(outs) >= compactions:
            break
        for _ in range(6):
            msgs.extend(_round(n, 40_000))
            n += 1
        out = eng.compress(msgs)
        status = eng._last_compression_status
        if status != "compacted":
            continue
        outs.append(out)
        msgs = [dict(m) for m in out]
        for m in msgs:
            m.pop("_src_idx", None)
        if rotate:
            # A compaction that mints a child session (non-in-place mode) rebinds the engine.
            child = f"{sid}_c{len(outs)}"
            eng.on_session_start(child, boundary_reason="compression", old_session_id=sid)
            sid = child
    assert len(outs) == compactions, f"{len(outs)}/{compactions} compactions; last status {status!r}"
    return outs


def _assert_carried(outs: list[list[dict]], marker: str) -> None:
    for i, out in enumerate(outs):
        objectives = _objectives(out)
        assert len(objectives) == 1 and marker in objectives[0], (
            f"compaction {i + 1}: request missing (objectives={[o[:80] for o in objectives]})"
        )


def test_request_with_inline_payload_is_carried_on_every_compaction(tmp_path: Path) -> None:
    outs = _run(tmp_path, PAYLOAD_REQUEST)
    _assert_carried(outs, "READMORE with screenshot")
    # The payload is externalised once, not re-written on every compaction.
    assert all(_B64 not in o for out in outs for o in _objectives(out))
    assert len({o for out in outs for o in _objectives(out)}) == 1


def test_request_with_image_part_is_carried_on_every_compaction(tmp_path: Path) -> None:
    _assert_carried(_run(tmp_path, PART_REQUEST), "READMORE with image part")


def test_request_survives_a_session_rotation_at_compaction(tmp_path: Path) -> None:
    _assert_carried(_run(tmp_path, REQUEST, rotate=True), REQUEST)


def test_summary_rows_of_any_depth_are_not_requests_and_lookalike_user_text_is(tmp_path: Path) -> None:
    eng = _engine(tmp_path)
    eng.on_session_start("objective_summary_rows")
    for depth, label in ((0, "Recent"), (1, "Session Arc"), (2, "Durable"), (3, "Depth-3")):
        row = {"role": "user", "content": f"[{label} Summary (d{depth}, node 7)]\nstuff\n[Expand for details: lcm_expand 7]"}
        assert eng._latest_user_context_anchor([row], []) is None, label
    for text in ("[Recent Summary of my week] please read it", "[Depth-3 Summary] notes from the meeting"):
        part = eng._latest_user_context_anchor([{"role": "user", "content": text}], [])
        assert part is not None and text in part, text
