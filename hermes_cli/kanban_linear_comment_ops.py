"""Linear comment append: offline pending-operation store (t_ee4dc330).

OFFLINE, opt-in primitive. Nothing calls it yet: no network, no credentials, no CLI or config, no dispatch. It
holds the identity of one comment append so that a send whose response was lost can be retried or reconciled
without a second, different comment, and so that success is recorded only from a matching remote readback.

Why: a create that reuses the same client-chosen comment UUID can come back as failed while the comment already
exists remotely. Mutation success (or failure) is therefore never the receipt; a scoped readback is.

Flow (the caller owns every network step):

1. :func:`reserve` BEFORE any send. The caller passes an opaque, stable invocation UUID of its own (not the body,
   not a task or run id), the trusted :class:`~hermes_cli.kanban_linear_intake.Enrollment`, the issue UUID, the
   actor and the exact body. The store mints a random v4 comment UUID, writes it with the scope, the actor and the
   SHA-256 of the body's exact UTF-8 bytes, and COMMITS before returning. The body itself is never stored.
2. The caller sends the comment with ``id = reservation.comment_id``.
3. The caller reads the comment back and calls :func:`confirm` with that readback. Only an exact match on comment
   id, workspace, team, issue, actor and body hash moves the operation to :data:`CONFIRMED`.

Replays: the same invocation with the same inputs (after a restart, or racing in another process) returns the
same comment id and its current status; a confirmed operation stays confirmed. The same invocation with any
changed scope, actor or body raises :class:`CommentOpConflict` and leaves the stored row untouched. A different
invocation with identical text gets its own comment id.

Limits: no remote API, no automatic retry, no resend. The store has no payload, so a pending operation is finished
only by the caller resubmitting the same body (same invocation) or by reconciling it from a readback; use
:func:`list_pending` to find them. Errors never include the body, and storage failures raise
:class:`CommentOpStorageError`.
"""
from __future__ import annotations

import hashlib
import re
import sqlite3
import time
import uuid
from dataclasses import dataclass
from os import PathLike, fspath
from typing import List, Optional, Union

from hermes_cli.kanban_linear_intake import Enrollment
from hermes_cli.sqlite_safe_read import connect_tracked

DB_FILENAME = "linear-comment-ops.db"
PENDING = "pending"
CONFIRMED = "confirmed"

_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_SCOPE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_SURROGATE_RE = re.compile("[\ud800-\udfff]")
_SYNC_EXTRA = 3  # PRAGMA synchronous = EXTRA: the rollback journal's directory is synced on every commit too

# ``seq`` is the explicit INTEGER PRIMARY KEY so insertion order survives VACUUM (implicit rowids may not).
_DDL = (
    "CREATE TABLE IF NOT EXISTS linear_comment_ops ("
    " seq INTEGER PRIMARY KEY AUTOINCREMENT,"
    " invocation_id TEXT NOT NULL UNIQUE,"
    " comment_id TEXT NOT NULL UNIQUE,"
    " enrollment_id TEXT NOT NULL,"
    " workspace_id TEXT NOT NULL,"
    " team_id TEXT NOT NULL,"
    " issue_id TEXT NOT NULL,"
    " actor TEXT NOT NULL,"
    " body_sha256 TEXT NOT NULL,"
    " status TEXT NOT NULL CHECK (status IN ('pending', 'confirmed')),"
    " reserved_at INTEGER NOT NULL,"
    " confirmed_at INTEGER)"
)
_COLS = ("invocation_id, comment_id, enrollment_id, workspace_id, team_id, issue_id, actor, body_sha256, status, "
         "reserved_at, confirmed_at")

StorePath = Union[str, "PathLike[str]"]


class CommentOpInputError(ValueError):
    """An identifier, actor or body is malformed. Nothing is written."""


class CommentOpConflict(RuntimeError):
    """The invocation is already reserved with a different scope, actor or body. The stored row is unchanged."""


class CommentOpUnknown(LookupError):
    """No reservation exists for this invocation."""


class CommentReceiptMismatch(RuntimeError):
    """The readback does not match the reservation. Nothing is confirmed."""


class CommentOpStorageError(RuntimeError):
    """The store file could not be opened, read or committed."""


@dataclass(frozen=True)
class CommentOp:
    """One reserved comment append. Carries the body's hash, never the body."""
    invocation_id: str
    comment_id: str
    enrollment_id: str
    workspace_id: str
    team_id: str
    issue_id: str
    actor: str
    body_sha256: str
    status: str               # PENDING | CONFIRMED
    reserved_at: int
    confirmed_at: Optional[int] = None


@dataclass(frozen=True)
class CommentReadback:
    """What the caller read back from the provider for one comment."""
    comment_id: str
    workspace_id: str
    team_id: str
    issue_id: str
    actor: str
    body: str


def body_sha256(body: str) -> str:
    """SHA-256 hex of the exact UTF-8 bytes: no newline or Unicode normalisation."""
    return hashlib.sha256(_check_body(body).encode("utf-8")).hexdigest()


def _check_body(body: object) -> str:
    if not isinstance(body, str) or _SURROGATE_RE.search(body):
        raise CommentOpInputError("linear comment op: body is not a well-formed string; refused")
    return body


def _uuid(value: object, name: str) -> str:
    v = value.strip().lower() if isinstance(value, str) else ""
    if not _UUID_RE.fullmatch(v):
        raise CommentOpInputError(f"linear comment op: {name} is not a UUID; refused")
    return v


def _scope(value: object, name: str) -> str:
    if not isinstance(value, str) or not _SCOPE_RE.fullmatch(value):
        raise CommentOpInputError(f"linear comment op: {name} is missing or malformed; refused")
    return value


def _canon_id(value: str) -> str:
    """Canonical lowercase hyphenated form of a UUID-shaped id; any other id unchanged."""
    try:
        return str(uuid.UUID(value))
    except ValueError:
        return value


def _connect(path: StorePath) -> sqlite3.Connection:
    # Refuse transient and URI names before SQLite sees them: whether "file:..." is parsed as a URI depends on
    # the SQLite build, and a build without URI support creates a literal file named after the URI.
    name = fspath(path) if isinstance(path, (str, PathLike)) else path
    if not isinstance(name, str) or name.strip() in ("", ":memory:") or name.lstrip().lower().startswith("file:"):
        raise CommentOpStorageError("linear comment op: store is not a durable file path")
    # isolation_level=None: every transaction below is an explicit BEGIN IMMEDIATE ... COMMIT.
    try:
        conn = connect_tracked(name, timeout=30.0, isolation_level=None)
    except sqlite3.Error as exc:
        raise CommentOpStorageError(f"linear comment op: cannot open store ({type(exc).__name__})") from None
    try:
        # An in-memory or temp database (":memory:", "", a mode=memory URI) has no file behind "main" and
        # would hand out a comment id that dies with the process: refuse it before any write.
        main = [r for r in conn.execute("PRAGMA database_list").fetchall() if r[1] == "main"]
        if not main or not main[0][2]:
            raise CommentOpStorageError("linear comment op: store is not a durable file")
        conn.execute(f"PRAGMA synchronous = {_SYNC_EXTRA}")
        applied = conn.execute("PRAGMA synchronous").fetchone()
        if not applied or applied[0] != _SYNC_EXTRA:
            raise CommentOpStorageError("linear comment op: synchronous=EXTRA not applied; refused")
        conn.execute(_DDL)
    except sqlite3.Error as exc:
        conn.close()
        raise CommentOpStorageError(f"linear comment op: store unusable ({type(exc).__name__}: {exc})") from None
    except CommentOpStorageError:
        conn.close()
        raise
    return conn


def _get(conn: sqlite3.Connection, invocation_id: str) -> Optional[CommentOp]:
    row = conn.execute(f"SELECT {_COLS} FROM linear_comment_ops WHERE invocation_id = ?", (invocation_id,)).fetchone()
    return CommentOp(*row) if row else None


def _storage(exc: sqlite3.Error) -> CommentOpStorageError:
    # sqlite messages never contain bound parameters, so they cannot echo the body.
    return CommentOpStorageError(f"linear comment op: storage failure ({type(exc).__name__}: {exc})")


def reserve(path: StorePath, invocation_id: str, enrollment: Enrollment, issue_id: str, actor: str,
            body: str) -> CommentOp:
    """Durably reserve (or return the existing) comment UUID for one invocation. Call BEFORE any send."""
    inv = _uuid(invocation_id, "invocation_id")
    issue = _uuid(issue_id, "issue_id")
    enr = tuple(_scope(getattr(enrollment, n, None), f"enrollment {n}")
                for n in ("enrollment_id", "workspace_id", "team_id"))
    act = _scope(actor, "actor")
    digest = body_sha256(body)
    if inv == issue or inv in {_canon_id(x) for x in enr}:
        raise CommentOpInputError("linear comment op: invocation_id must be its own identifier; refused")
    want = (*enr, issue, act, digest)
    conn = _connect(path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            have = _get(conn, inv)
            if have is None:
                conn.execute(
                    f"INSERT INTO linear_comment_ops ({_COLS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)",
                    (inv, str(uuid.uuid4()), *want, PENDING, int(time.time())))
                have = _get(conn, inv)
            elif (have.enrollment_id, have.workspace_id, have.team_id, have.issue_id, have.actor,
                  have.body_sha256) != want:
                conn.execute("ROLLBACK")
                raise CommentOpConflict(
                    "linear comment op: invocation already reserved with a different scope, actor or body; "
                    "refused, original unchanged")
            conn.execute("COMMIT")
        except sqlite3.Error:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        return have
    except sqlite3.Error as exc:
        raise _storage(exc) from None
    finally:
        conn.close()


def lookup(path: StorePath, invocation_id: str) -> Optional[CommentOp]:
    inv = _uuid(invocation_id, "invocation_id")
    conn = _connect(path)
    try:
        return _get(conn, inv)
    except sqlite3.Error as exc:
        raise _storage(exc) from None
    finally:
        conn.close()


def list_pending(path: StorePath) -> List[CommentOp]:
    """Every reservation not yet confirmed by a readback, in reservation (insertion) order: the worklist."""
    conn = _connect(path)
    try:
        rows = conn.execute(f"SELECT {_COLS} FROM linear_comment_ops WHERE status = ? "
                            "ORDER BY seq", (PENDING,)).fetchall()
        return [CommentOp(*r) for r in rows]
    except sqlite3.Error as exc:
        raise _storage(exc) from None
    finally:
        conn.close()


def confirm(path: StorePath, invocation_id: str, readback: CommentReadback) -> CommentOp:
    """Mark the reservation confirmed iff ``readback`` matches it exactly. Idempotent for a matching readback."""
    inv = _uuid(invocation_id, "invocation_id")
    got = (_uuid(readback.comment_id, "readback comment_id"),
           _scope(readback.workspace_id, "readback workspace_id"),
           _scope(readback.team_id, "readback team_id"),
           _uuid(readback.issue_id, "readback issue_id"),
           _scope(readback.actor, "readback actor"),
           body_sha256(readback.body))
    conn = _connect(path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            have = _get(conn, inv)
            if have is None:
                conn.execute("ROLLBACK")
                raise CommentOpUnknown("linear comment op: no reservation for this invocation")
            if (have.comment_id, have.workspace_id, have.team_id, have.issue_id, have.actor,
                    have.body_sha256) != got:
                conn.execute("ROLLBACK")
                raise CommentReceiptMismatch(
                    "linear comment op: readback does not match the reservation; not confirmed")
            if have.status != CONFIRMED:
                conn.execute("UPDATE linear_comment_ops SET status = ?, confirmed_at = ? "
                             "WHERE invocation_id = ? AND status = ?", (CONFIRMED, int(time.time()), inv, PENDING))
                have = _get(conn, inv)
            conn.execute("COMMIT")
        except sqlite3.Error:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        return have
    except sqlite3.Error as exc:
        raise _storage(exc) from None
    finally:
        conn.close()
