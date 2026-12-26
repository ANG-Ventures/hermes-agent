"""A ``head`` or ``tail`` of a private key, in every line-break shape a finished reply can hold (t_2168615f).

Keys are random per run and their armor is joined at run time, so no key literal sits in this file.
"""

import base64
import json
import os
import time

import pytest

from agent.redact import _redact_private_key_blocks, redact_for_egress, redact_sensitive_text

_DASHES = "-" * 5
_MARK = "[REDACTED PRIVATE KEY]"
_BREAKS = {"lf": "\n", "crlf": "\r\n", "escaped-lf": "\\n", "escaped-crlf": "\\r\\n",
           "twice-escaped-lf": "\\\\n", "twice-escaped-crlf": "\\\\r\\\\n"}
_LABELS = {"rsa": "RSA PRIVATE KEY", "pkcs8": "PRIVATE KEY", "openssh": "OPENSSH PRIVATE KEY",
           "pgp": "PGP PRIVATE KEY BLOCK"}
_PPK_LINES = "Private-" + "Lines: "

all_breaks = pytest.mark.parametrize("eol", _BREAKS.values(), ids=_BREAKS)
all_labels = pytest.mark.parametrize("label", _LABELS.values(), ids=_LABELS)


def _b64_line(length: int = 64) -> str:
    return base64.b64encode(os.urandom(48)).decode()[:length]


def _begin(label: str) -> str:
    return f"{_DASHES}BEGIN {label}{_DASHES}"


def _end(label: str) -> str:
    return f"{_DASHES}END {label}{_DASHES}"


def _key(label: str, last: str) -> tuple[list[str], list[str]]:
    """(lines between the armor lines, the secret ones among them)."""
    body = [_b64_line() for _ in range(3)] + [last]
    if "PGP" not in label:
        return body, body
    return ["Version: GnuPG v2", "Comment: https://gnupg.org", "", *body, "=" + _b64_line(4)], body


def _passes(text: str) -> list[str]:
    return [redact_for_egress(text), redact_sensitive_text(text, force=True, file_read=True)]


def _assert_hidden(text: str, body: list[str], start: str = "", end: str = "") -> None:
    for out in _passes(text):
        assert _MARK in out
        assert not [line for line in body if line in out]
        assert out.startswith(start) and out.endswith(end), out
        assert redact_for_egress(out) == out


@all_breaks
@all_labels
@pytest.mark.parametrize("last", ["full", "short", "padded"])
def test_a_tail_with_only_the_end_line_shows_no_body_line(eol, label, last):
    lines, body = _key(label, {"full": _b64_line(), "short": _b64_line(9), "padded": _b64_line(6) + "=="}[last])
    for skip in range(len(lines) - 1):  # tail -n: any number of lines from the top is gone
        text = eol.join(["$ tail k", *lines[skip:], _end(label), "exit 0"])
        _assert_hidden(text, body[-(len(lines) - skip):], f"$ tail k{eol}", f"{_MARK}{eol}exit 0")


@all_breaks
@all_labels
def test_a_head_with_only_the_begin_line_shows_no_body_line(eol, label):
    lines, body = _key(label, _b64_line(6) + "==")
    _assert_hidden(eol.join(["$ head k", _begin(label), *lines, "exit 0"]), body, "$ head k", f"{_MARK}{eol}exit 0")
    for count in range(len(lines) - len(body) - ("PGP" in label), len(lines)):  # cut inside or after a line
        for cut in (0, 20):
            text = eol.join([_begin(label), *lines[:count], lines[count][:cut] or _b64_line()])
            _assert_hidden(text, [line for line in body if line in text], _MARK)


@all_breaks
@all_labels
def test_a_head_cut_at_any_character_shows_no_whole_body_line(eol, label):
    """Output cut to a length can end inside an escaped line break, right after its backslash."""
    lines, body = _key(label, _b64_line())
    text = eol.join([_begin(label), *lines])
    for cut in range(text.index(body[0]) + 16, len(text) + 1):
        out = redact_for_egress(text[:cut])
        assert not [line for line in body if line in out], text[cut - 6:cut]


@pytest.mark.parametrize("dumps", [1, 2, 3])
@all_labels
@pytest.mark.parametrize("last", [64, 9])
def test_a_partial_print_inside_nested_json_goes_and_the_json_stays(dumps, label, last):
    lines, body = _key(label, _b64_line(last))
    for part in ([*lines[-3:], _end(label)], [*lines[-4:], _end(label), ""], [_begin(label), *lines[:-2]],
                 [_begin(label), *lines[:-2], "", "exit 0"], ["$ tail k", *lines[-3:], _end(label), "exit 0"]):
        out = "\n".join(part)
        for _ in range(dumps):
            out = json.dumps({"stdout": out, "code": 0})
        for shown in _passes(out):
            assert _MARK in shown and not [line for line in body if line in shown]
            for _ in range(dumps):
                shown = json.loads(shown)
                assert shown["code"] == 0
                shown = shown["stdout"]
            assert shown.strip("\n").split("\n") == [
                *(["$ tail k"] if part[0][0] == "$" else []), _MARK, *[p for p in part[-2:] if p in ("", "exit 0")]
            ] or shown == _MARK + "\n"


@all_breaks
def test_a_pgp_checksum_proves_the_short_line_before_it(eol):
    label, short, checksum = _LABELS["pgp"], _b64_line(7).lower(), "=" + _b64_line(4)
    _assert_hidden(eol.join(["x", short, checksum, _end(label)]), [short], f"x{eol}")
    _assert_hidden(eol.join([_begin(label), "", _b64_line(), short, checksum, "done"]), [short], _MARK, f"{eol}done")


@all_breaks
@all_labels
def test_words_and_digests_next_to_one_armor_line_stay(eol, label):
    digest = os.urandom(32).hex()
    for text in (
        eol.join(["The file ends with", _end(label), "and nothing else."]),
        eol.join(["The file starts with", _begin(label), "Version: any", "", "then the body."]),
        eol.join(["done", _end(label)]), eol.join([_begin(label), "done", "ok"]),
        eol.join([digest, _end(label)]), eol.join([_begin(label), digest, "ok"]),
        json.dumps({"path": "/srv/keys/production/server", "note": f"grep{eol}{_end(label)}"}),
    ):
        assert _passes(text) == [text, text]
    after = f"{eol}done{eol}ok"
    assert redact_for_egress(eol.join([_begin(label), "", _b64_line(), _b64_line()]) + after) == _MARK + after


@pytest.mark.parametrize("blank", ["\n    ", "\r\n\t", "\\n    ", "\\\\n", "\\\\r\\\\n", "\\", "\n", " ", "\r", '\\"',
                                   "\nVersion: a", "\nab", "\n=abcd", "a", "=", "0", "\n" + "Ab0" * 21])
@pytest.mark.parametrize("repeat", [30, 40_000])
@pytest.mark.parametrize("label", [_LABELS["rsa"], _LABELS["pgp"]], ids=["pem", "pgp"])
def test_text_around_one_armor_line_scans_in_linear_time(blank, repeat, label):
    run = blank * repeat
    texts = [f"{_begin(label)}\n{_b64_line()}{run}\n```", f"{_begin(label)}{run}\n```",
             f"{run}\n{_b64_line()}\n{_end(label)}", f"{run}{_end(label)}"]
    for text in texts:
        started = time.process_time()
        _redact_private_key_blocks(text)
        assert time.process_time() - started < (0.1 if repeat == 30 else 1.0)


@all_breaks
def test_a_ppk_clipped_inside_its_first_body_line(eol):
    for shown in ("AAAA", "AAAAgQ", "AAAAIFx", "AAAB" + _b64_line(11)):
        for gutter in ("", "     7|"):
            for close in ("", '"}', '\\"}'):
                head = f"{_PPK_LINES}14{eol}"
                assert redact_for_egress(head + gutter + shown + close) == f"{head}{_MARK}{eol}{close}"
            assert redact_for_egress(head + gutter + shown + eol) == f"{head}{_MARK}{eol}"
    for prose in (f"{_PPK_LINES}3{eol}done", f"{_PPK_LINES}3{eol}OK", f"{_PPK_LINES}3{eol}means", f"{_PPK_LINES}3{eol}OpenSSL", f"{_PPK_LINES}3{eol}"):
        assert redact_for_egress(prose) == prose


@pytest.mark.parametrize("tab", ["\t", "\\t", "\\\\t"])
def test_a_tab_after_the_ppk_line_count(tab):
    body = _b64_line()
    assert redact_for_egress(f"{_PPK_LINES}1{tab}\\n{body}\\nx") == f"{_PPK_LINES}1{tab}\\n{_MARK}\\nx"


@pytest.mark.parametrize("dumps", [json.dumps, lambda o: json.dumps(json.dumps(o)), repr], ids=["json", "twice", "repr"])
@all_labels
def test_a_body_like_field_and_an_armor_line_in_another_field_both_stay(dumps, label):
    line = _b64_line()
    for fields in (
        {"stdout": line + "\n", "code": 7, "note": _end(label)},
        {"note": _begin(label), "code": 7, "stdout": f"x\n{line}\n"},
        {"note": f"{_begin(label)}\nComment: a", "code": 7, "stdout": f"x\n{line}\n"},
    ):
        text = dumps(fields)
        assert _redact_private_key_blocks(text) == text


@all_breaks
@pytest.mark.parametrize("comment", ["C:\\keys", "C:\\new\\readme", "ends in \\", "Alex's \"old\" key", 'Signed by "Alice", example', '"quoted"'])
def test_a_pgp_comment_with_a_backslash_or_quote_does_not_end_the_header(eol, comment):
    slashes = eol.count("\\") // max(1, eol.count("n") + eol.count("r"))  # per escaped letter: 1, then 2
    for _ in range(slashes):
        comment = json.dumps(comment)[1:-1]
    body = [_b64_line(), _b64_line()]
    text = eol.join([_begin(_LABELS["pgp"]), f"Comment: {comment}", "", *body, "exit 0"])
    _assert_hidden(text, body, _MARK, f"{eol}exit 0")


@pytest.mark.parametrize("dumps", [1, 2])
def test_a_checksum_proves_a_short_line_that_opens_a_json_string(dumps):
    short = _b64_line(7) + "="
    text = f"{short}\n={_b64_line(4)}\n{_end(_LABELS['pgp'])}"
    for _ in range(dumps):
        text = json.dumps({"stdout": text, "code": 0})
    for shown in _passes(text):
        assert short not in shown
        for _ in range(dumps):
            shown = json.loads(shown)
            assert shown["code"] == 0
            shown = shown["stdout"]
        assert shown == _MARK


@all_breaks
def test_a_checksum_shaped_line_means_nothing_next_to_pem_armor(eol):
    label, line = _LABELS["rsa"], _b64_line()
    text = eol.join(["done", "=abcd", _end(label)])
    assert _redact_private_key_blocks(text) == text
    after = f"{eol}done{eol}=abcd"
    assert _redact_private_key_blocks(eol.join([_begin(label), line]) + after) == _MARK + after


@pytest.mark.parametrize("repeat", [30, 5_000])
@pytest.mark.parametrize("value", ["", "\\", "\\\\", "\\\\\\n", '"', "\\r"])
def test_pgp_header_values_scan_in_linear_time(repeat, value):
    pgp = _begin(_LABELS["pgp"])
    for eol in ("\n", "\\n", "\\\\n"):
        for text in (f"{pgp}{eol}Comment: {value * repeat}{eol}x", f"{pgp}{eol}Comment: {value}" * repeat):
            started = time.process_time()
            _redact_private_key_blocks(text)
            assert time.process_time() - started < (0.1 if repeat == 30 else 1.0)


@pytest.mark.parametrize("dumps", [1, 2])
@pytest.mark.parametrize("separators", [(" , ", " : "), ("\t,\n", "\n:"), (",", ":")])
@pytest.mark.parametrize("comment", ["note", "it's", 'a "b"', "ends in \\"])
def test_a_pgp_header_does_not_reach_into_the_next_json_field(dumps, separators, comment):
    head = f"{_begin(_LABELS['pgp'])}\nComment: {comment}"
    for fields in ([head, f"prefix\n{_b64_line(16)}"], {"note": head, "output": f"x\n{_b64_line()}\n", "code": 7}):
        text = fields
        for _ in range(dumps):
            text = json.dumps(text, separators=separators)
        assert _redact_private_key_blocks(text) == text


@all_breaks
@all_labels
@pytest.mark.parametrize("prose", ["OpenSSL's file format.", "openSsl' is quoted", "OpenSSL` is a tool", "GitHub\" said"])
def test_a_word_before_a_quote_after_a_partial_key_stays(eol, label, prose):
    if prose[6] == '"' and "PGP" not in label:
        prose = prose.replace('"', "'")  # a plain double quote ends a JSON string: main's rule
    after = f"{eol}{prose}"
    assert _redact_private_key_blocks(eol.join([_begin(label), "", _b64_line(), _b64_line()]) + after) == _MARK + after


@pytest.mark.parametrize("first", ["\n", "\\n"])
@pytest.mark.parametrize("rest", ["\n", "\\n", "\\\\n"])
def test_an_encrypted_pem_head_with_mixed_breaks_goes(first, rest):
    body = _b64_line()
    text = rest.join([f"{_begin(_LABELS['rsa'])}{first}Proc-Type: 4,ENCRYPTED", "DEK-Info: AES-128-CBC,00112233", "", body])
    assert _redact_private_key_blocks(text) == _MARK


@pytest.mark.parametrize("quote", ['"', "'", "`"])
def test_a_quote_before_a_pem_end_line_after_real_breaks_does_not_keep_the_body(quote):
    body = _b64_line()
    out = _redact_private_key_blocks(f"x\n{body}\n{quote}{_end(_LABELS['rsa'])}{quote}\ny")
    assert out == f"x\n{_MARK}{quote}\ny"


@all_breaks
@all_labels
def test_blank_lines_before_the_body_do_not_count_as_headers(eol, label):
    body = _b64_line()
    assert _redact_private_key_blocks(f"{_begin(label)}{eol * 50}{body}{eol}x") == f"{_MARK}{eol}x"


@pytest.mark.parametrize("separators", [(" , ", " : "), (",", ":")])
def test_a_pem_header_does_not_reach_into_the_next_json_field(separators):
    head = f"{_begin(_LABELS['rsa'])}\nProc-Type: 4,ENCRYPTED"
    text = json.dumps({"note": head, "output": f"x\n{_b64_line()}\n", "code": 7}, separators=separators)
    assert _redact_private_key_blocks(text) == text


@all_breaks
def test_a_pgp_header_after_pem_armor_is_output(eol):
    text = eol.join([_begin(_LABELS["rsa"]), "Comment: see", "OpenSSL", "x"])
    assert _redact_private_key_blocks(text) == text
