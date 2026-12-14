"""Reference sender for the kanban mirror e2e rig (store slice 2, S2-E).

The rig in ``kanban_mirror_rig.py`` drives any sender that has this shape (the interface S2-D builds
to); this module is the small stand-in it runs in hermetic CI until S2-D exists. It is a test
fixture, not a runtime component: nothing outside ``tests/live`` imports it.

One :meth:`ReferenceSender.drain_once` pass:

1. honours the rate budget (``budget_per_hour`` sends in any sliding virtual hour) and any backoff
   (a ``429 Retry-After`` or a transport failure), before it reads anything;
2. reads one capture batch (``kanban_db_capture.read_batch``: dirty keys + committed state, one
   read transaction);
3. maps the batch to the cards it touches, closed over their parent links, and builds the request
   through the egress boundary (``kanban_mirror_egress.prepare``); a card the boundary refuses at a
   ``cards[i]`` path is quarantined at its current generation and the request is rebuilt without it;
4. hands the bytes to its sink through ``kanban_mirror_egress.deliver``; the sink POSTs them to the
   endpoint with the envelope headers (namespace, board revision of the batch, request id);
5. acknowledges to the capture (``kanban_db_capture.ack``, generation CAS) ONLY the keys whose
   request the destination acknowledged with a 2xx;
6. sends card deletes as a separate tombstone request (ids only) and acknowledges them the same way.

``quiescent()`` is true only when no request is in flight and every dirty key is either quarantined
at its current generation or gone.
"""
from __future__ import annotations

import http.client
import json
import re
import sqlite3
from dataclasses import dataclass, field
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

from hermes_cli import kanban_db_capture as cap
from hermes_cli import kanban_mirror_egress as eg

TOMBSTONE_SCHEMA = "kanban-mirror-tombstone/1"
_CARD_ID_RE = re.compile(r"t_[0-9a-f]{8}")
_CARDS_PATH_RE = re.compile(r"^cards\[(\d+)\]")
BACKOFF_FIRST_S = 30.0
BACKOFF_MAX_S = 900.0


class _Refused(Exception):
    def __init__(self, status: int, retry_after: Optional[float] = None) -> None:
        super().__init__(status)
        self.status, self.retry_after = status, retry_after


@dataclass
class DrainReport:
    state: str                 # idle | sent | deferred_budget | deferred_backoff | refused | failed
    code: Optional[str] = None
    requests: int = 0          # POSTs attempted this pass
    acked: int = 0             # capture keys cleared this pass
    quarantined: int = 0       # keys parked this pass


@dataclass
class Ledger:
    committed_revision: int = 0                       # board revision at the newest batch read
    forwarded: list = field(default_factory=list)     # (request_id, [triples]) acknowledged by the destination
    acked: int = 0                                     # capture keys cleared
    sends: list = field(default_factory=list)          # virtual send times


class ReferenceSender:
    def __init__(self, *, board: str, namespace: str, enrollment_id: str, destination: str,
                 endpoint: str, clock: Callable[[], float], budget_per_hour: int,
                 instance: int = 1, batch_limit: int = 2000) -> None:
        from hermes_cli import kanban_db_connect as kbc

        self.board, self.namespace, self.enrollment_id = board, namespace, enrollment_id
        self.destination = destination
        split = urlsplit(endpoint)
        self.host, self.port = split.hostname, split.port
        self.clock = clock
        self.budget_per_hour = int(budget_per_hour)
        self.instance, self.seq = int(instance), 0
        self.batch_limit = batch_limit
        self.conn: sqlite3.Connection = kbc.connect(board=board)
        self.quarantine: dict[tuple[str, str], int] = {}
        self.ledger = Ledger()
        self.backoff_until = 0.0
        self.failures = 0
        self.inflight = False
        self.stopped = False
        self._http: Optional[http.client.HTTPConnection] = None

    # --- lifecycle -------------------------------------------------------------------------------
    def stop(self) -> None:
        """Stop now: abort an in-flight request; its keys stay dirty (no destination ACK seen)."""
        self.stopped = True
        conn = self._http
        if conn is not None and conn.sock is not None:
            try:
                import socket

                conn.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def close(self) -> None:
        self.stop()
        try:
            self.conn.close()
        except Exception:
            pass

    # --- quiescence ------------------------------------------------------------------------------
    def pending(self) -> list:
        """Dirty keys this sender still owes the destination (quarantined generations excluded)."""
        _rev, items = cap.read_batch(self.conn, namespace=self.namespace,
                                     enrollment_id=self.enrollment_id, limit=1_000_000)
        return [i for i in items if self.quarantine.get((i.kind, i.key)) != i.generation]

    def quiescent(self) -> bool:
        return not self.inflight and not self.pending()

    # --- budget ----------------------------------------------------------------------------------
    def _window_count(self) -> int:
        now = self.clock()
        return sum(1 for t in self.ledger.sends if now - t < 3600.0)

    # --- transport -------------------------------------------------------------------------------
    def _post(self, path: str, body: bytes, revision: int) -> str:
        self.seq += 1
        request_id = f"r{self.instance}-{self.seq}"
        self.ledger.sends.append(self.clock())
        conn = http.client.HTTPConnection(self.host, self.port, timeout=60)
        self._http = conn
        self.inflight = True
        try:
            if self.stopped:
                raise ConnectionError("stopped")
            conn.request("POST", path, body=body, headers={
                "Content-Type": "application/json",
                "X-Mirror-Namespace": self.namespace,
                "X-Mirror-Revision": str(revision),
                "X-Mirror-Request": request_id,
            })
            resp = conn.getresponse()
            resp.read()
            if resp.status == 429:
                raise _Refused(429, float(resp.getheader("Retry-After") or BACKOFF_FIRST_S))
            if not 200 <= resp.status < 300:
                raise _Refused(resp.status)
        finally:
            self.inflight = False
            self._http = None
            conn.close()
        return request_id

    def _failed(self, exc: BaseException) -> None:
        self.failures += 1
        if isinstance(exc, _Refused) and exc.retry_after is not None:
            wait = exc.retry_after
        else:
            wait = min(BACKOFF_MAX_S, BACKOFF_FIRST_S * (2 ** (self.failures - 1)))
        self.backoff_until = self.clock() + wait

    def _ack(self, triples: list, request_id: str) -> int:
        cleared = cap.ack(self.conn, triples, namespace=self.namespace, enrollment_id=self.enrollment_id)
        self.ledger.forwarded.append((request_id, list(triples)))
        self.ledger.acked += cleared
        return cleared

    # --- one pass --------------------------------------------------------------------------------
    def _closure(self, ids: list[str]) -> list[str]:
        out = list(dict.fromkeys(ids))
        seen = set(out)
        i = 0
        while i < len(out):
            for (parent,) in self.conn.execute("SELECT parent_id FROM task_links WHERE child_id = ?", (out[i],)):
                if parent not in seen and self.conn.execute("SELECT 1 FROM tasks WHERE id = ?", (parent,)).fetchone():
                    seen.add(parent)
                    out.append(parent)
            i += 1
        return out

    def drain_once(self) -> DrainReport:
        if self.stopped:
            return DrainReport("failed", "stopped")
        now = self.clock()
        if now < self.backoff_until:
            return DrainReport("deferred_backoff")
        if self._window_count() >= self.budget_per_hour:
            return DrainReport("deferred_budget")
        revision, items = cap.read_batch(self.conn, namespace=self.namespace,
                                         enrollment_id=self.enrollment_id, limit=self.batch_limit)
        self.ledger.committed_revision = revision
        items = [i for i in items if self.quarantine.get((i.kind, i.key)) != i.generation]
        if not items:
            return DrainReport("idle")

        owner: dict[tuple, Optional[str]] = {}   # item -> card whose delivery carries it
        tombstones: list[str] = []
        for it in items:
            if it.kind == "card":
                owner[(it.kind, it.key, it.generation)] = it.key if it.state is not None else None
                if it.state is None:
                    tombstones.append(it.key)
            elif it.kind == "comment":
                owner[(it.kind, it.key, it.generation)] = it.state["task_id"] if it.state else None
            else:
                child = it.key.partition(">")[2]
                exists = self.conn.execute("SELECT 1 FROM tasks WHERE id = ?", (child,)).fetchone()
                owner[(it.kind, it.key, it.generation)] = child if exists else None
        live = [c for c in dict.fromkeys(v for v in owner.values() if v)]
        report = DrainReport("sent")

        ids = self._closure(live)[: eg.MAX_CARDS]
        delivered: set[str] = set()
        while ids:
            request, outcome = eg.prepare(self.conn, self.board, ids, designated_destination=self.destination)
            if request is None:
                path = (outcome.evidence[0].get("path", "") if outcome.evidence else "")
                m = _CARDS_PATH_RE.match(path)
                if not m:  # a gate refusal (not enrolled, unknown config, ...): send nothing at all
                    return DrainReport("refused", outcome.code)
                bad = ids[int(m.group(1))]
                for it in items:
                    if owner.get((it.kind, it.key, it.generation)) == bad:
                        self.quarantine[(it.kind, it.key)] = it.generation
                        report.quarantined += 1
                ids = [i for i in ids if i != bad]
                continue
            sent_id: list[str] = []
            failure: list[BaseException] = []

            def sink(wire: bytes) -> None:
                try:
                    sent_id.append(self._post("/v1/graph", wire, revision))
                except BaseException as exc:
                    failure.append(exc)
                    raise

            report.requests += 1
            outcome = eg.deliver(request, sink, designated_destination=self.destination)
            if not outcome.ok:
                self._failed(failure[0] if failure else RuntimeError(outcome.code))
                return DrainReport("failed", outcome.code, report.requests, report.acked, report.quarantined)
            delivered = set(ids)
            triples = [t for t, card in owner.items() if card in delivered
                       and self.quarantine.get((t[0], t[1])) != t[2]]
            report.acked += self._ack(triples, sent_id[0])
            break

        # tombstones: ids only; owned-by-None items (gone with their card) ride on this request
        gone = [t for t, card in owner.items() if card is None]
        if gone:
            enrollment, outcome = eg.enrollment_gate(self.board, designated_destination=self.destination)
            if enrollment is None:
                return DrainReport("refused", outcome.code, report.requests, report.acked, report.quarantined)
            body = json.dumps({"schema": TOMBSTONE_SCHEMA, "namespace": self.namespace,
                               "ids": sorted(set(tombstones))}, sort_keys=True,
                              separators=(",", ":")).encode("ascii")
            assert all(_CARD_ID_RE.fullmatch(t) for t in tombstones)
            report.requests += 1
            try:
                request_id = self._post("/v1/tombstone", body, revision)
            except BaseException as exc:
                self._failed(exc)
                return DrainReport("failed", "tombstone", report.requests, report.acked, report.quarantined)
            report.acked += self._ack(gone, request_id)
        self.failures = 0
        return report


def make_sender(**kwargs: Any) -> ReferenceSender:
    return ReferenceSender(**kwargs)
