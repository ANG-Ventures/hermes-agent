"""Region masking around a cut (t_f1a0f66e).

#773 masked a WHOLE stored row before every cut, so each lcm_grep hit on a 300 KB tool row paid ~140 ms in the
redactor (Studio p95 2.3-2.8 s per call). A cut now masks a region around it: the cut, REGION_MARGIN chars on
each side, each edge pushed out to the nearest space; a JSON row masks only the string tokens the cut touches.
These tests pin that the region cut shows what the whole-row cut shows, and that the region stays bounded.
"""
from __future__ import annotations

import json
import random

import pytest

from plugins.context_engine.lcm import secret_mask as sm

# Built at runtime so no literal key shape sits in the source.
_BODY = "Zq7Xw2Lm9Pv4Rt8Ks1Hd6Jf3Nb5Cg0Yaq1Bc"
_KEY = "ghp_" + _BODY
_M = sm.REGION_MARGIN


def _filler(n: int) -> str:
    unit = "alpha beta gamma delta note line output value "
    return (unit * (n // len(unit) + 1))[:n]


def _whole_row_window(content: str, start: int, chars: int, segs=False) -> str:
    segs = sm.masked_segments(content) if segs is False else segs
    if segs is None:
        return content[start:start + chars]
    return sm.masked_page(content, segs, start, lambda _v: chars).text


def _region_window(content: str, start: int, chars: int) -> str:
    page = sm.masked_window(content, start, chars)
    return content[start:start + chars] if page is None else page.text


def _longest_body_run(text: str) -> int:
    return max((n for n in range(1, len(_BODY) + 1) for i in range(len(_BODY) - n + 1) if _BODY[i:i + n] in text),
               default=0)


@pytest.fixture
def spy(monkeypatch):
    """Lengths of every text the redactor is asked to mask."""
    import agent.redact as redact

    sizes: list[int] = []
    real = redact.redact_sensitive_text

    def wrapped(text, *a, **kw):
        sizes.append(len(text or ""))
        return real(text, *a, **kw)

    monkeypatch.setattr(redact, "redact_sensitive_text", wrapped)
    return sizes


# --- the card's case: a key just outside the old cut, just inside the margin ------------------------------------

@pytest.mark.parametrize("gap", [1, 5, 40, _M // 2, _M - 60])
def test_key_just_outside_the_cut_and_inside_the_margin(gap):
    head = _filler(3 * _M)
    content = head + " " + _filler(200) + " " * gap + _KEY + " " + _filler(3 * _M)
    start, chars = len(head) + 1, 200  # the cut ends `gap` chars before the key
    assert content[start + chars:].lstrip().startswith(_KEY)
    region = _region_window(content, start, chars)
    assert region == _whole_row_window(content, start, chars) == content[start:start + chars]
    assert "ghp_" not in region


@pytest.mark.parametrize("into", [1, 4, 10, 20, len(_KEY) - 1])
def test_key_straddling_the_cut_end_is_masked_like_the_whole_row(into):
    head = _filler(3 * _M)
    content = head + " " + _KEY + " " + _filler(3 * _M)
    start = len(head) + 1 + into - 200
    region = _region_window(content, start, 200)
    assert region == _whole_row_window(content, start, 200)
    assert _longest_body_run(region) <= 4


@pytest.mark.parametrize("into", [1, 4, 10, 20, len(_KEY) - 1])
def test_cut_starting_inside_a_key_snaps_back_like_the_whole_row(into):
    content = _filler(3 * _M) + " " + _KEY + " " + _filler(3 * _M)
    start = content.index(_KEY) + into
    whole = sm.masked_page(content, sm.masked_segments(content), start, lambda _v: 200)
    page = sm.masked_window(content, start, 200)
    assert page == whole and page.start == content.index(_KEY)
    assert _longest_body_run(page.text) <= 4


# --- equivalence on large rows ------------------------------------------------------------------------------------

def _text_row() -> str:
    parts = [_filler(9000), _KEY, "DB_PASSWORD=" + _BODY, "Authorization: Bearer " + _BODY,
             '"password": "correct horse ' + _BODY + '"', "ghp_abc\n123" + _BODY, _filler(9000)]
    return " ".join(p + " " + _filler(700) for p in parts)


def test_region_cut_equals_whole_row_cut_on_a_large_text_row():
    content = _text_row()
    assert len(content) > 4 * _M and "://" not in content
    whole = sm.masked_segments(content)
    for start in range(0, len(content), 97):
        for chars in (20, 200, 1000):
            assert _region_window(content, start, chars) == _whole_row_window(content, start, chars, whole), (
                start, chars)


def _json_row(indent=None) -> str:
    return json.dumps({
        "output": _filler(12000) + "\nprefix line\n" + _KEY + " done " + _filler(12000),  # \\n before the key
        "items": [{"token": "tiny value", "note": _filler(500)} for _ in range(20)],
        "nested": json.dumps({"password": "hunter2 x", "log": "line\nghp_" + _BODY + " end"}),
        "tail": _filler(3000),
    }, indent=indent)


@pytest.mark.parametrize("indent", [None, 2])
def test_region_cut_equals_whole_row_cut_on_a_large_json_row(indent):
    content = _json_row(indent)
    assert len(content) > 4 * _M and sm._is_json_row(content)
    whole = sm.masked_segments(content)
    for start in range(0, len(content), 89):
        for chars in (20, 200, 1000):
            assert _region_window(content, start, chars) == _whole_row_window(content, start, chars, whole), (
                start, chars)


def test_json_key_after_an_escaped_newline_deep_in_a_large_leaf_is_masked():
    content = _json_row()
    at = content.index("\\n" + _KEY) + 2
    for start in range(at - 150, at + 30, 7):
        region = _region_window(content, start, 200)
        assert _longest_body_run(region) <= 4, (start, region)


def test_json_value_under_a_secret_key_is_masked_whole():
    content = _json_row()
    at = content.index('"token": "tiny value"')
    region = _region_window(content, at, 60)
    assert "tiny value" not in region and region == _whole_row_window(content, at, 60)


# --- bounded cost -------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("row", ["text", "json"])
def test_mask_work_is_bounded_by_the_region_not_the_row(row, spy):
    content = (_filler(150_000) + " " + _KEY + " " + _filler(150_000)) if row == "text" else json.dumps(
        {"output": _filler(150_000) + "\n" + _KEY + " " + _filler(150_000), "exit_code": 0})
    start = content.index(_KEY) - 100
    spy.clear()
    page = sm.masked_window(content, start, 200)
    assert page is not None and _longest_body_run(page.text) <= 4
    unit = _filler(47)  # the margin counts non-whitespace chars: scale by the filler's chars per non-space char
    bound = 2 * (_M + sm._CONTEXT + 2 * sm._STEP) * len(unit) / len(unit.replace(" ", "")) + 200 + 400
    assert spy and max(spy) <= bound, (max(spy), bound)  # margin + context both sides, the walk's step, the snaps


def test_pem_row_is_masked_whole():
    pem = "-----BEGIN RSA " + "PRIVATE KEY-----\n" + ("QUJD" * 16 + "\n") * 200 + "-----END RSA " + "PRIVATE KEY-----"
    content = _filler(3 * _M) + "\n" + pem + "\n" + _filler(3 * _M)
    start = content.index("QUJD") + 9000
    region = _region_window(content, start, 200)
    assert "QUJD" not in region and region == _whole_row_window(content, start, 200)


# --- lcm_grep snippet: decided on the region around the FTS snippet ----------------------------------------------

def test_fts_snippet_kept_when_the_key_is_far_from_it():
    from plugins.context_engine.lcm import tools as lcm_tools
    content = _KEY + " " + _filler(3 * _M) + " NEEDLEWORD here " + _filler(200)
    at = content.index("NEEDLEWORD")
    hit = {"content": content, "snippet": "..." + content[at - 12:at] + ">>>NEEDLEWORD<<< here..."}
    assert lcm_tools._masked_hit_snippet(hit, "NEEDLEWORD") is None  # the FTS snippet stands


def test_fts_snippet_replaced_when_a_key_is_near_it():
    from plugins.context_engine.lcm import tools as lcm_tools
    content = _filler(3 * _M) + " NEEDLEWORD " + _KEY + " " + _filler(3 * _M)
    hit = {"content": content, "snippet": "...>>>NEEDLEWORD<<< >>>ghp<<<_" + _BODY + "..."}
    out = lcm_tools._masked_hit_snippet(hit, "NEEDLEWORD")
    assert out is not None and ">>>" not in out and _longest_body_run(out) <= 4, out


def test_unlocatable_fts_snippet_falls_back_to_the_whole_row():
    from plugins.context_engine.lcm import tools as lcm_tools
    content = _KEY + " " + _filler(3 * _M) + " NEEDLEWORD " + _filler(200)
    hit = {"content": content, "snippet": "...text that is not in the row..."}
    out = lcm_tools._masked_hit_snippet(hit, "NEEDLEWORD")
    assert out is not None and "NEEDLEWORD" in out  # row holds a key: plain window around the term, as before


# --- Prism round 1 on #782 ----------------------------------------------------------------------------------------

def test_mid_size_json_row_off_centre_cut_is_masked_as_json():  # 9d93449b7b74
    content = json.dumps({"a": _filler(4500), "msg": "line one\n" + _KEY + " tail", "b": _filler(800)})
    assert _M < len(content) <= 2 * _M and sm._is_json_row(content)
    start = content.index(_KEY)
    assert start > _M
    region = _region_window(content, start - 10, 60)
    assert region == _whole_row_window(content, start - 10, 60)
    assert _longest_body_run(region) <= 4, region


_OPAQUE = "OpaqueFixtureValueOnly"


@pytest.mark.parametrize("label", ["DB_PASSWORD =", "Authorization: Bearer"])
@pytest.mark.parametrize("gap", [5000, 9000])
def test_label_beyond_a_long_whitespace_gap_stays_in_the_region(label, gap):  # de99616816a8, d7eb23315aa3
    content = _filler(2 * _M) + " " + label + " " * gap + _OPAQUE + " done " + _filler(2 * _M)
    at = content.index(_OPAQUE)
    whole = _whole_row_window(content, at, len(_OPAQUE))
    assert _OPAQUE not in whole  # the whole-row pass masks it
    for start, chars in ((at, len(_OPAQUE)), (at + 3, 5), (at - 20, 60)):
        region = _region_window(content, start, chars)
        assert region == _whole_row_window(content, start, chars), (start, chars)
        assert "Fixture" not in region


def test_long_value_between_label_and_cut_keeps_the_label():
    value = "v" * (_M + 500)
    content = _filler(2 * _M) + " DB_PASSWORD = " + value + " done " + _filler(2 * _M)
    at = content.index(value) + len(value) - 50
    whole = _whole_row_window(content, at, 40)
    assert "vvvv" not in whole
    assert _region_window(content, at, 40) == whole


@pytest.fixture
def vault_value():
    import agent.redact as redact

    words = " ".join("漢字語" for _ in range(1000))  # 3,999 decoded chars, ~19,000 when \u-escaped
    redact.register_vault_redaction_value(words)
    try:
        yield words
    finally:
        redact.clear_vault_redaction_values()


def test_escaped_vault_value_in_a_long_json_leaf_is_masked(vault_value):  # 528337f2cbf1
    content = json.dumps({"message": _filler(3 * _M) + " " + vault_value + " " + _filler(3 * _M)})
    assert content.isascii() and len(vault_value) <= sm._margin()
    mid = content.index("\\u6f22", len(content) // 2 - 200)
    whole = _whole_row_window(content, mid, 60)
    assert "\\u6f22" not in whole
    region = _region_window(content, mid, 60)
    assert region == whole and "\\u6f22" not in region


def test_grep_snippet_with_literal_markers_in_the_row_is_decided_on_the_whole_row():  # 3b85a2d61f0c
    from plugins.context_engine.lcm import tools as lcm_tools
    from plugins.context_engine.lcm.search_query import build_snippet

    s = "a" * 80 + "prefix>>>NEEDLE<<<suffix" + "b" * 80
    row = json.dumps({"password": s, "pad": "word " * 2000, "public": s.replace(">>>", "").replace("<<<", "")})
    out = lcm_tools._masked_hit_snippet({"content": row, "snippet": build_snippet(row, ["NEEDLE"])}, "NEEDLE")
    assert out is not None and "prefix>>>NEEDLE" not in out, out


# --- Prism round 2 (c556701f2f39) ----------------------------------------------------------------------------------

_FIX = "Opaque" + "FixtureValueOnly"
_COOKIES = "name=value; " * 600


@pytest.mark.parametrize("row", [
    "{'cookie': '" + _COOKIES + _FIX + "; " + _COOKIES + "'}",  # Python repr field
    'prose "cookie": "' + _COOKIES + _FIX + "; " + _COOKIES + '" tail',  # JSON field inside a text row
    json.dumps({"output": "log: {'cookie': '" + _COOKIES + _FIX + "; " + _COOKIES + "'}"}),  # repr field in a JSON leaf
], ids=["repr", "json-field-in-text", "repr-in-json-leaf"])
def test_cut_deep_in_a_long_quoted_credential_field_is_masked(row):  # f19c3f63db6f
    at = row.index(_FIX)
    whole = _whole_row_window(row, at, 22)
    assert _FIX not in whole
    region = _region_window(row, at, 22)
    assert region == whole and _FIX not in region


def test_pem_header_escaped_in_a_json_leaf_masks_the_leaf_whole():  # 528337f2cbf1
    pem = "-----BEGIN RSA " + "PRIVATE KEY-----\n" + ("    " + "QUJD" * 16 + "\n") * 200 + "-----END RSA " + "PRIVATE KEY-----"
    row = json.dumps({"output": pem}).replace("PRIVATE KEY", "PRIVATE \\u004bEY")
    assert sm._PEM_ANCHOR not in row and json.loads(row)["output"] == pem
    at = row.index("QUJD") + 7000
    whole = _whole_row_window(row, at, 60)
    assert "QUJD" not in whole
    region = _region_window(row, at, 60)
    assert region == whole and "QUJD" not in region


# --- Prism round 3 (b82c6940c21c) ----------------------------------------------------------------------------------

@pytest.mark.parametrize("row", [
    'log "password": "DB_PASSWORD=abc' + chr(92) + '"' + " alpha beta" * 800 + " " + _FIX + " "
    + "alpha beta " * 800 + '"',  # an ENV match eats the escaped quote, the field runs to the last one
    'log "password": "DB_PASSWORD=abc"' + " alpha beta" * 800 + " " + _FIX + " " + "alpha beta " * 800 + '"',
    "{'secret': 'DB_PASSWORD=abc' " + " alpha beta" * 800 + " " + _FIX + " " + "alpha beta " * 800 + "'}",
], ids=["escaped-quote", "plain-quote", "repr"])
def test_quoted_field_closed_only_after_an_assignment_pass_is_masked(row):  # 24453b22630e
    at = row.index(_FIX)
    whole = _whole_row_window(row, at, len(_FIX))
    region = _region_window(row, at, len(_FIX))
    assert region == whole
    if _FIX not in whole:
        assert _FIX not in region


def test_short_quoted_fields_still_take_the_region_path():  # cost bound: no whole-row mask for ordinary fields
    row = 'x "password": "hunter2" y DB_PASSWORD=abc z ' + "alpha beta " * 3000
    assert not sm._long_quoted_field(row, sm._margin())


# --- Region edges snap to whole-row field / header matches (t_77d20a58) ---------------------------------------------

_SYNTH = "Zq7Synthetic" + "Pw9Kx2Lm"  # 20 chars, synthetic


_RND = random.Random(7)


def _prose(n: int) -> str:  # never repeats, so the mask alignment cannot sync on a copy of the same text
    rnd = _RND
    words = "alpha beta gamma delta lorem ipsum river stone cloud maple".split()
    out: list[str] = []
    while sum(map(len, out)) + len(out) < n:
        out.append(rnd.choice(words))
    return " ".join(out)[:n]


def _shift_row(repr_shape: bool = False) -> str:
    """A short quoted field opens before the region; its closing quote pairs with a later one inside the region and
    swallows the opening quote of the "password" field (the read of PR 782, case_parity.py)."""
    if repr_shape:
        return (_prose(300) + " 'note': '" + _prose(3000) + "'msg': '" + _prose(3000) + "'password': '" + _SYNTH
                + "' " + _prose(7200))
    return (_prose(300) + ' "secret": "' + _prose(3000) + '"token": "' + _prose(3000) + '"password": "' + _SYNTH
            + '" ' + _prose(7200))


def _no_synth(text: str) -> bool:
    from agent.redact import redact_sensitive_json

    text = redact_sensitive_json(text, force=True, json_strings=True)  # the dispatcher's final pass
    return not any(_SYNTH[i:i + 8] in text for i in range(len(_SYNTH) - 7))


@pytest.mark.parametrize("row", [
    _shift_row(),
    _shift_row(repr_shape=True),
    json.dumps({"role": "tool", "messages": [{"type": "text", "text": _shift_row()}]}),
    json.dumps({"role": "tool", "messages": [{"type": "text", "text": _shift_row(repr_shape=True)}]}),
    json.dumps({"output": "caf\u00e9 \U0001f600\n" * 40 + _shift_row()}),  # escapes shift leaf offsets
], ids=["json-field-text", "repr-text", "json-field-in-leaf", "repr-in-leaf", "json-field-in-escaped-leaf"])
@pytest.mark.parametrize("site", ["masked_window", "masked_page", "_masked_slice"])
def test_region_starting_inside_a_short_quoted_field_pairs_quotes_like_the_whole_row(row, site):
    from plugins.context_engine.lcm import tools as lcm_tools

    label = "password" + ('\\"' if row.startswith("{") else '"')
    at = row.index(label if "'password'" not in row else "password'")  # just after the label's opening quote
    assert _no_synth(_whole_row_window(row, at, 200))
    if site == "masked_window":
        text = _region_window(row, at, 200)
    elif site == "masked_page":
        page = sm.region_page(row, at, lambda _v: 200, 200)
        text = row[at:at + 200] if page is None else page.text
    else:
        out = lcm_tools._masked_slice(row, at, lambda _v: 200, 200)
        text = row[at:at + 200] if out is None else out["content"]
    assert _no_synth(text), text[:80]


def test_lcm_expand_on_the_quote_shift_row_returns_the_password_masked(tmp_path):
    """The read's end-to-end repro: lcm_expand through LCMEngine.handle_tool_call."""
    from plugins.context_engine.lcm.config import LCMConfig
    from plugins.context_engine.lcm.engine import LCMEngine

    row = _shift_row()
    eng = LCMEngine(config=LCMConfig(database_path=str(tmp_path / "lcm.db")), hermes_home=str(tmp_path))
    try:
        eng._session_id = "s2"
        (sid,) = eng._store.append_batch("s1", [{"role": "tool", "content": "placeholder"}])
        eng._store._conn.execute("UPDATE messages SET content=?, search_content=? WHERE store_id=?", (row, row, sid))
        eng._store._conn.commit()
        off = row.index('"password"') + 1
        out = eng.handle_tool_call("lcm_expand", {"store_id": sid, "content_offset": off, "max_tokens": 100})
    finally:
        eng.shutdown()
    assert "password" in out and _no_synth(out)


def test_authorization_scheme_longer_than_one_snap_keeps_the_header_label():  # Prism 6b82a7d8c421
    row = "Authorization: " + "S" * 600 + " " + "v" * 10000 + " tail"
    at = row.index("vvvv") + 4500
    whole = _whole_row_window(row, at, 32)
    assert "vvvvvvvv" not in whole
    region = _region_window(row, at, 32)
    assert region == whole


def _assignment_quote_row(leaf: bool = False) -> str:
    """Prism 3b1f83f062bd: an earlier ``DB_PASSWORD=abc"`` assignment pass eats a closing quote on the whole row, so
    the whole row pairs ``"secret"`` with ``"token"`` and masks the password; snapping to raw-row field matches
    paired ``"token"`` with ``"password"`` instead."""
    row = ('log "secret": "DB_PASSWORD=abc" ' + "'note': ' " + '"token": "' + "bravo " * 500 + "' "
           + '"password": "' + "charlie " * 400 + _SYNTH + '" ' + "tail " * 2000)
    return json.dumps({"output": row}) if leaf else row


@pytest.mark.parametrize("leaf", [False, True], ids=["text", "json-leaf"])
@pytest.mark.parametrize("site", ["masked_window", "masked_page", "_masked_slice"])
def test_assignment_pass_that_eats_a_quote_does_not_change_the_region_pairing(leaf, site):
    from plugins.context_engine.lcm import tools as lcm_tools

    row = _assignment_quote_row(leaf)
    at = row.index("Zq7Synthetic")
    assert _no_synth(_whole_row_window(row, at, 32))
    if site == "masked_window":
        text = _region_window(row, at, 32)
    elif site == "masked_page":
        page = sm.region_page(row, at, lambda _v: 32, 32)
        text = row[at:at + 32] if page is None else page.text
    else:
        out = lcm_tools._masked_slice(row, at, lambda _v: 32, 32)
        text = row[at:at + 32] if out is None else out["content"]
    assert _no_synth(text), text[:80]


def test_authorization_header_with_an_escaped_colon_in_a_json_leaf_keeps_the_label():  # Prism 3b1f83f062bd (round 2)
    row = "Authorization: " + "S" * 600 + " " + "v" * 10000 + " tail"
    leaf = json.dumps({"output": row}).replace("Authorization:", "Authorization\\u003a")
    assert json.loads(leaf)["output"] == row
    at = leaf.index("vvvv") + 4500
    assert "vvvvvvvv" not in _whole_row_window(leaf, at, 32)
    assert "vvvvvvvv" not in _region_window(leaf, at, 32)


@pytest.mark.parametrize("row", [
    _assignment_quote_row().replace('DB_PASSWORD=abc"', 'DB_PASSWORD=""'),  # Prism f89a60308116: =""
    'api key=abc"token": "' + "bravo " * 500 + '"password": "' + "charlie " * 400 + _SYNTH + '" ' + "tail " * 2000,
], ids=["empty-quotes", "spaced-config-key"])
def test_quote_rewriting_assignment_shapes_mask_like_the_whole_row(row):  # Prism f89a60308116 / 23d5b7daec36
    at = row.index(_SYNTH)
    assert _no_synth(_whole_row_window(row, at, 32))
    assert _no_synth(_region_window(row, at, 32))
