"""Per-attempt accounting evidence shared by the credit relays (claude elr, openai-credit, gemini-credit).

One ``relay_attempt`` log line per upstream attempt, and one per turn the relay answered without contacting
upstream. Every turn response carries ``x-pool-route-id``: 32 lowercase hex, minted fresh for each attempt, never
reused. The response's id joins exactly one log line, the one with ``final: true``; retried attempts on the same
turn log their own ids with ``final: false`` and share ``turn_id`` (the first attempt's id) so a turn groups.

``dispatch`` says how far the request got, which is what can bill:
  none      no request bytes left the relay (refused before upstream, or the connect failed)
  partial   the upload started and failed; the provider never had a complete request
  sent      the whole request was written; the provider may have generated and billed

``outcome``:
  no_dispatch  the relay answered without any upstream attempt (lane off, no eligible key, bad payload, ...)
  refused_after_attempts  the relay's own refusal after every attempt was retried or skipped (``attempts`` = n)
  skipped      a connect failure before any bytes; the turn moved on (dispatch none)
  retried      a complete request the provider refused in a class the relay re-routes (exhausted, 429, auth)
  served       200 delivered to the caller (stream fully relayed, or the whole body written)
  interrupted  200 head committed to the caller, then the stream/body broke
  error        an attempt that ended the turn with a non-200 (upstream status, read/write failure, org check)

Nothing here meters, counts, selects or reads credentials: it only records what the handler already did.
"""
from __future__ import annotations

import json
import secrets
import sys
import time
from typing import Any, Callable, Dict, List, Optional

ROUTE_ID_HEADER = "x-pool-route-id"
SERVED_BY_HEADER = "x-pool-served-by"
EVENT = "relay_attempt"


def new_route_id() -> str:
    return secrets.token_hex(16)


def stderr_sink(role: str) -> Callable[..., None]:
    """A JSON-line emitter on stderr (the launchd / container log), for relays without their own event log."""
    def emit(event: str, **fields) -> None:
        try:
            print(json.dumps({"ts": round(time.time(), 3), "event": event, "role": role, **fields},
                             separators=(",", ":"), default=str), file=sys.stderr, flush=True)
        except (OSError, ValueError):
            pass
    return emit


class Turn:
    """The attempts of one caller turn. Handler code calls ``start`` before each upstream try, ``sent`` once the
    request is fully written, ``retry``/``skip`` when the turn moves on, and ``headers(status)`` for the response
    it writes. ``close()`` (in a ``finally``) writes whatever is still pending, so no attempt goes unlogged."""

    def __init__(self, role: str, emit: Callable[..., None], *, stream: bool = False, model: Any = None,
                 clock: Callable[[], float] = time.time):
        self.role, self.emit, self.stream, self.model, self.clock = role, emit, stream, model, clock
        self.turn_id: Optional[str] = None
        self.n = 0
        self.cur: Optional[Dict[str, Any]] = None
        self.final: Optional[Dict[str, Any]] = None
        self.closed = False

    # ------------------------------------------------------------------ attempts
    def start(self, served_by: str) -> str:
        """A new upstream attempt on ``served_by`` (the role-prefixed seat). Returns its route id."""
        if self.cur is not None:
            self._write(self.cur, "skipped")
        self.n += 1
        rid = new_route_id()
        if self.turn_id is None:
            self.turn_id = rid
        self.cur = {"route_id": rid, "attempt": self.n, "served_by": served_by, "dispatch": "none",
                    "t0": self.clock()}
        return rid

    def uploading(self) -> None:
        if self.cur is not None and self.cur["dispatch"] == "none":
            self.cur["dispatch"] = "partial"

    def sent(self) -> None:
        if self.cur is not None:
            self.cur["dispatch"] = "sent"

    def retry(self, upstream_status: Optional[int], cls: str) -> None:
        """The provider refused a complete request and the handler moves to another key."""
        if self.cur is not None:
            self.cur.update(upstream_status=upstream_status, cls=cls)
            self._write(self.cur, "retried")
            self.cur = None

    def skip(self, reason: str) -> None:
        """The attempt ended before any request bytes left (connect failed, key went stale)."""
        if self.cur is not None:
            self.cur["cls"] = reason
            self._write(self.cur, "skipped")
            self.cur = None

    def note(self, **fields) -> None:
        target = self.final if self.final is not None else self.cur
        if target is not None:
            target.update({k: v for k, v in fields.items() if v is not None})

    # ------------------------------------------------------------------ the response
    def headers(self, status: int, code: Optional[str] = None) -> Dict[str, str]:
        """Bind the response to the current attempt (or a no-dispatch record) and return its route-id header.
        Idempotent per turn: a second call returns the same id (one response per turn)."""
        if self.final is None:
            if self.cur is not None:
                self.final, self.cur = self.cur, None
            else:
                rid = new_route_id()
                self.final = {"route_id": rid, "attempt": 0, "served_by": None, "dispatch": "none",
                              "t0": self.clock()}
                if self.turn_id is None:
                    self.turn_id = rid
            self.final["status"] = status
            if code:
                self.final["code"] = code
        return {ROUTE_ID_HEADER: self.final["route_id"]}

    def interrupted(self, detail: str) -> None:
        if self.final is not None:
            self.final["interrupted"] = detail

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        if self.cur is not None:  # an attempt no response was bound to (the handler raised)
            self._write(self.cur, "error")
            self.cur = None
        f = self.final
        if f is None:
            return
        if f["attempt"] == 0:
            # the response itself rode no attempt: none at all, or every attempt was retried/skipped
            outcome = "no_dispatch" if self.n == 0 else "refused_after_attempts"
            f["attempts"] = self.n
        elif f.get("status") == 200 and f.get("interrupted"):
            outcome = "interrupted"
        elif f.get("status") == 200:
            outcome = "served"
        else:
            outcome = "error"
        self._write(f, outcome, final=True)

    def _write(self, rec: Dict[str, Any], outcome: str, final: bool = False) -> None:
        t0 = rec.pop("t0", None)
        fields = {k: v for k, v in rec.items() if v is not None}
        if t0 is not None:
            fields["ms"] = int((self.clock() - t0) * 1000)
        self.emit(EVENT, role=self.role, turn_id=self.turn_id, outcome=outcome, final=final, stream=self.stream,
                  model=self.model, **fields)


_USAGE_KEYS = ("prompt_tokens", "completion_tokens", "total_tokens", "input_tokens", "output_tokens")


def openai_usage(data: bytes) -> Optional[Dict[str, int]]:
    """Token counts from an OpenAI-shaped JSON body (chat completions or responses); None when absent."""
    try:
        u = json.loads(data).get("usage") or {}
        out = {k: u[k] for k in _USAGE_KEYS if isinstance(u.get(k), int)}
    except (ValueError, AttributeError, TypeError):
        return None
    return out or None


def join(lines: List[str], route_id: str) -> List[Dict[str, Any]]:
    """The ``relay_attempt`` records carrying ``route_id`` (an exact string match after JSON parse)."""
    out = []
    for ln in lines:
        try:
            rec = json.loads(ln[ln.index("{"):])
        except (ValueError, TypeError):
            continue
        if isinstance(rec, dict) and rec.get("event") == EVENT and rec.get("route_id") == route_id:
            out.append(rec)
    return out
