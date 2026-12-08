"""Mask credential shapes in one stored row BEFORE an LCM tool cuts it into a page (t_66d769d6).

The dispatcher (``LCMEngine.handle_tool_call``) masks every tool result, but a page cut out of a row first can start
or end inside a key: ``lcm_expand(content_offset=4)`` on ``ghp_<body>`` dropped the prefix and the body no longer
matched any pattern (Prism 0861ca4655b8). So a cut row is masked whole first, with the same redactor the dispatcher
uses, and the page is cut from the masked row.

Offsets stay in SOURCE coordinates (indexes into the stored row), so ``next_content_offset`` and ``exact_ref`` keep
meaning what they meant: the masked row is aligned to the stored row as a list of segments, plain segments map 1:1
and a masked span is atomic. A page never starts or ends inside a masked span: a start inside one snaps back to the
span start, and an end inside one stops before it (or takes it whole when the page would otherwise be empty).
"""
from __future__ import annotations

import logging
import re
from typing import Callable, NamedTuple

from agent import redact as _redact
from agent.redact import redact_sensitive_json, redact_sensitive_text

logger = logging.getLogger(__name__)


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


def masked_segments(content: str, mask: Callable[[str], str] | None = None) -> tuple[Segment, ...] | None:
    """Align ``mask(content)`` (default ``mask_text``) to ``content``; None when nothing in the row is masked.

    Not cached: the mask depends on the profile's registered secrets, which change at runtime (Prism 11512670fbcc).
    """
    masked = (mask or mask_text)(content)
    if masked == content:
        return None
    p = _common_prefix_len(content, masked)
    s = _common_suffix_len(content, masked, min(len(content), len(masked)) - p)
    # Widen to whole tokens, so a masked key is one span even where the mask keeps its first / last chars.
    while p and not _DELIM_RE.match(content[p - 1]):
        p -= 1
    while s and not _DELIM_RE.match(content[len(content) - s]):
        s -= 1
    src_mid, dst_mid = content[p:len(content) - s], masked[p:len(masked) - s]
    a, a_at = _tokens(src_mid, p)
    b, b_at = _tokens(dst_mid, p)
    segs: list[Segment] = []
    if p:
        segs.append(Segment(0, p, None))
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
        segs.append(Segment(len(content) - s, len(content), None))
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


def masked_window(content: str, start: int, chars: int) -> MaskedPage | None:
    """``chars`` chars of ``content`` from ``start``, keys masked before the cut; None when the row has nothing to mask.

    The cut never lands inside a masked span (``masked_page``), so a window edge cannot leave a key fragment that is
    too short for the dispatcher's patterns.
    """
    segments = masked_segments(content)
    if segments is None:
        return None
    return masked_page(content, segments, start, lambda _view: chars)


def masked_head(content: str, chars: int) -> str:
    """``content[:chars]`` with keys masked before the cut. Masks only when the cut removes something."""
    if chars <= 0:
        return ""
    if len(content) <= chars:
        return content
    page = masked_window(content, 0, chars)
    return content[:chars] if page is None else page.text


# What the redactor writes where it masked something. A span whose replacement adds none of these is a formatting
# difference from re-encoding a JSON leaf (``\/`` -> ``/``, spacing), not a mask: the stored text keeps the source.
# ``redacted`` also covers the ASCII-escaped label (``\\u00abredacted:ghp_\\u2026\\u00bb``) of an ensure_ascii JSON row.
_MASK_MARKS = ("redacted", "REDACTED", "***", "...", "…", "\\u2026")


def fixed_width_mask(token: str) -> str:
    """The redactor's non-reusable label (``«redacted:ghp_…»``), padded with ``*`` to ``len(token)``.

    Same as scripts/lcm_scrub_stored_keys.fixed_width_mask: same length keeps every offset into the row valid. A token
    shorter than the label becomes all ``*``.
    """
    label = _redact._mask_token_nonreusable(token)
    return label.ljust(len(token), "*") if len(label) <= len(token) else "*" * len(token)


def _span_cut(src: str, repl: str, after_escape: bool) -> int:
    """Where the secret starts in one masked span. Text the mask kept before it stays (an assignment name like
    ``api_key=``, the letter of a JSON escape like the ``n`` of ``\\n``); the rest becomes the fixed-width label,
    never the head/tail chars the display mask keeps."""
    p = _common_prefix_len(src, repl)
    gates = _redact._PREFIX_SUBSTRINGS
    cut = next((i for i in range(p + 1) if src.startswith(gates, i)), None)
    if cut is None:
        cut = src.rfind("=", 0, p) + 1
        if not cut and after_escape:
            cut = _escape_len(src, p)
    return cut


_UNICODE_ESCAPE_RE = re.compile(r"u[0-9a-fA-F]{4}")


def _escape_len(src: str, p: int) -> int:
    """Length of the escape tail (``n`` of ``\\n``, ``u00e9`` of ``\\u00e9``) a span opens with, when the mask kept it."""
    if src[:1] in "nrtbf" and p >= 1:
        return 1
    if _UNICODE_ESCAPE_RE.match(src) and p >= 5:
        return 5
    return 0


def _after_escape(text: str, at: int) -> bool:
    """True when ``text[at]`` is the letter of a backslash escape (an odd run of backslashes before it)."""
    run = 0
    while at - run - 1 >= 0 and text[at - run - 1] == "\\":
        run += 1
    return run % 2 == 1


_UNICODE_ESCAPE_ANY_RE = re.compile(r"\\u([0-9a-fA-F]{4})")


def _format_norm(text: str) -> str:
    """``text`` without the differences re-encoding a JSON leaf makes: whitespace, ``\\/``, ``\\uXXXX``."""
    text = _UNICODE_ESCAPE_ANY_RE.sub(lambda m: chr(int(m.group(1), 16)), text.replace("\\/", "/"))
    return "".join(text.split())


def _is_mask_span(src: str, repl: str) -> bool:
    """A span the redactor masked: its replacement carries a mask mark and differs from the source beyond the
    formatting re-encoding changes. Not a mark count: a password that already holds ``...`` keeps one ``...`` in
    its display mask (Prism 8be6638f7ae2)."""
    return any(m in repl for m in _MASK_MARKS) and _format_norm(src) != _format_norm(repl)


# Structure the write never overwrites inside a masked span: JSON punctuation and quotes. A span can hold a
# re-encoding change next to the secret (``"k" : "v"`` read back as ``"k": "v"``); overwriting the whole span would
# erase the colon or the value's opening quote and store broken JSON (Prism 5f7c896d2e41, b4daebf9317a).
# A backslash escape stays with the run it sits in, so ``\\"`` is never split.
_SECRET_RUN_RE = re.compile(r"(?:\\.|[^\"',:{}\[\]\\])+", re.S)


def _mask_runs(text: str, row: str = "", at: int = 0) -> str:
    """Each run between structural chars masked as a same-length label; the structure and a run's edge whitespace
    stay at their offsets. ``row[:at]`` is the row text ahead of ``text`` (tells whether it starts inside a string)."""

    def repl(m: re.Match[str]) -> str:
        run = m.group(0)
        body = run.strip()
        if not body:
            return run
        lead = len(run) - len(run.lstrip())
        return run[:lead] + fixed_width_mask(body) + run[lead + len(body):]

    masked = _SECRET_RUN_RE.sub(repl, text)
    if masked != text:
        return masked
    # A secret made only of JSON punctuation has no run to mask (Prism 5f7c896d2e41, round 2): mask it, but when the
    # span holds a quote mask only what sits inside a string, so a key/value colon between strings stays (round 3).
    units = _UNIT_RE.findall(text)
    if '"' not in units:
        return _PUNCT_SECRET_RE.sub(lambda m: fixed_width_mask(m.group(0)), text)
    inside = len(_UNESCAPED_QUOTE_RE.findall(row, 0, at)) % 2 == 1
    out: list[str] = []
    run: list[str] = []
    for u in units:
        if u == '"' or not inside or u.isspace():
            if run:
                out.append(fixed_width_mask("".join(run)))
                run = []
            out.append(u)
            if u == '"':
                inside = not inside
        else:
            run.append(u)
    if run:
        out.append(fixed_width_mask("".join(run)))
    return "".join(out)


_PUNCT_SECRET_RE = re.compile(r"(?:\\.|[^\"\s\\])+", re.S)
_UNIT_RE = re.compile(r"\\.|.", re.S)
_UNESCAPED_QUOTE_RE = re.compile(r'(?<!\\)(?:\\\\)*"')


# A label mask_for_storage (or the scrub script) already wrote: kept as is, so masking a stored row again is a no-op
# (reconcile compares a stored row with the same message replayed raw, both masked).
# The opt-in LCM catalog's placeholder (lcm.sensitive_patterns_enabled) counts as a label too: kept, never re-masked.
# Only its exact shape (ingest_protection._sensitive_placeholder); any other text in brackets is scanned like the
# rest of the row (Prism 111500734576).
_LABEL = (
    r"(?:«redacted(?::[^«»\s]{1,40}…|-secret|-vault-secret)»"
    r"|\[LCM sensitive redaction: name=[A-Za-z0-9_.:/?-]{1,120}; chars=\d{1,12}; bytes=\d{1,12}"
    r"(?:; sha256=[0-9a-f]{16})?\])"
)
_STORED_LABEL_RE = re.compile(_LABEL + r"\**")
# Past the kept text a stored span holds labels, ``*`` padding and the structure ``_mask_runs`` left in place
# (``***,***}``). Without the structure chars a second pass re-masked that structure, so mask(mask(x)) != mask(x)
# on real rows (independent read of PR 781: 5 of 3,000 Studio rows).
_STORED_KEEP_RE = re.compile(r"(?:" + _LABEL + r"|[*\"',:{}\[\]\s])*")


def _already_masked(rest: str) -> bool:
    """``rest`` (a span past its kept text) is what a mask wrote: labels, padding, structure, and some mask."""
    return not rest or (("*" in rest or "«redacted" in rest or "[LCM sensitive" in rest)
                        and _STORED_KEEP_RE.fullmatch(rest) is not None)


_MASK_PASSES = 4


def mask_for_storage(text: str, mask: Callable[[str], str] | None = None) -> str:
    """``text`` with every span the read-path masker (``mask_text``) masks replaced by a same-length label (t_1481197e).

    Used at ingest so keys are not saved; the result is as long as ``text`` and every unmasked char sits at its
    source offset. Idempotent: mask_for_storage(mask_for_storage(x)) == mask_for_storage(x). A label already in
    ``text`` is hidden from the masker (as ``*``) and kept, and a row the pass changed is passed again until it holds
    still: the masker can see more of a value once part of it is masked (punctuation-heavy passwords). A row with
    nothing to mask costs one pass.
    """
    if not isinstance(text, str) or not text:
        return text
    out = _mask_once(text, mask)
    prev = text
    for _ in range(_MASK_PASSES - 1):
        if out == prev:
            break
        prev, out = out, _mask_once(out, mask)
    return out


def _mask_once(text: str, mask: Callable[[str], str] | None) -> str:
    work = (
        _STORED_LABEL_RE.sub(lambda m: "*" * len(m.group(0)), text)
        if "«redacted" in text or "[LCM sensitive redaction:" in text
        else text
    )
    segments = masked_segments(work, mask)
    if segments is None:
        return _prefix_pass(text) if _redact._has_known_prefix_substring(text) else text
    out: list[str] = []
    for seg in segments:
        src = work[seg.src_start:seg.src_end]
        orig = text[seg.src_start:seg.src_end]
        if seg.text is None or not src or not _is_mask_span(src, seg.text):
            out.append(orig)
            continue
        cut = _span_cut(src, seg.text, _after_escape(work, seg.src_start))
        if _already_masked(orig[cut:]):
            out.append(orig)  # nothing but labels (or padding) past the kept text: already masked
        else:
            out.append(orig[:cut] + _mask_runs(orig[cut:], text, seg.src_start + cut))
    stored = "".join(out)
    # Safety net: the alignment can resync on a repeated run of tokens and leave a masked key outside every span
    # (a Studio tool_calls row of escaped test fixtures, t_1481197e). The redactor's own prefix patterns catch any
    # vendor-prefixed key left, also right after a JSON escape.
    return _prefix_pass(stored) if _redact._has_known_prefix_substring(stored) else stored


def _plain_text_mask(text: str) -> str:
    return redact_sensitive_text(text, force=True)


_LOOKBEHIND = "(?<![A-Za-z0-9_-])"
_ESCAPED_PREFIX_RX: dict[str, re.Pattern[str]] = {}


def _prefix_pass(text: str) -> str:
    """agent.redact's prefix patterns (plugin ones included), also right after a real JSON escape (``\\n<key>``), as
    same-length labels. A net after the alignment, and the last resort when both maskers fail; the plain text pass
    cannot see a key whose look-behind is an escape letter."""
    pattern = _redact._PREFIX_RE.pattern
    rx = _ESCAPED_PREFIX_RX.get(pattern)
    if rx is None:
        body = pattern[len(_LOOKBEHIND):] if pattern.startswith(_LOOKBEHIND) else pattern
        rx = re.compile(r"(?:(?<![A-Za-z0-9_-])|(?<=\\[nrt\"\\/]))" + body)
        _ESCAPED_PREFIX_RX.clear()
        _ESCAPED_PREFIX_RX[pattern] = rx

    def repl(m: re.Match[str]) -> str:
        at = m.start(1)
        if at and text[at - 1] in "nrt" and not _after_escape(text, at - 1):
            return m.group(0)  # a plain letter n/r/t, not an escape: the key-boundary rule applies
        return fixed_width_mask(m.group(1))

    return rx.sub(repl, text)


def mask_for_storage_safe(text: str) -> str:
    """``mask_for_storage`` that never raises: on a masker error the plain text pass (no JSON decode; the
    escape-aware prefix pass still runs after it) masks the row; if that fails too, the prefix pass alone does.
    Ingest stores the row either way."""
    try:
        return mask_for_storage(text)
    except Exception:
        logger.warning("LCM ingest mask failed; using the plain text pass", exc_info=True)
    try:
        return mask_for_storage(text, _plain_text_mask)
    except Exception:
        logger.warning("LCM ingest plain text mask failed; using the prefix patterns", exc_info=True)
    return _prefix_pass(text)
