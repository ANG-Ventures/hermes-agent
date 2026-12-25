"""Region masking around a cut (t_f1a0f66e).

#773 masked a WHOLE stored row before every cut, so each lcm_grep hit on a 300 KB tool row paid ~140 ms in the
redactor (Studio p95 2.3-2.8 s per call). A cut now masks a region around it: the cut, REGION_MARGIN chars on
each side, each edge pushed out to the nearest space; a JSON row masks only the string tokens the cut touches.
These tests pin that the region cut shows what the whole-row cut shows, and that the region stays bounded.
"""
from __future__ import annotations

import json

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


# --- t_853eb8cc: items of a list under a credential key -----------------------------------------------------------

_KEYED_LIST = {"x": _filler(9000), "x-api-key": ["pad item"] * 900 + [[_FIX]] + ["pad item"] * 900, "tags": ["blue one", _filler(9000)]}


@pytest.mark.parametrize("row", [
    json.dumps(_KEYED_LIST), json.dumps(_KEYED_LIST, indent=2), "log " + json.dumps(_KEYED_LIST), "log " + repr(_KEYED_LIST),
    json.dumps({"output": "log " + json.dumps(_KEYED_LIST)}),
], ids=["json", "indented", "json-in-text", "repr", "json-in-json-leaf"])
def test_item_deep_in_a_list_under_a_credential_key_is_masked_like_the_whole_row(row):
    whole = sm.masked_segments(row)
    for at in (row.index(_FIX), row.index("pad item") + 2000, row.index("blue one")):
        region = _region_window(row, at, 40)
        assert region == _whole_row_window(row, at, 40, whole) and _FIX not in region
    assert _region_window(row, row.index("blue one"), 8) == "blue one"
