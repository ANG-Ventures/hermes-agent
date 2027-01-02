"""Mapping live rows to their stored rows must not compute a stored row's replay identity.

``_get_store_id_map_for_messages`` runs several times per turn over the whole uncompacted backlog (compaction
preflight, ignored-backlog scan, ledger passes). Deriving each stored row's identity (tool-call JSON canonicalization,
placeholder restore) on every call made it 28% of gateway GIL samples (t_676a681c). The ids need none of it, and there
is no cache that a rewritten row could leave stale.
"""
from __future__ import annotations

import pytest

from plugins.context_engine.lcm.config import LCMConfig
from plugins.context_engine.lcm.engine import LCMEngine


def _msgs(n: int) -> list[dict]:
    out: list[dict] = []
    for i in range(n):
        if i % 3 == 1:
            out.append({
                "role": "assistant",
                "content": f"calling {i}",
                "tool_calls": [{"id": f"c{i}", "type": "function",
                                "function": {"name": "terminal", "arguments": f'{{"command": "echo {i}"}}'}}],
            })
        elif i % 3 == 2:
            out.append({"role": "tool", "content": f"out {i}", "tool_call_id": f"c{i - 1}"})
        else:
            out.append({"role": "user", "content": f"question {i}"})
    return [{**m, "message_uid": f"u{i}"} for i, m in enumerate(out)]


def _engine(tmp_path, n: int) -> tuple[LCMEngine, list[dict], list[int]]:
    eng = LCMEngine(config=LCMConfig())
    eng._bind_storage(str(tmp_path / f"lcm-{n}.db"))
    eng._session_id = "S"
    store_ids = [eng._store.append("S", m) for m in _msgs(n)]
    return eng, [dict(m) for m in _msgs(n)], store_ids


@pytest.fixture
def no_identities(monkeypatch):
    def compute(*_args, **_kwargs):
        raise AssertionError("a replay identity was computed")

    monkeypatch.setattr(LCMEngine, "_compute_message_replay_identity", compute)


@pytest.mark.parametrize("n", [30, 300])
def test_each_call_maps_every_row_and_then_the_new_one(tmp_path, no_identities, n):
    eng, active, store_ids = _engine(tmp_path, n)
    for _ in range(2):
        found = eng._get_store_id_map_for_messages(active)
        assert [found[id(m)] for m in active] == store_ids

    new_msg = {"role": "user", "content": "brand new turn", "message_uid": "new"}
    new_id = eng._store.append("S", new_msg)
    third = eng._get_store_id_map_for_messages(active + [dict(new_msg)])
    assert list(third.values()) == store_ids + [new_id]


def test_a_rewritten_row_is_still_mapped_and_the_map_matches_a_cold_engine(tmp_path, no_identities):
    eng, active, store_ids = _engine(tmp_path, 30)
    eng._get_store_id_map_for_messages(active)

    # An in-place rewrite (GC, redaction) changes a row's content under the same store_id.
    gc_target = store_ids[2]
    eng._store._conn.execute("UPDATE messages SET content = 'rewritten' WHERE store_id = ?", (gc_target,))
    eng._store._conn.commit()
    warm = eng._get_store_id_map_for_messages(active)

    cold = LCMEngine(config=LCMConfig())
    cold._bind_storage(str(tmp_path / "lcm-30.db"))
    cold._session_id = "S"
    cold_map = cold._get_store_id_map_for_messages(active)
    assert [warm.get(id(m)) for m in active] == [cold_map.get(id(m)) for m in active] == store_ids
    assert warm[id(active[2])] == gc_target
