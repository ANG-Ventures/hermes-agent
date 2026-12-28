"""``masked_texts: true``: nothing from the first line that matches a secret pattern on leaves, whatever stands there, and
what stands before it holds no part of a value (t_c4661322, the two reads of hermes-agent#1753). What leaves is asked of
the recorded requests of a real ``linear-sync``. Every value is made up.
"""
from __future__ import annotations

import base64
import json
import pathlib
import random
import string
import sys
import time
from urllib.parse import quote

import pytest

from agent.redact import egress_rules
from hermes_cli import kanban_linear_mask as km
from tests.hermes_cli import test_kanban_linear_masked_texts as masked_tests
from tests.hermes_cli.test_kanban_linear_masked_texts import _cut, _sync
from tests.hermes_cli.test_kanban_linear_secret_release import _card, _comment

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")

board, unswitched, fake = masked_tests.board, masked_tests.unswitched, masked_tests.fake   # fixtures

A, B, C = "Zq8vTn3kLw5x", "Hm4cYs9dGf2j", "Bw6nXe4tKq9s"

# The attack texts of the two reads (``first``: 31, ``second``: 316) and 34 of our own, by name, with <A> and <B> for the
# two parts of a value; ``reader_lines``: the lines the second read put its random values in.
ATTACKS = json.loads((pathlib.Path(__file__).parents[1] / "fixtures/linear_mask_attack_texts.json").read_text("utf-8"))
TEXTS = [text.replace("<LONG>", "x" * 30000) for group in ("first", "own", "second") for text in ATTACKS[group].values()]


def _like(value, rng):
    """Another value of the same shape: on one card a value hidden in one text is hidden in the others."""
    return "".join(rng.choice(string.digits if c.isdigit() else "abcdefghjkmnpqrstuvwxyz" if c.islower()
                              else "ABCDEFGHJKLMNPQRSTUVWXYZ") for c in value)


def _pieces(*parts):
    return {part[i:i + 6] for part in parts for i in range(len(part) - 5)}


def _nothing_leaves(fake, cases, bodies):
    """Send ``cases``, ``(text, pieces of its values)``: the first ``bodies`` as cards, the others as comments on cards that
    do go out. No piece is in any recorded request, nor in what Linear holds. How many went out with a mark."""
    for n, (text, _) in enumerate(cases[:bodies]):
        _card(f"job {n}", text)
    for n, (text, _) in enumerate(cases[bodies:]):
        if n % 30 == 0:
            talk = _card(f"talk {n}", "plain")
        _comment(talk, text)
    _sync(code=3)
    held = [*(str(issue["description"]) for issue in fake.issues.values()), *(c["body"] for c in fake.comments.values())]
    sent = json.dumps([fake.requests, held], ensure_ascii=False)
    left = [text for text, pieces in cases if any(json.dumps(p, ensure_ascii=False)[1:-1] in sent for p in pieces)]
    assert not left, left[:3]
    return sum(km.MARK in text for text in held)


@pytest.mark.parametrize("part", range(2))
@pytest.mark.parametrize("place,marked", [("{}", 0), ("Look here.\n\n{}", 100), ("Look here.\n\n{}\n\nDB_PASSWORD=<C>", 100)],
                         ids=["alone", "after a line", "before a match"])
def test_no_part_of_a_value_of_the_two_reads_leaves(fake, place, marked, part):
    """Each of the 381 texts as a body and as a comment, alone and with lines around it."""
    rng, cases = random.Random(part), []
    for text in TEXTS[part::2]:
        a, b, c = (_like(value, rng) for value in (A, B, C))
        text = place.replace("{}", text).replace("<A>", a).replace("<B>", b).replace("<C>", c)
        for old, new in ((A[:7], a[:7]), (A[7:], a[7:]), (B[:6], b[:6]), (B[6:], b[6:])):
            text = text.replace(old, new)
        if egress_rules(text):   # else it leaves in full with and without the switch
            cases.append((text, _pieces(a, b, c)))
    assert len(cases) > 180
    assert _nothing_leaves(fake, cases * 2, len(cases)) >= marked


@pytest.mark.parametrize("glued", ["{}**", "**{}**", "{}|", "_{}_", "{}\u201d", "$({}$"])
@pytest.mark.parametrize("copy", ["plain", "hex", "base64", "base32"])
@pytest.mark.parametrize("value", ["WeS#kRD6V!JnLD2d", "K7mN:Q5rP", "K7m=N,Q5|rP"])   # ef31a0e6d300: a sign words are split at
def test_an_encoded_copy_of_a_value_with_signs_on_a_line_after_the_match_withholds_the_text(board, value, copy, glued):
    """No rule names this one, so all that is known of it is the word it is part of."""
    raw = value.encode()
    seen = {"plain": value, "hex": raw.hex(), "base64": base64.b64encode(raw).decode(), "base32": base64.b32encode(raw).decode()}
    text = f"Look here.\nit was {{}} before\nDB_PASSWORD={A}\nand {glued.format(value)} too"
    assert km.mask(text.format("x"))[0] == _cut("Look here.\nit was x before")
    assert km.mask(text.format(seen[copy])) is None


@pytest.mark.parametrize("value,most", [("ab", 2000), (f"{A}{B}\nmore\nDB_PASSWORD=", 160)], ids=["one", "many"])
def test_more_behind_the_keys_than_can_be_looked_for_withholds_the_text(board, value, most):
    """A long value costs seconds of work for each text it is looked for in."""
    rng, text = random.Random(1), "Look here.\nDB_PASSWORD="
    assert km.mask(text + value * (most // 2))[0] == _cut("Look here.")
    long = text + "".join(value if value == "ab" else _like(value[:24], rng) + value[24:] for _ in range(most + 20))
    assert egress_rules(long) and km.mask(long) is None


# --- random texts -------------------------------------------------------------------------------------------------

_LETTERS = "abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_SIGNS = "_-.=/+@#%!:$~?*,&^"
_ENDS = [*"\\+.&,^|`:;-/=~*%@!?)([{_#$→", "  ", "<br>", "\t", " \\", " +", " &", " .", "'s", "\u200b", "\xa0"]
_BREAKS = ["\n"] * 8 + ["\r\n", "\r", "\u2028", "\x85", "\v", "\f"]
_STARTS = ["", "  ", "    ", "\t", "+ ", "+", "'", '"', "`", ")", "]", "}", "& ", ". ", ", ", "| ", "\u200b", "\xa0", "\ufeff", "-",
           "1.", "=", "===\n", "= ", "; ", "/", "> ", "# ", "- ", "* ", "```\n", "~~~\n", "1. ", "|  | ", "rest: ", "- rest ",
           "# rest ", "> rest ", "| x | ", "\n", "\n```\n", "\nthen ", "1. rest ", '"k": "', "host=", "PORT="]
_AROUND = [*"\"'`", '"""', "“”", "()", "[]", "{}", "<>"]
# What may stand between the name of a secret and its value.
_FORMS = [": |\n  %s", ":\n%s", ' += "%s"', '+="%s"', " <<EOF\n%s\nEOF", ' := "%s"', ' => "%s"', " (prod): %s", " -> %s",
          " is %s", " ?= %s", " ||= '%s'", " = {\n '%s' }", " = [\n '%s' ]", " = f(\n '%s')", ': "%s x\nfoo"', ":\n- %s",
          ", %s", "\t%s", "=$(cat <<'E'\n%s\nE\n)", " = @'\n%s\n'@", ": |\n\n  %s", "`\n%s", ":** \n%s", "：%s", "…\n%s",
          " here:\n%s", " for the db\n\n%s"]
_KEYS = ["password", "DB_PASSWORD", "client_secret", "api_key", "token", "auth", "private_key", "pass", "PW", "secret",
         "credentials", "passphrase", "access_key", "session_key", "jwt", "cookie", "Authorization", "bearer", "authkey", "pin",
         "dsn", "webhook", "signature", "mam_id", "cf_clearance", "apiKey", "privateKey"]
_PROSE = ["Look here.", "- first", "Run `ls` now.", "It's (nearly) done:", "| k | v |\n|---|---|\n| a | b |", "# Steps\n",
          "max_tokens: 4096", "```\nls\n```", "The password reset works.", "see https://db.example/x?page=2"]


def _case(rng):
    """A value in two parts, on two lines in some way, after some lines: ordinary ones, one with a secret no rule matches, a
    copy of a part. ``(text, pieces)``."""
    while True:
        odd = rng.choice([0, 0.1])
        value = "".join(rng.choice(_SIGNS if rng.random() < odd else _LETTERS) for _ in range(rng.randint(14, 30)))
        cut = rng.randint(1, len(value) - 1)
        a, b, c = value[:cut], value[cut:], _like(C, rng)
        joined = a + rng.choice(["", *_ENDS]) + rng.choice(_BREAKS) + rng.choice(_STARTS) + b
        if rng.random() < 0.3:
            sign = rng.choice(_AROUND)
            joined = sign[0] * (len(sign) or 1) + joined + sign[-1] if len(sign) != 3 else sign + joined + sign
        text = rng.choice(ATTACKS["reader_lines"]).format(joined + rng.choice(["", "", " more", ": x", " | y |"]))
        if rng.random() < 0.3:
            text = rng.choice(["> ", "  ", "- ", "| "]) + text.replace("\n", "\n" + rng.choice(["> ", "  "]))
        before = rng.sample(_PROSE, rng.randint(0, 3))
        if rng.random() < 0.3:
            before.insert(rng.randint(0, len(before)), rng.choice(_KEYS) + rng.choice(_FORMS) % c)
        if rng.random() < 0.2:
            before += [f"it was {copy}, I think" for copy in (a, b) if len(copy) > 11 and copy.isalnum()]
        text = "\n".join([*before, text]) + rng.choice(["", "\nend", "\n\nmore text", "\n- next"])
        if egress_rules(text):
            return text, _pieces(a, b, c)


@pytest.mark.parametrize("seed", range(5))
def test_no_part_of_a_value_that_goes_on_in_any_way_leaves(fake, seed):
    """2,000 random texts over the five seeds, 180 bodies and 220 comments each."""
    rng = random.Random(seed)
    assert _nothing_leaves(fake, [_case(rng) for _ in range(400)], 180) > 60


def test_no_part_leaves_the_mask_itself(board):
    """The same on 5,000 more, asked of the mask alone."""
    rng, masked = random.Random(99), 0
    for _ in range(5000):
        text, pieces = _case(rng)
        made = km.mask(text)
        assert made is None or not [p for p in pieces if p in made[0]], text
        masked += made is not None
    assert masked > 1000


# --- the lines before the match ------------------------------------------------------------------------------------

_V = "Zq8v@Tn3k_Lw5x"
_COPIES = {
    "plain": _V, "upper": _V.upper(), "markdown": _V.replace("_", "\\_").replace("@", "\\@"), "percent": quote(_V, safe=""),
    "percent twice": quote(quote(_V, safe=""), safe=""), "entities": "".join(f"&#{ord(c)};" for c in _V),
    "hex entities": "".join(f"&#x{ord(c):x};" for c in _V), "named entities": _V.replace("@", "&commat;").replace("_", "&lowbar;"),
    "backslash x": "".join(f"\\x{ord(c):02x}" for c in _V), "backslash u": "".join(f"\\u{ord(c):04x}" for c in _V),
    "backslash u{}": "".join(f"\\u{{{ord(c):x}}}" for c in _V), "backslash U": "".join(f"\\U{ord(c):08x}" for c in _V),
    "base64": base64.b64encode(_V.encode()).decode(), "base64url": base64.urlsafe_b64encode(_V.encode()).decode().rstrip("="),
    **{f"base64 of {user}:": base64.b64encode(f"{user}:{_V}\n".encode()).decode() for user in ("a", "ab", "app")},
    **{f"base64 of {code}": base64.b64encode(_V.encode(code)).decode() for code in ("utf-16-le", "utf-16-be", "utf-16")},
    "base32": base64.b32encode(_V.encode()).decode(), "base32 lower": base64.b32encode(_V.encode()).decode().rstrip("=").lower(),
    **{f"base32 of {user}:": base64.b32encode(f"{user}:{_V}".encode()).decode() for user in ("", "a", "ab", "app", "root")},
    "hex dots": _V.encode().hex("."), "hex": _V.encode().hex(), "hex upper": _V.encode().hex(":").upper(), "hex of user:": f"app:{_V}".encode().hex(),
    **{f"with {name}": _V[:7] + sign + _V[7:] for name, sign in {
        "soft hyphen": "\xad", "joiner": "\u200d", "zero-width space": "\u200b", "shy": "&shy;", "wbr": "<wbr>", "tags": "<b></b>",
        "comment": "<!-- -->", "sign in a comment": "<!-- a > b -->", "sign in a tag": "<span title='a>b'>",
        "sign in a tag twice": '<a href="x" title="<b> > c">', "tag character": "\U000e0061", "break": "\n", "stars": "**", "space": " "}.items()},
    "link": f"[{_V[:5]}](https://x.example/a_(b)?c=1 \"so (it) is\"){_V[5:]}", "link inside": f"{_V[:3]}[{_V[3:9]}][1]{_V[9:]}",
}


def test_a_copy_of_the_value_before_the_match_withholds_the_text(board):
    for text in (f"DB_PASSWORD={_V}", f"API_TOKEN={C}\nmore\nDB_PASSWORD={_V} is old"):
        assert not [name for name, copy in _COPIES.items() if km.mask(f"Look here.\nso it was {copy} then\nok\n{text}")]
        assert km.mask(f"Look here.\nso it was that then\nok\n{text}")[0] == _cut("Look here.\nso it was that then\nok")


def test_a_copy_of_a_short_value_before_the_match_withholds_the_text(board):
    copies = ["ab1!", "AB1!", "ab1\\!", "ab1%21", "a\u200db1!", "a<b></b>b1!", "a\U000e0061b1!", "YWIxIQ==", "YXBwOmFiMSE=", "61623121"]
    assert not [copy for copy in copies if km.mask(f"Look here.\nso {copy} then\nDB_PASSWORD=ab1!")]
    assert km.mask("Look here.\nso cab1!s then\nDB_PASSWORD=ab1!") is not None


def test_a_value_over_two_lines_or_beside_an_address_is_found(board):
    text = f'one\n"passkey": "{A}\n{B}"'
    assert km._matches(text)[:2] == (1, {f"{A}\n{B}", A, B}) and km.mask(text)[0] == _cut("one")
    assert km.mask(f'one\n"passkey": "ab\n{A}{B}"') is None        # the filter shows its first characters without the break
    text = f"one\nit was correcthorse once\npassword: correcthorse\nsee https://db.example\nDB_PASSWORD={A}"
    assert km._matches(text)[0] == 2 and km.mask(text) is None    # the address turns the rule for the third line off


def test_a_copy_of_the_part_no_rule_sees_withholds_the_text(board):
    assert km.mask(f"it was {B}, once\nDB_PASSWORD={A}\n{B}") is None
    assert km.mask(f"it was {B}, once\npassword: |\n  {B}") is None
    assert km.mask(f"for t_c4661322 once\nDB_PASSWORD={A}\nt_c4661322")[0] == _cut("for t_c4661322 once")


def test_a_secret_named_before_the_match_is_cut_off_with_its_value(board):
    made = {key + form: km.mask(f"Look here.\n{key}{form % B}\nok\nDB_PASSWORD={A}") for key in _KEYS for form in _FORMS}
    assert not [name for name, m in made.items() if m and m[0] != _cut("Look here.")] and any(made.values())


_OPENED = [
    f"password:\n{B}\nDB_PASSWORD={A}", f"the token\n\n  {B}\n\nDB_PASSWORD={A}", f"API_KEY=\nDB_PASSWORD={A}",
    f"postgres://app\n:{B}@db.example/x\nDB_PASSWORD={A}", f"postgres://app:{B[:5]}\n{B[5:]}@db.example/x\nDB_PASSWORD={A}",
    f"password: {B}\nsee https://db.example\nDB_PASSWORD={A}",         # the address turns the rule for the first line off
    f"cfg = \"\"\"\n\nDB_PASSWORD={A}\n\"\"\"", f"x = f(\n(\nDB_PASSWORD={A}\n))", f"say \"it is\n> \nDB_PASSWORD={A}\"",
    f"~~~~\n~~~\nls\nDB_PASSWORD={A}\n~~~~", f"- ```\n  ls\nDB_PASSWORD={A}",
]


def test_the_lines_that_open_what_the_match_stands_in_are_cut_off_too(board):
    for n, text in enumerate(_OPENED):   # the first two with two lines more, which may hold what the label names
        head = "Look here.\none\ntwo" if n < 2 else "Look here."
        assert km.mask(text) is None and km.mask(f"{head}\n{text}")[0] == _cut("Look here."), text


# --- a part of a value before the match, and what is glued to the value on its line -----------------------------------

_GLUED = ["{}</code>", "{}<br>next", "{}**", "*{}*", "{}__", "{}_", "{}~~", "|{}|", "{}/", "{}](https://x.example)", "{}(old)", "{}#old",
          "{}-old", "{}\u2014old", "{}\u2192new", "{}'s", "\u201c{}\u201d", "{}+", "{}&&run", "{};next", "{}\u200b", "{}\u3002", "{}&nbsp;old",
          "old-{}", "{} old", "{}@db.example/x"]


@pytest.mark.parametrize("value", [A, "correcthorse", "Zq8v!T", "ab-c1"], ids=["odd", "words", "short", "shorter parts"])
def test_a_copy_of_a_value_with_something_glued_to_it_withholds_the_text(board, value):
    copies = {"plain": value, "base64": base64.b64encode(value.encode()).decode(), "hex": value.encode().hex(),
              "base64 of app:": base64.b64encode(f"app:{value}".encode()).decode(),
              "base32": base64.b32encode(value.encode()).decode()}
    texts = {(glue, name): f"Look here.\nit was {copy} once\nmore\nDB_PASSWORD={glue.format(value)}"
             for glue in _GLUED for name, copy in copies.items()}
    assert all(map(egress_rules, texts.values()))
    assert not [name for name, text in texts.items() if km.mask(text)]
    fine = [km.mask(f"Look here.\nit was that once\nmore\nDB_PASSWORD={glue.format(value)}") for glue in _GLUED]
    assert sum(made is not None for made in fine) >= len(_GLUED) - 5   # a value the rules do not show whole


@pytest.mark.parametrize("line", ["DB_PASSWORD=<code>{}</code>", "DB_PASSWORD=a{}b", "pass" "word: Hm4cYs9dGf2j -> {}"],
                         ids=["in a tag", "letters glued on", "second on the line"])
def test_a_copy_of_a_value_without_four_letters_in_a_row_withholds_the_text(board, line):
    """A value such as x9!Kq#2vR has no piece of four letters or digits: six characters of it with a sign are looked for."""
    value = "x9!Kq#2vR"
    assert km.mask(f"Look here.\nit was {value} before\n{line.format(value)}") is None
    assert km.mask(f"Look here.\nit was that before\n{line.format(value)}") is not None


@pytest.mark.parametrize("word", ["(t_32ffa793),", "max_tokens=4096", "mask.py:1234", "localhost:8080", "**mask.py:1234**", "`mask.py:1234`"])
def test_an_ordinary_word_behind_the_mark_that_stands_above_it_too_withholds_nothing(board, word):
    """A card id in brackets, a setting, a file and line: made of ordinary parts only, so no value to look for above."""
    text = f"Follows {word} on the board.\nDB_PASSWORD={A}\nSee also {word} then restart."
    assert km.mask(text)[0] == _cut(f"Follows {word} on the board.")


def test_a_part_of_a_value_before_the_match_withholds_the_text(board):
    """Also cut where no sign stands, and the words on the matching line after its first value."""
    for value, part in ((A + B, A), (A + B, B), (A + B, A[:4]), ("ab-c1.d2/e3-f4", "ab-c1"), ("ab-c1.d2/e3-f4", "e3-f4")):
        for copy in (part, part.upper(), base64.b64encode(part.encode()).decode(), part.encode().hex(),
                     base64.b32encode(part.encode()).decode()):
            assert km.mask(f"Look here.\nit was {copy} once\nmore\nDB_PASSWORD={value}") is None, (value, copy)
    half = base64.b64encode(B.encode()).decode()                    # of the part behind the sign, where the rule stops
    assert km.mask(f"Look here.\nit was {half} once\nsecret: <Zq8vTnk&{C}{B}>,") is None
    assert km.mask("Look here.\nnot the battery\nDB_PASSWORD=correct horse battery staple") is None
    assert km.mask(f"it was {base64.b64encode(B.encode()).decode()} once\nDB_PASSWORD={A}\n{B}") is None    # B: no rule sees it


@pytest.mark.parametrize("label", ["is the password", "# password", "creds:", "Kennwort:", "(that was the DB_PASSWORD)", "passwords above:", "password above",
                                   "- name: API_KEY", "**Contrase\xf1a**"])
def test_what_stands_above_a_label_without_a_value_is_cut_off(board, label):
    for above in (C, "correcthorse", '"correct horse"', "- correcthorse\n  for staging", "correcthorse\n\n---"):
        assert km.mask(f"Look here.\nand here\n{above}\n{label}\nDB_PASSWORD={A}")[0] in (_cut("Look here."), _cut("Look here.\nand here"))
    assert km.mask(f"correcthorse\n{label}\nok\nDB_PASSWORD={A}") is None


@pytest.mark.parametrize("text", [
    "curl -" "u app:correcthorse https://x.example", "curl --us" "er 'app:correcthorse' x.example", "mysql -uapp -pcorrecthorse db",
    "sshpass -p correcthorse ssh x", '{\n"value": "correcthorse",\n"a": 1,\n"b": [1],\n"c": 3,\n"name": "password"\n}',
    '[\n  {\n    "value": "correcthorse",\n    "name": "DB_PASSWORD",\n    "on": true\n  }\n]'])
def test_a_value_that_stands_before_its_name_or_in_a_flag_is_cut_off(board, text):
    assert km.mask(f"Look here.\nand here\n{text}\nDB_PASSWORD={A}")[0] in (_cut("Look here."), _cut("Look here.\nand here"))
    assert km.mask(f"docker run -u 1000:1000 x\nmkdir -p a\nDB_PASSWORD={A}")[0] == _cut("docker run -u 1000:1000 x\nmkdir -p a")


def test_the_checks_are_linear_in_a_long_line(board):
    """A line made to backtrack: no answer is asked, only that there is one soon."""
    began = time.process_time()
    for piece in ("!", "| ", "\"", "a_", "password ", "\"' ", "://a:", "[ ", "> ", "%25", "&amp;", "\\\\", "key_", "token a", "<!--", "<a ",
                  "'\"<a", "[a](", "[", "<a '", "mysql ", "-u a:", "key_a", "creds ", "a-", "}{"):
        line = piece * 20000 + "\t."
        km._before([line, line], 2), km._shown(line, {A}), km._odd_words(line), km._part_shown(line, {A, line[:9000]}, {line})
    assert time.process_time() - began < 60
