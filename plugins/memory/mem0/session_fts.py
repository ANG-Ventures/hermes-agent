"""Session-history full-text leg for mem0 recall (identifier-shaped queries only).

The capture gate keeps durable facts and deliberately drops work narration (PR numbers,
SHAs, card ids). The local session store (LCM, the SQLite database behind ``lcm_grep``)
keeps every message with an FTS5 index. When a recall query carries an identifier-shaped
token, this leg looks that token up in the session store and returns the surrounding
message windows, so recall can answer "what happened on PR 1320" without a second tool.

It is reachable ONLY through the ``mem0_search`` tool result (additive ``sessions`` key), which
the agent's tool-result masking covers; there is no automatic prefetch leg (operator ruling 2
on PR #738: prefetch injects into the model-bound user message outside that masking).

Design (DESIGN.md on card t_1d8d5081):
- gate: the plugin's own exact-token detector (``Mem0MemoryProvider._EXACT_TOKEN_RE``)
  plus PR/issue numbers, ``owner/repo#N``, card ids and 7-char short SHAs, which it does
  not match;
- query: quoted FTS5 phrases OR-joined (vault-memory ``fts_query``); hex ids as prefix
  queries so a short SHA finds the full one; ``owner/repo#N`` needs both repo and number;
- candidates newest-first (Honcho ``grep_messages`` orders by created_at desc; FTS5
  ``ORDER BY rowid DESC`` streams, ``ORDER BY rank`` scores every match: 1 ms vs
  100-230 ms on the Studio's 3.6M-message store), re-ranked by how many distinct
  identifiers a message carries, matched on identifier boundaries (SHAs as prefixes);
- user/assistant rows only, and rows that are themselves recall blocks are skipped
  (Letta ``conversation_search`` drops tool rows and its own search calls);
- each hit widened by neighbouring messages, overlapping windows in one session merged
  (Honcho ``_build_merged_snippets``), then cut to the best-matching character window
  (vault-memory ``best_window``) under a whole-block character budget;
- read-only connection, hard deadline through SQLite's progress handler, and any
  failure (no store, no FTS5, locked, deadline) returns [] so a turn never breaks.
"""

from __future__ import annotations

import logging
import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Pattern

logger = logging.getLogger(__name__)

# Loaded from the `mem0_session_fts` block of mem0.json. `enabled` defaults False:
# merging this changes nothing live.
SESSION_FTS_DEFAULTS: Dict[str, Any] = {
    "enabled": False,
    "db_path": "",                # "" -> the bound profile's <home>/lcm.db (see bound_db_path)
    "deadline_s": 1.0,            # whole leg, wall clock
    "max_hits": 4,                # merged windows returned
    "candidate_pool": 60,         # newest FTS matches considered before re-ranking
    "context_messages": 1,        # neighbouring user/assistant messages each side
    "window_chars": 1500,         # per merged window
    "char_budget": 6000,          # whole block
    "max_terms": 6,
}

# Rows that are themselves recall output must not be found again (recursion guard).
_RECALL_MARKERS = ("## Mem0 Memory", "## Local Docs (gbrain)")

# Identifier shapes the plugin's exact-token detector does not cover. A number counts only
# after PR/pull/issue or `#` and only with 3+ digits: "run 10 times", "build 2026 failed"
# and "#12" are ordinary numbers, not history lookups (operator ruling on PR #738).
_EXTRA_ID_RE = re.compile(
    r"(?<![\w.-])([a-z0-9][\w.-]*/[\w.-]+#\d{3,7})\b"                                # owner/repo#1320, kept whole
    r"|(?:\b(?:pr|prs|pull|issue|issues)\s*#?\s*|(?<!&)#)(\d{3,7})\b"               # PR 1320, #1320, repo#1320
    r"|\b(t_[0-9a-f]{8})\b"                                                          # kanban card id
    r"|\b((?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7})\b",                          # 7-char short SHA
    re.I,
)
# Matches of the shared detector that are not identifiers for a history lookup: calendar dates
# and clock times (gateway turns open with "[Mon 2026-12-07 15:02 ...]", which made 2,089 of
# the newest 4,000 user turns on the Studio "identifier-shaped") and plain hyphenated words
# ("end-to-end", "follow-up-card").
_NOT_AN_ID_RE = re.compile(
    r"^(?:\d{4}[-./]\d{1,2}[-./]\d{1,2}|\d{1,2}[:.]\d{2}(?:[:.]\d{2})?|[a-z]+(?:-[a-z]+)+)$", re.I)
_HEX_RE = re.compile(r"^[0-9a-f]{7,40}$", re.I)
_PORT_RE = re.compile(r"^port\s+(\d{2,5})$", re.I)
_QUALIFIED_RE = re.compile(r"^([\w.-]+/[\w.-]+)#(\d+)$")


def load_session_fts_config(raw: Optional[dict]) -> Dict[str, Any]:
    """Merge a `mem0_session_fts` block over the defaults. Missing block -> defaults (off)."""
    cfg = dict(SESSION_FTS_DEFAULTS)
    if isinstance(raw, dict):
        for k, v in raw.items():
            if k in cfg and v is not None:
                cfg[k] = v
    return cfg


def identifier_terms(query: str, exact_re: Pattern[str], max_terms: int = 6) -> List[str]:
    """Identifier-shaped tokens of `query`, in order, deduplicated case-insensitively.

    Empty list = not an identifier query, so the leg does not run."""
    if not query:
        return []
    found: List[tuple] = []
    for m in exact_re.finditer(query):
        tok = m.group(0)
        pm = _PORT_RE.match(tok)
        found.append((m.start(), pm.group(1) if pm else tok))
    for m in _EXTRA_ID_RE.finditer(query):
        tok = next(g for g in m.groups() if g)
        found.append((m.start(), tok))
    out: List[str] = []
    seen = set()
    for _, tok in sorted(found, key=lambda x: x[0]):
        tok = tok.strip().strip(".-_").replace('"', "")
        key = tok.lower()
        # exact-token dedupe only: "PR 1320 and PR 320" keeps both
        if len(tok) < 2 or key in seen or _NOT_AN_ID_RE.match(tok):
            continue
        seen.add(key)
        out.append(tok)
        if len(out) >= max(1, int(max_terms)):
            break
    return out


def fts_expression(terms: List[str]) -> str:
    """FTS5 MATCH text: quoted phrases OR-joined; hex ids as prefix queries; owner/repo#N
    as repo phrase AND number, so the repo is not dropped."""
    parts = []
    for t in terms:
        t = t.replace('"', "")
        if not t:
            continue
        q = _QUALIFIED_RE.match(t)
        if q:
            parts.append(f'("{q.group(1)}" AND "{q.group(2)}")')
        else:
            parts.append(f'"{t}"*' if _HEX_RE.match(t) else f'"{t}"')
    return " OR ".join(parts)


def bound_db_path(configured: str = "") -> Optional[Path]:
    """The LCM database of the profile bound to THIS call (no existence check).

    Resolution: the profile's own `db_path` (from its mem0.json) -> the bound profile's
    <home>/lcm.db. `$LCM_DATABASE_PATH` is the process (launch) profile's override, so it is
    honoured only when no profile scope is bound: the multiplex runtime binds a routed profile
    through a contextvar (set_hermes_home_override), not os.environ, and reading the env there
    would search the launch profile's archive from another profile (Prism 8527820b6717).
    Visibility: each profile's session store is its own file and the fleet is single-owner,
    so every row of the bound profile's store is the caller's own history; there is no
    per-user filter by design (Prism 3d65fd18a315)."""
    raw = (configured or "").strip()
    if raw:
        return Path(os.path.expanduser(raw))
    try:
        from hermes_constants import get_hermes_home, get_hermes_home_override
        if get_hermes_home_override() is None:
            env = (os.environ.get("LCM_DATABASE_PATH") or "").strip()
            if env:
                return Path(os.path.expanduser(env))
        return Path(get_hermes_home()) / "lcm.db"
    except Exception:
        return None


def resolve_db_path(configured: str = "") -> Optional[Path]:
    """bound_db_path() when that file exists, else None."""
    p = bound_db_path(configured)
    return p if p is not None and p.is_file() else None


def best_window(text: str, terms: List[str], size: int) -> str:
    """The `size`-char window of `text` holding the most term occurrences (vault-memory)."""
    size = max(80, int(size))
    if len(text) <= size:
        return text
    low = text.lower()
    lows = [t.lower() for t in terms if t]
    step = max(1, size // 4)
    best, best_score = 0, -1
    for start in range(0, max(1, len(text) - size + step), step):
        chunk = low[start:start + size]
        score = sum(chunk.count(t) for t in lows)
        if score > best_score:
            best, best_score = start, score
    return ("…" if best else "") + text[best:best + size] + ("…" if best + size < len(text) else "")


def _bounded(s: str, *, prefix: bool = False, repo: bool = False) -> Pattern[str]:
    edge = r"[\w-]" if repo else r"[0-9a-z]"
    return re.compile(rf"(?<!{edge})" + re.escape(s) + ("" if prefix else rf"(?!{edge})"), re.I)


def _term_patterns(terms: List[str]) -> List[List[Pattern[str]]]:
    """Per term, the patterns that must all match for a message to carry it: identifier
    boundaries (#13201 does not carry 1320), hex ids as prefixes (a short SHA matches the full
    one), owner/repo#N needs both the repo and the number."""
    out = []
    for t in terms:
        q = _QUALIFIED_RE.match(t)
        if q:
            out.append([_bounded(q.group(1), repo=True), _bounded(q.group(2))])
        else:
            out.append([_bounded(t, prefix=bool(_HEX_RE.match(t)))])
    return out


def _coverage(text: str, pats: List[List[Pattern[str]]]) -> int:
    text = text or ""
    return sum(1 for ps in pats if all(p.search(text) for p in ps))


def search_sessions(
    query: str,
    *,
    exact_re: Pattern[str],
    cfg: Dict[str, Any],
    exclude_session_id: str = "",
    deadline_s: Optional[float] = None,
    db_path: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    """Run the leg. Returns [{session_id, timestamp, store_ids, terms, text}] newest-relevant
    first, or [] for a non-identifier query, a missing store, or any failure."""
    terms = identifier_terms(query, exact_re, int(cfg.get("max_terms", 6)))
    if not terms:
        return []
    # db_path: what the provider pinned under its bound profile at initialize()
    db = Path(db_path) if db_path else resolve_db_path(str(cfg.get("db_path") or ""))
    if db is None or not db.is_file():
        return []
    budget = float(deadline_s if deadline_s is not None else cfg.get("deadline_s", 1.0))
    deadline = time.monotonic() + max(0.05, budget)
    conn = None
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=max(0.05, budget),
                               check_same_thread=False)
        conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 1000)
        pool = max(1, int(cfg.get("candidate_pool", 60)))
        rows = conn.execute(
            "SELECT m.store_id, m.session_id, m.role, m.search_content, m.timestamp "
            "FROM messages_fts JOIN messages m ON m.store_id = messages_fts.rowid "
            "WHERE messages_fts MATCH ? AND m.role IN ('user','assistant') "
            "ORDER BY messages_fts.rowid DESC LIMIT ?",
            (fts_expression(terms), pool),
        ).fetchall()
        if time.monotonic() > deadline:   # the progress handler only ticks every 1000 VM ops
            return []
        pats = _term_patterns(terms)
        cands = []
        for sid_row, sess, _role, text, ts in rows:
            if not text or (exclude_session_id and sess == exclude_session_id):
                continue
            if any(mk in text for mk in _RECALL_MARKERS):
                continue
            cov = _coverage(text, pats)
            if cov == 0:      # tokenizer matched a fragment the text does not spell as asked
                continue
            cands.append((cov, sid_row, sess, ts))
        cands.sort(key=lambda c: (-c[0], -c[1]))
        max_hits = max(1, int(cfg.get("max_hits", 4)))
        ctx = max(0, int(cfg.get("context_messages", 1)))
        windows: List[Dict[str, Any]] = []
        for cov, sid_row, sess, ts in cands:
            if len(windows) >= max_hits or time.monotonic() > deadline:
                break
            if any(w["session_id"] == sess and w["lo"] <= sid_row <= w["hi"] for w in windows):
                continue
            before = conn.execute(
                "SELECT store_id, role, search_content FROM messages WHERE session_id=? "
                "AND store_id<? AND role IN ('user','assistant') ORDER BY store_id DESC LIMIT ?",
                (sess, sid_row, ctx)).fetchall() if ctx else []
            after = conn.execute(
                "SELECT store_id, role, search_content FROM messages WHERE session_id=? "
                "AND store_id>? AND role IN ('user','assistant') ORDER BY store_id ASC LIMIT ?",
                (sess, sid_row, ctx)).fetchall() if ctx else []
            hit = conn.execute(
                "SELECT store_id, role, search_content FROM messages WHERE store_id=?",
                (sid_row,)).fetchall()
            msgs = list(reversed(before)) + hit + after
            lo, hi = msgs[0][0], msgs[-1][0]
            merged = False
            for w in windows:   # Honcho: overlapping windows in one session become one
                if w["session_id"] == sess and lo <= w["hi"] and hi >= w["lo"]:
                    known = {m[0] for m in w["msgs"]}
                    w["msgs"] = sorted(w["msgs"] + [m for m in msgs if m[0] not in known])
                    w["lo"], w["hi"] = min(w["lo"], lo), max(w["hi"], hi)
                    merged = True
                    break
            if not merged:
                windows.append({"session_id": sess, "timestamp": ts, "lo": lo, "hi": hi, "msgs": msgs})
        if time.monotonic() > deadline:   # the neighbour reads above can overrun too
            return []
        out: List[Dict[str, Any]] = []
        used = 0
        budget_chars = max(200, int(cfg.get("char_budget", 6000)))
        per = max(80, int(cfg.get("window_chars", 1500)))
        for w in windows:
            body = "\n".join(f"{role}: {(txt or '').strip()}" for _, role, txt in w["msgs"]
                             if (txt or "").strip() and not any(mk in txt for mk in _RECALL_MARKERS))
            text = best_window(body, terms, min(per, budget_chars - used))
            if not text:
                continue
            out.append({"session_id": w["session_id"], "timestamp": w["timestamp"],
                        "store_ids": [m[0] for m in w["msgs"]], "terms": terms, "text": text})
            used += len(text)
            if used >= budget_chars - 80:
                break
        return out
    except Exception as e:  # degraded-safe: deadline, locked, no FTS5, schema drift
        logger.debug("session_fts degraded: %s", e)
        return []
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
