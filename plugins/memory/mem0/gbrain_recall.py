"""gbrain document-recall leg for the mem0 plugin (Phase 2b, 2026-07-08).

The only document leg (the qmd leg was retired 2026-08-28): when the `mem0_gbrain`
config block sets `enabled: true`, the prefetch + mem0_search document lanes call the
warm gbrain serve (loopback MCP-over-HTTP, OAuth 2.1 client_credentials).

Design:
- stdlib-only (http.client / urllib), no `mcp` SDK, no new pip dependency;
- a hard wall-clock deadline enforced by a watchdog that shuts the live socket
  (interrupts an SSE keepalive trickle hang);
- degraded-safe: ANY failure -> [] — a down gbrain must never break a turn;
- returns the pointer shape [{file, title, score, line, docid}] so the
  hits ride the existing rendering / budget / intent-gate machinery unchanged.
  `file` carries the gbrain page slug (the brain's stable identifier — resolvable
  via `rail.sh graph <slug>` / the `get_page` op); `docid` is "gbrain:<page_id>".

OAuth: client credentials are read from a 600-mode env file (`creds_path`, required —
GBRAIN_RAIL_CLIENT_ID / _SECRET). The bearer is
cached at module level (process-wide, thread-safe) and refreshed <120s from expiry,
so steady-state turns pay ZERO auth round-trips (one mint per process per ~hour).
"""

from __future__ import annotations

import http.client
import json
import logging
import math
import os
import re
import socket
import threading
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlencode, urlparse

try:
    from .config_schema import MissingConfigKey, gbrain_block, require  # noqa: F401  (re-exported)
except ImportError:  # loaded as a top-level module (tests)
    from config_schema import MissingConfigKey, gbrain_block, require  # type: ignore  # noqa: F401

logger = logging.getLogger(__name__)

# ---- config defaults --------------------------------------------------------
# Loaded from the `mem0_gbrain` (fallback `gbrain`) block of mem0.json.
# `enabled` defaults False: deploy is inert until flipped.
GBRAIN_DEFAULTS: Dict[str, Any] = {
    "enabled": False,
    # Sub-lane gates (meaningful only when `enabled`). Both default true so flipping
    # only `enabled` turns BOTH lanes on in one move.
    "prefetch_enabled": True,
    "search_enabled": True,
    # `url` (the warm serve base) and `creds_path` (the rail client env file) have NO default:
    # they name this host's own brain. endpoint() raises MissingConfigKey when one is unset.
    # Whole-operation wall-clock deadline (token mint, when needed, included).
    # gbrain `search` measured warm p50 1.14s / p95 1.58s (2026-07-08) — 4.0s
    # leaves headroom for a cold token mint.
    "total_deadline_s": 4.0,
    "mem0_budget_s": 6.0,      # INV-4a: skip the leg when mem0 overran this
    # gbrain scores are calibrated-ish vector/RRF blends (top hits ~0.8+); 0.5
    # trims junk-tail rows without clipping legitimate rank-2/3 results.
    "min_score": 0.5,
    "prefetch_limit": 3,
    "search_limit": 5,
    "intent_min_tokens": 1,    # floor for is_lookup_intent; the leader-word set is the real gate
    # Prefetch only: deliver the matched capture-router fact line under its page pointer (see
    # pick_router_facts). Off -> the block is exactly the pointer list (INV-5 for every page).
    "router_facts_enabled": False,
}

# Router-fact delivery budget (fixed, not config): at most ROUTER_FACTS_MAX fact lines per turn, one
# per page, each cut to ROUTER_FACT_CHARS characters of fact text.
ROUTER_FACTS_MAX = 2
ROUTER_FACT_CHARS = 240
# A fact line qualifies only when it shares >= ROUTER_FACT_MIN_SHARED content words with the query
# AND those cover >= ROUTER_FACT_MIN_COVER of the fact's own content words.
ROUTER_FACT_MIN_SHARED = 2
ROUTER_FACT_MIN_COVER = 0.2

# leading tokens that mark a NON-lookup turn (affirmation / imperative-action) — D-9/INV-7
_NON_LOOKUP_LEADERS = {
    "yes", "yep", "yeah", "ok", "okay", "sure", "thanks", "thank", "thx", "ty",
    "ship", "do", "go", "fix", "run", "add", "delete", "remove", "make", "build",
    "create", "commit", "push", "merge", "send", "post", "stop", "cancel", "no",
    "nope", "yup", "sounds", "great", "perfect", "good", "nice", "cool",
}

# "do" + a subject pronoun is a question auxiliary ("do you remember ...",
# "do we have ...") — a lookup, not the imperative "do it" / "do that".
_QUESTION_SUBJECTS = {"you", "we", "i", "they", "he", "she", "y'all", "ya"}

_TOKEN_REFRESH_MARGIN_S = 120.0

# Process-wide token cache: one auth per process, not per turn. Keyed by
# (base_url, creds_path) so tests / multi-instance configs can't cross-feed.
_token_lock = threading.Lock()
_token_cache: Dict[Any, Dict[str, Any]] = {}
_mint_locks: Dict[Any, threading.Lock] = {}  # per-key mint serialization (stampede guard)


def load_gbrain_config(raw: Optional[dict]) -> Dict[str, Any]:
    """Merge a `mem0_gbrain` sub-block over the defaults (plus the required endpoint keys,
    which have no default). Missing block -> defaults (enabled False)."""
    cfg = dict(GBRAIN_DEFAULTS)
    if isinstance(raw, dict):
        for k, v in raw.items():
            if (k in cfg or k in _ENDPOINT_KEYS) and v is not None:
                cfg[k] = v
    return cfg


def endpoint(cfg: Dict[str, Any], block: str = "mem0_gbrain") -> Tuple[str, str]:
    """(url, creds_path) from a loaded config, or MissingConfigKey naming the unset key under
    `block`, the name gbrain_block() picked."""
    return require(cfg, block, "url"), require(cfg, block, "creds_path")


_ENDPOINT_KEYS = ("url", "creds_path")


def _read_client_creds(creds_path: str) -> Optional[Dict[str, str]]:
    """Parse the KEY=VALUE env file holding the OAuth client credentials."""
    path = os.path.expanduser(creds_path or "")
    try:
        out: Dict[str, str] = {}
        with open(path, "r", encoding="utf-8-sig") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                out[k.strip()] = v.strip().strip('"').strip("'")
        cid = out.get("GBRAIN_RAIL_CLIENT_ID", "")
        sec = out.get("GBRAIN_RAIL_CLIENT_SECRET", "")
        if not cid or not sec:
            return None
        return {"client_id": cid, "client_secret": sec}
    except Exception as e:
        logger.debug("gbrain creds read failed: %s", e)
        return None


def _http_post(base_url: str, path: str, body: bytes, headers: Dict[str, str],
               timeout_s: float, state: Optional[Dict[str, Any]] = None,
               lock: Optional[threading.Lock] = None):
    """One POST via http.client. When (state, lock) are provided, the live
    connection/socket handles are published for the caller's watchdog to shut."""
    parsed = urlparse(base_url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 8199
    conn = http.client.HTTPConnection(host, port, timeout=max(0.05, float(timeout_s)))
    if state is not None and lock is not None:
        with lock:
            if state.get("fired"):
                conn.close()
                raise TimeoutError("gbrain deadline tripped")
            state["conn"] = conn
    try:
        conn.request("POST", path, body=body, headers=headers)
        if state is not None and lock is not None:
            with lock:
                state["sock"] = getattr(conn, "sock", None)
        resp = conn.getresponse()
        data = resp.read().decode("utf-8", "replace")
        return resp.status, data
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _get_token(base_url: str, creds_path: str, timeout_s: float) -> Optional[str]:
    """Cached bearer for the warm serve. One /token round-trip per process per
    token lifetime (server TTL ~3600s); refreshed <120s from expiry. Never raises.

    Stampede-safe: a per-key mint lock serializes concurrent minters; each minter
    re-checks the cache after acquiring it, so N threads racing an empty/expired
    cache produce exactly ONE /token round-trip (Greptile #248)."""
    key = (base_url, os.path.expanduser(creds_path or ""))

    def _cached() -> Optional[str]:
        ent = _token_cache.get(key)
        if ent and ent.get("token") and float(ent.get("expires_at", 0)) > time.time() + _TOKEN_REFRESH_MARGIN_S:
            return ent["token"]
        return None

    with _token_lock:
        tok = _cached()
        if tok:
            return tok
        mint_lock = _mint_locks.setdefault(key, threading.Lock())

    with mint_lock:
        # Re-check under the mint lock: a racing thread may have minted while we waited.
        with _token_lock:
            tok = _cached()
            if tok:
                return tok
        creds = _read_client_creds(creds_path)
        if not creds:
            return None
        try:
            body = urlencode({
                "grant_type": "client_credentials",
                "client_id": creds["client_id"],
                "client_secret": creds["client_secret"],
            }).encode("utf-8")
            st, data = _http_post(
                base_url, "/token", body,
                {"Content-Type": "application/x-www-form-urlencoded"},
                timeout_s,
            )
            if st != 200:
                return None
            d = json.loads(data)
            tok = d.get("access_token")
            if not tok:
                return None
            expires_at = time.time() + float(d.get("expires_in", 3600) or 3600)
            with _token_lock:
                _token_cache[key] = {"token": tok, "expires_at": expires_at}
            return tok
        except Exception as e:
            logger.debug("gbrain token mint failed: %s", e)
            return None


def _invalidate_token(base_url: str, creds_path: str) -> None:
    key = (base_url, os.path.expanduser(creds_path or ""))
    with _token_lock:
        _token_cache.pop(key, None)


def _extract_json(raw: str) -> Optional[Any]:
    """Parse a possibly-SSE-framed JSON body (collect `data:` lines, else raw)."""
    data_lines = [ln[5:].lstrip() for ln in raw.splitlines() if ln.startswith("data:")]
    body = "".join(data_lines) if data_lines else raw
    try:
        return json.loads(body)
    except Exception:
        return None


def gate_score(row: Dict[str, Any]) -> float:
    """The score `min_score` is compared with, on the same scale for gbrain v0.48 and v0.60.

    v0.48 `score` is the fused vector/keyword score (top hits ~0.5..1.2). v0.60 (#7156, src/core/search/score-contract.ts)
    puts the rerank/rank score in `score` (raw reranker logits, e.g. -7.4..18.5) and keeps the fused value it replaced
    as `fused_score` on every row whose score it changed; a row it left alone has score == fused score. So
    `fused_score`, else `score`, is the fused score on both versions."""
    fused = row.get("fused_score")
    return float((fused if fused is not None else row.get("score", 0)) or 0)


def _payload_rows(payload: Any) -> List[Any]:
    """The row list of a `search` tools/call response (result.content[0].text, a JSON array), else []."""
    try:
        result = (payload or {}).get("result", {})
        if result.get("isError"):
            return []
        content = result.get("content") or []
        text = content[0].get("text", "") if content else ""
        rows = json.loads(text) if text else []
    except (AttributeError, IndexError, ValueError, TypeError):
        return []
    return rows if isinstance(rows, list) else []


# One capture-router fact as the gbrain inbox filer writes it on an entity, topic or capture-journal
# timeline: `- **<date>** (source: `brain/inbox/<day>/<16 hex>.md`; ...; fact_id: `...`): <text>`.
# The 16-hex file name is the router's (its turn id); other inbox writers (etd-*, ...) never match.
_ROUTER_FACT_RE = re.compile(
    r"^- \*\*(\d{4}-\d{2}-\d{2})\*\* \(source: `brain/inbox/\d{4}-\d{2}-\d{2}/[0-9a-f]{16}\.md`;"
    r"[^)\n]*\): (.+)$")
_CONFIDENCE_RE = re.compile(r"\s*_\(confidence:\s*[0-9.]+\)_\s*$")
_WORD_RE = re.compile(r"[a-z0-9]+")
_STOPWORDS = frozenset("""
the and for are was were you your our its not but how why when where which who whom does did has had have
been being into out than then them they their there these those some any all more most very here now yes okay
let get got see use one two this that with from about would could should please just also like need want make
know think really going will can what over under after before while again still only even much many such each
other same both into onto upon per via http https www com org net html
""".split())


def _content_words(text: str) -> set:
    return {w for w in _WORD_RE.findall((text or "").lower()) if len(w) >= 3 and w not in _STOPWORDS}


def _fact_qualifies(fact_words: set, query_words: set) -> bool:
    shared = len(fact_words & query_words)
    return shared >= ROUTER_FACT_MIN_SHARED and shared >= ROUTER_FACT_MIN_COVER * len(fact_words)


_RENDERED_FACT_RE = re.compile(r"^fact \d{4}-\d{2}-\d{2}: ")


def recheck_router_facts(hits: List[Dict[str, Any]], query: str) -> List[Dict[str, Any]]:
    """Pure: the prefetch picks facts against the turn that just ENDED; this re-applies the same
    qualification against the turn that RECEIVES the block, dropping a fact that no longer
    qualifies. Pointers are never dropped; hits without a fact come back unchanged."""
    q = _content_words(query)
    out = []
    for h in hits or []:
        fact = h.get("fact")
        if fact:
            text = h.get("fact_text") or _RENDERED_FACT_RE.sub("", fact).rstrip("…")
            if not _fact_qualifies(_content_words(text), q):
                h = {k: v for k, v in h.items() if k not in ("fact", "fact_text")}
        out.append(h)
    return out


def router_fact_lines(chunk_text: str) -> List[Tuple[str, str]]:
    """Pure: the complete capture-router fact lines in one chunk, as (date, fact text) pairs. A chunk
    boundary can cut the last line; that line is kept only when it still ends in the confidence marker."""
    lines = (chunk_text or "").split("\n")
    out: List[Tuple[str, str]] = []
    for i, line in enumerate(lines):
        m = _ROUTER_FACT_RE.match(line.strip())
        if not m:
            continue
        if i == len(lines) - 1 and not _CONFIDENCE_RE.search(line):
            continue
        text = " ".join(_CONFIDENCE_RE.sub("", m.group(2)).split())
        if text:
            out.append((m.group(1), text))
    return out


def pick_router_facts(rows: List[Any], query: str, *, max_facts: int = ROUTER_FACTS_MAX,
                      max_chars: int = ROUTER_FACT_CHARS,
                      full_text: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """Pure: {page slug: rendered fact line} for at most `max_facts` pages, one line per page.

    Only capture-router fact lines in a row's matched chunk qualify (router_fact_lines), and only when
    gbrain reports that chunk as timeline text (`chunk_source == "timeline"`, where the inbox filer
    appends them); the rest of the chunk, and every other document, stays a pointer (INV-5). A
    timeline chunk holds several
    facts: the one shown is the line sharing the most content words with the query (ties: newest
    date, then first in the chunk), and only when it shares >= ROUTER_FACT_MIN_SHARED words covering
    >= ROUTER_FACT_MIN_COVER of its own words. Pages are taken best match first, then search rank. A
    row gbrain marks `unconfirmed` (agent-written text its instruction gate flagged) gives none."""
    q = _content_words(query)
    if not q or max_facts <= 0:
        return {}
    cands = []
    for rank, r in enumerate(rows or []):
        if not isinstance(r, dict) or r.get("unconfirmed") or r.get("chunk_source") != "timeline":
            continue
        slug = str(r.get("slug", "") or "")
        text = r.get("chunk_text")
        if not slug or not isinstance(text, str):
            continue
        best = None
        for pos, (date, fact) in enumerate(router_fact_lines(text)):
            fw = _content_words(fact)
            if not _fact_qualifies(fw, q):
                continue
            shared = len(fw & q)
            key = (shared, date, -pos)
            if best is None or key > best[0]:
                best = (key, date, fact)
        if best is not None:
            cands.append((-best[0][0], rank, slug, best[1], best[2]))
    out: Dict[str, str] = {}
    for _neg, _rank, slug, date, fact in sorted(cands):
        if slug in out:
            continue
        if full_text is not None:
            full_text[slug] = fact          # the uncut line, for recheck_router_facts
        if len(fact) > max_chars:
            fact = fact[:max(1, max_chars - 1)].rstrip() + "…"
        out[slug] = f"fact {date}: {fact}"
        if len(out) >= max_facts:
            break
    return out


def parse_gbrain_results(payload: Any, min_score: float) -> List[Dict[str, Any]]:
    """Pure: map a `search` tools/call response to the pointer shape.

    GROUND-TRUTHED response shape (v0.42.x, 2026-07-08): the MCP result carries
    result.content[0].text = a JSON ARRAY of rows, each with slug / page_id /
    title / score (float) / chunk_text / ... . Pointers only — chunk_text is
    DROPPED (INV-5: never inject document bodies).
    """
    out: List[Dict[str, Any]] = []
    for r in _payload_rows(payload):
        if not isinstance(r, dict):
            continue
        try:
            score = gate_score(r)
        except (TypeError, ValueError):
            score = 0.0
        # NaN passes `<` (every NaN comparison is false) and +inf passes it outright; either makes the renderer raise.
        if not math.isfinite(score) or score < float(min_score):
            continue
        slug = str(r.get("slug", "") or "")
        if not slug:
            continue
        page_id = r.get("page_id")
        out.append({
            "file": slug,                     # brain-relative identifier (page slug)
            "title": str(r.get("title", "") or ""),
            "score": round(score, 4),
            "line": 0,                        # gbrain chunks carry no line numbers
            "docid": f"gbrain:{page_id}" if page_id is not None else "gbrain:",
        })
    return out


def render_gbrain_block(hits: List[Dict[str, Any]]) -> str:
    """Pure renderer: empty -> ""
    (no header). The header names the backend so a transcript reader can tell
    which leg served the turn. A hit carrying a `fact` (router facts on) gets it on the
    line under its pointer; a hit without one renders exactly as before."""
    if not hits:
        return ""
    lines = ["## Local Docs (gbrain)"]
    for h in hits:
        pct = f"{round(float(h.get('score', 0)) * 100)}%"
        title = h.get("title") or h.get("file", "")
        lines.append(f"- {h.get('file','')} — {title} ({pct})")
        if h.get("fact"):
            lines.append(f"  - {h['fact']}")
    return "\n".join(lines)


def is_lookup_intent(query: str, min_tokens: int) -> bool:
    """Pure intent gate (D-9). False for short or imperative/affirmation turns."""
    if not query or not query.strip():
        return False
    toks = query.strip().lower().split()
    if len(toks) < max(1, int(min_tokens)):
        return False
    first = "".join(ch for ch in toks[0] if ch.isalpha())
    if first in _NON_LOOKUP_LEADERS:
        if first == "do" and len(toks) > 1 and toks[1].strip(",.!?") in _QUESTION_SUBJECTS:
            return True
        return False
    return True


def join_blocks(mem0_block: str, docs_block: str) -> str:
    """Join the two recall blocks. Skip the separator when a side is empty (INV-6/m2 byte-guard)."""
    a = mem0_block or ""
    b = docs_block or ""
    if a and b:
        return a + "\n\n" + b
    return a or b


def gbrain_search(query: str, *, limit: int, min_score: float, deadline_s: float,
                  url: str, creds_path: str, router_facts: bool = False,
                  ) -> List[Dict[str, Any]]:
    """Hard-cancellable `search` op against the warm gbrain serve. ANY failure -> [].

    The wall-clock deadline covers the WHOLE operation including a token mint when
    the cache is cold (steady state: zero auth round-trips). A watchdog timer trips
    at `deadline_s` and shuts down the live socket so a blocked read — including an
    SSE keepalive trickle — raises immediately instead of hanging the turn.
    Degraded-safe: never raises; the watchdog is always cancelled.
    `router_facts`: also set `fact` on hits whose matched chunk holds a capture-router fact
    for `query` (pick_router_facts); the request is the same either way.
    """
    t0 = time.monotonic()
    deadline_s = max(0.05, float(deadline_s))

    state: Dict[str, Any] = {"conn": None, "sock": None, "fired": False}
    lock = threading.Lock()

    def _trip() -> None:
        with lock:
            state["fired"] = True
            conn = state.get("conn")
            sock = state.get("sock")
        for s in (sock, getattr(conn, "sock", None) if conn is not None else None):
            if s is None:
                continue
            try:
                s.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                s.close()
            except Exception:
                pass
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    timer = threading.Timer(deadline_s, _trip)
    timer.daemon = True
    timer.start()
    try:
        token = _get_token(url, creds_path, timeout_s=deadline_s)
        if not token:
            return []
        remaining = deadline_s - (time.monotonic() - t0)
        if remaining < 0.2:
            return []
        body = json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "search",
                       "arguments": {"query": query, "limit": int(limit)}},
        }).encode("utf-8")
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Connection": "close",
        }
        st, data = _http_post(url, "/mcp", body, headers, remaining, state, lock)
        if st in (401, 403):
            # Token revoked/expired server-side (e.g. serve restarted with a fresh
            # key). Invalidate and retry ONCE within the remaining budget; the next
            # turn then rides the fresh cached token.
            _invalidate_token(url, creds_path)
            token = _get_token(url, creds_path,
                               timeout_s=max(0.05, deadline_s - (time.monotonic() - t0)))
            remaining = deadline_s - (time.monotonic() - t0)
            if not token or remaining < 0.2:
                return []
            headers["Authorization"] = f"Bearer {token}"
            st, data = _http_post(url, "/mcp", body, headers, remaining, state, lock)
        if st != 200:
            return []
        payload = _extract_json(data)
        if payload is None:
            return []
        hits = parse_gbrain_results(payload, min_score)
        if router_facts and hits:
            try:  # a fact failure keeps the pointers
                shown = {h["file"] for h in hits}
                full: Dict[str, str] = {}
                facts = pick_router_facts(
                    [r for r in _payload_rows(payload) if isinstance(r, dict) and r.get("slug") in shown],
                    query, full_text=full)
                for h in hits:
                    if h["file"] in facts:
                        h["fact"] = facts.pop(h["file"])
                        h["fact_text"] = full[h["file"]]   # uncut, for the receiving-turn recheck
            except Exception as e:
                logger.debug("gbrain router facts skipped: %s", e)
        return hits
    except Exception as e:  # degraded-safe: ANY failure -> []
        logger.debug("gbrain_search degraded: %s", e)
        return []
    finally:
        timer.cancel()
