"""gbrain document-recall leg for the mem0 plugin (Phase 2b, 2026-07-08).

The only document leg (the qmd leg was retired 2026-08-28): when the `mem0_gbrain`
config block sets `enabled: true`, the prefetch + memory_search document lanes call the
warm gbrain serve (loopback MCP-over-HTTP, OAuth 2.1 client_credentials).

Design:
- stdlib-only (http.client / urllib), no `mcp` SDK, no new pip dependency;
- a hard wall-clock deadline enforced by a watchdog that shuts the live socket
  (interrupts an SSE keepalive trickle hang);
- degraded-safe: ANY failure -> [] — a down gbrain must never break a turn;
- returns the pointer shape [{file, title, score, line, docid}] so the
  hits ride the existing rendering / budget / intent-gate machinery unchanged.
  `text_chars` > 0 adds `text`, the matched passage, to the first hits (README "Note text in recall").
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
import socket
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlencode, urlparse

try:
    from .config_schema import MissingConfigKey, gbrain_block, private_slug_prefixes, require  # noqa: F401  (re-exported)
except ImportError:  # loaded as a top-level module (tests)
    from config_schema import MissingConfigKey, gbrain_block, private_slug_prefixes, require  # type: ignore  # noqa: F401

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
    "text_chars": 0,           # passage text handed over per lookup, all hits together; 0 = names only
}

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


def text_budget(cfg: Dict[str, Any]) -> int:
    """`text_chars` as a count; anything that is not a positive number is 0, names only."""
    try:
        return max(0, int(cfg.get("text_chars") or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def endpoint(cfg: Dict[str, Any], block: str = "mem0_gbrain") -> Tuple[str, str]:
    """(url, creds_path) from a loaded config, or MissingConfigKey naming the unset key under
    `block`, the name gbrain_block() picked."""
    return require(cfg, block, "url"), require(cfg, block, "creds_path")


_ENDPOINT_KEYS = ("url", "creds_path")

# Rows asked for on top of the caller's limit when prefixes are hidden, so a private page takes no slot.
HIDDEN_EXTRA_ROWS = 20


def hidden_prefixes(raw: Any, *chat_ids: Any) -> Tuple[str, ...]:
    """The configured private prefixes an agent in this chat/thread must not see. No id is on no list.
    ValueError on a malformed `private_slug_prefixes`."""
    here = {str(i) for i in chat_ids if i}
    return tuple(p.lower() for p, ids in private_slug_prefixes(raw).items() if here.isdisjoint(ids))


def leg_state(block: str, raw: Any, cfg: Dict[str, Any], truthy: Callable[[Any], bool],
              *chat_ids: Any) -> Tuple[bool, bool, bool, Tuple[str, ...]]:
    """(enabled, prefetch on, search on, prefixes hidden from this chat) for a loaded config. A privacy
    filter that cannot be read turns the leg off, with one logged error."""
    enabled = truthy(cfg.get("enabled", False))
    hidden: Tuple[str, ...] = ()
    try:
        hidden = hidden_prefixes(raw, *chat_ids)
    except ValueError as e:
        if enabled:
            logger.error("gbrain document leg off: %s.%s", block, e)
        enabled = False
    return (enabled, enabled and truthy(cfg.get("prefetch_enabled", True)),
            enabled and truthy(cfg.get("search_enabled", True)), hidden)


def visible(rows: List[Dict[str, Any]], hidden: Tuple[str, ...], limit: int) -> List[Dict[str, Any]]:
    """The first `limit` rows whose slug is under no hidden prefix."""
    return [r for r in rows if not r["file"].lower().startswith(hidden)][:limit]


_MIN_PASSAGE_CHARS = 200  # a shorter remainder of the budget is not worth a cut passage


def fill_passages(rows: List[Dict[str, Any]], budget: int) -> List[Dict[str, Any]]:
    """Best hit first, keep passage text until `budget` characters are spent; later rows stay names only."""
    for row in rows:
        text = row.pop("text", "")
        if not text or (len(text) > budget and budget < _MIN_PASSAGE_CHARS):
            continue
        row["text"] = text if len(text) <= budget else text[:budget].rstrip() + " [cut]"
        budget -= min(len(text), budget)
    return rows


class TurnDocs:
    """One turn's own document search, run beside its memory search and read once by that turn."""

    def __init__(self, search: Callable[[], List[Dict[str, Any]]], spawn: Callable[..., threading.Thread]):
        self._search = search
        self._rows: List[Dict[str, Any]] = []
        self._done = threading.Event()
        spawn(self._run, name="mem0-turn-docs").start()

    def _run(self) -> None:
        try:
            self._rows = self._search()
        finally:
            self._done.set()

    def block(self, deadline: float) -> str:
        """The rendered hits, or "" when the search is not done by `deadline` (time.monotonic())."""
        done = self._done.wait(timeout=max(0.0, deadline - time.monotonic()))
        logger.info("gbrain.turn_docs outcome=%s hits=%d", "ok" if done else "timeout", len(self._rows) if done else 0)
        return render_gbrain_block(self._rows) if done else ""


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


def parse_gbrain_results(payload: Any, min_score: float, with_text: bool = False) -> List[Dict[str, Any]]:
    """Pure: map a `search` tools/call response to the pointer shape.

    GROUND-TRUTHED response shape (v0.42.x, 2026-07-08): the MCP result carries
    result.content[0].text = a JSON ARRAY of rows, each with slug / page_id /
    title / score (float) / chunk_text / ... . chunk_text is DROPPED (INV-5: no document
    bodies by default) unless `with_text`, which keeps it as `text`.
    """
    try:
        result = (payload or {}).get("result", {})
        if result.get("isError"):
            return []
        content = result.get("content") or []
        text = content[0].get("text", "") if content else ""
        rows = json.loads(text) if text else []
    except (AttributeError, IndexError, ValueError, TypeError):
        return []
    if not isinstance(rows, list):
        return []
    out: List[Dict[str, Any]] = []
    for r in rows:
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
            **({"text": str(r.get("chunk_text") or "").strip()} if with_text else {}),
        })
    return out


def render_gbrain_block(hits: List[Dict[str, Any]]) -> str:
    """Pure renderer: empty -> ""
    (no header). The header names the backend so a transcript reader can tell
    which leg served the turn."""
    if not hits:
        return ""
    lines = ["## Local Docs (gbrain)"]
    for h in hits:
        pct = f"{round(float(h.get('score', 0)) * 100)}%"
        title = h.get("title") or h.get("file", "")
        lines.append(f"- {h.get('file','')} — {title} ({pct})")
        # Indented: a heading or bullet inside a note never reads as part of the recall block's own list.
        lines.extend(f"  | {ln}" for ln in h.get("text", "").splitlines() if ln.strip())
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
                  url: str, creds_path: str, with_text: bool = False,
                  ) -> List[Dict[str, Any]]:
    """Hard-cancellable `search` op against the warm gbrain serve. ANY failure -> [].

    The wall-clock deadline covers the WHOLE operation including a token mint when
    the cache is cold (steady state: zero auth round-trips). A watchdog timer trips
    at `deadline_s` and shuts down the live socket so a blocked read — including an
    SSE keepalive trickle — raises immediately instead of hanging the turn.
    Degraded-safe: never raises; the watchdog is always cancelled.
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
                       # Lean rows (the remote default) drop `fused_score`, the scale min_score is written for, and
                       # `page_id`. `fields` asks for whole rows on this call only; include_meta does not restore them.
                       "arguments": {"query": query, "limit": int(limit), "fields": "full"}},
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
        return parse_gbrain_results(payload, min_score, with_text)
    except Exception as e:  # degraded-safe: ANY failure -> []
        logger.debug("gbrain_search degraded: %s", e)
        return []
    finally:
        timer.cancel()
