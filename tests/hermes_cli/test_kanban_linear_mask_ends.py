"""``masked_texts: true``: a line is masked only when its value is proven to end there (t_c4661322, the read of
hermes-agent#1753). What leaves is asked of the recorded requests of a real ``linear-sync``. Every value is made up.
"""
from __future__ import annotations

import json
import random
import sys

import pytest

from agent.redact import egress_rules
from hermes_cli import kanban_linear_mask as km, kanban_linear_mask_ends as ends, kanban_linear_out as lo
from tests.hermes_cli import test_kanban_linear_masked_texts as masked_tests
from tests.hermes_cli.test_kanban_linear_masked_texts import _config, _gate, _mark, _sync
from tests.hermes_cli.test_kanban_linear_secret_release import _card, _comment

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")

board, unswitched, fake = masked_tests.board, masked_tests.unswitched, masked_tests.fake   # fixtures

A, B = "Zq8vTn3kLw5x", "Hm4cYs9dGf2j"

# The 31 shapes of the read whose second part left, by the names of its probes.
LEAKED = {
    "pem_label": f"private_key: {A}\n{B}\nend",
    "url_wrap_plus": f"DB_PASSWORD=TestOnlyValue77\nsee postgres://app:{A}\n{B}@db.example/x",
    "hardwrap": f"password={A}\n{B}\nend",
    "hardwrap_list": f"- DB_PASSWORD={A}\n  {B}\n- n",
    "hardwrap_auth": "Authorization: Basic " + f"{A}{A}\n{B}{B}==\nend",
    "b64wrap": f"DB_SECRET={A * 5}\n{B * 5}\n{B}==",
    "backtick_js": f"const DB_PASSWORD=`{A}\n{B}`;\nend",
    "backtick_md": f"run `DB_PASSWORD={A}\n{B}` now",
    "ps_bt": f"DB_PASSWORD={A} `\n{B}\nend",
    "plus_tight": f'DB_PASSWORD="{A}"+\n"{B}"\nend',
    "php_dot": f'DB_PASSWORD="{A}" .\n"{B}"\nend',
    "next_plus": f'DB_PASSWORD="{A}"\n+ "{B}"\nend',
    "amp": f'DB_PASSWORD="{A}" &\n"{B}"\nend',
    "paren": f'DB_PASSWORD=("{A}"\n"{B}")\nend',
    "array": f"DB_PASSWORDS=({A}\n{B})\nend",
    "flow": f"password: [{A},\n{B}]\nend",
    "comma": f"passwords: {A},\n{B}\nend",
    "apos": f"DB_PASSWORD={A}'s\n{B}'\nend",
    "caret": f"set DB_PASSWORD={A}^\n{B}\nend",
    "slash": f"DB_PASSWORD={A}/\n{B}",
    "dash": f"DB_PASSWORD={A}-\n{B}",
    "brace": f"password: {{a: {A},\nb: {B}}}",
    "keynext": f"password:\n{A}\nDB_PASSWORD={B}",
    "keynext_ind": f"password:\n  {A}\nDB_PASSWORD={B}",
    "yaml_tab": f"    password: {A}\n\t{B}",
    "br": f"password={A}<br>\n{B}",
    "md2sp": f"password={A}  \n{B}",
    "html_comment": f"DB_PASSWORD={A} <!--\n{B}",
    "tilde": f"password={A}\n~~~\n{B}",
    "md_esc": f"DB_PASSWORD=ab_{A}\nab\\_{A}",
    "urlenc": f"DB_PASSWORD=a@{A}\na%40{A}",
}

# One per condition where a blank line, a list or a pair after it does not help.
OPEN = {
    "odd quote before a blank line": f"5\" disk DB_PASSWORD=\"{A}\n\n{B}\"",
    "open bracket before a blank line": f"DB_PASSWORD=({A}\n\n{B})",
    "a contraction in the value": f"DB_PASSWORD={A}'s\n\n{B}'",
    "joined before a blank line": f"DB_PASSWORD={A} +\n\n{B}",
    "a quote after a blank line": f"DB_PASSWORD=\"{A}\"\n\n\"{B}\"",
    "deeper after a blank line": f"- password: {A}\n\n    {B}\nDB_PASSWORD={A}",
    "a line break before a list": f"DB_PASSWORD={A}  \n- then {B}",
    "a tab before a list": f"DB_PASSWORD={A}\t\n- then {B}",
    "a here-document after the value": f"DB_PASSWORD={A} <<EOF\n\nthen {B}\nEOF",
    "an odd quote before a sentence": f"5\" disk DB_PASSWORD=\"{A}\n\nthen {B}\"",
    "a quote opened before the key": f"say \"set DB_PASSWORD={A}\n\nthen {B}\"",
    "an open bracket before a sentence": f"DB_PASSWORD=({A}\n\nthen {B})",
    "a deeper sentence": f"password: {A}\n\n  then {B}",
    "a deeper sentence in a quote": f"> DB_PASSWORD={A}\n>\n>   then {B}",
    "an operator before a sentence": f"DB_PASSWORD={A}\n\n+ then {B}",
    "one word after a blank line": f"DB_PASSWORD={A}\n\n{B}",
    "a list of the parts": f"DB_PASSWORD={A}\n- {B}",
    "a list item that starts with it": f"DB_PASSWORD={A}\n- {B} is the rest",
    "a deeper quote": f"DB_PASSWORD={A}\n> {B}",
    "a wrapped cell": f"| db | DB_PASSWORD={A} |\n|  | {B} |",
    "an open cell": f"| db | DB_PASSWORD={A}\n- it is {B} |",
    "a new code block": f"DB_PASSWORD={A}\n```\n{B}\n```",
    "a value with an equals sign": f"DB_PASSWORD={A}\nab=c{B}",
    "a here-document": f"password: <<EOF\n\nit is {B}\nEOF",
    "a yaml tag": f"password: !!str\n- {B}\nDB_PASSWORD={A}",
    "only the scheme": f"Authorization: Basic\n{B}\nDB_PASSWORD={A}",
    "a table head": f"| password |\n| {B} |\n\nDB_PASSWORD={A}",
    "a list item no rule matches": f"- password: {A}\n\nDB_PASSWORD={B}",
    "a cell no rule matches": f"| password: | {A} |\n\nDB_PASSWORD={B}",
    "xml no rule matches": f"<password>{A}</password>\n\nDB_PASSWORD={B}",
    "a value that holds a key": f"x {{\"password\": \"{A}[\n  /PW={B}\"}}",
    "a url cut before its colon": f"postgres://app\n:{B}@db.example/x\n\nDB_PASSWORD={A}",
    "a copy over two lines": f"DB_PASSWORD={A}\n\nit is {A[:7]}\n{A[7:]}",
    "a copy with spaces": f"DB_PASSWORD={A}\n\nit is {' '.join(A)}\n{B}",
}


def _masked(text):
    made = km.mask(text)
    return made and made[0]


def test_a_text_whose_value_is_not_proven_to_end_is_withheld_whole(fake):
    shapes = {**LEAKED, **OPEN}
    assert len(LEAKED) == 31 and not [name for name, text in shapes.items() if not egress_rules(text)]
    assert not {name: got for name, text in shapes.items() if (got := _masked(text))}
    cards = [_card(f"job {n}", text) for n, text in enumerate(shapes.values())]
    talk = _card("talk", "plain")
    for text in shapes.values():
        _comment(talk, text)
    _sync(code=3)
    sent = fake.sent_text()
    assert A not in sent and B not in sent and "rest of line withheld" not in sent and fake.comments == {}
    assert {_gate(card) for card in cards} == {lo.REFUSE_PENDING} and len(fake.issues) == 1


@pytest.mark.parametrize("after", [
    "", "\n", "\n\nThen restart it.", "\n\r\nThen restart it.", "\n\n- `a` list", "\n\n```\ncode\n```", "\n# Next steps",
    "\n- next", "\n* then restart it", "\n2. then restart it", "\n- [ ] then restart it", "\n- **Next:** restart it",
    "\nDB_HOST=db.example", "\nport: 5432", "\nuser = \"app\"", "\n\"port\": 5432", "\n> somebody said it", "\n| k | v |",
])
@pytest.mark.parametrize("line", [f"DB_PASSWORD={A}", f"password: '{A}'", f"see (DB_PASSWORD={A}) in Ace's file",
                                  "Authorization: Basic " + A, f"1) at postgres://app:{A}@db.example/x now"])
def test_a_line_that_is_complete_before_a_block_of_its_own_is_still_masked(board, line, after):
    sent, hidden, _ = km.mask(line + after)
    assert A not in sent and sent.endswith(_mark() + after) and km._restored(sent, hidden) == line + after


@pytest.mark.parametrize("text,want", [
    (f"- DB_PASSWORD={A}\n- next", f"- {_mark()}\n- next"),
    (f"> DB_PASSWORD={A}\n>\n> next one", f"> {_mark()}\n>\n> next one"),
    (f"| k | v |\n|---|---|\n| db | DB_PASSWORD={A} |\n| b | c |", f"| k | v |\n|---|---|\n| db | {_mark()}\n| b | c |"),
    (f"max_tokens: 4096\ntokens=500, tries=2\n\nDB_PASSWORD={A}", f"max_tokens: 4096\ntokens=500, tries=2\n\n{_mark()}"),
    (f"```sh\nexport DB_PASSWORD={A}\n```\nok", f"```sh\nexport {_mark()}\n```\nok"),
    *((f"DB_PASSWORD={value}\n\ncopy {copy} here\n\nok then", f"{_mark(1, 2)}\n\n{_mark(2, 2)}\n\nok then")
      for value, copy in ((f"a@{A}", f"a%40{A}"), (f"a@{A}", f"a%2540{A}"), (f"a@{A}", f"a\\u0040{A}"),
                          (f"a@{A}", f"a&#64;{A}"), (f"ab_{A}", f"ab\\_{A}"), ("ab*c!", "ab\\*c\\!"))),
])
def test_blocks_and_encoded_copies_are_masked_line_by_line(board, text, want):
    assert _masked(text) == want


@pytest.mark.parametrize("text", [
    f'{{\n  "user": "x",\n  "password": "{A}",\n  "note": "ok"\n}}',            # a comma, or the closing bracket after it
    f'{{\n  "user": "x",\n  "password": "{A}"\n}}',
    f'{{"password": [\n"{A}",\n"{B}"\n]}}', f'{{"password": ["{A}",\n"{B}"]}}',
    f"DB_PASSWORD={A}\nThen restart it.", f"DB_PASSWORD={A}.\n\nThen restart it.",
    f"The new token\n\nDB_PASSWORD={A}",
])
def test_good_texts_that_are_withheld_because_nothing_proves_them(board, text):
    assert km.mask(text) is None


# --- the property -------------------------------------------------------------------------------------------------

_LETTERS = "abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_SIGNS = "_-.=/+@#%!:$~?*,&^"
_LINES = ["DB_PASSWORD={}", "password: {}", 'DB_PASSWORD="{}"', "export API_TOKEN='{}'", "DB_PASSWORD={} is old",
          "Authorization: Bearer {}", "postgres://app:{}@db.example/x", '{{"password": "{}"}}', "secret = {}"]
_ENDS = ["\\", "+", ".", "&", ",", "^", "|", "`", "  ", "<br>", "-", "/", "=", ":", ";", "(", "[", "{", "\t", "→"]
_QUOTES = [*"\"'`", '"""', "“”"]
_BRACKETS = ["()", "[]", "{}", "<>"]


def _joined(rng, a, b):
    """``a`` and ``b`` as two parts of one value: on two lines, or beside each other with a tab."""
    line = rng.choice(["\n", "\n", "\r\n"]) + rng.choice(["", "", "  ", "    ", "\t"])
    sign, quote, pair = rng.choice(_ENDS), rng.choice(_QUOTES), rng.choice(_BRACKETS)
    start, stop = (quote[0], quote[-1]) if quote == "“”" else (quote, quote)
    gap = rng.choice(["", " "])
    return rng.choice([
        f"{a}{line}{b}", f"{a}{gap}{sign}{line}{b}", f"{a}{line}{sign}{gap}{b}", f"{start}{a}{line}{b}{stop}",
        f"{start}{a}{stop}{gap}{sign}{line}{start}{b}{stop}", f"{start}{a}{stop}{line}{start}{b}{stop}",
        f"{pair[0]}{a}{line}{b}{pair[1]}", f"{pair[0]}{a},{line}{b}{pair[1]}", f"{a}\t{b}"])


def _placed(rng, text):
    lines = text.split("\n")
    text = rng.choice([
        text, "- first\n- " + rng.choice(["\n", "\n  "]).join(lines), "\n".join(f"> {line}" for line in lines),
        f"| k | v |\n|---|---|\n| db | {text} |\n| b | c |", f"```\n{text}\n```",
        "| k | v |\n|---|---|\n| db | " + " |\n|  | ".join(lines) + " |\n| b | c |"])
    return rng.choice(["", "See this.\n\n"]) + text + rng.choice(["", "\nend", "\n\nmore text", "\n- next"])


def _case(rng):
    while True:
        odd = rng.choice([0, 0.1])
        value = "".join(rng.choice(_SIGNS if rng.random() < odd else _LETTERS) for _ in range(rng.randint(14, 30)))
        cut = rng.randint(1, len(value) - 1)
        text = _placed(rng, rng.choice(_LINES).format(_joined(rng, value[:cut], value[cut:])))
        if egress_rules(text):   # else it leaves in full with and without the switch
            return text, [part[i:i + 6] for part in (value[:cut], value[cut:]) for i in range(len(part) - 5)]


@pytest.mark.parametrize("seed", range(5))
def test_no_part_of_a_value_that_goes_on_in_any_way_leaves(fake, seed):
    """2,450 random texts over the five seeds: bodies of cards of their own, and comments on cards that do go out."""
    rng, cases = random.Random(seed), []
    for n in range(190):
        cases.append(_case(rng))
        _card(f"job {n}", cases[-1][0])
    for n in range(10):
        talk = _card(f"talk {n}", "plain")
        for _ in range(30):
            cases.append(_case(rng))
            _comment(talk, cases[-1][0])
    _sync(code=3)
    sent = json.dumps(fake.requests, ensure_ascii=False)
    left = [text for text, pieces in cases if any(json.dumps(p, ensure_ascii=False)[1:-1] in sent for p in pieces)]
    assert not left, left[:3]
    marked = ["rest of line withheld" in text for text in (
        *(str(issue["description"]) for issue in fake.issues.values()), *(c["body"] for c in fake.comments.values()))]
    assert len(fake.issues) > 12 and len(fake.comments) > 10 and sum(marked) > 12   # some of both kinds did go out


def test_no_part_leaves_the_mask_itself(board):
    """The same property on 6,000 more, asked of the mask alone."""
    rng, masked = random.Random(99), 0
    for _ in range(6000):
        text, pieces = _case(rng)
        sent = _masked(text)
        assert sent is None or not [p for p in pieces if p in sent], text
        masked += sent is not None
    assert masked > 100


def test_the_checks_are_linear_in_a_long_line(board):
    """A line made to backtrack: no answer is asked, only that there is one."""
    for piece in ("!", "| ", "\"", "a_", "password ", "\"' ", "://a:", "[ ", "> ", "%25", "&amp;", "\\\\"):
        lines = ["DB_PASSWORD=x " + piece * 20000, piece * 20000]
        ends.closed(lines, 0), ends.key_without_value("\n".join(lines)), ends.value_left(lines[0]), ends.shown(lines[1], {A}, km._MARK)
