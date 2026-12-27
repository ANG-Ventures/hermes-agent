"""What :mod:`hermes_cli.kanban_linear_mask` must be able to prove before a line may be masked and the lines around it
sent (t_c4661322): the value ends on its line, and no other line holds it or another one.

Each check names what is PROVEN closed. Whatever it does not know withholds the text: a shape that is missing here costs a
mask, never a part of a value.
"""
from __future__ import annotations

import html
import re
from typing import Iterable, Optional
from urllib.parse import unquote

SHORT = 8            # a value shorter than this is found again only as a word of its own
_FLAT = 6            # fewer letters and digits than this say nothing about a longer one

# --- the line itself ---
_TRAILING = re.compile(r"\s\s$|[^\S ]$")                # a Markdown line break, a tab
_LAST = re.compile(r"[\w!?;*)\]}\"'`]$")                # a line may end in these; any other sign may join the next one
_NUMBER = re.compile(r"^[\s>]*[0-9]+[.)]\s")            # its bracket is no bracket
_CONTRACTION = re.compile(r"(?<![\w=:'-])([A-Za-z]+)'(?=(?:s|t|re|ve|ll|d|m)\b)")
_QUOTED = re.compile(r"(?<![\w\\])([\"'`])[^\"'`\\]*(?<![=:])\1(?!\w)")
_PAIRS = {")": "(", "]": "[", "}": "{", "”": "“", "»": "«"}

# --- the line after it ---
_LEAD = re.compile(r"([ \t]*)((?:>[ \t]?)*)([ \t]*)")   # indentation, block quote, indentation in the quote
_FENCE = re.compile(r"(`{3,}(?=[^`]*$)|~{3,})\s*(.*)$")
_ROW = re.compile(r"\|(.*)\|\s?$")
_ITEM = re.compile(r"(?:#{1,6}|[-*]|[0-9]{1,3}[.)])\s+(\S.*)$")   # a heading or a list item; ``+`` may join two values
# a name in one style; a piece of a value seldom reads as one
_KEY = r"(?:[A-Z]?[a-z]+[0-9]{0,2}(?:[_.-][a-z]+[0-9]{0,2})*|[A-Z]+[0-9]{0,2}(?:[_.-][A-Z]+[0-9]{0,2})*)"
_ENV = (r"[A-Z]{2,}[0-9]?(?:_[A-Z]{2,}[0-9]?)+|(?i:host|hostname|port|user|username|name|dbname|database|url|path|mode|env"
        r"|region|timeout|debug|version)")               # before a bare ``=``, which a value may hold too
_PAIR = re.compile(rf"(?:(?:export\s+)?(?:{_ENV})=|{_KEY}(?:\s+=\s+|(?<=\w\w):\s+)|\"[\w .-]+\"\s*:\s*)[^\s=]")
_FIRST = re.compile(rf"(?:\[[ xX]\]\s+)?[\"'`*_(\[]*(?:{_KEY}|[0-9]{{1,4}}|[^\W\d_][^\W\d_A-Z]*)[\"'`*_)\]]*[.:,;!?]?[*_]*(?:\s|$)")
_PLAIN = re.compile(r"(?:[^\W\d_][^\W\d_A-Z]{0,11}|[A-Z]{1,12})[.:!?]?$")   # one word that is no piece of a value
_START = re.compile(r"[\w*(\[@]")                       # how a paragraph may start: no operator, no quote, no closer

# --- a value no rule sees ---
_STRONG = r"(?:pass(?:word|wd|phrase|code)|pwd|token|secret|credential|bearer|api[ _.-]?key)"
_WEAK = r"(?:key|pass|pw|auth|authorization|basic|digest|cookie)"
_NO_VALUE = re.compile(
    rf"{_STRONG}\w*\W*$|(?:authorization|cookie)\W+\w*\W*$"
    rf"|(?:{_STRONG}|{_WEAK})\w*[^\w\s:=]*\s*[:=]+\s*(?:[!&]\S*(?:\s+|$))*(?:[|>][-+0-9]*|<<\S*)?\s*(?:\#.*)?$",
    re.IGNORECASE)
_NAMED = re.compile(rf"{_STRONG}\w*[^\w\s:=|>]*\s*[:=|>]+[\s\"'`*|]*(?![\s\"'`*|]|[0-9]{{1,9}}(?![^\s,;)])|\(rest of line )\S",
                    re.IGNORECASE)
_URL_OPEN = re.compile(r"://(?:[^\s/?#@]*|[^\s/?#@]*:(?![0-9]+/)[^\s@]*)$")   # its ``user:password@`` may go on

_ESCAPE = re.compile(r"\\(?:u([0-9a-fA-F]{4})|x([0-9a-fA-F]{2})|([!-/:-@\[-`{-~]))")


def _balanced(line: str) -> bool:
    """Every quote and bracket of ``line`` is closed on it, and none is closed that it did not open."""
    line, opened = _NUMBER.sub("", line), []
    for sign in line:
        if sign in _PAIRS.values():
            opened.append(sign)
        elif sign in _PAIRS and (not opened or opened.pop() != _PAIRS[sign]):
            return False
    bare, before = _CONTRACTION.sub(r"\1", line), None
    while bare != before:
        before, bare = bare, _QUOTED.sub(" ", bare)
    return not opened and not re.search(r"[\"'`]", bare)


def _ends(line: str) -> bool:
    """Nothing on ``line`` says that it goes on."""
    row, table = _ROW.match(line.lstrip(" \t>")), line.lstrip(" \t>").startswith("|")
    cells = [cell.strip() for cell in row[1].split("|")] if row else [line.rstrip()]
    return (bool(row) == table and not _TRAILING.search(line) and "<<" not in line and _balanced(line)
            and all(_LAST.search(cell) for cell in cells if cell or not row))


def _own_text(text: str) -> bool:
    """``text`` is more than one word that could be a piece of a value."""
    return len(text.split()) > 1 or _PLAIN.match(text) is not None


def _own_item(text: str) -> bool:
    """:func:`_own_text` after a sign that opens a block, but could stand in or before a value too: it has to start with
    a word or a pair, and one word alone has to be a short one."""
    return _PAIR.match(text) is not None or _FIRST.match(text) is not None and (
        len(text.split()) > 1 or len(text) < _FLAT and _PLAIN.match(text) is not None)


def _fence(lines: list) -> str:
    """The sign that ends the code block which is open after ``lines``, '' when none is."""
    is_open = ""
    for line in lines:
        if fence := _FENCE.match(line.strip(" \t\r>")):
            if not is_open:
                is_open = fence[1]
            elif fence[1].startswith(is_open) and not fence[2]:
                is_open = ""
    return is_open


def _opens(text: str, fence: str) -> Optional[bool]:
    """``text``, the line right after one in the code block ``fence``, opens a block or a pair of its own; None: it is no
    such line."""
    if _FENCE.match(text):          # the end of the code the line is in; a new one may show the value
        return bool(fence) and text.startswith(fence) and not text.strip(fence[0] + " \t")
    if text.startswith("|"):
        cells = [cell.strip() for cell in row[1].split("|")] if (row := _ROW.match(text)) else [""]
        return bool(cells[0]) and sum(map(bool, cells)) > 1        # else a cell that was wrapped
    if item := _ITEM.match(text):
        return _own_item(item[1])
    return True if _PAIR.match(text) else None


def closed(lines: list, n: int) -> bool:
    """The value on ``lines[n]`` is proven to end there: no text follows, or the line is complete and what follows is a
    blank line or opens a block or a pair of its own, not indented deeper."""
    line = lines[n].removesuffix("\r")
    after = next((i for i in range(n + 1, len(lines)) if lines[i].strip(" \t\r>")), None)
    if after is None:
        return True
    text = lines[after].removesuffix("\r")
    own, its = _LEAD.match(line), _LEAD.match(text)
    assert own is not None and its is not None   # every part of it may be empty
    depth, other = own[2].count(">"), its[2].count(">")
    if not _ends(line) or not own[1].startswith(its[1]) or not (own[3] if other == depth else "").startswith(its[3]):
        return False
    text = text[its.end():]
    if after > n + 1 and _FENCE.match(text):
        return True
    opens = _own_item(text) if other > depth else _opens(text, _fence(lines[:n]))
    if opens is None:
        opens = after > n + 1 and _START.match(text) is not None and _own_text(text)
    return opens


def key_without_value(text: str) -> bool:
    """A line of ``text`` ends in the name of a secret, or inside the ``user:password@`` of a URL, and more follows: the
    value may stand on the next line, where no rule sees it."""
    lines = [line for line in text.splitlines() if line.strip(" \t>")]
    return any(_NO_VALUE.search(line) or _URL_OPEN.search(line.rstrip()) and any("@" in more for more in lines[n:])
               for n, line in enumerate(lines[:-1], 1))


def value_left(sent: str) -> bool:
    """A line of the masked text ``sent`` still names a secret with something other than a count or our mark after it: a
    value in a form no rule matches, such as the first line of a quoted one."""
    return _NAMED.search(sent) is not None


def _plain(text: str) -> str:
    """``text`` without backslash escapes, percent-encoding and HTML entities, however often one is inside another."""
    for _ in range(4):
        before = text
        text = _ESCAPE.sub(lambda m: m[3] or chr(int(m[1] or m[2], 16)), html.unescape(unquote(text)))
        if text == before:
            break
    return text


def _flat(text: str) -> str:
    return re.sub(r"[^\w\0]|_", "", text).casefold()


def bounded(value: str) -> re.Pattern:
    """``value`` as it is looked for: a short one only as a word of its own."""
    return re.compile(re.escape(value) if len(value) >= SHORT else rf"(?<!\w){re.escape(value)}(?!\w)")


def shown(text: str, values: Iterable[str], mark: re.Pattern) -> set:
    """Those of ``values`` that ``text`` holds: as they are, escaped or encoded (:func:`_plain`), or, a long one, by its
    letters and digits alone, whatever stands between them. ``mark``: our own marks, which join nothing."""
    values = set(values)
    if not values:
        return values
    plain = _plain(text)
    flat = _flat(mark.sub("\0", plain))

    def held(value: str) -> bool:
        bare = _plain(value)
        return (bounded(value).search(text) is not None or bool(bare) and bounded(bare).search(plain) is not None
                or len(value) >= SHORT and len(_flat(bare)) >= _FLAT and _flat(bare) in flat)
    return {value for value in values if held(value)}
