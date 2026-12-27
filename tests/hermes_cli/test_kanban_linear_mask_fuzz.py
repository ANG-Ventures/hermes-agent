"""``masked_texts: true``: the third read's random texts (t_c4661322, hermes-agent#1753) through a real ``linear-sync``: no
four letters or digits in a row of a value, nor an encoded copy of one, are in what is sent. Every value is made up.
"""
from __future__ import annotations

import base64
import json
import random
import re
import sys

import pytest

from agent.redact import egress_rules
from hermes_cli import kanban_linear_mask as km
from tests.hermes_cli import test_kanban_linear_masked_texts as masked_tests
from tests.hermes_cli.test_kanban_linear_masked_texts import _sync
from tests.hermes_cli.test_kanban_linear_secret_release import _card, _comment

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")

board, unswitched, fake = masked_tests.board, masked_tests.unswitched, masked_tests.fake   # fixtures

_LETTERS = "abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def _b64(raw):
    return base64.b64encode(raw).decode()


_ENCODED = {
    "plain": str, "upper": str.upper, "lower": str.lower, "base64": lambda v: _b64(v.encode()),
    "base64 bare": lambda v: _b64(v.encode()).rstrip("="), "base64url": lambda v: base64.urlsafe_b64encode(v.encode()).decode(),
    "base64 of app:": lambda v: _b64(b"app:" + v.encode()), "base64 of UTF-16": lambda v: _b64(v.encode("utf-16-le")),
    "base32": lambda v: base64.b32encode(v.encode()).decode(), "base32 lower": lambda v: base64.b32encode(v.encode()).decode().rstrip("=").lower(),
    "hex": lambda v: v.encode().hex(), "hex colons": lambda v: v.encode().hex(":"), "hex dots": lambda v: v.encode().hex("."),
    "hex 0x": lambda v: "0x" + v.encode().hex(), "hex of app:": lambda v: f"app:{v}".encode().hex(),
    "hex mixed": lambda v: "".join(c.upper() if n % 2 else c for n, c in enumerate(v.encode().hex())),
    "percent": lambda v: "".join(f"%{b:02X}" for b in v.encode()), "percent twice": lambda v: "".join(f"%25{b:02X}" for b in v.encode()),
    "entities": lambda v: "".join(f"&#{ord(c)};" for c in v), "hex entities": lambda v: "".join(f"&#x{ord(c):x};" for c in v),
    "backslash x": lambda v: "".join(f"\\x{ord(c):02x}" for c in v), "backslash u": lambda v: "".join(f"\\u{ord(c):04x}" for c in v),
    "markdown": lambda v: "".join(c if c.isalnum() else f"\\{c}" for c in v), "backticks": lambda v: f"`{v}`",
    "soft hyphen": lambda v: f"{v[:5]}\xad{v[5:]}", "zero width": "\u200b".join, "joiner entity": lambda v: f"{v[:4]}&zwnj;{v[4:]}",
    "tag": lambda v: f"{v[:4]}<b>{v[4:7]}</b>{v[7:]}", "sign in a tag": lambda v: f"{v[:4]}<span class='a>b'>{v[4:]}</span>",
    "sign in a comment": lambda v: f"{v[:4]}<!-- a > b -->{v[4:]}", "link": lambda v: f"[{v[:5]}](https://x.example){v[5:]}",
}
_WORDS = ("the job runs nightly and we restart worker after each deploy because cache fills up quickly when many users log in at"
          " once see notes below for details").split()
_KEYS = ["DB_PASSWORD=", "password: ", "API_TOKEN=", "api_key = ", "export SECRET_KEY=", "client_secret: ", '"password": ',
         "Authorization: Bearer ", "Authorization: Basic ", "postgres://app:", "password=", "--password ", "secret: ",
         "private_key: ", "passphrase: "]
_JOINERS = ["", "", " ", "\n", "\r\n", "\r", "\u2028", "\x85", "\v", "\f", "\\\n", " \\\n", "\n  ", "\n\n", "\n\n  ", '"\n"', '" +\n"',
            "' .\n'", "`\n`", "\n> ", "\n- ", "\n| ", "<br>\n", "\u200b", "\u200b\n", "\xad\n", ",\n", ";\n", "&\n", "|\n", "-\n",
            "_\n", "/\n", "=\n", "+\n", "\t\n", "\n# ", "\n```\n", "\n~~~\n", "\nmore: ", "\n\nthen ", "\n---\n", " <<EOF\n",
            "\n\n\n", '\n"', "\n'", "\n}", "\n]", "\n)", "\n&"]
_QUOTES = ["", "", "", '""', "''", "``", "()", "[]", "{}", '""""""', "<>"]
_ENDS = ["", "", "\n", ";", ",", "@db.example/x", " and so on", "</code>", "**", "(old)", "|", "\u201d"]


def _prose(rng):
    return " ".join(rng.choices(_WORDS, k=rng.randint(3, 14))).capitalize() + rng.choice([".", ":", "", "?", " -"])


def _table(rng):
    return "| name | value |\n|---|---|\n" + "\n".join(f"| {rng.choice(_WORDS)} | {rng.randint(1, 99)} |" for _ in range(rng.randint(1, 3)))


def _code(rng):
    fence = rng.choice(["```", "~~~", "````"])
    lines = rng.choices(["ls -la", "cd /srv && make", "echo done", "x = 1"], k=rng.randint(1, 3))
    return "\n".join([fence + rng.choice(["", "sh", "json"]), *lines, fence])


_BLOCKS = [lambda rng: "\n".join(_prose(rng) for _ in range(rng.randint(1, 3))), _table, _code,
           lambda rng: "\n".join(rng.choice(["- ", "* ", "1. ", "  - "]) + _prose(rng) for _ in range(rng.randint(1, 4))),
           lambda rng: "service:\n  name: web\n  port: 8080\n  hosts:\n    - a.example\n    - b.example",
           lambda rng: json.dumps({"name": "web", "port": 8080, "tags": ["a", "b"]}, indent=rng.choice([None, 2])),
           lambda rng: "cat > conf <<EOF\nhost=db.example\nEOF", lambda rng: "$ export MODE=fast\n$ ./run.sh \\\n    --verbose"]


def _value(rng):
    while True:
        value = "".join(rng.choices(_LETTERS, k=rng.randint(8, 16)))
        if re.search("[0-9]", value) and re.search("[a-z]", value) and re.search("[A-Z]", value):
            return value


def _case(rng):
    """``(text, value in two parts, encoded copy of one or both or None)``: the value after the name of a secret, its parts
    joined in some way, among blocks of ordinary text. A line no rule matches is not made: it leaves with and without the
    mask, and it may stand above another that matches."""
    while True:
        a, b, copy = _value(rng), _value(rng), None
        if rng.random() < .25:
            n = rng.randint(1, len(a) - 1)
            a = a[:n] + rng.choice("@_-+/.!%&=$#*") + a[n:]
        quote = rng.choice(_QUOTES)
        half = len(quote) // 2
        secret = rng.choice(_KEYS) + quote[:half] + a + rng.choice(_JOINERS) + b + quote[half:] + rng.choice(_ENDS)
        if rng.random() < .25:
            secret = rng.choice(["> ", "  ", "- ", "| x | ", "    "]) + secret
        if not egress_rules(secret):
            continue
        before = [rng.choice(_BLOCKS)(rng) for _ in range(rng.randint(0, 4))]
        if rng.random() < .6:
            copy = _ENCODED[rng.choice([*_ENCODED])](rng.choice([a, b, a + b]))
            line = rng.choice(["it was {} before", "{}", "- {}", "| old | {} |", "see {}, then go", "> {}"])
            before.insert(rng.randint(0, len(before)), line.format(copy))
        after = [rng.choice(_BLOCKS)(rng) for _ in range(rng.randint(0, 3))]
        if rng.random() < .2:
            after.append("API_TOKEN=" + _value(rng))
        text = rng.choice(["\n", "\n\n"]).join([*before, secret, *after])
        text = text.replace("\n", "\r\n") if rng.random() < .08 else text
        if egress_rules(text):   # an address elsewhere in it may turn the rule off
            return text, (a, b), copy


def _texts_in(value):
    """Every description, comment and title in a request."""
    if isinstance(value, dict):
        for key, item in value.items():
            yield from [item] if key in ("description", "body", "title") and isinstance(item, str) else _texts_in(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _texts_in(item)


@pytest.mark.parametrize("seed", range(6))
def test_no_four_characters_of_a_value_nor_an_encoded_copy_leave(fake, seed):
    rng = random.Random(seed)
    cases = [_case(rng) for _ in range(300)]
    for n, (text, _, _) in enumerate(cases):
        if n < 100:
            _card(f"job {n}", text)
            continue
        if n % 25 == 0:
            talk = _card(f"talk {n}", "plain")
        _comment(talk, text)
    _sync(code=3)
    sent = "\n".join({*_texts_in(fake.requests), *(str(i["description"]) for i in fake.issues.values()),
                      *(c["body"] for c in fake.comments.values())})
    ours = " ".join(_WORDS) + km.MARK + "".join(make(rng) for make in _BLOCKS for _ in range(20))
    left = [(text, copy) for text, parts, copy in cases if copy and copy in sent or any(
        run[n:n + 4] in sent and run[n:n + 4] not in ours
        for part in parts for run in re.findall("[A-Za-z0-9]{4,}", part) for n in range(len(run) - 3))]
    assert not left, left[:3]
    everything = json.dumps(fake.requests, ensure_ascii=False)
    assert not [part for _, parts, _ in cases for part in parts if part in everything]
    assert sent.count(km.MARK) > 40
