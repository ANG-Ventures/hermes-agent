"""Mask credential shapes in one stored row BEFORE an LCM tool cuts it into a page (t_66d769d6).

The dispatcher (``LCMEngine.handle_tool_call``) masks every tool result, but a page cut out of a row first can start
or end inside a key: ``lcm_expand(content_offset=4)`` on ``ghp_<body>`` dropped the prefix and the body no longer
matched any pattern (Prism 0861ca4655b8). So a cut row is masked first, with the same redactor the dispatcher
uses, and the page is cut from the masked row. Only a region around the cut is masked, not the whole row
(t_f1a0f66e, see REGION_MARGIN).

Offsets stay in SOURCE coordinates (indexes into the stored row), so ``next_content_offset`` and ``exact_ref`` keep
meaning what they meant: the masked row is aligned to the stored row as a list of segments, plain segments map 1:1
and a masked span is atomic. A page never starts or ends inside a masked span: a start inside one snaps back to the
span start, and an end inside one stops before it (or takes it whole when the page would otherwise be empty).
"""
from __future__ import annotations

import bisect
import functools
import json
import re
from typing import Callable, NamedTuple

from agent.redact import redact_sensitive_json


def mask_text(text: str) -> str:
    """The dispatcher's redaction for one text value: JSON containers structurally, anything else as text."""
    return redact_sensitive_json(text, force=True, json_strings=True)


class Segment(NamedTuple):
    """A piece of the masked row: plain (1:1 with the source) or a masked span (atomic)."""

    src_start: int
    src_end: int
    text: str | None  # None: plain source text; str: the masked replacement for src_start:src_end


# Tokens for the alignment: runs of non-delimiters, runs of whitespace, single delimiters. Keys never contain a
# delimiter, so a masked key is one replaced token run.
_TOKEN_RE = re.compile(r"\s+|[^\s\"',;:{}\[\]()<>\\]+|.", re.S)
_DELIM_RE = re.compile(r"[\s\"',;:{}\[\]()<>\\]")


def _common_prefix_len(a: str, b: str) -> int:
    lo, hi = 0, min(len(a), len(b))
    while lo < hi:  # slice compares run in C: O(n log n) instead of a Python char loop
        mid = (lo + hi + 1) // 2
        if a[:mid] == b[:mid]:
            lo = mid
        else:
            hi = mid - 1
    return lo


def _common_suffix_len(a: str, b: str, limit: int) -> int:
    lo, hi = 0, limit
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if a[len(a) - mid:] == b[len(b) - mid:]:
            lo = mid
        else:
            hi = mid - 1
    return lo


def _tokens(text: str, base: int) -> tuple[list[str], list[int]]:
    toks: list[str] = []
    starts: list[int] = []
    for m in _TOKEN_RE.finditer(text):
        toks.append(m.group(0))
        starts.append(base + m.start())
    starts.append(base + len(text))
    return toks, starts


_SYNC_TOKENS = 4  # a run this long of equal tokens ends a masked span
_SYNC_WINDOW = 128  # tokens searched ahead on each side for that run


def _synced(a: list[str], b: list[str], i: int, j: int) -> bool:
    if len(a) - i < _SYNC_TOKENS or len(b) - j < _SYNC_TOKENS:
        return a[i:] == b[j:]
    return a[i:i + _SYNC_TOKENS] == b[j:j + _SYNC_TOKENS]


def _align(a: list[str], b: list[str]):
    """Opcodes (difflib shape) for the masked tokens ``b`` against the source tokens ``a``.

    Redaction only rewrites short local spans, so this walks both lists together and, at each difference, takes the
    nearest point where ``_SYNC_TOKENS`` tokens agree again. Linear in the row for a few masked spans, where
    difflib.SequenceMatcher was quadratic on repeated text without autojunk and, with autojunk, folded repeated text
    between two keys into one atomic span (Prism 866eb21bcc6f). No sync point within the window: the rest is one span.
    """
    i = j = 0
    while i < len(a) or j < len(b):
        i0, j0 = i, j
        while i < len(a) and j < len(b) and a[i] == b[j]:
            i += 1
            j += 1
        if i > i0:
            yield "equal", i0, i, j0, j
            continue
        sync = None
        for dist in range(1, 2 * _SYNC_WINDOW + 1):
            for di in range(max(0, dist - _SYNC_WINDOW), min(dist, _SYNC_WINDOW) + 1):
                if i + di <= len(a) and j + dist - di <= len(b) and _synced(a, b, i + di, j + dist - di):
                    sync = (i + di, j + dist - di)
                    break
            if sync:
                break
        ni, nj = sync or (len(a), len(b))
        yield "replace", i, ni, j, nj
        i, j = ni, nj


def _piece_segments(content: str, lo: int, hi: int, masked: str) -> list[Segment]:
    """Align ``masked`` (the mask of ``content[lo:hi]``) to that piece of ``content``, in source coordinates."""
    src = content[lo:hi]
    p = _common_prefix_len(src, masked)
    s = _common_suffix_len(src, masked, min(len(src), len(masked)) - p)
    # Widen to whole tokens, so a masked key is one span even where the mask keeps its first / last chars.
    while p and not _DELIM_RE.match(src[p - 1]):
        p -= 1
    while s and not _DELIM_RE.match(src[len(src) - s]):
        s -= 1
    src_mid, dst_mid = src[p:len(src) - s], masked[p:len(masked) - s]
    a, a_at = _tokens(src_mid, lo + p)
    b, b_at = _tokens(dst_mid, p)
    segs: list[Segment] = []
    if p:
        segs.append(Segment(lo, lo + p, None))
    for op, i1, i2, j1, j2 in _align(a, b):
        if op == "equal":
            segs.append(Segment(a_at[i1], a_at[i2], None))
            continue
        repl = masked[b_at[j1]:b_at[j2]]
        if segs and segs[-1].text is not None and segs[-1].src_end == a_at[i1]:
            prev = segs.pop()  # merge adjacent masked pieces into one atomic span
            segs.append(Segment(prev.src_start, a_at[i2], prev.text + repl))
        else:
            segs.append(Segment(a_at[i1], a_at[i2], repl))
    if s:
        segs.append(Segment(hi - s, hi, None))
    return segs


# Region masking (t_f1a0f66e). Masking a whole 300 KB row for a 200-char snippet made every lcm_grep hit cost
# ~140 ms (Studio p95 2.3-2.8 s per call). A cut now masks only a REGION around it:
# - text: the cut plus REGION_MARGIN NON-WHITESPACE chars on each side (a whitespace run of any length is free: the
#   assignment / header shapes allow ``\s*`` between a label and its value, Prism d7eb23315aa3 / de99616816a8),
#   each edge then pushed outward to the nearest ASCII space, then _CONTEXT more non-whitespace chars and a space
#   again, so a label stays in the region even when a long value sits between it and the cut. No pattern match
#   without whitespace can cross a space, so every key, JWT, URL, token, control-split token (token chars + control
#   chars only) and form body that touches the cut lies wholly in the region, at ANY length. Matches that may
#   contain whitespace are the assignment / header shapes (the JSON ``"password": "a b c"`` and Python-repr values
#   may hold spaces) and registered vault values; the margin (4,096 non-whitespace chars, raised to the longest
#   registered vault value) covers any of those up to that length. Context checks that look beyond a match
#   (``://`` gates, line start, the PASS/FAIL counter, the form-body shape) can only see LESS of the row in a
#   region, which masks more, never less, and only within a margin of the region edge, which is outside the cut.
# - JSON rows (the dispatcher masks a JSON container leaf by leaf, a sensitive key's value whole): only the string
#   tokens that overlap the cut are masked, each exactly as the whole-row pass masks it (key text, key rule under
#   its parent key, nested JSON decoded); a string leaf longer than the region gets the text region inside it,
#   counted in DECODED chars (a ``\uXXXX`` escape is one char, an escaped newline is whitespace, Prism
#   528337f2cbf1). Any row that parses as JSON takes this path, whatever its size (Prism 9d93449b7b74).
# - PEM private keys (``[\s\S]*?`` up to END, or base64 lines of any length) are not bounded: a row that holds
#   ``PRIVATE KEY`` is masked whole, as is any row the region would cover anyway. A JSON leaf is checked DECODED,
#   so an escaped header (``PRIVATE \u004bEY``) still masks the leaf whole (Prism 528337f2cbf1).
# - Quoted fields (``"cookie": "a=b; c=d"``, ``{'cookie': '...'}``) may hold spaces and have no length bound, so a
#   region inside a long one sees neither its label nor its closing quote. A text row or JSON leaf holding such a
#   field longer than the margin is masked whole (Prism f19c3f63db6f); shorter ones fit the margin.
# - Region edges never split a quoted-field or Authorization-header match of the whole row (or leaf): an edge inside
#   one is widened to its whole span, so the region pairs quotes as the whole row does (t_77d20a58, _field_spans).
REGION_MARGIN = 4096
_CONTEXT = 256  # non-whitespace chars kept past a token that touches the region edge (label + separator)
_STEP = 256  # least chars read per step of the walk, so a long whitespace run is crossed in few steps
_PEM_ANCHOR = "PRIVATE KEY"
_JSON_STR_RE = re.compile(r'"[^"\\]*(?:\\.[^"\\]*)*"')
_JSON_KEY_COLON_RE = re.compile(r"\s*:")
_JSON_COLON_RE = re.compile(r"\s*:\s*")
_WS_RE = re.compile(r"\s+")


def _margin() -> int:
    from agent.redact import registered_redaction_max_len

    return max(REGION_MARGIN, registered_redaction_max_len())


_REPR_OPEN_RE = re.compile(r"'[A-Za-z_][A-Za-z0-9_]*'\s*:\s*[bB]?(['\"])")


def _long_quoted_field(text: str, margin: int) -> bool:
    """True when ``text`` may hold a quoted credential-field match (JSON or Python-repr shape) longer than ``margin``.

    Measured from each field opener to the first closing quote no earlier pass can consume: the ENV / config
    assignment passes run before the quoted-field passes and their ``\\S+`` / ``[^\\s&]+`` values can swallow a
    quote, after which the field runs on to a later one (Prism 24453b22630e). Those matches are blanked (length
    kept) before the closing quote is looked for; blanking more than the redactor would only masks more rows whole.
    """
    if ":" not in text:
        return False
    from agent.redact import (_CFG_ANCHORED_RE, _CFG_DOTTED_RE, _CFG_SECRET_WORD_RE, _ENV_ASSIGN_LOWER_RE,
                              _ENV_ASSIGN_RE, _JSON_KEY_NAMES)

    def blank(w: str) -> str:
        if "=" not in w:
            return w
        rxs = [_ENV_ASSIGN_RE, _ENV_ASSIGN_LOWER_RE]
        if _CFG_SECRET_WORD_RE.search(w):
            rxs += [_CFG_DOTTED_RE, _CFG_ANCHORED_RE]
        for rx in rxs:
            w = rx.sub(lambda m: "x" * len(m.group(0)), w)
        return w

    openers = []
    if '"' in text:
        openers.append((re.compile(rf'"{_JSON_KEY_NAMES}"\s*:\s*"', re.IGNORECASE), '"', False))
    if "'" in text:
        openers.append((_REPR_OPEN_RE, None, True))
    for rx, quote, escapes in openers:
        for m in rx.finditer(text):
            q = quote or m.group(1)
            w = blank(text[m.end():m.start() + margin + 1])
            i = w.find(q)
            while escapes and i > 0 and w[i - 1] == "\\":  # repr values may hold escaped quotes
                i = w.find(q, i + 1)
            if i < 0 and m.start() + margin < len(text):  # no close within the margin (an unclosed field never matches)
                return True
    return False


_EQ_QUOTE_RUN_RE = re.compile(r"=\s*(\S*['\"]\S*)")  # an assignment value is one non-whitespace run after its "="
_QUOTED_RUN_RE = re.compile(r"(['\"])[^'\"]+\1")  # a nonempty quoted value: the rewrite keeps both quotes
_ANCHOR_PREFIX_RE = re.compile(r"[ \t]*(?:[0-9]+(?:[|:\-]|\t)[ \t]*)?(?:export[ \t]+)?", re.IGNORECASE)
_NAME_TAIL_RE = re.compile(r"[A-Za-z0-9_.\-]*")  # every assignment pattern's name chars (matched on the reversed text)
_NAME_CAP = 8192


def _name_start(text: str, name_end: int) -> int | None:
    """Where an assignment name ending at ``name_end`` can start, or None when it cannot be bounded.

    Names are runs of ``[A-Za-z0-9_.-]`` except the one space of ``api key`` (_SECRET_CFG_NAMES); the line-anchored
    config pass also needs the line start, behind an indent, a line-number gutter and ``export`` (Prism 23d5b7daec36).
    """
    floor = max(0, name_end - _NAME_CAP)
    i = name_end - _NAME_TAIL_RE.match(text[floor:name_end][::-1]).end()
    if i == floor and floor > 0:
        return None
    if i >= 4 and text[i - 1] == " " and text[i - 4:i - 1].lower() == "api" and text[i:i + 3].lower() == "key":
        i -= 1
        i -= _NAME_TAIL_RE.match(text[max(0, i - _NAME_CAP):i][::-1]).end()
        if i <= max(0, name_end - 2 * _NAME_CAP) and i > 0:
            return None
    ls = text.rfind("\n", 0, i) + 1  # an indent of any length may precede the anchored pass's name
    if _ANCHOR_PREFIX_RE.fullmatch(text, ls, i):
        i = ls
    return i


def _quote_rewrite(text: str) -> bool:
    """True when an ENV / config assignment pass may add or drop a quote char in ``text``.

    Those passes run before the quoted-field passes, and a value such as ``DB_PASSWORD=abc"`` takes a quote with it,
    so the field passes pair quotes differently from the raw text that ``_field_spans`` reads. Then no region edge is
    safe and the row (or leaf) is masked whole (Prism 3b1f83f062bd). A value's own nonempty enclosing quotes (``\\2``)
    are kept by the rewrite and do not count; ``=""`` is a value of two quotes (Prism f89a60308116). Gates are dropped
    (``://``), so this flags more rows, never fewer. The four patterns over a whole 370 KB row cost ~70 ms, so each
    ``=`` whose value run holds a quote is matched in a window from its name start (``_name_start``) instead.
    """
    if "=" not in text or ('"' not in text and "'" not in text):
        return False
    from agent.redact import (_CFG_ANCHORED_RE, _CFG_DOTTED_RE, _CFG_SECRET_WORD_RE, _ENV_ASSIGN_LOWER_RE,
                              _ENV_ASSIGN_RE)

    for c in _EQ_QUOTE_RUN_RE.finditer(text):
        if "=" not in c.group(1) and _QUOTED_RUN_RE.fullmatch(c.group(1)):  # a run with "=" may hold an assignment
            continue
        name_end = c.start()
        while name_end and text[name_end - 1].isspace():  # ``\s*=``: any whitespace between the name and "="
            name_end -= 1
        lo = _name_start(text, name_end)
        if lo is None:
            return True
        window = text[lo:c.end(1)]
        rxs = [_ENV_ASSIGN_RE, _ENV_ASSIGN_LOWER_RE]
        if _CFG_SECRET_WORD_RE.search(window):
            rxs += [_CFG_DOTTED_RE, _CFG_ANCHORED_RE]
        for rx in rxs:
            for m in rx.finditer(window):
                name_value = m.group(1) + m.group(3)
                if '"' in name_value or "'" in name_value:
                    return True
    return False


def _units(chunk: str, encoded: bool) -> int:
    """Non-whitespace chars in ``chunk``; ``encoded``: in its JSON-decoded form, rounded DOWN (a chunk edge may
    split an escape), so the walk over-reaches, never under-reaches."""
    if not encoded:
        return len(chunk) - sum(map(len, _WS_RE.findall(chunk)))
    for cut in range(7):  # a trailing split escape (``\``, ``\u00``) does not decode; drop it
        try:
            text = json.loads('"' + chunk[:len(chunk) - cut] + '"')
        except ValueError:
            continue
        return max(0, len(text) - sum(map(len, _WS_RE.findall(text))) - 8)
    return 0


def _walk(content: str, lo: int, hi: int, pos: int, need: int, step: int, encoded: bool) -> int:
    """Move ``pos`` by ``step`` (-1 / +1) until ``need`` non-whitespace chars are passed or a bound is hit."""
    while need > 0 and lo < pos < hi:
        size = max(need, _STEP)
        nxt = max(lo, pos - size) if step < 0 else min(hi, pos + size)
        need -= _units(content[min(pos, nxt):max(pos, nxt)], encoded)
        pos = nxt
    return pos


def _snap(content: str, lo_bound: int, hi_bound: int, a: int, b: int) -> tuple[int, int]:
    """``[a, b)`` widened to the nearest ASCII space on each side, inside ``[lo_bound, hi_bound)``."""
    if a <= lo_bound:
        a = lo_bound
    else:
        i = content.rfind(" ", lo_bound, a)
        a = lo_bound if i < 0 else i + 1
    if b >= hi_bound:
        b = hi_bound
    else:
        i = content.find(" ", b, hi_bound)
        b = hi_bound if i < 0 else i
    return a, b


_ESCAPE_RE = re.compile(r"\\(?:u[dD][89abAB][0-9a-fA-F]{2}\\u[dD][c-fC-F][0-9a-fA-F]{2}|u[0-9a-fA-F]{4}|.)", re.S)


@functools.lru_cache(maxsize=8)
def _field_spans(content: str, lo: int, hi: int, encoded: bool) -> tuple[tuple[int, int], ...]:
    """Spans (source coordinates) of the quoted-field and Authorization-header matches over all of ``[lo, hi)``.

    Those passes pair quotes / take a scheme word left to right, so a region edge inside one of these matches can
    pair differently from the whole row: a short field's closing quote then opens a spurious match that swallows a
    later ``"password"`` field's opening quote (the read of PR 782), or a long scheme word pushes the header label
    out of the region (Prism 6b82a7d8c421). ``_region`` widens its edges to these spans (t_77d20a58). ``encoded``:
    ``[lo, hi)`` is a JSON string leaf body, matched DECODED and mapped back. Static patterns only, so cacheable.
    """
    from agent.redact import _AUTH_HEADER_RE, _JSON_FIELD_RE, _PYTHON_REPR_FIELD_RE

    raw = content[lo:hi]
    if ":" not in raw and not (encoded and ("\\u003a" in raw or "\\u003A" in raw)):  # an escaped colon decodes to one
        return ()  # (Prism 3b1f83f062bd); checked before decoding, which costs a json.loads of every long leaf
    text = json.loads('"' + raw + '"') if encoded else raw
    spans: list[tuple[int, int]] = []
    if '"' in text:
        spans += [m.span() for m in _JSON_FIELD_RE.finditer(text)]
    if "'" in text:
        spans += [m.span() for m in _PYTHON_REPR_FIELD_RE.finditer(text)]
    if "uthorization" in text or "UTHORIZATION" in text:  # the redactor's own gate
        spans += [m.span() for m in _AUTH_HEADER_RE.finditer(text)]
    if not spans:
        return ()
    if not encoded:
        return tuple((lo + s, lo + e) for s, e in spans)
    # decoded -> encoded offsets: every escape is one decoded char (a surrogate pair too)
    dec_at: list[int] = []  # decoded index of each escape
    enc_end: list[int] = []  # encoded offset just past it
    shift = 0
    for m in _ESCAPE_RE.finditer(raw):
        dec_at.append(m.start() - shift)
        enc_end.append(m.end())
        shift += len(m.group(0)) - 1

    def enc(d: int) -> int:
        i = bisect.bisect_left(dec_at, d) - 1  # last escape that decodes before ``d``
        return lo + (d if i < 0 else enc_end[i] + d - dec_at[i] - 1)

    return tuple((enc(s), enc(e)) for s, e in spans)


def _region(content: str, lo: int, hi: int, start: int, end: int, margin: int,
            encoded: bool = False) -> tuple[int, int]:
    """The region masked for the cut ``[start, end)`` inside ``[lo, hi)`` (see REGION_MARGIN), each edge widened to
    the whole of any quoted-field / Authorization match that straddles it (``_field_spans``)."""
    start, end = min(max(lo, start), hi), max(min(hi, end), lo)
    a, b = _snap(content, lo, hi, _walk(content, lo, hi, start, margin, -1, encoded),
                 _walk(content, lo, hi, end, margin, 1, encoded))
    a, b = _snap(content, lo, hi, _walk(content, lo, hi, a, _CONTEXT, -1, encoded),
                 _walk(content, lo, hi, b, _CONTEXT, 1, encoded))
    spans = _field_spans(content, lo, hi, encoded) if (a > lo or b < hi) else ()
    moved = True
    while moved:  # a widened edge may land inside another (overlapping) span
        moved = False
        for s, e in spans:
            if s < a < e:
                a, moved = s, True
            if s < b < e:
                b, moved = e, True
    return a, b


def _no_dup_keys(pairs):
    keys = [k for k, _ in pairs]
    if len(set(keys)) != len(keys):
        raise ValueError("duplicate JSON object key")
    return None


def _is_json_row(content: str) -> bool:
    """True when ``mask_text`` takes the structural JSON path for this row (same test as the redactor's)."""
    if content.lstrip()[:1] not in ("{", "["):
        return False
    try:
        json.loads(content, object_pairs_hook=_no_dup_keys, parse_float=str, parse_int=str)
    except (ValueError, RecursionError):
        return False
    return True


def _text_pieces(content: str, lo: int, hi: int, start: int, end: int, margin: int, encode=None):
    """The masked text region around ``[start, end)``, inside ``[lo, hi)``: ``[(a, b, masked)]`` or ``[]``."""
    from agent.redact import redact_sensitive_text

    a, b = _region(content, lo, hi, start, end, margin, encode is not None)
    src = content[a:b] if encode is None else json.loads('"' + content[a:b] + '"')
    if _quote_rewrite(src):  # a region start can let an anchored assignment pass match where the whole row's does not
        a, b = lo, hi
        src = content[a:b] if encode is None else json.loads('"' + content[a:b] + '"')
        masked = mask_text(src)
        return [] if masked == src else [(a, b, masked if encode is None else encode(masked)[1:-1])]
    masked = redact_sensitive_text(src, force=True)
    if masked == src:
        return []
    return [(a, b, masked if encode is None else encode(masked)[1:-1])]


def _json_pieces(content: str, start: int, end: int, margin: int) -> list[tuple[int, int, str]]:
    """Masked string tokens of a JSON row that overlap ``[start, end)``, each masked as the whole-row pass does."""
    from agent.redact import _ENV_LOOKUP_VALUE_RE, _JSON_KEY_FULL_RE, _mask_token, redact_sensitive_json
    from agent.redact import redact_sensitive_text

    ascii_only = content.isascii()

    def encode(value: str) -> str:
        return json.dumps(value, ensure_ascii=ascii_only)

    pieces: list[tuple[int, int, str]] = []
    prev = None
    for m in _JSON_STR_RE.finditer(content):
        if m.end() <= start:
            prev = m
            continue
        if m.start() >= end:
            break
        tok_s, tok_e = m.span()
        raw = m.group(0)
        value = json.loads(raw)
        parent = None
        if prev is not None and _JSON_COLON_RE.fullmatch(content, prev.end(), tok_s):
            parent = json.loads(prev.group(0))
        prev = m
        if _JSON_KEY_COLON_RE.match(content, tok_e):  # an object key
            masked = redact_sensitive_text(value, force=True)
        elif (parent is not None and value and _JSON_KEY_FULL_RE.fullmatch(parent)
              and not _ENV_LOOKUP_VALUE_RE.match(value)):
            masked = _mask_token(value)  # redact_sensitive_json's key rule: the value under such a key, whole
        elif (len(raw) > 2 * margin + (end - start) and value.lstrip()[:1] not in ("{", "[")
              and _PEM_ANCHOR not in value and not _long_quoted_field(value, margin) and not _quote_rewrite(value)):
            pieces.extend(_text_pieces(content, tok_s + 1, tok_e - 1, start, end, margin, encode))
            continue
        else:
            masked = redact_sensitive_json(value, json_strings=True, force=True)
        if masked != value:
            pieces.append((tok_s, tok_e, encode(masked)))
    return pieces


def _clip(segs: list[Segment], start: int, end: int) -> list[Segment]:
    """Segments over ``[start, end)``; a masked span that crosses an edge is kept whole."""
    out: list[Segment] = []
    for seg in segs:
        if seg.text is None:
            s, e = max(seg.src_start, start), min(seg.src_end, end)
            if s < e:
                out.append(Segment(s, e, None))
        elif (seg.src_start < end and seg.src_end > start) or (
                seg.src_start == seg.src_end and start <= seg.src_start <= end):
            out.append(seg)
    return out


def masked_segments(content: str, start: int = 0, end: int | None = None) -> tuple[Segment, ...] | None:
    """Align the masked row to ``content`` over at least ``[start, end)``; None when nothing there is masked.

    Default: the whole row. With a range, only a region around it is masked (see REGION_MARGIN) and the segments
    cover ``[start, end)``, widened to whole masked spans at either edge.

    Not cached: the mask depends on the profile's registered secrets, which change at runtime (Prism 11512670fbcc).
    """
    n = len(content)
    start = min(max(0, start), n)
    end = n if end is None else min(max(start, end), n)
    margin = _margin()
    if (start - margin <= 0 and end + margin >= n) or _PEM_ANCHOR in content:
        pieces = [(0, n, mask_text(content))]
    elif _is_json_row(content):
        pieces = _json_pieces(content, start, end, margin)
    elif _long_quoted_field(content, margin) or _quote_rewrite(content):
        pieces = [(0, n, mask_text(content))]
    else:
        a, b = _region(content, 0, n, start, end, margin)
        if a == 0 and b == n:
            pieces = [(0, n, mask_text(content))]
        else:
            pieces = _text_pieces(content, 0, n, start, end, margin)
    pieces = [p for p in pieces if p[2] != content[p[0]:p[1]]]
    if not pieces:
        return None
    lo, hi = min(start, pieces[0][0]), max(end, pieces[-1][1])
    segs: list[Segment] = []
    pos = lo
    for a, b, masked in pieces:
        if a > pos:
            segs.append(Segment(pos, a, None))
        segs.extend(_piece_segments(content, a, b, masked))
        pos = b
    if pos < hi:
        segs.append(Segment(pos, hi, None))
    if lo < start or hi > end:
        segs = _clip(segs, start, end)
    if not any(seg.text is not None for seg in segs):
        return None
    return tuple(segs)


class MaskedPage(NamedTuple):
    start: int  # source offset of the page (snapped back to a masked span's start when it fell inside one)
    end: int  # source offset just past the page
    text: str  # the page, masked
    masked_spans: int


def masked_page(
    content: str,
    segments: tuple[Segment, ...],
    offset: int,
    keep: Callable[[str], int] | None = None,
) -> MaskedPage:
    """Cut a page out of the masked row, in source coordinates.

    ``keep(view)`` returns how many leading chars of the masked view from the page start fit the budget (None: all).
    """
    offset = min(max(0, offset), len(content))
    for seg in segments:  # snap a start that falls inside a masked span back to its start
        if seg.text is not None and seg.src_start < offset < seg.src_end:
            offset = seg.src_start
            break
    pieces: list[tuple[int, int, str, bool]] = []
    for seg in segments:
        if seg.src_end < offset or (seg.src_end == offset and seg.src_start != seg.src_end):
            continue
        if seg.text is None:
            start = max(seg.src_start, offset)
            if start < seg.src_end:
                pieces.append((start, seg.src_end, content[start:seg.src_end], False))
        elif seg.src_start >= offset:
            pieces.append((seg.src_start, seg.src_end, seg.text, True))
    view = "".join(p[2] for p in pieces)
    budget = len(view) if keep is None else max(0, keep(view))
    out: list[str] = []
    used = 0
    end = offset
    spans = 0
    for src_s, src_e, txt, atomic in pieces:
        room = budget - used
        if atomic:
            if len(txt) > room and end > offset:
                break
            out.append(txt)
            used += len(txt)
            end = src_e
            spans += 1
            if len(txt) > room and end > offset:
                break  # took one span whole so the page always consumes source
            continue  # an insert-only span (src_start == src_end) never ends a page on its own
        if room <= 0:
            if end == offset:
                out.append(txt[:1])  # always make progress, as the plain slicer does
                end = src_s + 1
            break
        take = min(room, len(txt))
        out.append(txt[:take])
        used += take
        end = src_s + take
        if take < len(txt):
            break
    return MaskedPage(offset, end, "".join(out), spans)


def region_page(content: str, offset: int, keep: Callable[[str], int] | None, span: int) -> MaskedPage | None:
    """``masked_page`` from ``offset``, masked over a region around the page instead of the whole row (t_f1a0f66e).

    ``span``: source chars the page is expected to cover (the plain cut's length). None when nothing in the region
    is masked: the caller's plain cut of at most ``span`` chars from ``offset`` is then the masked cut. A page that
    reaches the end of the masked region (masks shortened the text, so the budget takes more source) is redone
    over a larger region, so the page is the one the whole-row mask gives.
    """
    n = len(content)
    offset = min(max(0, offset), n)
    span = max(1, span)
    end = min(n, offset + span)
    segments = masked_segments(content, offset, end)
    if segments is None:
        return None
    while True:
        page = masked_page(content, segments, offset, keep)
        covered = segments[-1].src_end
        if page.end < covered or covered >= n:
            return page
        end = min(n, covered + max(span, covered - offset))
        segments = masked_segments(content, offset, end) or (Segment(offset, end, None),)


def masked_window(content: str, start: int, chars: int) -> MaskedPage | None:
    """``chars`` chars of ``content`` from ``start``, keys masked before the cut; None when the region around the
    window has nothing to mask.

    The cut never lands inside a masked span (``masked_page``), so a window edge cannot leave a key fragment that is
    too short for the dispatcher's patterns.
    """
    return region_page(content, start, lambda _view: chars, chars)


def masked_head(content: str, chars: int) -> str:
    """``content[:chars]`` with keys masked before the cut. Masks only when the cut removes something."""
    if chars <= 0:
        return ""
    if len(content) <= chars:
        return content
    page = masked_window(content, 0, chars)
    return content[:chars] if page is None else page.text
