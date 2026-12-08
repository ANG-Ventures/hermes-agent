"""Two read-path key leaks left after PR 769, and the ingest default that stops storing keys (t_66d769d6).

0861ca4655b8: lcm_expand cut the row at content_offset BEFORE the dispatcher masked it, so an offset inside a key
dropped its prefix and the body came back raw. Now the whole row is masked before any cut, and offsets stay in
source coordinates (a cut never lands inside a masked span: the page start snaps back to the span start, the page
end stops before it or takes it whole).

b61ef46532d8: a tool row whose content is itself JSON is one string leaf of the result; a key after an escaped
newline (``\\n`` read as the letter n) was not matched, and an assignment match in compact JSON could swallow the
neighbouring fields. Now a string leaf that is valid JSON is decoded, redacted structurally, and re-encoded.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent.redact import redact_sensitive_json
from plugins.context_engine.lcm.config import LCMConfig
from plugins.context_engine.lcm.engine import LCMEngine

# Built at runtime so no literal key shape sits in the source.
_GHP = "ghp_" + "A" * 36
_BODY = "A" * 36


def _seed_raw(eng: LCMEngine, session_id: str, rows: list[tuple[str, str]]) -> list[int]:
    ids = eng._store.append_batch(session_id, [{"role": r, "content": "placeholder"} for r, _ in rows])
    conn = eng._store._conn
    for sid, (_, text) in zip(ids, rows):
        conn.execute("UPDATE messages SET content = ?, search_content = ? WHERE store_id = ?", (text, text, sid))
    conn.commit()
    return ids


@pytest.fixture
def engine(tmp_path: Path):
    eng = LCMEngine(config=LCMConfig(database_path=str(tmp_path / "lcm.db")), hermes_home=str(tmp_path))
    eng._session_id = "s2"
    yield eng
    eng.shutdown()


def _expand(engine: LCMEngine, **args) -> dict:
    return json.loads(engine.handle_tool_call("lcm_expand", args))


# --- 0861ca4655b8: offset inside a key ---------------------------------------------------------------------------

def test_offset_inside_key_does_not_return_its_body(engine):
    (sid,) = _seed_raw(engine, "s1", [("tool", _GHP)])
    out = engine.handle_tool_call("lcm_expand", {"store_id": sid, "content_offset": 4})
    assert _BODY not in out, out


@pytest.mark.parametrize("offset", range(0, 41))
def test_every_offset_into_a_key_is_masked(engine, offset):
    (sid,) = _seed_raw(engine, "s1", [("tool", "lead " + _GHP + " tail")])
    data = _expand(engine, store_id=sid, content_offset=offset)
    assert "A" * 11 not in data["content"], (offset, data["content"])


_MIXED_BODY = "Zq7Xw2Lm9Pv4Rt8Ks1Hd6Jf3Nb5Cg0Yaq1Bc"
_MIXED = "ghp_" + _MIXED_BODY


@pytest.mark.parametrize("max_tokens", [3, 5, 8, 12, 15])
def test_key_straddling_a_page_boundary_is_masked_on_both_pages(engine, max_tokens):
    text = ("word " * 7) + _MIXED + (" word" * 7)
    (sid,) = _seed_raw(engine, "s1", [("tool", text)])
    seen = []
    offset = 0
    for _ in range(400):
        data = _expand(engine, store_id=sid, content_offset=offset, max_tokens=max_tokens)
        assert data["content_offset"] <= max(offset, 0)
        seen.append(data["content"])
        if not data["has_more"]:
            break
        assert data["next_content_offset"] > offset  # always progresses
        offset = data["next_content_offset"]
    else:  # pragma: no cover
        pytest.fail("pagination did not finish")
    joined = "".join(seen)
    # Pages read back to back must not rebuild the key: no 5-char run from the middle of its body.
    middle = _MIXED_BODY[2:-4]  # the mask may show the first 2 and last 4 body chars
    leaked = [middle[i:i + 5] for i in range(len(middle) - 4) if middle[i:i + 5] in joined]
    assert not leaked, (max_tokens, joined)
    assert joined.count("ghp_") == 1  # the masked key is shown once
    assert joined.startswith("word word") and joined.endswith("word word")


def test_offsets_stay_in_source_coordinates(engine):
    text = "head " + _GHP + " tail-marker"
    (sid,) = _seed_raw(engine, "s1", [("tool", text)])
    data = _expand(engine, store_id=sid, include_exact_ref=True)
    assert data["content_chars"] == len(text)
    assert data["content_returned_chars"] == len(text)  # source chars covered, not masked length
    assert data["exact_ref"] == f"lcm:{sid}:0-{len(text)}"
    tail = text.index("tail-marker")
    data = _expand(engine, store_id=sid, content_offset=tail)
    assert data["content"] == "tail-marker" and data["content_offset"] == tail


def test_offset_inside_key_snaps_back_to_the_key_start(engine):
    text = "head " + _GHP + " tail"
    (sid,) = _seed_raw(engine, "s1", [("tool", text)])
    data = _expand(engine, store_id=sid, content_offset=9)
    assert data["content_offset"] == 5
    assert "gh" in data["content"][:12] and data["content"].endswith(" tail")
    assert _BODY not in data["content"]


def test_row_without_a_key_is_byte_identical(engine):
    text = "plain words " * 50
    (sid,) = _seed_raw(engine, "s1", [("tool", text)])
    from plugins.context_engine.lcm import tools as lcm_tools
    for off in (0, 7, 300):
        args = {"store_id": sid, "content_offset": off, "max_tokens": 20}
        assert engine.handle_tool_call("lcm_expand", dict(args)) == lcm_tools.lcm_expand(dict(args), engine=engine)


# --- b61ef46532d8: JSON inside a string leaf ----------------------------------------------------------------------

def test_key_after_escaped_newline_in_json_row_is_masked(engine):
    (sid,) = _seed_raw(engine, "s1", [("tool", json.dumps({"stdout": "ready\n" + _GHP}))])
    out = engine.handle_tool_call("lcm_expand", {"store_id": sid})
    assert _BODY not in out, out
    inner = json.loads(json.loads(out)["content"])  # the row content is still valid JSON
    assert inner["stdout"].startswith("ready\nghp_")


def test_compact_json_assignment_does_not_swallow_neighbours(engine):
    row = json.dumps({"cmd": "env", "out": "DB_PASSWORD=hunter2hunter2", "rc": 0, "next": "keep-me"},
                     separators=(",", ":"))
    (sid,) = _seed_raw(engine, "s1", [("tool", row)])
    out = engine.handle_tool_call("lcm_expand", {"store_id": sid})
    content = json.loads(out)["content"]
    inner = json.loads(content)  # still parses: no field was swallowed
    assert inner["rc"] == 0 and inner["next"] == "keep-me" and inner["cmd"] == "env"
    assert "hunter2hunter2" not in out
    assert "," in content and ", " not in content  # compact form kept


def test_redact_sensitive_json_decodes_nested_json_leaves():
    leaf = json.dumps({"stdout": "ready\n" + _GHP, "nested": json.dumps({"err": "x\n" + _GHP})})
    out = redact_sensitive_json({"content": leaf}, force=True, json_strings=True)
    assert _BODY not in json.dumps(out)
    inner = json.loads(out["content"])
    assert _BODY not in json.loads(inner["nested"])["err"]


@pytest.mark.parametrize("leaf", [
    json.dumps({"a": 1, "b": [1, 2, {"c": "plain"}]}),
    json.dumps({"a": 1, "b": "x"}, separators=(",", ":")),
    json.dumps({"a": "caf\u00e9", "b": "\u00e9"}, ensure_ascii=False),
    json.dumps({"a": "caf\u00e9"}),
    json.dumps({"a": 1}, indent=2),
    '{"a": 1,   "b":2}',
    "[1, 2, 3]",
    "{not json",
    "123",
    '"quoted"',
])
def test_ordinary_json_leaves_come_back_byte_identical(leaf):
    assert redact_sensitive_json({"content": leaf}, force=True, json_strings=True) == {"content": leaf}


def test_json_strings_is_opt_in():
    leaf = json.dumps({"stdout": "ready\n" + _GHP})
    # Default behaviour of the shared helper is unchanged for its other callers.
    assert redact_sensitive_json({"c": leaf}, force=True) == {"c": leaf}
