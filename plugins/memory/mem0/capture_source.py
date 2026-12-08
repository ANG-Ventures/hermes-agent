"""Source turn for auto-captured facts (mem0.json `capture_source`, default off).

The capture gate drops identifiers (PR numbers, SHAs, job ids) from the facts it keeps. The raw turn
lived only in each host's local capture queue, so recall could not reach it. With `write` on, the
drain stores a size-capped copy of the turn on every fact it adds, as metadata `source_text` next
to `capture_idem` (the mem0 server deep-copies add metadata onto each extracted fact). The text is
therefore server-side, readable from any host, and lives and dies with its fact.

Secrets are handled by a gate, not by redaction: sync_turn runs the secret detectors over the
ORIGINAL user text, the original assistant text and their concatenation, before any truncation. Any
hit and the turn stores no source at all (the fact itself is written exactly as without the switch).
A clean turn is stored verbatim, then truncated. The decision is stamped on the queue row, so the
profile that produced the turn decides, not the profile that happens to drain the shared queue.

With `recall` on, prefetch and mem0_search attach an excerpt of that text to each auto fact, the
window covering the most query terms, under one character budget per query (Hindsight
`include_chunks` + `max_chunk_tokens`: relevance order, one copy per source, the last one truncated,
then stop).

Both halves are off by default, so a deploy with no config change writes and renders exactly what it
did before.
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional

try:
    from . import capture_scrub
except ImportError:  # flat import (tests run with PYTHONPATH=<dir>)
    import capture_scrub  # type: ignore

SOURCE_KEY = "source_text"
# queue-row payload key: True = clean turn, store its source; SECRET = a detector hit, store none
PAYLOAD_KEY = "capture_source"
SECRET = "secret"

# stored copy: characters of turn text (head and tail kept), and the JSON-encoded byte size of that
# text. The server refuses metadata over MEM0_MAX_METADATA_BYTES (64 KiB) with a 413, which the
# drain dead-letters, so the byte cap keeps the source from ever costing its capture.
MAX_CHARS = 6000
MAX_JSON_BYTES = 24000
# recall: total excerpt characters per query, and at most this many per fact
RECALL_BUDGET_CHARS = 2400
EXCERPT_CHARS = 800

_ELLIPSIS = "…"
# any private-key armour line, BEGIN or END (capture_scrub only knows some BEGIN spellings)
_PEM = re.compile(r"-----(?:BEGIN|END) [A-Z0-9 ]*PRIVATE KEY-----")
_STOP = frozenset(
    "the and for are was were what which who whom whose when where why how did does done has have had "
    "that this with from into about our your you his her its their they them there then than not but "
    "can could would should will shall may might must any all some one ace".split()
)
_TERM_RE = re.compile(r"[a-z0-9][a-z0-9._#/-]*[a-z0-9]|[0-9]")


def _hit(text: str) -> bool:
    return bool(text) and (bool(capture_scrub.scan(text)) or bool(_PEM.search(text)))


def has_secret(user: str, assistant: str) -> bool:
    """True when any secret detector matches the user text, the assistant text, or the two joined
    (a pattern can span the seam). Run on the ORIGINAL texts, before any truncation."""
    user, assistant = user or "", assistant or ""
    return _hit(user) or _hit(assistant) or _hit(f"{user}\n{assistant}")


def _cap(text: str, max_chars: int) -> str:
    """Keep the head and the tail (a reply's outcome line, "merged as <sha>", sits at its end)."""
    if len(text) <= max_chars:
        return text
    keep = max(0, max_chars - len(_ELLIPSIS))
    head = (keep * 3) // 5
    return text[:head] + _ELLIPSIS + text[len(text) - (keep - head):]


def build_source(user: str, assistant: str) -> Optional[str]:
    """The text stored as metadata `source_text` for one turn the gate passed (verbatim, then
    capped), or None when there is nothing to store. The user side is kept whole when it fits in
    half the cap."""
    user, assistant = (user or "").strip(), (assistant or "").strip()
    if not user and not assistant:
        return None
    u_part = f"user: {user}" if user else ""
    a_part = f"assistant: {assistant}" if assistant else ""
    if u_part and a_part:
        u_part = _cap(u_part, max(MAX_CHARS // 2, MAX_CHARS - len(a_part) - 1))
        a_part = _cap(a_part, max(0, MAX_CHARS - len(u_part) - 1))
        text = f"{u_part}\n{a_part}" if a_part else u_part
    else:
        text = _cap(u_part or a_part, MAX_CHARS)
    limit = MAX_CHARS
    while len(json.dumps(text).encode("utf-8")) > MAX_JSON_BYTES and limit > 64:
        limit //= 2
        text = _cap(text, limit)
    if len(json.dumps(text).encode("utf-8")) > MAX_JSON_BYTES:
        return None
    return text


def _terms(query: str) -> List[str]:
    seen: List[str] = []
    for t in _TERM_RE.findall((query or "").lower()):
        t = t.strip("._#/-")
        if not t or t in _STOP or (len(t) < 3 and not t.isdigit()):
            continue
        if t not in seen:
            seen.append(t)
    return seen[:24]


def _term_re(t: str):
    # identifier boundaries: "73" must not match inside "736" or "pr73x"
    return re.compile(r"(?<![a-z0-9])" + re.escape(t) + r"(?![a-z0-9])")


def excerpt(text: str, query: str, width: int) -> str:
    """At most `width` characters of `text`: the window covering the most distinct query terms
    (ties: the earliest), or the head when no term occurs. Cut points carry an ellipsis."""
    if len(text) <= width:
        return text
    low = text.lower()
    spans = []  # (start, end, term index), every match of every term
    for ti, t in enumerate(_terms(query)):
        for n, m in enumerate(_term_re(t).finditer(low)):
            if n >= 100:
                break
            spans.append((m.start(), m.end(), ti))
    spans.sort()
    # sliding window over the match spans: the run of matches that fits in width - 2 (room for both
    # ellipses) with the most distinct terms
    fit = max(1, width - 2)
    best = (0, 0, 0)  # (distinct terms, span start, span end)
    counts: Dict[int, int] = {}
    j = 0
    for i, (s, _e, ti) in enumerate(spans):
        j = max(j, i)
        while j < len(spans) and spans[j][1] - s <= fit:
            counts[spans[j][2]] = counts.get(spans[j][2], 0) + 1
            j += 1
        if j == i:  # this match alone is wider than the excerpt
            continue
        if len(counts) > best[0]:
            best = (len(counts), s, max(e for _s, e, _t in spans[i:j]))
        counts[ti] -= 1
        if not counts[ti]:
            del counts[ti]
    start = 0
    if best[0]:
        slack = width - (best[2] - best[1])
        start = min(max(0, best[1] - slack // 3), len(text) - width)
    end = start + width
    body = text[start:end]
    if start > 0:
        body = _ELLIPSIS + body[1:]
    if end < len(text):
        body = body[:-1] + _ELLIPSIS
    return body


def attach(results: List[Dict[str, Any]], query: str) -> Dict[int, str]:
    """{index in results: excerpt} for the auto facts that carry a source, in result order, one per
    source (facts from the same turn share it; the first, best-ranked one shows it), under the
    per-query character budget. The fact that would overflow it gets the remainder; then stop."""
    out: Dict[int, str] = {}
    remaining = RECALL_BUDGET_CHARS
    seen = set()
    for i, r in enumerate(results):
        if remaining <= 0:
            break
        md = r.get("metadata")
        if not isinstance(md, dict) or md.get("write_kind") != "auto":
            continue
        src = md.get(SOURCE_KEY)
        if not isinstance(src, str) or not src.strip():
            continue
        key = md.get("capture_idem") or src
        if key in seen:
            continue
        seen.add(key)
        out[i] = excerpt(src, query, min(EXCERPT_CHARS, remaining))
        remaining -= len(out[i])
    return out
