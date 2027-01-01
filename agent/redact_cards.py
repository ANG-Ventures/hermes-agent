"""Payment card numbers in tool results, inbound user text and browser screenshots (t_90c8b36c).

On 2026-11-27 one card's full number sat in 15 stored message rows, written by three routes: terminal output
of checkout form-fill scripts, image reads of screenshots, and an owner chat message. Part of the runtime's
redaction layer (``agent/redact.py`` masks secrets; this module masks card numbers). Three switches, each
read from ``security.*`` in config.yaml:

- ``security.mask_card_numbers_tool_results`` (default true): ``mask_card_numbers`` runs on every tool result
  in ``make_tool_result_message`` (``agent/tool_dispatch_helpers.py``), so the masked text is what enters the
  transcript, the session stores and the next model request. ``read_file``/``search_files`` are exempt: their
  text must match the disk so an edit never writes the X's back.
- ``security.mask_card_numbers_user_messages`` (default FALSE): the same mask on inbound user text. It changes
  what the owner typed, so it is turned on only after the owner's decision is recorded on t_90c8b36c.
- ``security.mask_card_numbers_memory_capture`` (default true): the same mask on the turn's user text and
  reply as handed to external memory (``AIAgent._sync_external_memory_for_turn``), t_0171c33b. The stored
  transcript is not changed.
- ``security.mask_card_numbers_replies`` (default true): ``mask_reply_text`` on the assistant's chat reply at
  the send boundary (final send, reconciliation edit, streamed edits and overflow splits), t_abd83687.
- ``security.browser_vision_card_ocr`` (default true): ``browser_vision`` OCRs its own screenshot locally and
  refuses with ``CARD_IMAGE_REFUSAL`` before any model sees a full card number. Same check and wording as the
  home repo's hook gate (``hooks/gate_card_image.py``), which covers local-file image reads.
- ``security.image_read_card_ocr`` (default true): the same OCR check inside ``vision_analyze`` on the image
  bytes it is about to send (any source: a remote terminal host's file, a data: URL, http), t_56a9d083.

Masking rule (false positives cost more than misses): a 15 or 16 digit run in card grouping (4-4-4-4, 4-6-5,
or unbroken), not touching a letter or digit, that passes the Luhn check, starts with a card-network prefix,
and is not a published sample number. All but the last four digits become ``X``, separators are kept. A CVC
or expiry is masked only when it carries its label and sits on the same line as a masked number, on one of the
three lines before it or on one of the next four, blank lines not counted. In a table the label may be the
column's header (t_d2ee648e, t_ccbdec72).
In a person's own words, whose mask is off by default, a number also counts against a letter, over line breaks and over the
parts of a message (``mask_said_content``, t_867b410c).
"""
from __future__ import annotations

import bisect
import itertools
import json
import logging
import os
import re
import subprocess
import unicodedata
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, List, Optional, Tuple

logger = logging.getLogger(__name__)

# Published test numbers sites print as placeholders (Luhn-valid, never a real account). Kept equal to
# PLACEHOLDERS in the home repo's hooks/gate_card_image.py.
PLACEHOLDERS = frozenset({
    "4444333322221111", "4111111111111111", "4242424242424242", "4012888888881881", "4000056655665556",
    "5555555555554444", "5105105105105100", "2223003122003222", "378282246310005", "371449635398431",
    "6011111111111117", "3056930009020004", "3566002020360505"})

# Same wording as hooks/gate_card_image.py DOOR.
CARD_IMAGE_REFUSAL = (
    "the image shows a full payment card number; black out the card number, expiry and CVC fields (or crop "
    "them away) in a copy of the image and read that copy; never ask a model to read an unmasked card")

GROUPINGS = ((4, 4, 4, 4), (4, 6, 5), (16,), (15,))
# A space or tab, raw or as its JSON escape (``\\t``); a hyphen/dash, raw or as a JSON ``\\u2010``-``\\u2015``
# escape (``json.dumps`` with ``ensure_ascii``). Escape digits are separator text, never card digits.
_SP = r"(?:[ \t]|\\t)"
_SEP = r"%s{0,3}(?:[-\u2010-\u2015]|\\u201[0-5])%s{0,3}|%s{1,3}" % (_SP, _SP, _SP)
_RUN = re.compile(r"\d+(?:(?:%s)\d+)*" % _SEP)
_GROUP = re.compile(r"\\u201[0-5]|\d+")
_TAIL_SEP = re.compile(f"(?:{_SEP})?")
_MENTION = re.compile(r"@\w+")
_ESCAPED_DASH = re.compile(r"\\u201[0-5]")

# What a person types (``said=True``): a number may also stand against a letter, go on in the next line or in the next
# part of a message, and have a dot, a slash, an underscore or any other blank between its groups.
_BLANK = r"(?:[^\S\r\n]|[\u00ad\u200b-\u200d\u2060\ufeff]|\\t)"
_MARK = r"(?:[-\u2010-\u2015\u2212._/\u00b7\u2022]|\\u201[0-5])"
_BREAK = re.compile(r"\r\n|[\r\n]|\\[nr]")
_SAID_SEP = r"%s{0,3}%s%s{0,3}|%s{1,3}|(?:(?:%s|%s){0,6}(?:%s)){1,6}(?:%s|%s){0,6}" % (
    _BLANK, _MARK, _BLANK, _BLANK, _BLANK, _MARK, _BREAK.pattern, _BLANK, _MARK)
_SAID_RUN = re.compile(r"\d+(?:(?:%s)\d+)*" % _SAID_SEP)
# More lines of bare numbers than this in one block are a column of figures: a number is read down it only when it is
# there twice, which figures are not by chance, or shares a line with other words.
_COLUMN = 8
_HASH = re.compile(r"[0-9a-fA-F]{32,}")

TESSERACT = ("/opt/homebrew/bin/tesseract", "/usr/local/bin/tesseract", "/usr/bin/tesseract")
OCR_TIMEOUT_S = 5.0
MAX_OCR_BYTES = 64 << 20


def luhn(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        n = int(ch) * (2 if i % 2 else 1)
        total += n - 9 if n > 9 else n
    return total % 10 == 0


def has_network_prefix(digits: str) -> bool:
    """Issuer prefix for the number's length: 15 digits = American Express (34/37); 16 digits = Visa (4),
    Mastercard (51-55, 2221-2720), Discover (6011, 644-649, 65), UnionPay (62), JCB (3528-3589),
    Diners (300-305, 36, 38, 39)."""
    if len(digits) == 15:
        return digits[:2] in ("34", "37")
    if len(digits) != 16:
        return False
    p2, p3, p4 = int(digits[:2]), int(digits[:3]), int(digits[:4])
    return (
        digits[0] == "4"
        or 51 <= p2 <= 55 or 2221 <= p4 <= 2720
        or p4 == 6011 or 644 <= p3 <= 649 or p2 in (62, 65)
        or 3528 <= p4 <= 3589
        or 300 <= p3 <= 305 or p2 in (36, 38, 39)
    )


def _touches_word(text: str, start: int, end: int) -> bool:
    """True when a letter or digit touches [start, end) (a hex hash, a longer id). A JSON escape
    (``\\n``, ``\\t``, ``\\r``) just before the number is a separator, not a letter."""
    if start > 0 and text[start - 1].isalnum():
        if not (text[start - 1] in "ntr" and start > 1 and text[start - 2] == "\\"):
            return True
    return end < len(text) and text[end].isalnum()


def _said_ends(run: str, groups: list) -> Iterator[Tuple[int, int, int]]:
    """``(first, past the last, the column of figures it is read down or 0)`` of *groups* that make one card shape in
    *run*, where a line break may also cut a group of the shape in two. A blank line ends a column (``_COLUMN``)."""
    breaks = [len(_BREAK.findall(run, a.end(), b.start())) for a, b in zip(groups, groups[1:])]
    column, block = [0] * len(breaks), []
    for at, count in enumerate([*breaks, 2]):
        if count == 1:
            block.append(at)
        elif count > 1:
            for one in block if len(block) > _COLUMN else ():
                column[one] = at + 1
            block = []
    sizes = [len(g[0]) for g in groups]
    for first in range(len(groups)):
        for shape in GROUPINGS:
            at = first
            for size in shape:
                got = 0
                while got < size and at < len(sizes) and (got == 0 or breaks[at - 1]):
                    got, at = got + sizes[at], at + 1
                if got != size:
                    break
            else:
                down = max((column[i] for i in range(first, at - 1)), default=0)
                yield first, at, down   # every shape: a line of one digit may follow a number of 15


def _in_hash(text: str, start: int, end: int) -> bool:
    """Whether [start, end) is a piece of a hash: a person's words name files and commits by them."""
    lo, hi = start, end
    while lo > 0 and start - lo < 128 and text[lo - 1].isalnum():
        lo -= 1
    while hi < len(text) and hi - end < 128 and text[hi].isalnum():
        hi += 1
    return hi - lo > end - start and _HASH.fullmatch(text, lo, hi) is not None


def _beside_words(text: str, start: int, end: int) -> bool:
    """Whether a word, or a picture (a card emoji), stands in the first or the last line of [start, end): those are no
    lines of bare figures."""
    before, after = _BREAK.split(text[max(0, start - 200):start])[-1], _BREAK.split(text[end:end + 200], maxsplit=1)[0]
    return any(ch.isalpha() or unicodedata.category(ch) == "So" for ch in before + after)


def _said_spans(text: str, *, strict: bool) -> Iterator[List[Tuple[int, int]]]:
    """``_card_spans`` of what a person typed."""
    for run in _SAID_RUN.finditer(text):
        if run.end() - run.start() < 15:
            continue
        groups = [g for g in _GROUP.finditer(run[0]) if g[0][0] != "\\"]
        found: List[Tuple[str, int, List[Tuple[int, int]]]] = []
        for first, past, down in _said_ends(run[0], groups):
            part = [(run.start() + g.start(), run.start() + g.end()) for g in groups[first:past]]
            digits = _ascii_digits("".join(text[s:e] for s, e in part))
            if (luhn(digits) and digits not in PLACEHOLDERS and (has_network_prefix(digits) or not strict)
                    and not _in_hash(text, part[0][0], part[-1][1])):
                found.append((digits, 0 if down and _beside_words(text, part[0][0], part[-1][1]) else down, part))
        # Twice in ONE column: the copies of a message are looked at together, each a block of its own.
        times = Counter((digits, down) for digits, down, _start in {(digits, down, part[0][0]) for digits, down, part in found})
        yield from (part for digits, down, part in found if not down or times[digits, down] > 1)


def _card_spans(text: str, *, strict: bool, said: bool = False) -> Iterator[List[Tuple[int, int]]]:
    """The digit-group spans (absolute ``(start, end)``) of each card number in *text*. Every group is tried
    as a start, so two numbers that share a group are both found. ``strict`` (the mask) also requires a
    network prefix and no letter/digit touching the number; non-strict is the hook gate's OCR check.
    ``said``: *text* is what a person typed (``_SAID_SEP``)."""
    if said:
        yield from _said_spans(text, strict=strict)
        return
    for run in _RUN.finditer(text):
        if run.end() - run.start() < 15:
            continue  # shorter than any GROUPINGS shape: skipping it here is most of the scan's cost on long text
        groups = [g for g in _GROUP.finditer(run.group(0)) if g.group(0)[0] != "\\"]
        for i in range(len(groups)):
            for shape in GROUPINGS:
                part = groups[i:i + len(shape)]
                if tuple(len(g.group(0)) for g in part) != shape:
                    continue
                # Unicode decimal digits (full-width etc.) are judged as their ASCII values.
                digits = "".join(str(int(c)) for g in part for c in g.group(0))
                if not luhn(digits) or digits in PLACEHOLDERS:
                    continue
                start, end = run.start() + part[0].start(), run.start() + part[-1].end()
                if strict:
                    if not has_network_prefix(digits):
                        continue
                    if _touches_word(text, start, end):
                        continue
                yield [(run.start() + g.start(), run.start() + g.end()) for g in part]
                break


def unfinished_card_start(text: str) -> int:
    """Where a digit run that ends *text*, and that more digits could still make a card number, starts; else
    ``len(text)``. It has 8 or more digits in card grouping (a group may have its separator already) and a
    card-network prefix, and touches no letter or digit."""
    lo = max(0, len(text) - 96)  # longer than any card with its separators
    tail = left_guard(text, lo) + text[lo:]
    run = next((r for r in _RUN.finditer(tail) if _TAIL_SEP.fullmatch(tail, r.end())), None)
    groups = [g for g in _GROUP.finditer(run[0]) if g[0][0] != "\\"] if run else []
    for i, first in enumerate(groups):
        start, sizes = run.start() + first.start(), tuple(len(g[0]) for g in groups[i:])
        digits = "".join(str(int(c)) for g in groups[i:] for c in g[0])
        if len(digits) < 8 or _touches_word(tail, start, run.end()):
            continue
        for shape in GROUPINGS:
            whole = shape[:len(sizes)]  # with a separator after it the last group is whole too
            fits = sizes == whole or (run.end() == len(tail) and sizes[:-1] == whole[:-1] and sizes[-1] < whole[-1])
            if fits and len(digits) < sum(shape) and has_network_prefix(digits.ljust(sum(shape), "0")):
                return len(text) - len(tail) + start
    return len(text)


def card_numbers(text: str, *, strict: bool = True, said: bool = False) -> set[str]:
    """The numbers ``mask_card_numbers`` masks in *text*, as ASCII digits."""
    return {_ascii_digits("".join(text[s:e] for s, e in groups)) for groups in _card_spans(text, strict=strict, said=said)}


def hide_numbers(text: str, numbers: Iterable[str]) -> str:
    """*text* with each of *numbers* masked to its last four wherever ``holds_only_masked`` would still see it."""
    masked: set = set()
    for ignored in ((), (_MENTION,), (_ESCAPED_DASH,), (_MENTION, _ESCAPED_DASH)):
        skip = {i for rx in ignored for m in rx.finditer(text) for i in range(*m.span())}
        at = [i for i, ch in enumerate(text) if ch.isdecimal() and i not in skip]
        digits = _ascii_digits("".join(text[i] for i in at))
        for number in numbers:
            start = digits.find(number)
            while start >= 0:
                masked.update(at[start:start + len(number) - 4])
                start = digits.find(number, start + 1)
    return _render(text, masked, {}) if masked else text


def holds_only_masked(text: str, numbers: set[str]) -> bool:
    """Whether *text* shows none of *numbers* in full, whatever non-digits stand between the digits. A mention may stand
    there too (``@bot2``: the turn text drops the bot's), and a dash's JSON escape. A number *text* never held is not
    shown."""
    shown = [_ascii_digits(t) for said in (text, _MENTION.sub("", text)) for t in (said, _ESCAPED_DASH.sub("", said))]
    return not any(number in digits for number in numbers for digits in shown)


def _ascii_digits(text: str) -> str:
    return "".join(str(int(c)) for c in text if c.isdecimal())


def count_card_numbers(text: str) -> int:
    """How many card numbers *text* shows, by the hook gate's rule (per line, no prefix requirement)."""
    return sum(1 for line in (text or "").splitlines() for _ in _card_spans(line, strict=False))


# A line break in raw text, or the two-character ``\n`` escape inside a JSON-encoded tool result.
_LINE_BREAK = re.compile(r"\r\n|\n|\r|\\n")
# The same for a card's window, where blank lines belong to the break before them.
_WINDOW_BREAK = re.compile(r"(?:%s)(?:[ \t]*(?:%s))*" % (_LINE_BREAK.pattern, _LINE_BREAK.pattern))
_LINES_BEFORE, _LINES_AFTER = 3, 4
# Label left edge: not inside a word (a JSON ``\n``/``\t``/``\r`` escape counts as a break), except a
# camelCase join (``cardCvc``, ``cardExpiry``).
_LEFT = r"(?:(?<![A-Za-z])|(?<=\\[ntr])|(?<=[a-z])(?=[A-Z]))"
_RIGHT = r"(?![A-Za-z])"
# Markdown between label and value (a table's pipe, code, bold, italic) and a table column's padding count too.
_LABEL_SEP = r"[ \t\"'\\:=|`*_]{0,200}"
_MONTH = (r"(?i:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sept?(?:ember)?"
          r"|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)")
_CVC_LABEL = _LEFT + r"(?i:cvc2?|cvv2?|csc|security[ _-]?code)" + _RIGHT
_EXP_LABEL = (_LEFT + r"(?i:exp(?:iry|iration|ires)?(?:[ _-]?(?:date|month|year|mm/?yy|mm|yy))?|valid[ _-]?thru)"
              + _RIGHT)
_CVC_GAP = _LABEL_SEP + r"(?:(?i:is)[ \t:]" + _LABEL_SEP + ")?"
# ``Exp. 09/29``, ``Expiry (MM/YY): 09/29``, ``expires on 09/29``
_EXP_GAP = (r"(?:(?<=[Ee][Xx][Pp])\.)?" + _LABEL_SEP + r"(?:\((?i:mm?[ \t]?[/-]?[ \t]?(?:yy)?yy)\)" + _LABEL_SEP
            + r")?(?:(?i:is|on)[ \t:]" + _LABEL_SEP + ")?")
_CVC_VALUE = r"(?P<v>\d{3,4})(?!\d)"
_MONTH_GAP = r"[ \t.,/'\u2019-]{0,3}"
# After a month's name two digits are a year from 26 on, else a day (``expires May 12``).
_EXP_VALUE = (r"(?P<v>\d{1,2}[ \t]?[/-][ \t]?(?:\d{4}|\d{2})"
              r"|(?:\d{1,2}[ \t]{1,3})?" + _MONTH + _MONTH_GAP + r"(?:\d{1,2},?[ \t]{1,3})?\d{4}"
              r"|" + _MONTH + _MONTH_GAP + r"(?:2[6-9]|[3-9]\d)|\d{4}|\d{2})(?![\d/-])")
_CELL_PAD = r"[ \t`*_]*"
# (label with its value, a further value cell right of that one, label in a table's header cell, value alone in a
# cell of that column).
_FIELDS = tuple(
    (re.compile(label + gap + value), re.compile(_CELL_PAD + r"\|" + _CELL_PAD + value), re.compile(label),
     re.compile(_CELL_PAD + value + _CELL_PAD))
    for label, gap, value in ((_CVC_LABEL, _CVC_GAP, _CVC_VALUE), (_EXP_LABEL, _EXP_GAP, _EXP_VALUE)))
_ANY_LABEL = re.compile("%s|%s" % (_CVC_LABEL, _EXP_LABEL))


class _LineBreaks:
    """Every match of *rx* in *text*, found once per result, so each card's window is a bisect
    instead of a rescan from the start of the text (20,000 card rows took 60 s, t_c497904d)."""

    def __init__(self, text: str, rx: re.Pattern = _WINDOW_BREAK):
        spans = [m.span() for m in rx.finditer(text)]
        self.starts = [s for s, _ in spans]
        self.ends = [e for _, e in spans]
        self.size = len(text)


def _window(text: str, start: int, end: int, breaks: Optional[_LineBreaks] = None) -> Tuple[int, int]:
    """From the start of the third line before the one holding [start, end) to the end of the fourth after it.
    A card's first and last characters are digits, so no line break straddles ``start`` or ``end``."""
    if breaks is None:
        breaks = _LineBreaks(text)
    i = bisect.bisect_right(breaks.ends, start) - 1 - _LINES_BEFORE
    j = bisect.bisect_left(breaks.starts, end) + _LINES_AFTER
    return breaks.ends[i] if i >= 0 else 0, breaks.starts[j] if j < len(breaks.starts) else breaks.size


def _label_columns(cells: List[str]) -> set:
    """(column, value pattern) of each cell that names a CVC or expiry."""
    return {(n, value) for n, cell in enumerate(cells) for _, _, label, value in _FIELDS if label.search(cell)}


def _table_rows(text: str, card_starts: List[int]) -> Iterator[Tuple[int, List[str], bool, set]]:
    """(start, cells, whether it holds a card, the labelled columns above it) of each line; a line without a
    pipe has one cell. The columns are named by every cardless row above it, with no line without a pipe
    between: a word like ``expires`` in a later row must not hide the table's header. One pass."""
    breaks = _LineBreaks(text, _LINE_BREAK)
    columns: set = set()
    for lo, hi in zip([0, *breaks.ends], [*breaks.starts, breaks.size]):
        cells = text[lo:hi].split("|")
        i = bisect.bisect_left(card_starts, lo)
        carded = i < len(card_starts) and card_starts[i] < hi
        if len(cells) == 1:
            columns = set()
        yield lo, cells, carded, columns
        if len(cells) > 1 and not carded:
            columns = columns | _label_columns(cells)


def _table_values(text: str, card_starts: List[int]) -> Iterator[Tuple[int, int]]:
    """The CVC/expiry cells on each table row that holds a card, named by the table's header row."""
    if "|" not in text:
        return
    for lo, cells, carded, columns in _table_rows(text, card_starts):
        if not (carded and columns):
            continue
        for n, cell in enumerate(cells):
            for _, _, _, value in _FIELDS:
                m = value.fullmatch(cell) if (n, value) in columns else None
                if m:
                    yield lo + m.start("v"), lo + m.end("v")
            lo += len(cell) + 1


def _labelled_values(text: str, cards: List[Tuple[int, int]]) -> List[Tuple[int, int]]:
    """Every CVC/expiry beside one of *cards*. The union of the cards' windows is scanned once (many cards on one
    long line share one window, t_c497904d). Windows are whole lines and no label match crosses a line break, so
    the union finds the same matches as scanning each card's window."""
    if not cards:
        return []
    breaks = _LineBreaks(text)
    found = list(_table_values(text, sorted(s for s, _ in cards)))
    for lo, hi in _merge([_window(text, s, e, breaks) for s, e in cards]):
        for labelled, further, _, _ in _FIELDS:
            for m in labelled.finditer(text, lo, hi):
                while m:  # ``| CVC | 417 | 913 |``: one value per card
                    found.append(m.span("v"))
                    m = further.match(text, m.end(), hi)
    return found


# A made-up number standing for a card that may still arrive, and what may still follow a value cut short.
_NEXT_CARD = " | 4000000000000002"
_RESTS = ("", "0", "00", "9", "99", "099", "2099", " 2099", "/99", "Sep 2099")
_MONTH_NAMES = ("january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
                "november", "december")
_LAST_WORD = re.compile(r"[A-Za-z]{1,9}\Z")


def _values(text: str, *, card_next: bool = False, said: bool = False) -> List[Tuple[int, int]]:
    """The CVC/expiry spans the mask finds in *text*; ``card_next``: were a card number to follow it."""
    text += _NEXT_CARD if card_next else ""
    return _labelled_values(text, [(g[0][0], g[-1][1]) for g in _card_spans(text, strict=True, said=said)])


def _alnums(text: str) -> tuple:
    return tuple(re.findall(r"[^\W_]+", text))


def _either(one: str, other: str) -> str:
    """What two masked copies of one text both show."""
    return "".join("X" if "X" in at else at[0] for at in zip(one, other, strict=True))


def mask_alike(text: str, turn: str, *, numbers: Iterable[str] = (), all_values: bool = False,
               json_quoting: bool = False) -> str:
    """*text*, a person's words, masked where it repeats words of *turn*: its own card numbers, *numbers* also where the
    mask leaves them (split by a mention, begun in another text), and each labelled CVC/expiry the mask hides in *turn*,
    since the number that marks it may be in *turn* only (a link's URL, a quoted message). ``all_values``: every labelled one. The same digits
    elsewhere (an order number) stay. Same length out as in, so equal words stay equal in every copy, unless
    ``json_quoting`` (``mask_card_numbers``)."""
    beside = _mask_beside(mask_card_numbers(text, json_quoting=False, said=True), turn, all_values)
    # In both: a hidden CVC may have stood inside a number, or have been digits of it.
    masked = _either(hide_numbers(beside, numbers), hide_numbers(text, numbers))
    return _said_quoted(text, masked) if json_quoting else masked


def mask_every_value(text: str) -> str:
    """*text* without any labelled CVC/expiry, whether or not a card number is near: the same for a message alone and
    for its copy that was masked beside the message with the card."""
    return mask_alike(text, "", all_values=True) if _ANY_LABEL.search(text) else text


def _said_quoted(text: str, masked: str, shown: str = "") -> str:
    """*masked*, a copy of *text* of the same length, with each bare JSON number it hides quoted (``mask_card_numbers``).
    *shown*: the copy to return instead, which hides more: digits of a number that goes on in another text, not quoted."""
    shown = shown or masked
    if shown == text:
        return text
    spans = [(groups[0][0], groups[-1][1]) for groups in _card_spans(text, strict=True, said=True)] + _values(text, said=True)
    if masked != mask_card_numbers(text, json_quoting=False, said=True):
        spans += [m.span() for m in re.finditer(r"\d+", text) if masked[m.start():m.end()] != m[0]]
    return _json_quoted(text, {i for i, ch in enumerate(text) if shown[i] != ch}, spans)


def _mask_beside(text: str, turn: str, all_values: bool) -> str:
    """*text* without each labelled CVC/expiry the mask hides in *turn* (``mask_alike``). Same length out as in."""
    hidden = {_alnums(turn[start:end]) for start, end in _values(turn, said=True)}
    if not (hidden or all_values):
        return text
    # The turn text drops the bot's mention, so one may stand between a label and its value.
    skip = {i for m in _MENTION.finditer(text) for i in range(*m.span())}
    at = [i for i in range(len(text)) if i not in skip]
    said = "".join(text[i] for i in at)
    pieces = {piece for value in hidden for piece in value}
    # A table names its values in a header row: judge each row that holds one of them.
    rows = [m.start() for m in re.finditer(r"[^\W_]+", said) if m[0] in pieces or (all_values and m[0].isdecimal())]
    found = _labelled_values(said, [(0, len(said))]) + list(_table_values(said, rows))
    return _render(text, {at[i] for start, end in found if all_values or _alnums(said[start:end]) in hidden
                          for i in range(start, end) if said[i].isalnum()}, {})


_MASKED_CARD = re.compile(rf"(?<!X)X(?:(?:{_SAID_SEP})?X){{10,11}}(?:{_SAID_SEP})?\d(?:(?:{_SAID_SEP})?\d){{3}}(?!\d)")


def holds_masked_card(text: str) -> bool:
    """Whether *text* shows a card number the mask already hid."""
    return bool(_MASKED_CARD.search(text))


def marks_every_value(text: str, numbers: Iterable[str]) -> bool:
    """Whether *text* holds a card number the matcher does not see there, so no CVC is known by standing near it: one
    masked before, or one of *numbers* in a shape the mask leaves (split by a mention), also when *text* shows it whole
    further on."""
    if holds_masked_card(text):
        return True
    numbers = set(numbers)
    seen = {i for groups in _card_spans(text, strict=True, said=True) for i in [i for s, e in groups for i in range(s, e)][:-4]}
    return bool(numbers) and not holds_only_masked(_render(text, seen, {}), numbers)   # a hidden CVC may be digits of one


_QUOTING = re.compile(r'[\\"]')


def same_but_masked(one: str, other: str) -> bool:
    """Whether two texts differ only in which of their numbers and labelled CVC/expiry values are hidden."""
    bare = [_QUOTING.sub("", t) for t in (one, other)]   # the mask quotes a bare JSON number it hides
    if len(bare[0]) != len(bare[1]) or any(a != b and "X" not in (a, b) for a, b in zip(*bare)):
        return False
    hidden = [mask_alike(t, "", numbers=shown_numbers(t), all_values=True, json_quoting=True) for t in (one, other)]
    return hidden[0] == hidden[1]


def all_behind_card_mask(path: Path) -> List[Path]:
    """The other entries of its folder that *path* may name once the card mask hid a number in it: their names differ only
    in what the mask hides."""
    if "XXXX" not in path.name:
        return []
    try:
        return [path.parent / entry for entry in os.listdir(path.parent)
                if entry != path.name and same_but_masked(entry, path.name)]
    except OSError:
        return []


def behind_card_mask(path: Path) -> Path:
    """The file *path* names once the card mask hid a number in it. *path* when there is none, or two."""
    found = all_behind_card_mask(path)
    return found[0] if len(found) == 1 else path


def shown_numbers(text: str) -> set[str]:
    """Every number in *text* that may be a card's, also one the mask leaves: glued to a letter, or split by a mention."""
    return {number for t in (text, _MENTION.sub("", text)) for number in card_numbers(t, strict=False, said=True)}


def told_numbers(text: str) -> set[str]:
    """The ``shown_numbers`` of *text* that a masked one in it tells of, by its last four digits: the name of the file
    sent with these words was masked before they were."""
    last = {_ascii_digits(m[0])[-4:] for t in (text, text.replace("_", "\n")) for m in _MASKED_CARD.finditer(t)}   # as ``masked_name`` reads
    if not last:
        return set()
    told = {number for number in shown_numbers(text) if number[-4:] in last}
    typed = _MASKED_CARD.sub(" ", text)
    for said in (typed, _MENTION.sub("", typed)):   # words may stand between its groups: whole groups that make a card
        groups = [_ascii_digits(m[0]) for m in re.finditer(r"\d+", said)]
        digits, at = "".join(groups), 0
        edges = {0, *itertools.accumulate(map(len, groups))}
        for group in groups:
            told |= {number for end in (at + 15, at + 16) if end in edges and (number := digits[at:end])[-4:] in last
                     and has_network_prefix(number) and luhn(number)}
            at += len(group)
    return told


def _cut_value_start(text: str, *, card_next: bool = False) -> int:
    """Where a CVC/expiry still arriving at the end of *text* starts (``CVC: 41``, ``Expiry: 30 Sep``), else
    ``len(text)``: a few more characters would make it one the mask finds."""
    word = _LAST_WORD.search(text)
    months = [name[len(word[0]):] + " 2099" for name in _MONTH_NAMES if name.startswith(word[0].lower())] if word else []
    for rest in (*_RESTS, *months):
        for start, end in _values(text + rest, card_next=card_next):
            if start < len(text) <= end:
                return start
    return len(text)


def awaited_value_start(text: str, start: int = 0) -> int:
    """Where the first CVC/expiry past *start* begins that is readable now but would be masked if a card number
    came next, or that is still arriving; else ``len(text)``. A live stream shows nothing from there on. With the
    replies mask off nothing would be masked, so nothing waits."""
    if not _ANY_LABEL.search(text) or not card_knob("mask_card_numbers_replies"):
        return len(text)
    masked = {span for span in _values(text) if span[1] < len(text)}
    waiting = [max(s, start) for s, e in _values(text, card_next=True) if e > start and (s, e) not in masked]
    return min(waiting) if waiting else max(_cut_value_start(text, card_next=True), start)


CONTEXT_LINE_CHARS = 1024


def left_guard(text: str, cut: int) -> str:
    """What to put before ``text[cut:]`` so digits glued to a longer word or number still read as glued."""
    escaped = text[max(0, cut - 2):cut] in ("\\n", "\\t", "\\r")  # a JSON escape is a separator
    return "x" if cut > 0 and text[cut - 1].isalnum() and not escaped else ""


def _clip_line(line: str) -> str:
    """``line`` cut to its last characters, with its last card number kept: the card marks a CVC some lines
    below, however long its own line is."""
    cut = len(line) - CONTEXT_LINE_CHARS
    if cut <= 0:
        return line
    cards = list(_card_spans(line, strict=True))
    card = line[cards[-1][0][0]:cards[-1][-1][1]] + " " if cards else ""
    return card + left_guard(line, cut) + line[cut:]


def card_context(text: str) -> str:
    """The end of *text* that still decides what is masked in the text after it: the lines a card marks a CVC
    from, under the rows that name the columns of a table still open there. Long lines are clipped."""
    tail = [0, *(m.end() for m in _WINDOW_BREAK.finditer(text)), len(text)][-2 - _LINES_AFTER:]
    named: List[Tuple[int, int]] = []
    if "|" in text[:tail[0]]:
        rows = list(_table_rows(text, sorted(g[0][0] for g in _card_spans(text, strict=True))))
        for (lo, cells, _, above), (end, _, _, columns) in zip(rows, rows[1:]):  # the last line is not complete yet
            if len(cells) == 1:
                named = []
            elif columns > above:
                named.append((lo, end))
    spans = [span for span in named if span[0] < tail[0]] + list(zip(tail, tail[1:]))
    return "".join(_clip_line(text[a:b]) for a, b in spans)


# A bare JSON value: right after ``"key":`` and right before ``,`` ``}`` ``]`` or the end of the text.
_JSON_KEY_BEFORE = re.compile(r'"[ \t]*:[ \t]*$')
_JSON_VALUE_AFTER = re.compile(r"[ \t]*(?:[,}\]]|$)")
# One pass over a valid JSON document: each string (skipped whole) or each number outside every string.
_JSON_TOKEN = re.compile(r'"(?:[^"\\]+|\\.)*"|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?')


def _quote_share(text: str, q: int) -> int:
    """How many backslashes escape the quote at *q*: n backslashes before it = (2**d - 1) for the quote at
    depth d, plus whole escaped backslashes of the string it ends (2**(d+1) each); the trailing run of
    1-bits of n is the quote's share."""
    b = q
    while b > 0 and text[b - 1] == "\\":
        b -= 1
    n = q - b
    return n & ~(n + 1)


def mask_card_numbers(text: str, *, json_quoting: bool = True, cut_short: bool = False, stopped: bool = False,
                      said: bool = False) -> str:
    """*text* with every card number masked to its last four, plus labelled CVC/expiry near one.

    Digits become ``X`` and separators are kept. Numbers that share a group are masked together. A masked
    bare JSON number (``"cvv":123``, ``[4000...]``, or the whole text) is quoted so a valid JSON payload
    stays valid; array/root quotes only for number tokens outside every string of a valid JSON *text*.
    ``json_quoting=False`` (chat replies, display previews) adds no characters: same length out as in.
    ``cut_short``: *text* stopped mid-way, so a CVC/expiry that was still arriving is masked too.
    ``stopped``: nor may a card number be complete: a CVC/expiry before one that was still arriving at the end is
    masked as if it were; its own digits stay, since it may be any other number.
    ``said``: *text* is what a person typed: a number is also found against a letter and over line breaks (``_SAID_SEP``)."""
    if not isinstance(text, str) or len(text) < 15:
        return text
    cards = list(_card_spans(text, strict=True, said=said))
    arriving = unfinished_card_start(text) if stopped else len(text)
    if not cards and arriving == len(text):
        return text
    masked: set = set()
    values: List[Tuple[int, int]] = []
    for groups in cards:
        digit_pos = [i for s, e in groups for i in range(s, e)]
        masked.update(digit_pos[:-4])
        values.append((groups[0][0], groups[-1][1]))
    found = _labelled_values(text, values)
    if arriving < len(text):
        found += [v for v in _labelled_values(text, [(arriving, len(text))]) if v[1] <= arriving]
    if cut_short:
        context = card_context(text)
        found.append((len(text) - len(context) + _cut_value_start(context), len(text)))
    for vs, ve in found:
        masked.update(i for i in range(vs, ve) if text[i].isalnum())  # a spelled month too
        values.append((vs, ve))
    return _json_quoted(text, masked, values) if json_quoting else _render(text, masked, {})


def _json_quoted(text: str, masked: set, values: List[Tuple[int, int]]) -> str:
    """*text* with the characters at *masked* hidden, and each of the masked *values* that is a bare JSON number quoted."""
    # The inserted quote copies the key's closing quote with its backslashes, so a bare value inside a
    # JSON-encoded string (``\\"key\\":4000...``) gets ``\\"`` and the outer JSON stays valid too.
    quote_at = {}
    rest = []
    raw_keyed = []
    for vs, ve in values:
        if vs > 0 and text[vs - 1] == '"':
            continue
        lo = max(0, vs - 16)
        key = _JSON_KEY_BEFORE.search(text, lo, vs)
        if key and _JSON_VALUE_AFTER.match(text, ve):
            share = _quote_share(text, key.start())
            if share:
                quote_at[vs] = quote_at[ve] = "\\" * share + '"'
            else:
                raw_keyed.append((vs, ve))
        else:
            rest.append((vs, ve))
    if not (rest or raw_keyed):
        return _render(text, masked, quote_at)
    if not _parses(text):
        # Not one JSON document (prose, JSON lines, a cut-off payload): a raw-keyed value is quoted as before.
        for vs, ve in raw_keyed:
            quote_at[vs] = quote_at[ve] = '"'
        return _render(text, masked, quote_at)
    # Valid JSON: one scan finds every string and every number token outside them (t_c497904d). A RAW quote
    # goes in only outside every string (Prism 1aa4cb0d2a7a: '":<card>,' inside a string value looked like a
    # key). Accepted (main's behaviour, the outer result stays valid): the same text inside a NESTED JSON
    # document still gets the escaped form, so the inner document can come out invalid, and text that only
    # looks like a key inside a string gains two escaped quotes.
    strings: List[Tuple[int, int]] = []
    numbers = {}
    for m in _JSON_TOKEN.finditer(text):
        s, e = m.span()
        if text[s] == '"':
            strings.append((s, e))
            continue
        tok = m.group()
        if "e" in tok or "E" in tok:
            # Exponent form: its digits touch the letter, so they are no card here; only ``mask_alike`` asks for them.
            if whole := re.match(r"-?(\d+)[eE]", tok):
                numbers[(s + whole.start(1), s + whole.end(1))] = (s, e)
            continue
        # The integer digits of the token, mapped to the whole token (leading minus, fraction part), so the
        # quotes go around all of it (item 8, t_110f649d).
        ds = s + (tok[0] == "-")
        dot = tok.find(".")
        numbers[(ds, s + dot if dot >= 0 else e)] = (s, e)
    starts = [s for s, _ in strings]
    for vs, ve in raw_keyed:
        i = bisect.bisect_right(starts, vs) - 1
        if i < 0 or strings[i][1] <= vs:
            quote_at[vs] = quote_at[ve] = '"'
    # A masked bare number in an array or at the root: quoted only when it is a whole number token outside
    # every string. Inside a string nothing is added.
    for vs, ve in rest:
        tok = numbers.get((vs, ve))
        if tok is not None:
            quote_at[tok[0]] = quote_at[tok[1]] = '"'
    return _render(text, masked, quote_at)


def _merge(windows: List[Tuple[int, int]]) -> List[Tuple[int, int]]:
    merged: List[Tuple[int, int]] = []
    for lo, hi in sorted(windows):
        if merged and lo <= merged[-1][1]:
            if hi > merged[-1][1]:
                merged[-1] = (merged[-1][0], hi)
        else:
            merged.append((lo, hi))
    return merged


def _parses(text: str) -> bool:
    try:
        json.loads(text)
    except (ValueError, RecursionError):
        return False
    return True


def _render(text: str, masked: set, quote_at: dict) -> str:
    out = []
    for i, ch in enumerate(text):
        if i in quote_at:
            out.append(quote_at[i])
        out.append("X" if i in masked else ch)
    if len(text) in quote_at:
        out.append(quote_at[len(text)])
    return "".join(out)


def mask_card_numbers_in_content(content: Any, mask: Callable[[str], str] = mask_card_numbers) -> Any:
    """*mask* over a message ``content``: a string, or a list of parts whose ``text`` is masked.
    Image parts and other shapes pass through unchanged. Returns the input object when nothing changed."""
    if isinstance(content, str):
        return mask(content)
    if isinstance(content, list):
        changed, parts = False, []
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                masked = mask(part["text"])
                if masked != part["text"]:
                    part, changed = {**part, "text": masked}, True
            parts.append(part)
        return parts if changed else content
    return content


def mask_card_numbers_deep(obj: Any) -> Any:
    """``mask_card_numbers`` over every string in nested dicts/lists (a provider-only copy of a transcript).
    Unchanged containers are returned as the same object, so the input is never mutated."""
    if isinstance(obj, str):
        return mask_card_numbers(obj)
    if isinstance(obj, dict):
        out = {k: mask_card_numbers_deep(v) for k, v in obj.items()}
        return out if any(out[k] is not obj[k] for k in obj) else obj
    if isinstance(obj, list):
        items = [mask_card_numbers_deep(v) for v in obj]
        return items if any(a is not b for a, b in zip(items, obj)) else obj
    return obj


def mask_card_numbers_speakers(speakers: List[dict]) -> List[dict]:
    """A masked copy of a turn's ``{"names", "text"}`` records (``turn_author.turn_speakers``). The texts are masked as
    the one text they were: a CVC in one message is found by the card number in another."""
    sep = "\n\n"
    whole = mask_card_numbers(sep.join(s["text"] for s in speakers), json_quoting=False)   # keeps every length
    out, at = [], 0
    for s in speakers:
        end = at + len(s["text"])
        out.append({**s, "names": mask_card_numbers_deep(s["names"]), "text": whole[at:end]})
        at = end + len(sep)
    return out


_KNOB_DEFAULTS = {
    "mask_card_numbers_tool_results": True,
    "mask_card_numbers_user_messages": False,
    "mask_card_numbers_memory_capture": True,
    "mask_card_numbers_replies": True,
    "browser_vision_card_ocr": True,
    "image_read_card_ocr": True,
}


def card_knob(name: str, *, unreadable: Optional[bool] = None) -> bool:
    """``security.<name>`` from config.yaml, or its default when unset or unreadable. ``unreadable``: the answer for a
    config that could not be read instead, also when the loader serves a fallback for it (``FailedConfigRead``)."""
    default = _KNOB_DEFAULTS[name]
    try:
        from hermes_cli.config import FailedConfigRead, load_config_readonly
        config = load_config_readonly()
        if unreadable is not None and isinstance(config, FailedConfigRead):
            return unreadable
        value = (config.get("security") or {}).get(name)
    except (Exception, SystemExit):  # ConfigBackendUnavailable is a SystemExit: a refused read keeps the default
        return default if unreadable is None else unreadable
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def mask_tool_result_content(content: Any) -> Any:
    """Tool-result entry point (``security.mask_card_numbers_tool_results``)."""
    if not card_knob("mask_card_numbers_tool_results"):
        return content
    return mask_card_numbers_in_content(content)


def mask_reply_text(text: Any, *, cut_short: bool = False, stopped: bool = False) -> Any:
    """Chat-reply entry point (``security.mask_card_numbers_replies``): length-preserving, adds no characters."""
    if not card_knob("mask_card_numbers_replies"):
        return text
    return mask_card_numbers(text, json_quoting=False, cut_short=cut_short, stopped=stopped)


def scrub_reply(text: str, scrub: Callable[[str], str]) -> str:
    """``scrub(text)``, except when the scrub would hide a card from ``mask_reply_text`` at the send:
    ``+<15 digits>`` is also a phone number, ``password: <card>`` a secret. The CVC and expiry beside such a
    card would then go out readable, so it is masked before the scrub (t_060fd625). A card the send can still
    find stays as written: the replies mask belongs to the send, not to the transcript."""
    out = scrub(text)
    masked = mask_reply_text(text)
    if masked == text:
        return out
    masked_first = scrub(masked)
    return out if mask_reply_text(out) == masked_first else masked_first


def mask_tool_display_value(value: Any) -> Any:
    """Tool-progress display entry point (``security.mask_card_numbers_tool_results``): a preview string, or
    a tool's args dict/list with every string inside masked. Display copies only; never the dispatched args.

    Previews collapse whitespace (agent.display._oneline), which can join a card split across lines back into
    one number, and verbose progress json.dumps the args with the line breaks escaped. So every string, whole
    length, is collapsed when (and only when) its collapsed copy shows a card the uncollapsed copy does not;
    otherwise it keeps its line breaks. Accepted side effect: a column of 4-digit numbers whose joined groups
    pass the card check is collapsed and masked in the DISPLAY copy only; the tool still gets its real args.
    Callers mask before they clip (t_110f649d)."""
    if not card_knob("mask_card_numbers_tool_results"):
        return value

    def walk(v: Any) -> Any:
        if isinstance(v, str):
            masked = mask_card_numbers(v, json_quoting=False)
            collapsed = " ".join(masked.split())
            if collapsed == masked:
                return masked
            recollapsed = mask_card_numbers(collapsed, json_quoting=False)
            return masked if recollapsed == collapsed else recollapsed
        if isinstance(v, dict):
            # Keys too: verbose progress json.dumps the args, keys included (t_abd83687).
            return {walk(k): walk(x) for k, x in v.items()}
        if isinstance(v, list):
            return [walk(x) for x in v]
        # A card supplied as a JSON number renders as its digits (verbose progress json.dumps the args); a
        # whole-number float (``<card>.0``) renders with all of them too.
        if isinstance(v, float) and v.is_integer():
            masked = mask_card_numbers(repr(v), json_quoting=False)
            return masked if masked != repr(v) else v
        if isinstance(v, tuple):
            return tuple(walk(x) for x in v)
        if isinstance(v, int) and not isinstance(v, bool):
            masked = mask_card_numbers(str(v), json_quoting=False)
            return masked if masked != str(v) else v
        return v
    return walk(value)


def said_words(*words: Any) -> str:
    """The *words* a turn's text is joined from, a content's text parts too. One message's card number marks the CVC in
    the next, and a number may begin in one and end in the next."""
    said = [part.get("text") if isinstance(part, dict) else part
            for one in words for part in (one if isinstance(one, list) else [one])]
    return "\n\n".join(w for w in said if isinstance(w, str) and w)


def cut_like(joined: str, words: List[str]) -> List[str]:
    """The pieces of *joined* where *words*, joined by blank lines, stood before the mask."""
    out, at = [], 0
    for one in words:
        out.append(joined[at:at + len(one)])
        at += len(one) + 2
    return out


def hidden_across(words: List[str], numbers: Iterable[str], typed: List[str]) -> List[str]:
    """*words* without one of *numbers* that begins in one of them and ends in the next, there or as they were *typed*: a
    CVC hidden since may have been digits of it."""
    return cut_like(_either(*(hide_numbers("\n\n".join(copy), numbers) for copy in (words, typed))), words)


def mask_said_content(content: Any, beside: str = "", numbers: Iterable[str] = ()) -> Any:
    """The one mask of a person's message ``content``, a text or a list of parts, whichever store or server it goes to. A
    number is hidden wherever *content* or the words *beside* it show one, also split over two parts, and marks a CVC or
    expiry; so does one that was masked before. *numbers*: those known from elsewhere."""
    words = said_words(beside, content)
    numbers = card_numbers(words, said=True).union(numbers, told_numbers(words))
    every = marks_every_value(words, numbers)
    typed: List[str] = []
    mask_card_numbers_in_content(content, lambda text: typed.append(text) or text)
    alone = [mask_alike(t, words, numbers=numbers, all_values=every) for t in typed]
    pieces = map(_said_quoted, typed, alone, hidden_across(alone, numbers, typed))
    masked = mask_card_numbers_in_content(content, lambda _text: next(pieces))
    return masked if masked != content else content


def mask_user_message_content(content: Any, beside: str = "") -> Any:
    """Inbound user-message entry point (``security.mask_card_numbers_user_messages``, default off). *beside*: the other
    copies of the same words (``mask_said_content``)."""
    if content is None or not card_knob("mask_card_numbers_user_messages"):
        return content
    return mask_said_content(content, beside)


def mask_title(title: Any) -> Any:
    """A session title a person typed, as the store may keep it: masked before and after the store joins what stood on
    several lines. One too long for the store stays so, for the store to refuse: a chat still shows it."""
    if not isinstance(title, str) or not card_knob("mask_card_numbers_user_messages"):
        return title
    from persistence.conversation.sessions import clean_title
    return mask_said_content(clean_title(mask_said_content(title)) or "")


def _ocr(path: str) -> Tuple[Optional[str], Optional[str]]:
    """(text, None) or (None, why OCR did not run). Same tesseract call as hooks/gate_card_image.py."""
    binary = next((b for b in TESSERACT if os.access(b, os.X_OK)), None)
    if binary is None:
        return None, "tesseract not installed"
    try:
        with open(path, "rb") as f:
            data = f.read(MAX_OCR_BYTES + 1)
        if len(data) > MAX_OCR_BYTES:
            return None, "image larger than %d MiB, not OCRed" % (MAX_OCR_BYTES >> 20)
        from terminal_backends.local import build_subprocess_env
        out = subprocess.run([binary, "stdin", "stdout", "--psm", "11"], input=data, capture_output=True,
                             timeout=OCR_TIMEOUT_S, env=build_subprocess_env(extra={"OMP_THREAD_LIMIT": "1"}))
    except subprocess.TimeoutExpired:
        return None, "OCR timed out after %.0f s" % OCR_TIMEOUT_S
    except OSError as exc:
        return None, "OCR failed (%s)" % type(exc).__name__
    if out.returncode != 0:
        return None, "OCR exited %d" % out.returncode
    return out.stdout.decode("utf-8", "replace"), None


def screenshot_card_refusal(path: Any, *, knob: str = "browser_vision_card_ocr",
                            what: str = "screenshot") -> Optional[str]:
    """``CARD_IMAGE_REFUSAL`` when the image at *path* shows a full card number, else None.
    Fails open like the hook gate: no tesseract, an OCR error or timeout allows the image with one warning.
    ``knob`` names the ``security.*`` switch: ``browser_vision_card_ocr`` for browser screenshots,
    ``image_read_card_ocr`` for ``vision_analyze`` (t_56a9d083: its bytes may come from a worker's remote
    terminal host, where the hook gate cannot open the file)."""
    if not card_knob(knob):
        return None
    text, why = _ocr(str(path))
    if text is None:
        logger.warning("card-image OCR: %s; %s sent UNCHECKED for a card number: %s", why, what, path)
        return None
    return CARD_IMAGE_REFUSAL if count_card_numbers(text) else None
