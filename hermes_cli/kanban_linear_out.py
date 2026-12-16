"""Linear backend, OUT half (prototype, shipped OFF): pending from captured revisions, confirmed flush, claim gate.

Design v0.4 (t_dfee554a), with owner ruling Q3 = option B. Nothing in the runtime constructs a :class:`Gate` or
calls :func:`enroll`, and no config key does: a board is "enrolled" for this slice only when a caller passes a
:class:`Gate` to a kanban verb (``claim_task``, ``archive_task``, ``delete_task``, ``delete_archived_task``). With
no gate those verbs run exactly as before. No network, no credentials: the transports are injected.

* **Pending is derived (P1).** The capture triggers (:mod:`hermes_cli.kanban_db_capture`) stamp every changed
  card, comment and link with a generation inside the writer's own transaction. A card is pending exactly when one
  of its keys (the card, its comments, a link with the card at either end) has a captured generation newer than the
  generation this module confirmed for it. There is no pending flag to set or forget: a process killed between the
  verb's commit and the send leaves the card pending. The capture's own ``ack`` is never called here, so the
  mirror sender's dirty hint is untouched.
* **Flush confirms only on a matching readback (P2).** :func:`flush` sends the card's unconfirmed revisions oldest
  generation first through ``transport.send``, reads each back with ``transport.read`` and confirms the generation
  only when the read equals what was sent (title and description compared after :func:`normalize`, every other
  field exactly). A raised send, a raised or empty read leaves the card :data:`PENDING`; a read that differs is a
  :data:`CONFLICT` (sticky, never resent). The remote id of a key is derived once (uuid5 of the enrollment id,
  kind and key) and stored before the first send, so an uncertain create is only ever repeated under the SAME id,
  and every delivery reads first: a write that already landed is confirmed with no second send.
* **The claim is the one gate (P3).** :meth:`Gate.claim_refusal` names why an enrolled card may not be claimed:
  ``linear_conflict`` / ``linear_pending`` for the card, ``linear_parent_conflict`` / ``linear_parent_pending``
  for a parent over a link kind that gates readiness (``kanban_db.GATING_LINK_KINDS``, NULL kind = default),
  whatever that parent's status. ``claim_task`` checks it inside its write transaction.
* **Agent text edits are written directly, with detect-and-hold (P4, Q3 option B).** Per card and field (title,
  description) the store keeps the hash of the normalized text last confirmed equal on both sides. Before a card
  send, a field whose remote hash differs from that stored hash was changed by a person: nothing is sent, the card
  is held in conflict and ONE comment carrying the agent's intended text and the text found is appended through
  the merged :class:`~hermes_cli.kanban_linear_append.AppendCoordinator`. A readback after the send that differs
  holds the card the same way; the write is never retried on its own. :func:`clear_conflict` is the only way out:
  explicit, after two equal reads, naming which text stands. The exact source bytes travel in the revision payload.
* **Tombstone before removal (P5).** :meth:`Gate.tombstone` sends a ``tombstone`` record for the card and reads it
  back before archive or delete touch the row; anything short of an exact readback raises
  :class:`TombstoneUnconfirmed` and the verb changes nothing.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid
from dataclasses import dataclass
from typing import Any, Optional, Protocol

from hermes_cli import kanban_db_capture as cap

CONFIRMED, PENDING, CONFLICT = "confirmed", "pending", "conflict"
REFUSE_PENDING, REFUSE_CONFLICT = "linear_pending", "linear_conflict"
REFUSE_PARENT_PENDING, REFUSE_PARENT_CONFLICT = "linear_parent_pending", "linear_parent_conflict"
TEXT_FIELDS = ("title", "body")  # body = the Linear description
COMMENT_WORKER = "kanban-linear-out"
_ID_NS = uuid.UUID("0b9f3c52-7a1e-5d44-8c2f-61e0a9d4b7c3")
_BULLET = re.compile(r"^(\s*)[*+](?=\s)")

_SCHEMA = (
    # The remote id of a key, written before its first send and never changed (generation: the first one sent).
    "CREATE TABLE IF NOT EXISTS kanban_linear_out_sent ("
    " kind TEXT NOT NULL, key TEXT NOT NULL, remote_id TEXT NOT NULL, generation INTEGER NOT NULL,"
    " PRIMARY KEY (kind, key))",
    # The newest generation of a key Linear was read back to hold.
    "CREATE TABLE IF NOT EXISTS kanban_linear_out_confirmed ("
    " kind TEXT NOT NULL, key TEXT NOT NULL, generation INTEGER NOT NULL, PRIMARY KEY (kind, key))",
    # A readback that differed, or a person edit found before a send: sticky until clear_conflict.
    "CREATE TABLE IF NOT EXISTS kanban_linear_out_conflict ("
    " kind TEXT NOT NULL, key TEXT NOT NULL, generation INTEGER NOT NULL, reason TEXT NOT NULL,"
    " comment_handle TEXT, PRIMARY KEY (kind, key))",
    # Hash of the normalized text last confirmed equal on both sides, per card and text field.
    "CREATE TABLE IF NOT EXISTS kanban_linear_out_text ("
    " card TEXT NOT NULL, field TEXT NOT NULL, hash TEXT NOT NULL, PRIMARY KEY (card, field))",
)


class LinearOutRefused(RuntimeError):
    """A kanban verb or operation refused on an enrolled board; ``code`` is the fixed reason."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class TombstoneUnconfirmed(LinearOutRefused):
    """Archive/delete refused: the tombstone was not read back from Linear."""


@dataclass(frozen=True)
class Revision:
    kind: str  # card | comment | link | tombstone
    key: str
    generation: int
    remote_id: str
    payload: dict  # exact source bytes; normalization is only ever applied to compare


@dataclass(frozen=True)
class Outcome:
    status: str  # CONFIRMED | PENDING | CONFLICT
    reason: str = ""
    sent: int = 0
    confirmed: int = 0


class Transport(Protocol):
    def send(self, revision: Revision) -> Any:
        """Write ``revision.payload`` under ``revision.remote_id``. The result is ignored; raising = uncertain."""

    def read(self, kind: str, remote_id: str) -> Optional[dict]:
        """The payload Linear holds for ``remote_id`` now; None = not visible (yet); raising = read outage."""


def normalize(text: Optional[str]) -> str:
    """What Linear does to a description before storing it, as far as this slice models it: CRLF/CR to LF,
    trailing spaces and tabs dropped per line, ``*``/``+`` bullets written as ``-``, outer blank lines dropped."""
    lines = (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return "\n".join(_BULLET.sub(r"\1-", line.rstrip(" \t")) for line in lines).strip("\n")


def text_hash(text: Optional[str]) -> str:
    return hashlib.sha256(normalize(text).encode("utf-8")).hexdigest()


def enroll(conn: sqlite3.Connection, namespace: str) -> cap.Enrollment:
    """Create the OUT tables, then enroll capture (schema, triggers, snapshot: every card starts pending)."""
    if conn.in_transaction:
        raise cap.CaptureError("enroll needs a connection with no open transaction")
    for sql in _SCHEMA:
        _write(conn, sql, ())
    return cap.enroll(conn, namespace)


_CARD_KEYS = (
    "SELECT d.kind, d.key, d.generation FROM kanban_capture_dirty d "
    "LEFT JOIN kanban_linear_out_confirmed c ON c.kind = d.kind AND c.key = d.key "
    "WHERE (c.generation IS NULL OR c.generation < d.generation) AND ("
    " (d.kind = 'card' AND d.key = :id)"
    " OR (d.kind = 'comment' AND d.key IN (SELECT CAST(id AS TEXT) FROM task_comments WHERE task_id = :id"
    "  UNION SELECT CAST(comment_id AS TEXT) FROM kanban_capture_retained WHERE task_id = :id))"
    " OR (d.kind = 'link' AND (substr(d.key, 1, length(:id) + 1) = :id || '>'"
    "  OR substr(d.key, -length(:id) - 1) = '>' || :id))) "
    "ORDER BY d.generation, d.kind, d.key"
)


def unconfirmed(conn: sqlite3.Connection, card: str) -> list[tuple[str, str, int]]:
    """``(kind, key, generation)`` of every captured revision of ``card`` Linear has not confirmed."""
    return [(str(k), str(key), int(g)) for k, key, g in conn.execute(_CARD_KEYS, {"id": card}).fetchall()]


def _conflicted(conn: sqlite3.Connection, card: str) -> bool:
    keys = [(k, key) for k, key, _ in unconfirmed(conn, card)] + [("card", card), ("tombstone", card)]
    return any(conn.execute("SELECT 1 FROM kanban_linear_out_conflict WHERE kind = ? AND key = ?", kk).fetchone()
               for kk in keys)


def card_state(conn: sqlite3.Connection, card: str) -> str:
    """CONFLICT, PENDING or CONFIRMED for ``card`` on an enrolled board. Read only."""
    if _conflicted(conn, card):
        return CONFLICT
    return PENDING if unconfirmed(conn, card) else CONFIRMED


def is_pending(conn: sqlite3.Connection, card: str) -> bool:
    return card_state(conn, card) != CONFIRMED


def _payload(kind: str, key: str, state: Optional[dict]) -> dict:
    if state is None:
        return {"kind": kind, "key": key, "deleted": True}
    return {"kind": kind, "key": key, "state": json.loads(json.dumps(state, sort_keys=True))}


def _write(conn: sqlite3.Connection, sql: str, params: tuple) -> None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(sql, params)
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _remote_id(conn: sqlite3.Connection, enrollment_id: str, kind: str, key: str, generation: int) -> str:
    """The key's remote id: stored before its first send, reused for every later send of any generation."""
    row = conn.execute("SELECT remote_id FROM kanban_linear_out_sent WHERE kind = ? AND key = ?",
                       (kind, key)).fetchone()
    if row is not None:
        return str(row[0])
    rid = str(uuid.uuid5(_ID_NS, f"{enrollment_id}:{kind}:{key}"))
    _write(conn, "INSERT INTO kanban_linear_out_sent (kind, key, remote_id, generation) VALUES (?, ?, ?, ?)",
           (kind, key, rid, generation))
    return rid


def _texts(payload: Optional[dict]) -> Optional[dict]:
    state = (payload or {}).get("state")
    return {f: state.get(f) for f in TEXT_FIELDS} if isinstance(state, dict) and "title" in state else None


def _matches(remote: Optional[dict], sent: dict) -> bool:
    """Text fields equal after normalization, everything else exactly."""
    if remote is None or _texts(sent) is None or _texts(remote) is None:
        return remote == sent
    strip = lambda p: {**p, "state": {k: v for k, v in p["state"].items() if k not in TEXT_FIELDS}}  # noqa: E731
    return strip(remote) == strip(sent) and all(
        normalize(_texts(remote)[f]) == normalize(_texts(sent)[f]) for f in TEXT_FIELDS)


def _confirm(conn: sqlite3.Connection, rev: Revision) -> None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("INSERT INTO kanban_linear_out_confirmed (kind, key, generation) VALUES (?, ?, ?) "
                     "ON CONFLICT (kind, key) DO UPDATE SET generation = max(generation, excluded.generation)",
                     (rev.kind, rev.key, rev.generation))
        for field, text in (_texts(rev.payload) or {}).items():
            conn.execute("INSERT OR REPLACE INTO kanban_linear_out_text (card, field, hash) VALUES (?, ?, ?)",
                         (rev.key, field, text_hash(text)))
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _person_edited(conn: sqlite3.Connection, card: str, remote: Optional[dict]) -> bool:
    found = _texts(remote)
    if found is None:
        return False
    stored = dict(conn.execute("SELECT field, hash FROM kanban_linear_out_text WHERE card = ?", (card,)).fetchall())
    return any(f in stored and stored[f] != text_hash(found[f]) for f in TEXT_FIELDS)


def _hold(conn: sqlite3.Connection, rev: Revision, remote: Optional[dict], reason: str, comments: Any) -> None:
    """Record the conflict, then append ONE comment with the intended and the found text (card revisions)."""
    _write(conn, "INSERT OR REPLACE INTO kanban_linear_out_conflict (kind, key, generation, reason) "
           "VALUES (?, ?, ?, ?)", (rev.kind, rev.key, rev.generation, reason))
    intended, found = _texts(rev.payload), _texts(remote)
    if comments is None or intended is None:
        return
    parts = [f"kanban: held ({reason}). The agent's write and the text in Linear differ; Linear is left as found."]
    for f in TEXT_FIELDS:
        label = "description" if f == "body" else f
        parts += [f"--- {label}, intended by the agent:", intended[f] or "",
                  f"--- {label}, found in Linear:", (found or {}).get(f) or ""]
    try:
        out = comments.begin(rev.remote_id, "\n".join(parts), worker_id=COMMENT_WORKER)
        handle = getattr(out, "handle", None)
    except Exception:
        handle = None  # never re-begun automatically: a second begin is a second comment
    if handle:
        _write(conn, "UPDATE kanban_linear_out_conflict SET comment_handle = ? WHERE kind = ? AND key = ?",
               (handle, rev.kind, rev.key))


def _deliver(conn: sqlite3.Connection, transport: Transport, rev: Revision, comments: Any = None
             ) -> tuple[str, str, int]:
    """Read first, check for a person edit, send once under the stored id, read back. ``(status, reason, sends)``."""
    try:
        remote = transport.read(rev.kind, rev.remote_id)
    except Exception:
        return PENDING, "read_failed", 0
    if _matches(remote, rev.payload):
        _confirm(conn, rev)
        return CONFIRMED, "", 0
    if rev.kind == "card" and _person_edited(conn, rev.key, remote):
        _hold(conn, rev, remote, "person_edit", comments)
        return CONFLICT, "person_edit", 0
    before, reason = remote, "readback_absent"
    try:
        transport.send(rev)
    except Exception:
        reason = "send_uncertain"
    try:
        remote = transport.read(rev.kind, rev.remote_id)
    except Exception:
        return PENDING, "read_failed", 1
    if _matches(remote, rev.payload):
        _confirm(conn, rev)
        return CONFIRMED, "", 1
    if remote is None or (reason == "send_uncertain" and remote == before):
        return PENDING, reason, 1  # nothing visible, or a raised send that changed nothing: not landed (yet)
    _hold(conn, rev, remote, "readback_mismatch", comments)
    return CONFLICT, "readback_mismatch", 1


def flush(conn: sqlite3.Connection, card: str, transport: Transport, *, comments: Any = None) -> Outcome:
    """Send ``card``'s unconfirmed revisions in generation order; stop at the first one not confirmed.
    ``comments``: the append coordinator that carries the one hold comment (None: hold without a comment)."""
    enr = cap.enrollment(conn)
    if enr is None:
        raise cap.CaptureUnsupported("board is not enrolled for capture")
    if _conflicted(conn, card):
        return Outcome(CONFLICT, "conflict_recorded")
    conn.execute("BEGIN")  # one read transaction: keys and the states they carry agree
    try:
        cap._verify(conn, enr.namespace, enr.enrollment_id)
        todo = [(k, key, g, cap._state(conn, k, key)) for k, key, g in unconfirmed(conn, card)]
    finally:
        if conn.in_transaction:
            conn.execute("COMMIT")
    sent = done = 0
    for kind, key, gen, state in todo:
        rev = Revision(kind, key, gen, _remote_id(conn, enr.enrollment_id, kind, key, gen), _payload(kind, key, state))
        status, reason, sends = _deliver(conn, transport, rev, comments)
        sent += sends
        if status != CONFIRMED:
            return Outcome(status, reason, sent, done)
        done += 1
    # A write committed after the read above leaves a newer generation: still pending.
    return Outcome(PENDING if unconfirmed(conn, card) else CONFIRMED, "", sent, done)


def clear_conflict(conn: sqlite3.Connection, card: str, transport: Transport, *, stands: str) -> dict:
    """Explicitly clear ``card``'s conflict once two reads of its Linear text agree; ``stands`` records which text
    stands. ``agent``: the next flush sends the agent's text over what was found. ``person``: the agent's revision
    is superseded (confirmed as is) and the caller applies the returned found text through the normal verb."""
    if stands not in ("agent", "person"):
        raise ValueError("stands must be 'agent' or 'person'")
    row = conn.execute("SELECT remote_id FROM kanban_linear_out_sent WHERE kind = 'card' AND key = ?",
                       (card,)).fetchone()
    first, second = (transport.read("card", str(row[0])) if row else None for _ in range(2))
    found = _texts(first)
    if found is None or first != second:
        raise LinearOutRefused("linear_conflict_unstable", f"refused: {card}'s Linear text is not stable or absent")
    conn.execute("BEGIN IMMEDIATE")
    try:
        for f in TEXT_FIELDS:
            conn.execute("INSERT OR REPLACE INTO kanban_linear_out_text (card, field, hash) VALUES (?, ?, ?)",
                         (card, f, text_hash(found[f])))
        held = conn.execute("SELECT generation FROM kanban_linear_out_conflict WHERE kind = 'card' AND key = ?",
                            (card,)).fetchone()
        if stands == "person" and held is not None:
            conn.execute("INSERT INTO kanban_linear_out_confirmed (kind, key, generation) VALUES ('card', ?, ?) "
                         "ON CONFLICT (kind, key) DO UPDATE SET generation = max(generation, excluded.generation)",
                         (card, int(held[0])))
        conn.execute("DELETE FROM kanban_linear_out_conflict WHERE kind = 'card' AND key = ?", (card,))
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return found


@dataclass(frozen=True)
class Gate:
    """An enrolled board for this process: pass it to a kanban verb as ``linear_out=``."""

    transport: Transport

    def _enrollment(self, conn: sqlite3.Connection) -> cap.Enrollment:
        enr = cap.enrollment(conn)
        if enr is None:
            raise cap.CaptureUnsupported("linear_out gate on a board that is not enrolled for capture")
        return cap._verify(conn, enr.namespace, enr.enrollment_id)

    def claim_refusal(self, conn: sqlite3.Connection, task_id: str) -> Optional[str]:
        """The fixed reason ``task_id`` may not be claimed, or None. Runs inside the claim's write txn."""
        self._enrollment(conn)
        state = card_state(conn, task_id)
        if state != CONFIRMED:
            return REFUSE_CONFLICT if state == CONFLICT else REFUSE_PENDING
        from hermes_cli.kanban_db import DEFAULT_LINK_KIND, GATING_LINK_KINDS
        marks = ", ".join("?" for _ in GATING_LINK_KINDS)
        parents = [str(r[0]) for r in conn.execute(
            f"SELECT parent_id FROM task_links WHERE child_id = ? AND COALESCE(kind, ?) IN ({marks}) "
            "ORDER BY parent_id", (task_id, DEFAULT_LINK_KIND, *GATING_LINK_KINDS)).fetchall()]
        states = [card_state(conn, p) for p in parents]
        if CONFLICT in states:
            return REFUSE_PARENT_CONFLICT
        return REFUSE_PARENT_PENDING if PENDING in states else None

    def tombstone(self, conn: sqlite3.Connection, task_id: str) -> None:
        """Write and read back the card's tombstone; raise :class:`TombstoneUnconfirmed` unless it is confirmed."""
        enr = self._enrollment(conn)
        if conn.execute("SELECT 1 FROM tasks WHERE id = ?", (task_id,)).fetchone() is None:
            return  # nothing to remove: the verb reports not-found itself
        gen = enr.revision
        rev = Revision("tombstone", task_id, gen, _remote_id(conn, enr.enrollment_id, "tombstone", task_id, gen),
                       {"kind": "tombstone", "key": task_id, "tombstone": True})
        status, reason, _ = _deliver(conn, self.transport, rev)
        if status != CONFIRMED:
            raise TombstoneUnconfirmed(
                f"linear_tombstone_{status}",
                f"refused: the tombstone for {task_id} was not confirmed in Linear ({reason}); the card is unchanged",
            )
