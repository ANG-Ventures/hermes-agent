"""Every LCM tool result is masked for API-key shapes before it reaches the model (t_d3fd03ac).

Why: 56 of 3.7 M stored session messages on the Studio carry an API-key shape (sk-, AIza, ghp_, AKIA, hf_,
pypi-, mem0_) that was stored before ingest redaction covered it, and lcm_grep / lcm_expand / lcm_load_session
returned them to the model verbatim. The fix masks at the one dispatch point every LCM tool passes through,
``LCMEngine.handle_tool_call``, with the existing ``agent.redact.redact_sensitive_text(..., force=True)``.
Stored rows are not rewritten: these tests seed the store with raw SQL so the key is really on disk.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from plugins.context_engine.lcm.config import LCMConfig
from plugins.context_engine.lcm.engine import LCMEngine

# Fake keys, built at runtime so no literal key shape sits in the source.
_KEYS = {
    "openai": "sk-" + "proj-" + "Zq7Xw2Lm9Pv4Rt8Ks1Hd6Jf3Nb5Cg0Ya",
    "google": "AIza" + "SyD8Qm2Lx7Wv4Rt9Ks1Hd6Jf3Nb5Cg0Ya",
    "github": "ghp_" + "Zq7Xw2Lm9Pv4Rt8Ks1Hd6Jf3Nb5Cg0Yaq1",
    "aws": "AKIA" + "QZ7XW2LM9PV4RT8K",
    "hf": "hf_" + "Zq7Xw2Lm9Pv4Rt8Ks1Hd6Jf3Nb5Cg0YaQ",
}

# Near-miss shapes that must come back byte-for-byte.
_SHA = "683aadae39f1c2b3d4e5f60718293a4b5c6d7e8f"
_UUID = "123e4567-e89b-12d3-a456-426614174000"
_IMG = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAAB"


def _seed_raw(eng: LCMEngine, session_id: str, rows: list[tuple[str, str]]) -> list[int]:
    """Insert rows with raw SQL (bypassing ingest protection), as legacy rows were stored."""
    ids = eng._store.append_batch(session_id, [{"role": r, "content": "placeholder"} for r, _ in rows])
    conn = eng._store._conn
    for sid, (_, text) in zip(ids, rows):
        # msg_fts_update keeps messages_fts in step with search_content.
        conn.execute("UPDATE messages SET content = ?, search_content = ? WHERE store_id = ?", (text, text, sid))
    conn.commit()
    return ids


@pytest.fixture
def engine(tmp_path: Path):
    eng = LCMEngine(config=LCMConfig(database_path=str(tmp_path / "lcm.db")), hermes_home=str(tmp_path))
    keys = " ".join(_KEYS.values())
    ids = _seed_raw(eng, "s1", [
        ("user", f"zebrafox deploy note: the key is {keys} end"),
        ("tool", json.dumps({"stdout": f"zebrafox OPENAI_API_KEY={_KEYS['openai']}", "api_key": _KEYS["github"]})),
        ("assistant", f"quokkanote commit {_SHA} run {_UUID} image {_IMG}"),
        # Shapes whose text-pattern masking eats JSON syntax when run over the encoded result.
        ("user", f'zebrafox shell: export OPENAI_API_KEY="{_KEYS["openai"]}" and DB_PASSWORD= and SECRET="a\\"b"'),
    ])
    eng._session_id = "s2"
    eng._test_ids = ids
    yield eng
    eng.shutdown()


def _call(engine: LCMEngine, name: str, **args) -> tuple[str, object]:
    out = engine.handle_tool_call(name, args)
    return out, json.loads(out)


def _assert_no_key(out: str) -> None:
    leaked = [k for k, v in _KEYS.items() if v in out]
    assert not leaked, f"unmasked keys {leaked} in: {out[:600]}"


@pytest.mark.parametrize("match", [None, "any"])
def test_lcm_grep_masks_keys_both_match_modes(engine, match):
    args = {"query": "zebrafox", "session_scope": "all"}
    if match:
        args["match"] = match
    out, data = _call(engine, "lcm_grep", **args)
    assert "zebrafox" in out, out[:400]  # the rows were actually found
    _assert_no_key(out)


def test_lcm_expand_masks_keys(engine):
    for sid in engine._test_ids[:2]:
        out, data = _call(engine, "lcm_expand", store_id=sid)
        assert "zebrafox" in out, out[:400]
        _assert_no_key(out)
        assert isinstance(data, dict) and "content" in data


def test_lcm_load_session_masks_keys(engine):
    out, data = _call(engine, "lcm_load_session", session_id="s1")
    assert "zebrafox" in out, out[:400]
    _assert_no_key(out)


def test_near_miss_shapes_unchanged(engine):
    out, _ = _call(engine, "lcm_expand", store_id=engine._test_ids[2])
    body = json.loads(out)["content"]
    for shape in (_SHA, _UUID, _IMG):
        assert shape in body, (shape, body)
    # A result with nothing to mask comes back byte for byte.
    from plugins.context_engine.lcm import tools as lcm_tools
    assert out == lcm_tools.lcm_expand({"store_id": engine._test_ids[2]}, engine=engine)


@pytest.mark.parametrize("name,args", [
    ("lcm_grep", {"query": "zebrafox", "session_scope": "all"}),
    ("lcm_grep", {"query": "zebrafox deploy", "session_scope": "all", "match": "any"}),
    ("lcm_expand", {"store_id": "__id0__"}),
    ("lcm_expand", {"store_id": "__id1__"}),
    ("lcm_expand", {"store_id": "__id1__", "include_exact_ref": True}),
    ("lcm_expand", {"store_id": "__id3__"}),
    ("lcm_load_session", {"session_id": "s1"}),
    ("lcm_recent", {}),
    ("lcm_describe", {}),
    ("lcm_status", {}),
    ("lcm_doctor", {}),
])
def test_redacted_result_still_parses_as_json_with_same_keys(engine, name, args):
    """The redactor's ENV/JSON assignment passes run over the encoded payload: it must stay valid JSON."""
    args = {k: (engine._test_ids[int(v[-3])] if isinstance(v, str) and v.startswith("__id") else v)
            for k, v in args.items()}
    out = engine.handle_tool_call(name, dict(args))
    data = json.loads(out)  # must parse
    _assert_no_key(out)

    # Compare key structure with the unredacted handler output.
    from plugins.context_engine.lcm import tools as lcm_tools
    handler = getattr(lcm_tools, name)
    raw_out = handler(dict(args), engine=engine)
    raw_data = json.loads(raw_out)

    def keys(o):
        if isinstance(o, dict):
            return {k: keys(v) for k, v in o.items()}
        if isinstance(o, list):
            return [keys(v) for v in o]
        return None

    def drop_volatile(o):
        # status/doctor carry timings that differ between two calls; compare top-level keys only there.
        return set(o) if isinstance(o, dict) else o

    if name in ("lcm_status", "lcm_doctor", "lcm_describe", "lcm_recent"):
        assert drop_volatile(data) == drop_volatile(raw_data)
    else:
        assert keys(data) == keys(raw_data)
