"""Linear backend: the masked form of a body or comment that only a secret PATTERN refuses (t_1e895c38, t_c4661322).

On a board with ``masked_texts: true`` such a text leaves up to the first line that matches, and one :data:`MARK` stands
for all the rest. Nothing after the first match is ever sent, so nothing has to be known about where a value ends. The
local text never changes. A text that holds a known secret value, or that any rule outside :data:`RULES` refuses, is
never masked and stays withheld whole. So does a title.

* **What stands before the mark** (:func:`mask`) passes the filter on its own and holds no copy of a value found anywhere in
  the text, or of a part of one (:func:`_part_shown`), nor an odd word that stands behind the mark too (:func:`_odd_words`):
  a copy withholds the text whole. A line that names a secret is cut off too, with something after it that may be its value
  (:func:`_names`) or, when it is only a label, with what stands above it (:func:`_above`), and so is the end of what is
  left when it is inside a quote, a bracket or a code block.
* **One record per text.** :data:`TABLE` keeps, per (kind, key, field, sha256 of the full text), the exact form that is
  sent. Every send, read, comparison and checkpoint row takes the form from there (:func:`sent_form`,
  :func:`local_form`), so a changed rule cannot make our own text look like a person's edit.
* **Made for a text the filter refuses** (:func:`make`) and Linear does not hold, those of one card before the first of
  them is sent. One that is there in full stays compared in full.
* **A value once hidden stays hidden.** The values the rules found are kept in :data:`HIDDEN`, apart from the records and
  for good: a record goes with its text, a replaced password does not become harmless. A line that repeats one, in a
  later text of the field or in another text of the card, counts as a match, though no rule matches it there
  (:func:`carried`). Where no mask can be made, that text is refused. The live panel and the links to finished cards
  withhold a text that repeats one (:func:`repeats`).
* **A person's edit** of a masked body gets the hidden rest back behind it (:func:`imported`), also behind what they wrote
  below the mark; a mark that is changed, missing, there twice, not alone on its line or replaced by the text it stands for holds the card.
* **A comment that may be in Linear keeps its form** (:data:`CREATING`): one whose create began is read there before its
  form may change.

Named limits. Withheld whole, as before: a text whose first line matches, one that already contains the mark, one with a
matching value that cannot be told for certain (:func:`_values`), one with more than :data:`LONG` characters after its
keys, and one of a card taken in from a person's Linear issue, its comments included. A masked comment stays masked:
comments in Linear are append-only. With the switch off again no new mask is made; the recorded ones stay in use. A value
is followed on its own card only, a short one (:data:`SHORT`) in its own field only, with what is glued to it; one of a
text that never got a mask, or that no rule names, is not followed. A text or panel that is in Linear already stays as it
is. Before the mark, a copy is not found when it is reversed, fullwidth, octal, in decimal codes, quoted-printable, in
base64 twice, percent-encoded more than four times or shorter than :data:`_PART` characters, nor an encoded one of a word
behind the mark that no rule names and that is glued to letters; a second secret there that no rule matches is not seen.
"""
from __future__ import annotations

import base64
import difflib
import html
import json
import math
import os.path
import re
import sqlite3
from typing import Any, Callable, Iterable, Optional
from urllib.parse import unquote

from hermes_cli import kanban_db as kb, kanban_db_capture as cap, kanban_linear_secret_release as sr

TABLE = "kanban_linear_out_masked"
# hidden: JSON, of a card's text what the mark stands for. confirmed: read back from Linear. A row whose hash is that of
# ``sent`` itself only says what the mark still in Linear stands for: the operator released the text (:func:`unmask`), or
# let the agent's text stand over a person's edit (:func:`keep`; ``null``: it is not clear what for).
SCHEMA = (f"CREATE TABLE IF NOT EXISTS {TABLE} (kind TEXT NOT NULL, key TEXT NOT NULL, field TEXT NOT NULL,"
          " hash TEXT NOT NULL, sent TEXT NOT NULL, hidden TEXT NOT NULL,"
          " confirmed INTEGER NOT NULL DEFAULT 0,"
          " PRIMARY KEY (kind, key, field, hash))")
HIDDEN = "kanban_linear_out_hidden"       # every value ever hidden in a text of ``card``; no row is ever removed
HIDDEN_SCHEMA = (f"CREATE TABLE IF NOT EXISTS {HIDDEN} (card TEXT NOT NULL, kind TEXT NOT NULL, key TEXT NOT NULL,"
                 " field TEXT NOT NULL, value TEXT NOT NULL, PRIMARY KEY (card, kind, key, field, value))")
CREATING = "kanban_linear_out_creating"   # the comments whose create began and that were not read back since
CREATING_SCHEMA = f"CREATE TABLE IF NOT EXISTS {CREATING} (key TEXT PRIMARY KEY)"
TABLES = (TABLE, HIDDEN, CREATING)
RULES = frozenset({"assignment", "auth_header", "url_credential"})
MASKED = "masked"   # beside kanban_linear_secret_release.RELEASED and REFUSED
MARK = "(the rest of this text is kept on the board: a line in it looks like a secret)"
WRITTEN_OUT = "(the rest of this text is written out in Linear)"   # what a read shows for a mark a person replaced by it
CHANGED = "mask_mark_changed_in_linear"   # the hold reason of a person's edit that changed or removed a mark
SHORT = 8            # a value shorter than this is found again only as a word of its own
LONG = 4000          # more than this after the keys: a text is withheld, looking for parts of it above would take seconds

# --- the values ---
# What the redactor puts for a value: these, or the value's first ``_HEAD`` and last ``_TAIL`` characters around ``...``.
_REPLACED = re.compile(r"\*{3}|\.{3}|\[redacted\]")
_RUN = re.compile(r"\*{4}|\.{4}")   # one of these beside a character of the text like its own: where it starts is not clear
_HEAD, _TAIL = 6, 4   # agent.redact._mask_token
_AROUND = "`'\"()[]{}<>,;.:!?\\ \t\r\n"

# --- a copy of one ---
_PART = 4            # a part of a value this long is looked for in the lines before the match
_FLAT = 6            # fewer letters and digits than this say nothing about a longer value
_CODED = 4           # nor do fewer characters of its base64 or hex form
_ESCAPE = re.compile(r"\\(?:u\{([0-9a-fA-F]{1,5})\}|u([0-9a-fA-F]{4})|U000([0-9a-fA-F]{5})|x([0-9a-fA-F]{2})|([!-/:-@\[-`{-~]))")
_SOFT = ("[\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180b-\u180f\u200b-\u200f\u202a-\u202e\u2060-\u206f\u3164"
         "\ufe00-\ufe0f\ufeff\uffa0\U000e0000-\U000e0fff]|<!--(?s:.{0,2000}?)-->|")
_UNSEEN = (re.compile(_SOFT + r"</?[A-Za-z][^<>]*>"),                       # and comments and inline tags; also a tag with
           re.compile(_SOFT + r"""</?[A-Za-z](?:[^<>"']|"[^"]{0,300}"|'[^']{0,300}'){0,300}>"""))   # a quoted ``>``
_LINK = re.compile(r"""\[([^\[\]]{0,1000})\](?:\((?:[^()"]|"[^"]{0,300}"|\([^()]{0,300}\)){0,1000}\)|\[[^\[\]]{0,300}\])""")
_SIGN = re.compile(r"[\W_]+")
_RUNS = re.compile(rf"[^\W_]{{{_PART},}}")
_BETWEEN = re.compile(r"[\s\"'`=:,;|<>()\[\]{}]+")
_USUAL = re.compile(r"[A-Z]+|[A-Z]?[a-z]+|[A-Z]?[a-z]{2,}(?:[A-Z][a-z]{2,})+")   # a word, a name of code
_CARD_ID = re.compile(r"t_[0-9a-f]{8}[.!?]?")

# --- the lines before the first match ---
_NO_URL = ":__"      # for ``://``, which turns rules off for the whole text; as long as it
_NAMED = re.compile(r"(?i:pass(?:word|wd|phrase|code|wort)|kennwort|contrase[nñ]a|pwd|token|secret|credential|creds(?![a-z])|bearer"
                    r"|(?:api|private|access)[ _.-]?key)"
                    r"|(?:(?<![A-Za-z])(?i:key|pass|pw|auth|authorization|basic|digest|cookie|jwt|signature|pin|dsn|webhook"
                    r"|session|clearance|mam_id|login)|(?<=[a-z])(?:Key|Pass|Auth))")
_NAME = re.compile(_NAMED.pattern +   # one of the second kind counts by itself only before a sign or at the end of the line
                   r"(?=\w{0,40}[^\w\s:=|>]{0,9}\s{0,9}(?:[:=|>]|->|→|<<|$))")
# After the name: a few plain words and the end of the line or sentence, or a count of tokens. Anything else may be the value.
_WORDS = re.compile(r"[A-Za-z_-]*(?! (?:is|was) )(?: [a-z']{1,12},?){1,30}(?:[.;!?)](?: |$)|$)")
_COUNT = re.compile(r"[A-Za-z_-]*[\"'`*]*[ ]?[:=][ ]?[0-9]{1,9}(?![^ ,;)])")
# The name ends the line: what it names may stand above it.
_LABEL = re.compile(rf"(?:{_NAMED.pattern})" r"(?:s|[0-9]{1,9}|[_-]\w{1,40})?[\W_]{0,40}(?i:above[\W_]{0,40})?$")
# ``curl -u user:password``, ``mysql -ppassword``
_FLAG = re.compile(r"(?<!\S)(?:-u|--(?:proxy-)?user)[ =]?(?!\d+:\d+(?!\S))[^\s:]{1,200}:\S"
                   r"|\b(?i:mysql|mariadb)[\w-]{0,40}\s(?:.{0,300}?\s)?-p\S|\bsshpass\s+-p\s?\S")
_URL_OPEN = re.compile(r"://(?:[^\s/?#@]{0,300}|[^\s/?#@]{0,300}:(?![0-9]+/)[^\s@]{0,300})$")   # ``user:password@`` may go on
_FENCE = re.compile(r"[\s>]*(?:(?:[-*+]|[0-9]{1,9}[.)])\s+)*(`{3,}|~{3,})(.*)$")
_NO_QUOTE = re.compile(r"\\.|(?<=\w)'(?=\w)")            # an escaped one, an apostrophe


def _judged(text: str) -> str:
    """What the pattern rules make of ``text``, as ``agent.redact.egress_rules`` asks them."""
    from agent import redact
    judging = redact._JUDGING.set(True)
    try:
        return redact.redact_for_egress(text)
    finally:
        redact._JUDGING.reset(judging)


def _values(text: str, judged: str, own: Optional[str] = None) -> Optional[tuple]:
    """``(values, text after the key)``: what the rules replaced in ``text``, a line or more, with and without the
    punctuation around it, and all from the first value to the end of the last one's line, as they stand in ``own``, which
    is as long as ``text`` (default: ``text`` itself). None: it cannot be told for certain. The text itself holds what
    reads as a replacement, what was kept fits it in more than one way, a value has a backslash (its own, or an escape a
    copy of it elsewhere is without) or a quote that opens and does not close (a rule stopped inside it)."""
    if text == judged:
        return set(), ""
    kept, shown = _REPLACED.split(judged), _REPLACED.findall(judged)
    start, stop = len(kept[0]), len(text) - len(kept[-1])
    if (not shown or _REPLACED.search(text) or _RUN.search(judged) or start > stop
            or not text.startswith(kept[0]) or not text.endswith(kept[-1])):
        return None
    first, last = [], []   # where each kept part between two values stands: the leftmost fit, and the rightmost
    at = start
    for part in kept[1:-1]:
        first.append(text.find(part, at, stop))
        if first[-1] < 0:
            return None
        at = first[-1] + len(part)
    at = stop
    for part in reversed(kept[1:-1]):
        at = text.rfind(part, start, at)
        last.insert(0, at)
    if first != last:
        return None
    out, own = set(), text if own is None else own
    for mark, at, end in zip(shown, [start, *(i + len(part) for i, part in zip(first, kept[1:-1]))], [*first, stop]):
        value = own[max(0, at - _HEAD):end + _TAIL] if mark == "..." else own[at:end]
        if "\\" in value or value[:1] in ("'", '"') and value.count(value[0]) % 2:
            return None
        out |= {value, value.strip(_AROUND)}   # and the long parts of a cookie, a pair or a phrase
        parts = [re.split(r"[=:]", pair, maxsplit=1)[-1].strip(_AROUND) for pair in value.split(";")]
        parts += re.split(r"[\s=;:&,]+", value.strip(_AROUND))
        out.update(part for part in parts if len(part) >= SHORT)
    rest = own[max(0, start - _HEAD) if shown[0] == "..." else start:stop] + own[stop:].partition("\n")[0]
    return out - {""}, rest


def _matches(text: str) -> Optional[tuple]:
    """``(line the first match starts on, values, texts after the keys)``, the line None when no rule matches; None: a
    value cannot be told. Also asked with no ``://`` in the text: a URL anywhere in it turns off rules that match the same
    line without one. The values are those of the text itself: it may hold a :data:`_NO_URL` of its own."""
    at: Optional[int] = None
    found: set = set()
    rests: set = set()
    lines = text.split("\n")
    for view in {text.replace("://", _NO_URL), text}:
        judged = _judged(view)
        if judged == view:
            continue
        n = view.count("\n", 0, len(os.path.commonprefix([view, judged])))
        at = n if at is None else min(at, n)
        a, b = view.split("\n"), judged.split("\n")
        pairs = zip(a, b, lines) if len(a) == len(b) else [["\n".join(c[n:]) for c in (a, b, lines)]]   # one over several
        for told in (_values(*pair) for pair in pairs):
            if told is None:
                return None
            found |= told[0]
            rests.add(told[1])
    return at, found, rests


def _plain(text: str) -> str:
    """``text`` without backslash escapes, percent-encoding and HTML entities, however often one is inside another."""
    for _ in range(4):
        before = text
        text = _ESCAPE.sub(lambda m: m[5] or chr(int(m[1] or m[2] or m[3] or m[4], 16)), html.unescape(unquote(text)))
        if text == before:
            break
    return text


def _bare(plain: str) -> list:
    """``plain`` without unseen characters, comments and tags, with links as they are and as their text alone."""
    return list(dict.fromkeys(unseen.sub("", text) for text in (plain, _LINK.sub(r"\1", plain)) for unseen in _UNSEEN))


def _flat(text: str) -> str:
    return re.sub(r"[^\w\0]|_", "", text).casefold()


def _core(word: str) -> str:
    """``word`` without the signs around it."""
    at = [n for n, sign in enumerate(word) if sign.isalnum()]
    return word[at[0]:at[-1] + 1] if at else ""


def _odd_words(text: str, whole: bool = False) -> set:
    """The words of ``text``, with and without the signs around them, and their parts between signs, that could be a value:
    eight or more letters and digits, both of them or in no usual case. No card id. ``whole``: also all that stands between
    two spaces, a value may hold a ``:`` or a ``=``."""
    plain = _plain(text)
    forms = "\n".join([text, plain, *_bare(plain)])
    words = set(_BETWEEN.split(forms))
    if whole:   # not one made of ordinary parts only: ``(t_1234abcd)``, ``mask.py:12``, ``tries=2``
        words |= {word for word in forms.split() if not all(
            not part or part.isdigit() or _CARD_ID.fullmatch(part) or all(_USUAL.fullmatch(p) or p.isdigit() for p in re.split(r"[._/-]+", part) if p)
            for part in _BETWEEN.split(_core(word)))}   # without what is put around it: ``**mask.py:12**``
    words = {word for word in words | set(map(_core, words)) if not _CARD_ID.fullmatch(word)}
    words |= {part for word in words for part in _SIGN.split(word)}
    return {word for word in words if len(flat := _flat(word)) >= SHORT and not flat.isdigit()
            and not (flat.isalpha() and all(_USUAL.fullmatch(part) for part in _SIGN.split(word) if part))}


def _coded(raw: bytes, encode: Callable[[bytes], bytes], bits: int) -> set:
    """What every text in base64 (6 ``bits`` a character) or base32 (5) shows of ``raw``, wherever in the encoded bytes it
    stands (``user:value``)."""
    out = set()
    for before in range(math.lcm(8, bits) // 8):
        whole = encode(b"\0" * before + raw).decode()
        out.add(whole[-(-before * 8 // bits):(before + len(raw)) * 8 // bits])   # without what its neighbours change
    return {part for part in out if len(part) >= _CODED}


class _Views:
    """The forms of a text in which a copy of a value is looked for: as it is, escaped or encoded (:func:`_plain`), without
    unseen characters, tags and links (:func:`_bare`), by its letters and digits alone, and as base64, base32 or hex with
    nothing between the characters. Our own mark joins nothing."""

    def __init__(self, text: str) -> None:
        text = text.replace(MARK, "\0")
        plain = _plain(text)
        bare = _bare(plain)
        self.forms = [form.casefold() for form in dict.fromkeys((text, plain, *bare))]
        self.flats = {_flat(form) for form in (plain, *bare)}
        tight = {re.sub(r"\s+", "", form) for form in (text, *bare)}
        self.base64 = {form.replace("-", "+").replace("_", "/") for form in tight}
        self.base32 = {form.replace("-", "").casefold() for form in tight}
        self.hex = {re.sub(r"0x|[\s:,._-]+", "", form.casefold()) for form in (text, *bare)}

    def coded(self, value: str) -> bool:
        """``value`` in base64, also of its UTF-16, in base32 or in hex."""
        raw = value.encode("utf-8", "surrogatepass")
        wide = [value.encode(name, "surrogatepass") for name in ("utf-16-le", "utf-16-be")]
        return (any(part in form for data in (raw, *wide) for part in _coded(data, base64.b64encode, 6) for form in self.base64)
                or any(part.lower() in form for part in _coded(raw, base64.b32encode, 5) for form in self.base32)
                or len(raw) * 2 > _CODED and any(raw.hex() in form for form in self.hex))

    def hold(self, value: str) -> bool:
        """``value`` in any case and form: a short one as a word of its own, a long one also by its letters and digits,
        whatever stands between them."""
        for look in {value, _plain(value)} - {""}:
            word, flat = look.casefold(), _flat(look)
            if any(word in form and (len(value) >= SHORT or re.search(rf"(?<![^\W_]){re.escape(word)}(?![^\W_])", form))
                   for form in self.forms):
                return True
            if self.coded(look) or len(value) >= SHORT and len(flat) >= _FLAT and any(flat in form for form in self.flats):
                return True
        return False


def _shown(text: str, values: Iterable[str]) -> set:
    """Those of ``values`` that ``text`` holds in some form."""
    if not (values := set(values)):
        return values
    views = _Views(text)
    return {value for value in values if views.hold(value)}


def _starts(value: str) -> list:
    """The shortest start of ``value`` that ends before a sign and is long enough to be looked for, and the shortest that
    is by its letters and digits alone. One of them stands in every longer such start."""
    out, letters = [], 0
    for n, sign in enumerate(value):
        letters += sign.isalnum()
        if sign.isalnum() or n < _PART:
            continue
        out = out or [value[:n]]
        if n >= SHORT and letters >= _FLAT:
            return [*out, value[:n]]
    return out


def _part_shown(text: str, values: Iterable[str], rests: Iterable[str]) -> bool:
    """``text`` holds one of ``values`` or a part of one. What is glued to a value on its line reads as a part of it, so its
    pieces are looked for: what stands between signs in ``rests``, the lines from the first value on; it without signs
    around it; its starts and ends beside a sign. And, wherever it is cut, a word of ``text`` that stands in it, and any
    :data:`_PART` characters of it in base64, base32 or hex."""
    views, values = _Views(text), {form for value in values for form in (value, _plain(value))}
    pieces = {piece for rest in rests for piece in _RUNS.findall(rest)}
    values |= {piece for piece in pieces if _odd_words(piece)}   # a rule may have stopped inside the value
    for value in values:
        core = _core(value)
        pieces |= {value, core, *_starts(core), *(start[::-1] for start in _starts(core[::-1]))}
    words = {word for form in views.forms for word in _RUNS.findall(form)}
    grams = {gram for rest in rests for gram in _grams(rest)}
    return (any(word in value for value in map(str.casefold, values) for word in words)
            or any(views.hold(piece) for piece in pieces - {""})
            or any(gram.casefold() in form for gram in grams for form in views.forms) or any(map(views.coded, grams))
            or any(views.coded(part) for part in {value[n:n + _PART] for value in values for n in range(len(value) - _PART + 1)}))


def _grams(rest: str) -> set:
    """Any six characters of ``rest`` with a sign between letters or digits: a value may have no piece of ``_PART``."""
    text = re.sub(r"https?://", " ", _plain(rest))
    return {gram for n in range(len(text) - 5) if re.fullmatch(r"\S{6}", gram := text[n:n + 6]) and re.search(r"[^\W_].*[\W_]|[\W_].*[^\W_]", gram)}


def _names(line: str, after: str) -> bool:
    """``line`` names a secret and ends there, or goes on with what may be its value, which no rule sees; or an odd word
    stands on it or on ``after``, the next line with text."""
    line = line.rstrip()
    if _FLAG.search(line) or _LABEL.search(line) or _NAMED.search(line) and _odd_words(f"{line}\n{after}"):
        return True
    return any(not (_WORDS.match(line, m.end()) or m[0].lower() == "token" and _COUNT.match(line, m.end()))
               for m in _NAME.finditer(line))


def _is_open(line: str) -> bool:
    """A quote or a bracket of ``line`` is not closed on it."""
    bare = _NO_QUOTE.sub("", line)
    return (any(bare.count(quote) % 2 for quote in "\"'`") or bare.rstrip().endswith("<")
            or any(bare.count(a) > bare.count(b) for a, b in ("()", "[]", "{}", "“”", "‘’", "«»", "‹›", "「」", "（）")))


def _code_block(lines: list) -> Optional[int]:
    """The line that opens the code block which is open after ``lines``."""
    at, sign = None, ""
    for n, line in enumerate(lines):
        if fence := _FENCE.match(line):
            if at is None:
                at, sign = n, fence[1]
            elif fence[1].startswith(sign) and not fence[2].strip():
                at = None
    return at


def _above(lines: list, n: int) -> int:
    """The first line that may hold the value of the label on line ``n``, which has none: two lines of text above it, or
    where the ``{`` or ``[`` it stands in opens."""
    texts = [i for i in range(n) if any(map(str.isalnum, lines[i]))]
    at, depth = texts[-2:][0] if texts else n, 0
    for i in reversed(range(n)):
        depth += sum(map(lines[i].count, "}]")) - sum(map(lines[i].count, "{["))
        if depth < 0:
            return min(at, i)
    return at


def _before(lines: list, n: int) -> int:
    """How many of the ``n`` lines before the first match may be sent."""
    after, at_sign = "", any("@" in line for line in lines[n:])
    for i in reversed(range(n)):   # the first such line counts
        line = lines[i]
        if _names(line, after) or at_sign and _URL_OPEN.search(line.rstrip()):
            n = min(n, _above(lines, i) if _LABEL.search(line.rstrip()) else i)
        after, at_sign = line if line.strip(" \t\r>") else after, at_sign or "@" in line
    while n:
        if not lines[n - 1].strip(" \t\r>") or _is_open(lines[n - 1]):
            n -= 1
        elif (at := _code_block(lines[:n])) is not None:
            n = at
        else:
            break
    return n


def _too_long(texts: Iterable[str], most: float = LONG) -> bool:
    return sum(map(len, texts)) > most


def mask(text: str, before: Iterable[str] = (), most: float = LONG) -> Optional[tuple]:
    """``(masked form, what its mark stands for, values found)``, or None: nothing matches, it may not be masked, or
    masking is not enough. ``before``: values hidden before, in this field or on its card, which match like a rule.
    ``most``: the characters there may be after the keys, and in the values of ``before`` it holds."""
    from agent.redact import egress_rules, known_secret_classes
    rules, found = egress_rules(text), _shown(text, before)
    if not (rules or found) or not RULES.issuperset(rules) or known_secret_classes(text) != () or MARK in text:
        return None
    if (match := _matches(text)) is None:
        return None
    lines, (at, values, rests) = text.split("\n"), match
    if _too_long(rests, most) or _too_long(found, most):
        return None
    first = [n for n in (at, next((n for n, line in enumerate(lines) if _shown(line, found)), None)) if n is not None]
    sent = "\n".join(lines[:_before(lines, min(first))]).rstrip("\n") if first else ""
    found |= values
    masked = f"{sent}\n\n{MARK}"
    if not sent.strip() or egress_rules(masked) or known_secret_classes(masked) != () or _part_shown(sent, found, rests):
        return None
    if _shown(sent, _odd_words(text[len(sent):], whole=True)):   # the part of a value that no rule sees, on the line after it
        return None
    return masked, text[len(sent):], sorted(found)


def _restored(text: str, hidden: Optional[str]) -> Optional[str]:
    """``text`` with ``hidden`` back for its mark, behind what a person wrote below it; None unless the mark is there
    exactly once, on a line of its own, and when it is not known what it stands for (``hidden`` None)."""
    if hidden is None or text.count(MARK) != 1:
        return None
    above, below = text.split(MARK)
    if (above.rpartition("\n")[2] + below.partition("\n")[0]).strip():
        return None
    above = above.rstrip("\n")
    if not below.strip():
        return (above + hidden if above else hidden.lstrip("\n")) + below
    return "\n\n".join(part for part in (above, below.strip("\n"), hidden.lstrip("\n")) if part)


def _records(conn: Optional[sqlite3.Connection], kind: str, key: str, field: str) -> dict:
    """``{hash of the full text: (sent, hidden)}``."""
    if conn is None or not sr._has(conn, TABLE):
        return {}
    return {h: (sent, json.loads(hidden)) for h, sent, hidden in conn.execute(
        f"SELECT hash, sent, hidden FROM {TABLE} WHERE kind = ? AND key = ? AND field = ?", (kind, key, field))}


def _card_of(conn: sqlite3.Connection, kind: str, key: str) -> Optional[str]:
    return key if kind == "card" else (cap._state(conn, kind, key) or {}).get("task_id")


def _values_hidden(conn: sqlite3.Connection, kind: str, key: str, field: str) -> set:
    """The values hidden so far that this text may not show: its own field's, and the long ones of its card."""
    if not sr._has(conn, HIDDEN):
        return set()
    return {value for *where, value in conn.execute(
        f"SELECT kind, key, field, value FROM {HIDDEN} WHERE card = ?", (_card_of(conn, kind, key),))
        if where == [kind, key, field] or len(value) >= SHORT}


def _record(conn: sqlite3.Connection, kind: str, key: str, field: str, text: str, sent: str, hidden: str,
            found: Iterable[str] = ()) -> None:
    from hermes_cli.kanban_linear_out import text_hash
    with kb.write_txn(conn):
        conn.execute(SCHEMA)
        conn.execute(f"INSERT OR REPLACE INTO {TABLE} (kind, key, field, hash, sent, hidden) VALUES (?, ?, ?, ?, ?, ?)",
                     (kind, key, field, text_hash(text), sent, json.dumps(hidden if kind == "card" else None)))
        _hide(conn, kind, key, field, found)


def _hide(conn: sqlite3.Connection, kind: str, key: str, field: str, found: Iterable[str]) -> None:
    """Keep the values ``found`` in a text for good. Inside the caller's transaction."""
    card = _card_of(conn, kind, key)
    conn.execute(HIDDEN_SCHEMA)
    conn.executemany(f"INSERT OR IGNORE INTO {HIDDEN} (card, kind, key, field, value) VALUES (?, ?, ?, ?, ?)",
                     [(card, kind, key, field, value) for value in found])


def sent_form(conn: Optional[sqlite3.Connection], kind: str, key: str, field: str, text: Any) -> Any:
    """``text`` as Linear is sent it: its recorded masked form, else itself. Read only, no rule is asked."""
    from hermes_cli.kanban_linear_out import text_hash
    if not isinstance(text, str) or not text:
        return text
    return _records(conn, kind, key, field).get(text_hash(text), (text,))[0]


def as_sent(conn: sqlite3.Connection, card: str, hashes: dict) -> dict:
    """``hashes`` of ``card``'s full texts by field, that of a masked one replaced by its form's: texts that differ in
    what their mark hides only are the same text in Linear."""
    from hermes_cli.kanban_linear_out import text_hash
    out = dict(hashes)
    for field, digest in hashes.items():
        record = _records(conn, "card", card, field).get(digest)
        if record is not None:
            out[field] = text_hash(record[0])
    return out


def carried(conn: Optional[sqlite3.Connection], kind: str, key: str, field: str, text: Any) -> list:
    """The hidden values that ``text`` shows as it is sent, in its masked form if it has one: of an older text of the
    field or of another text of its card. [] when Linear holds it or the operator released it. Else it may not leave
    like that, though no rule matches."""
    from hermes_cli.kanban_linear_out import text_hash
    if conn is None or not isinstance(text, str) or not text:
        return []
    form = sent_form(conn, kind, key, field, text)
    held = _shown(form, _values_hidden(conn, kind, key, field))
    return [] if held and (_in_linear(conn, kind, key, field, text_hash(text))
                           or sr.released(conn, kind, key, field, text)) else sorted(held)


def repeats(conn: sqlite3.Connection, cards: Iterable[str], text: str) -> bool:
    """``text``, shown on an issue but no text of a card in Linear, holds a value ever hidden on one of ``cards``, a short
    one too. It has no masked form."""
    return sr._has(conn, HIDDEN) and bool(_shown(text, [value for card in cards for (value,) in conn.execute(
        f"SELECT value FROM {HIDDEN} WHERE card = ?", (card,))]))


def outgoing(conn: Optional[sqlite3.Connection], kind: str, key: str, field: str, text: Any) -> Any:
    """:func:`sent_form` for egress to judge before a send: the full text when it holds a known secret value by now, so
    that nothing of it is sent."""
    from agent.redact import known_secret_classes
    from hermes_cli.kanban_linear_out import text_hash
    form = sent_form(conn, kind, key, field, text)
    if conn is None or form == text:
        return text
    return text if sr.known(conn, text_hash(text)) or known_secret_classes(text) != () else form


def local_form(conn: Optional[sqlite3.Connection], card: str, field: str, sent: str, local: Any) -> Optional[str]:
    """The full text of ``card`` whose recorded form is exactly ``sent``, as read from Linear, the current ``local`` one
    before any other; None: there is none. A full text there that was only ever sent masked is a person's edit: it reads
    as its form with :data:`WRITTEN_OUT` at the mark, equal to no text of ours."""
    from hermes_cli.kanban_linear_out import text_hash
    records = _records(conn, "card", card, field)
    form = records.get(text_hash(sent), (sent,))[0]
    if form != sent:
        return form.replace(MARK, WRITTEN_OUT)
    full = {h: _restored(sent, hidden) for h, (form, hidden) in records.items() if form == sent and h != text_hash(form)}
    return full.get(text_hash(local), next(iter(full.values()), None))


def _in_linear(conn: sqlite3.Connection, kind: str, key: str, field: str, digest: str) -> bool:
    """Linear may hold this text in full, or a comment as it was sent: a card's of this hash was confirmed or sent, or
    the comment's create began (:data:`CREATING`) or was confirmed once, by this enrollment or an archived one (a
    comment there never changes)."""
    from hermes_cli import kanban_linear_out as lo
    if kind == "card":
        return digest in lo._rows(conn, key).get(field, ())
    if creating(conn, key):
        return True
    return any(conn.execute(f'SELECT 1 FROM "{table}" WHERE kind = ? AND key = ?', (kind, key)).fetchone()
               for (table,) in conn.execute(
                   "SELECT name FROM sqlite_master WHERE type = 'table' AND (name = 'kanban_linear_out_confirmed'"
                   " OR (substr(name, 1, 29) = 'kanban_linear_out_unenrolled_' AND substr(name, -10) = '_confirmed'))").fetchall())


def creating(conn: sqlite3.Connection, key: str) -> bool:
    """The create of comment ``key`` began and no read has shown yet whether it landed."""
    return sr._has(conn, CREATING) and conn.execute(
        f"SELECT 1 FROM {CREATING} WHERE key = ?", (key,)).fetchone() is not None


def note_create(conn: sqlite3.Connection, key: str, begins: bool) -> None:
    """The create of comment ``key`` ``begins``, or a read has shown that the last one did not land."""
    with kb.write_txn(conn):
        conn.execute(CREATING_SCHEMA)
        conn.execute(f"INSERT OR IGNORE INTO {CREATING} (key) VALUES (?)" if begins else
                     f"DELETE FROM {CREATING} WHERE key = ?", (key,))


def make(conn: Optional[sqlite3.Connection], kind: str, key: str, field: str, text: Any) -> bool:
    """Record a masked form of the refused ``text``; False when it may not have one, as no title may, or has it. A recorded form that
    shows a value hidden elsewhere since is made again without it, or dropped."""
    from hermes_cli.kanban_linear_out import text_hash
    if conn is None or not isinstance(text, str) or not text or field == "title":
        return False
    digest = text_hash(text)
    own, shown = _records(conn, kind, key, field).get(digest), carried(conn, kind, key, field, text)
    if (own and not shown or sr.known(conn, digest)
            or _in_linear(conn, kind, key, field, digest) or sr.released(conn, kind, key, field, text)):
        return False
    made = mask(text, before := _values_hidden(conn, kind, key, field))
    if made is not None:
        _record(conn, kind, key, field, text, *made)
        return True
    _, values, rests = _matches(text) or (None, set(), ())
    from agent.redact import egress_rules
    # withheld for a length alone: its values stay hidden. Only of a text that is refused as it stands: a match in the
    # view with addresses rewritten is none of it.
    if (egress_rules(text) or shown) and (_too_long(rests) or _too_long(_shown(text, before))) and not values <= before:
        with kb.write_txn(conn):
            _hide(conn, kind, key, field, values)
    if own:
        with kb.write_txn(conn):
            conn.execute(f"DELETE FROM {TABLE} WHERE kind = ? AND key = ? AND field = ? AND hash = ?",
                         (kind, key, field, digest))
    return False


def confirm(conn: sqlite3.Connection, kind: str, key: str, texts: dict) -> None:
    """Linear holds ``texts`` (the key's full ones by field): their records are the confirmed ones, those of older texts
    go. Inside the confirming transaction."""
    from hermes_cli.kanban_linear_out import text_hash
    if kind == "comment" and creating(conn, key):
        conn.execute(f"DELETE FROM {CREATING} WHERE key = ?", (key,))
    if not sr._has(conn, TABLE):
        return
    for field, text in texts.items():   # one that is its own form (:func:`keep`) hides nothing once Linear holds it
        conn.execute(f"DELETE FROM {TABLE} WHERE kind = ? AND key = ? AND field = ? AND (hash != ? OR sent = ?)",
                     (kind, key, field, text_hash(text), text or ""))
    conn.execute(f"UPDATE {TABLE} SET confirmed = 1 WHERE kind = ? AND key = ?", (kind, key))


def marked(text: str) -> bool:
    """``text`` has our mark, or what an edit left of it: half of its words, in their order and three or more in a row."""
    if MARK in text:
        return True
    mark, words = (re.findall(r"\w+", t.casefold()) for t in (MARK, text))
    blocks = difflib.SequenceMatcher(None, mark, words, autojunk=False).get_matching_blocks()
    return 2 * sum(b.size for b in blocks if b.size >= 3) > len(mark)


def in_full(conn: sqlite3.Connection, card: str, text: Optional[str]) -> None:
    """Both sides have the description ``text``. With no mark in it, one that a release left for it (:func:`keep`) stands for
    nothing any more, or every later edit would be asked to bring it back. Inside the caller's transaction."""
    if text and sr._has(conn, TABLE) and not marked(text):
        from hermes_cli.kanban_linear_out import text_hash
        conn.execute(f"DELETE FROM {TABLE} WHERE kind = 'card' AND key = ? AND field = 'body' AND hash = ? AND sent = ?",
                     (card, text_hash(text), text))


def confirmed(conn: sqlite3.Connection) -> list:
    """``(kind, key, field, hash of the full text, number of marks)`` of every masked text Linear holds."""
    return [(*row, sent.count(MARK)) for *row, sent in conn.execute(
        f"SELECT kind, key, field, hash, sent FROM {TABLE} WHERE confirmed = 1")] if sr._has(conn, TABLE) else []


def unmask(conn: sqlite3.Connection, card: str, field: str, text: str) -> None:
    """The operator released ``text``: the masked form in Linear becomes the plain baseline, and the card goes out
    again, now with the full text. The record stays, under the hash of the form, until Linear holds the full text: a
    person may still edit beside the marks, and a checkpoint names them. Inside the releasing transaction."""
    from hermes_cli import kanban_linear_out as lo
    full, form = lo.text_hash(text), sent_form(conn, "card", card, field, text)
    if form == text:
        return
    for column in ("hash", "sent_hash"):
        conn.execute(f"UPDATE kanban_linear_out_text SET {column} = ? WHERE card = ? AND field = ? AND {column} = ?",
                     (lo.text_hash(form), card, field, full))
    conn.execute(f"UPDATE OR REPLACE {TABLE} SET hash = ? WHERE kind = 'card' AND key = ? AND field = ?"
                 " AND hash = ?", (lo.text_hash(form), card, field, full))
    if cap.enrollment(conn) is not None:
        lo.mark_card(conn, card)


def _stands_for(conn: sqlite3.Connection, card: str, records: dict) -> list:
    """``(form, what its mark hides)`` of ``card``'s confirmed and last sent body: what a mark in Linear may stand for."""
    from hermes_cli import kanban_linear_out as lo
    return [records[digest] for digest in lo._rows(conn, card).get("body", ()) if digest in records]


def keep(conn: sqlite3.Connection, card: str, texts: dict, whole: bool = False) -> None:
    """The operator's release makes ``texts``, read from Linear, the baseline: a record under the body's own hash says
    what a mark there stands for until the next confirm. ``whole``: the body is the card's in full and has no mark, so one that
    an earlier release left for it goes. Before the baseline is written, in its transaction."""
    from hermes_cli import kanban_linear_out as lo
    if "body" not in texts:
        return
    records, text = _records(conn, "card", card, "body"), texts["body"] or ""
    held = list(dict.fromkeys(hidden for _, hidden in _stands_for(conn, card, records)))
    if whole:
        in_full(conn, card, text)
    elif held and lo.text_hash(text) not in records:
        conn.execute(f"INSERT INTO {TABLE} (kind, key, field, hash, sent, hidden) VALUES ('card', ?, 'body', ?, ?, ?)",
                     (card, lo.text_hash(text), text, json.dumps(held[0] if len(held) == 1 else None)))


def imported(conn: sqlite3.Connection, card: str, values: dict, local_body: Optional[str]) -> Optional[dict]:
    """``values`` read from Linear (the local header still on the body) as the local card may take them: in a body whose
    confirmed or last sent text is masked, what the mark hides is back, and Linear's text is recorded as the form of the
    result. That is the card's rest of the text as it is now, where Linear shows the same form for it: no edit an agent
    made behind the mark is lost. None: the mark was changed or removed, or it is not clear what it stands for."""
    from hermes_cli import kanban_linear_out as lo
    records = _records(conn, "card", card, "body") if "body" in values else {}
    if not records:   # never masked
        return dict(values)
    value, local = values["body"] or "", lo.split_body(local_body)[1]
    text, held = lo._linear_text(value, local_body), _stands_for(conn, card, records)
    if not held:
        return None if MARK in text or WRITTEN_OUT in text else dict(values)
    head, sents = value[:len(value) - len(text)], {sent for sent, _ in held}
    now = records.get(lo.text_hash(local)) or mask(local, _values_hidden(conn, "card", card, "body"), math.inf)
    if now is None:   # however long: else what an agent added behind the mark would be lost
        from agent.redact import egress_rules
        if egress_rules(local):   # a text that needs a mask and may have none: what is behind its mark is not known
            return None
        now = (local, None)
    form = records.get(lo.text_hash(text), (text,))[0]
    if form != text and form in {now[0], *sents}:   # unchanged: :func:`local_form` has mapped it
        full = local if now[0] == form else text
        if now[1] is not None and lo.text_hash(full) not in records:
            _record(conn, "card", card, "body", full, *now)
    else:   # ``form`` is Linear's text, also where an import that was given up left a record of it
        rest = {hidden for _, hidden in held} if now[0] not in sents or len(sents) > 1 else {now[1]}
        hidden = rest.pop() if len(rest) == 1 else None
        full = _restored(form, hidden)
        if full is None or hidden is None:
            return None
        if lo.text_hash(full) not in records:
            _record(conn, "card", card, "body", full, form, hidden, *now[2:])
    return {**values, "body": head + full}
