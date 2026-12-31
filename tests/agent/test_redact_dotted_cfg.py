"""Dotted config keys (``a.token=x``, ``token.a=x``): what they match, in time linear in the token length (t_4073338f)."""

import itertools
import re
import time

import pytest

from agent.redact import _CFG_DOTTED_RE, _CFG_VALUE, _SECRET_CFG_NAMES

# The language of a dotted key as it reads, with no care for speed.
_PLAIN = re.compile(
    rf"(?<![\w\-])(?<![\w\-]\.)([\w\-]+\.[\w.\-]*{_SECRET_CFG_NAMES}[\w.\-]*"
    rf"|[\w.\-]*{_SECRET_CFG_NAMES}[\w.\-]*\.[\w.\-]+)={_CFG_VALUE}",
    re.IGNORECASE | re.ASCII,
)
_TOKENS = (".", "a", "token", "api key", "api", " key", "=", " ")


def _pairs(pattern: re.Pattern[str], text: str) -> list[tuple[str, ...]]:
    # Stray dots in front of a key may or may not count as part of it: they are written back either way.
    return [(m[1].lstrip("."), m[2], m[3]) for m in pattern.finditer(text)]


def test_matches_exactly_the_plain_dotted_key_language():
    texts = ["".join(t) + end for n in range(1, 6) for t in itertools.product(_TOKENS, repeat=n) for end in ("", "=v1")]
    assert [t for t in texts if _pairs(_CFG_DOTTED_RE, t) != _pairs(_PLAIN, t)] == []
    assert sum(bool(_pairs(_PLAIN, t)) for t in texts) > 1000  # the comparison is not over empty lists


@pytest.mark.parametrize("unit, length, tail", [
    ("token.", 1024, ""),      # each secret word against each later dot
    ("token.", 1024, "= "),    # the same, with a ``=`` that has no value
    ("..token", 256, ""),      # a new start after every ``..``
    ("a..", 4096, " token"),
    (".", 4096, " token"),
    ("token", 8192, ""),       # no dot at all
])
def test_time_follows_the_text_size_not_the_token_length(unit, length, tail):
    """The same bytes cut into tokens 16 times longer cost the same. A ratio, so a slow host slows both sides."""
    def seconds(token_length: int) -> float:
        line = (unit * token_length)[:token_length] + tail + "\n"
        text = line * (128 * 1024 // token_length)
        started = time.process_time()
        assert _CFG_DOTTED_RE.sub("X", text) == text
        return time.process_time() - started

    ratios = []
    for _ in range(3):  # noise only adds: one clean round is enough
        ratios.append(seconds(length) / seconds(length // 16))
        if ratios[-1] < 4:
            return
    pytest.fail(f"{length}-character tokens cost {min(ratios):.0f}x the time of {length // 16}-character ones")
