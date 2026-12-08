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


def masked_segments(content: str) -> tuple[Segment, ...] | None:
    """Align ``mask_text(content)`` to ``content``; None when nothing in the row is masked.

    Not cached: the mask depends on the profile's registered secrets, which change at runtime (Prism 11512670fbcc).
    """
    masked = mask_text(content)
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
