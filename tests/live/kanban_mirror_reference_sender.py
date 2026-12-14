"""Reference sender for the kanban mirror e2e rig (store slice 2, S2-E): a TEST DOUBLE.

This is not the product sender (that is S2-D, card t_2ce8a001). It exists so the rig in ``kanban_mirror_rig.py`` can
pass, and its mutants can fail, hermetically today. The rig takes a sender factory argument
(``Rig(..., sender_factory=...)``); a later card passes the real sender's factory there in code.
Nothing outside ``tests/live`` imports this module.

One :meth:`ReferenceSender.drain_once` pass:

1. honours the rate budget (``budget_per_hour`` sends in any sliding virtual hour) and any backoff
   (a ``429 Retry-After`` or a transport failure), before it reads anything;
2. reads one capture batch (``kanban_db_capture.read_batch``: dirty keys + committed state, one
   read transaction);
3. names, for every key, the request that carries it: a live card's graph (the card itself, the
   card a comment belongs to, the child of a link), or a gone card's tombstone (the card, a link
   whose child is gone, a comment whose orphan row names a card deleted in this batch). A gone
   comment whose card cannot be named is carried by re-sending every card on the board: the
   destination replaces each card's comments whole, so that removes it wherever it was;
4. builds the graph request through the egress boundary (``kanban_mirror_egress.prepare``); a card
   the boundary refuses at a ``cards[i]`` path is dropped from the request, which is rebuilt
   without it; the bytes go to the endpoint through ``kanban_mirror_egress.deliver`` with the
   envelope headers (namespace, board revision of the batch, request id);
5. sends gone cards AND refused cards as a separate tombstone request (ids only), if the budget
   still has a slot: a card the boundary refuses must not stay at the destination;
6. acknowledges to the capture (``kanban_db_capture.ack``, generation CAS) ONLY keys whose carrying
   request the destination acknowledged with a 2xx. It keeps no ledger of its own: the rig reads
   the capture table around every pass and matches each cleared key to a request the fake
   provider received.

``quiescent()`` is true only when no request is in flight and no key is dirty.
"""
from __future__ import annotations

import http.client
import json
import re
import sqlite3
from dataclasses import dataclass
from typing import Callable, Optional
from urllib.parse import urlsplit

from hermes_cli import kanban_db_capture as cap
from hermes_cli import kanban_mirror_egress as eg

TOMBSTONE_SCHEMA = "kanban-mirror-tombstone/1"
_CARDS_PATH_RE = re.compile(r"^cards\[(\d+)\]")
BACKOFF_FIRST_S = 30.0
BACKOFF_MAX_S = 900.0
BATCH_LIMIT = 2000


class _Refused(Exception):
    def __init__(self, status: int, retry_after: Optional[float] = None) -> None:
        super().__init__(status)
        self.status, self.retry_after = status, retry_after


@dataclass
class DrainReport:
    state: str                 # idle | sent | deferred_budget | deferred_backoff | refused | failed
    code: Optional[str] = None


class ReferenceSender:
    def __init__(self, *, board: str, namespace: str, enrollment_id: str, destination: str,
                 endpoint: str, clock: Callable[[], float], budget_per_hour: int,
                 instance: int = 1) -> None:
        from hermes_cli import kanban_db_connect as kbc

        self.board, self.namespace, self.enrollment_id = board, namespace, enrollment_id
        self.destination = destination
        split = urlsplit(endpoint)
        self.host, self.port = split.hostname, split.port
        self.clock = clock
        self.budget_per_hour = int(budget_per_hour)
        self.instance, self.seq = int(instance), 0
        self.conn: sqlite3.Connection = kbc.connect(board=board)
        self.sends: list[float] = []  # virtual send times (the rate budget)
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
        """Dirty keys this sender still owes the destination."""
        return cap.read_batch(self.conn, namespace=self.namespace, enrollment_id=self.enrollment_id,
                              limit=1_000_000)[1]

    def quiescent(self) -> bool:
        return not self.inflight and not self.pending()

    # --- budget ----------------------------------------------------------------------------------
    def _window_count(self) -> int:
        now = self.clock()
        return sum(1 for t in self.sends if now - t < 3600.0)

    # --- transport -------------------------------------------------------------------------------
    def _post(self, path: str, body: bytes, revision: int) -> str:
        self.seq += 1
        request_id = f"r{self.instance}-{self.seq}"
        self.sends.append(self.clock())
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

    def _ack(self, triples: list) -> None:
        """Generation-CAS ack of ``[(kind, key, generation)]``."""
        if triples:
            cap.ack(self.conn, triples, namespace=self.namespace, enrollment_id=self.enrollment_id)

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
                                         enrollment_id=self.enrollment_id, limit=BATCH_LIMIT)
        if not items:
            return DrainReport("idle")

        owner: dict[tuple, str] = {}    # key -> live card whose graph carries it
        tomb: dict[tuple, str] = {}     # key -> gone card whose tombstone carries it
        resync: list[tuple] = []        # gone comments whose card cannot be named
        gone_cards = {it.key for it in items if it.kind == "card" and it.state is None}
        for it in items:
            t = (it.kind, it.key, it.generation)
            if it.kind == "card":
                (owner if it.state is not None else tomb)[t] = it.key
            elif it.kind == "comment":
                if it.state is not None:
                    owner[t] = it.state["task_id"]
                    continue
                row = self.conn.execute("SELECT task_id FROM task_comments WHERE id = ?", (int(it.key),)).fetchone()
                if row is not None and row[0] in gone_cards:
                    tomb[t] = row[0]
                else:  # row gone, or re-parented off the card the destination holds it under
                    resync.append(t)
            else:
                child = it.key.partition(">")[2]
                exists = self.conn.execute("SELECT 1 FROM tasks WHERE id = ?", (child,)).fetchone()
                (owner if exists else tomb)[t] = child
        live = list(dict.fromkeys(owner.values()))
        board: set[str] = set()
        if resync:
            board = {cid for (cid,) in self.conn.execute("SELECT id FROM tasks")}
            live += sorted(board - set(live))

        refused: set[str] = set()
        sent: set[str] = set()
        ids = self._closure(live)[: eg.MAX_CARDS]
        while ids:
            request, outcome = eg.prepare(self.conn, self.board, ids, designated_destination=self.destination)
            if request is None:
                path = (outcome.evidence[0].get("path", "") if outcome.evidence else "")
                m = _CARDS_PATH_RE.match(path)
                if not m:  # a gate refusal (not enrolled, unknown config, ...): send nothing at all
                    return DrainReport("refused", outcome.code)
                bad = ids[int(m.group(1))]
                refused.add(bad)
                ids = [i for i in ids if i != bad]
                continue
            failure: list[BaseException] = []

            def sink(wire: bytes) -> None:
                try:
                    self._post("/v1/graph", wire, revision)
                except BaseException as exc:
                    failure.append(exc)
                    raise

            outcome = eg.deliver(request, sink, designated_destination=self.destination)
            if not outcome.ok:
                self._failed(failure[0] if failure else RuntimeError(outcome.code))
                return DrainReport("failed", outcome.code)
            sent = set(ids)
            acks = [t for t, card in owner.items() if card in sent]
            # a gone comment no card can be named for: carried only once every card was re-sent
            if resync and not refused and board <= sent:
                acks += resync
            self._ack(acks)
            break

        # tombstones: ids only; a key whose card is gone rides on its card's tombstone, and a card the
        # boundary refused is tombstoned too (it may hold an older copy, or a gone comment, there)
        if (tomb or refused) and self._window_count() >= self.budget_per_hour:
            return DrainReport("deferred_budget")  # the graph took the last slot: the tombstone waits
        if tomb or refused:
            enrollment, outcome = eg.enrollment_gate(self.board, designated_destination=self.destination)
            if enrollment is None:
                return DrainReport("refused", outcome.code)
            body = json.dumps({"schema": TOMBSTONE_SCHEMA, "namespace": self.namespace,
                               "ids": sorted(set(tomb.values()) | refused)}, sort_keys=True,
                              separators=(",", ":")).encode("ascii")
            try:
                self._post("/v1/tombstone", body, revision)
            except BaseException as exc:
                self._failed(exc)
                return DrainReport("failed", "tombstone")
            acks = list(tomb) + [t for t, card in owner.items() if card in refused]
            if resync and refused and board <= sent | refused:
                acks += resync
            self._ack(acks)
        self.failures = 0
        return DrainReport("sent")
