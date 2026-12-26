"""Text that names private-key headers and holds no whole key: masked as before, in linear time (t_58401ce1).

Header names are joined at run time, so no key literal sits in this file.
"""

import re
import time

import pytest

from agent.redact import _EGRESS_RULES, _redact_private_key_blocks

_KEY = "PRIVATE " + "KEY"
_BEGIN, _END = f"-----BEGIN RSA {_KEY}-----", f"-----END RSA {_KEY}-----"
_PGP_BEGIN, _PGP_END = f"-----BEGIN PGP {_KEY} BLOCK-----", f"-----END PGP {_KEY} BLOCK-----"
_MARK = f"[REDACTED {_KEY}]"

_NAMES_HEADERS = {
    "prose": f"It starts with {_BEGIN} and ends with -----END, see? ",
    "end-one-dash-short": f"{_BEGIN}\n{_END[:-1]}\n",
    "end-left-open": f"{_BEGIN} then {_END[:-5]} and prose.\n",
    "pgp": f"{_PGP_BEGIN} then {_PGP_END[5:-5]}.\n",
}


def _seconds(rule, text: str) -> float:
    """The best of three, so another process on the host cannot fail the test."""
    best = float("inf")
    for _ in range(3):
        started = time.process_time()
        assert rule(text) == text
        best = min(best, time.process_time() - started)
    return best


@pytest.mark.parametrize("unit", _NAMES_HEADERS.values(), ids=_NAMES_HEADERS)
@pytest.mark.parametrize("rule", [_redact_private_key_blocks, dict(_EGRESS_RULES)["private_key"]], ids=["redact", "egress"])
def test_named_headers_with_no_key_scan_in_linear_time(rule, unit):
    small, large = (unit * (size // len(unit)) for size in (100_000, 400_000))
    assert _seconds(rule, small) < 0.05
    assert _seconds(rule, large) < 0.2


@pytest.mark.parametrize("begin,end", [(_BEGIN, _END), (_PGP_BEGIN, _PGP_END)], ids=["pem", "pgp"])
@pytest.mark.parametrize("text", [
    "a {b}\nxx\n{e} b", "{b}{e}", "{e} x {b} y {e} z {b} w", "{b} 1 {b} 2 {e} 3 {e} 4", "{b}1{e}{b}2{e}", "{b} x {c}", "none",
])
def test_blocks_pair_as_the_single_pattern_did(begin, end, text):
    text = text.format(b=begin, e=end, c=end[:-1])
    whole = re.compile(re.escape(begin) + r"[\s\S]*?" + re.escape(end))
    assert _redact_private_key_blocks(text) == whole.sub(_MARK, text)
