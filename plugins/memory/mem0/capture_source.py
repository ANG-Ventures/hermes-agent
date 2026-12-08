"""Source turn for auto-captured facts (mem0.json `capture_source`, default off).

The capture gate drops identifiers (PR numbers, SHAs, job ids) from the facts it keeps. The raw turn
lived only in each host's local capture queue, so recall could not reach it. With `write` on, the
drain stores a scrubbed, size-capped copy of the turn on every fact it adds, as metadata
`source_text` next to `capture_idem` (the mem0 server deep-copies add metadata onto each extracted
fact). The text is therefore server-side, readable from any host, and lives and dies with its fact.
With `recall` on, prefetch and mem0_search attach an excerpt of that text to each auto fact,
centred on the query's terms, under one character budget per query (Hindsight `include_chunks` +
`max_chunk_tokens`: relevance order, one copy per source, the last one truncated, then stop).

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

DEFAULTS: Dict[str, Any] = {
    "write": False,
    "recall": False,
    # stored copy: characters of turn text, and the JSON-encoded byte size of that text. The
    # server refuses metadata over MEM0_MAX_METADATA_BYTES (64 KiB) with a 413, which the drain
    # dead-letters, so the byte cap keeps a non-ASCII turn from costing its whole capture.
    "max_chars": 6000,
    "max_json_bytes": 24000,
    # recall: total excerpt characters per query, and at most this many per fact
    "recall_budget_chars": 2400,
    "excerpt_chars": 800,
}

_ELLIPSIS = "…"
_STOP = frozenset(
    "the and for are was were what which who whom whose when where why how did does done has have had "
    "that this with from into about our your you his her its their they them there then than not but "
    "can could would should will shall may might must any all some one ace".split()
)
_TERM_RE = re.compile(r"[a-z0-9][a-z0-9._#/-]*[a-z0-9]|[0-9]")


def resolve(raw: Any) -> Dict[str, Any]:
    """mem0.json `capture_source` -> settings. `true` turns both halves on; a dict sets keys;
    anything else (absent, false, garbage) is all-off. Never raises."""
    out = dict(DEFAULTS)
    if raw is True or (isinstance(raw, str) and raw.strip().lower() in ("1", "true", "yes", "on")):
        out["write"] = out["recall"] = True
        return out
    if not isinstance(raw, dict):
        return out
    for k in ("write", "recall"):
        v = raw.get(k, False)
        out[k] = v is True or (isinstance(v, str) and v.strip().lower() in ("1", "true", "yes", "on"))
    for k in ("max_chars", "max_json_bytes", "recall_budget_chars", "excerpt_chars"):
        try:
            v = int(raw.get(k, DEFAULTS[k]))
            if v > 0:
                out[k] = v
        except (TypeError, ValueError):
            pass
    return out


def _scrub(text: str) -> Optional[str]:
    """Replace every line that trips capture_scrub with a marker naming the pattern. The scan is the
    one the drain runs on facts (no entropy check: bare SHAs are what we are keeping). If the
    redacted text as a whole still trips it (a pattern spanning lines), store nothing."""
    out = []
    for line in text.split("\n"):
        hits = capture_scrub.scan(line)
        out.append(f"[redacted: {','.join(sorted(set(hits)))}]" if hits else line)
    res = "\n".join(out)
    if capture_scrub.scan(res):
        return None
    return res


def _cap(text: str, max_chars: int) -> str:
    """Keep the head and the tail (a reply's outcome line, "merged as <sha>", sits at its end)."""
    if len(text) <= max_chars:
        return text
    keep = max(0, max_chars - len(_ELLIPSIS))
    head = (keep * 3) // 5
    return text[:head] + _ELLIPSIS + text[len(text) - (keep - head):]


def build_source(user: str, assistant: str, *, max_chars: int, max_json_bytes: int) -> Optional[str]:
    """The text stored as metadata `source_text` for one captured turn, or None (nothing to store,
    or the scrub refused it). The user side is kept whole when it fits in half the cap."""
    user = (user or "").strip()
    assistant = (assistant or "").strip()
    if not user and not assistant:
        return None
    u_part = f"user: {user}" if user else ""
    a_part = f"assistant: {assistant}" if assistant else ""
    if u_part and a_part:
        u_cap = max(max_chars // 2, max_chars - len(a_part) - 1)
        u_part = _cap(u_part, u_cap)
        a_part = _cap(a_part, max(0, max_chars - len(u_part) - 1))
        text = f"{u_part}\n{a_part}" if a_part else u_part
    else:
        text = _cap(u_part or a_part, max_chars)
    text = _scrub(text)
    if not text:
        return None
    limit = max_chars
    while len(json.dumps(text).encode("utf-8")) > max_json_bytes and limit > 64:
        limit //= 2
        text = _cap(text, limit)
    if len(json.dumps(text).encode("utf-8")) > max_json_bytes:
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


def excerpt(text: str, query: str, width: int) -> str:
    """At most `width` characters of `text`: the window holding the most distinct query terms
    (ties: the earliest), or the head when no term occurs. Cut points carry an ellipsis."""
    if width <= 0:
        return ""
    if len(text) <= width:
        return text
    low = text.lower()
    terms = _terms(query)
    positions: List[int] = []
    for t in terms:
        start = 0
        while len(positions) < 400:
            p = low.find(t, start)
            if p < 0:
                break
            positions.append(p)
            start = p + 1
    best_start, best_score = 0, 0
    for p in sorted(set(positions)):
        s = min(max(0, p - width // 3), len(text) - width)
        window = low[s:s + width]
        score = sum(1 for t in terms if t in window)
        if score > best_score:
            best_start, best_score = s, score
    s, e = best_start, best_start + width
    body = text[s:e]
    if s > 0:
        body = _ELLIPSIS + body[1:]
    if e < len(text):
        body = body[:-1] + _ELLIPSIS
    return body


def attach(results: List[Dict[str, Any]], query: str, settings: Dict[str, Any]) -> Dict[int, str]:
    """{index in results: excerpt} for the auto facts that carry a source, in result order, one per
    source (facts from the same turn share it; the first, best-ranked one shows it), under the
    per-query character budget. The fact that would overflow it gets the remainder; then stop."""
    out: Dict[int, str] = {}
    remaining = int(settings.get("recall_budget_chars", DEFAULTS["recall_budget_chars"]))
    per = int(settings.get("excerpt_chars", DEFAULTS["excerpt_chars"]))
    seen = set()
    for i, r in enumerate(results or []):
        if remaining <= 0:
            break
        md = r.get("metadata") if isinstance(r, dict) else None
        if not isinstance(md, dict) or md.get("write_kind") != "auto":
            continue
        src = md.get(SOURCE_KEY)
        if not isinstance(src, str) or not src.strip():
            continue
        key = md.get("capture_idem") or src
        if key in seen:
            continue
        seen.add(key)
        ex = excerpt(src, query, min(per, remaining))
        if ex:
            out[i] = ex
            remaining -= len(ex)
    return out
