"""Durable revisioned capture of card-record changes on an ENROLLED board (store slice 2, S2-B).

A board is captured only after :func:`enroll` ran on it. Nothing in the runtime calls
:func:`enroll` and nothing on a kanban verb path imports this module: an unenrolled board has no
capture table, no capture trigger and pays no DDL, init or per-write cost. This module sends
nothing anywhere; it is the local half a later one-way mirror would read.

What enrollment installs, in ONE ``BEGIN IMMEDIATE`` transaction (schema + snapshot together, so a
crash leaves either a fully enrolled board or an untouched one):

* ``kanban_capture_meta``      one row: the stable enrollment ``namespace`` (given by the caller),
  a random ``enrollment_id``, the board ``revision`` counter and a ``paused`` flag.
* ``kanban_capture_dirty``     one row per logical key with changes not yet acknowledged:
  ``(kind, key, generation)``; ``kind`` is ``card`` (``tasks.id``), ``comment``
  (``task_comments.id``) or ``link`` (``<parent_id>><child_id>``). A link deletion also
  stores the removed kind on that exact dirty generation; legacy rows have no such evidence.
* ``kanban_capture_retained``  comment rows a same-source retention move took out of
  ``task_comments`` while their card still exists. A retention move is not a delete: the logical
  comment is kept here and its key is not marked dirty.
* triggers on ``tasks``, ``task_comments`` and ``task_links`` (``CAPTURE_TRIGGERS``).
* the snapshot: every existing card, comment and link marked dirty at generation 1.

Capture is in the writer's own transaction (SQLite triggers), so it covers every producer that
writes the tables (the verbs, worker tools, CLI, and raw SQL from any other connection) and commits
or rolls back with the change. Each captured change bumps ``revision`` and stamps the key with it:
a key's ``generation`` names the newest committed state of that key.

Card record = ``title, body, status, assignee, priority``. A write that changes none of them
(heartbeats, claim lock/expiry, worker pid, run pointer, model/workspace fields...) captures
nothing; a status transition (claim ``ready -> running``, block, complete, archive) is captured.

Tombstones are read-time: a dirty key whose source row is gone, or whose card is gone, reads as
``state=None``. A card delete (through the verbs or a raw ``DELETE FROM tasks`` that leaves orphan
rows) also tombstones the card's comments (hot and retained) and links.

:func:`read_batch` returns dirty keys with their generation and current state from ONE read
transaction; :func:`ack` clears a key only if its generation is still the one delivered (CAS), so
a newer change committed after the read stays dirty. Pausing (:func:`set_paused`) is a flag for a
sender; capture never consults it and nothing is skipped while paused.

Fail closed: :func:`read_batch` and :func:`ack` raise :class:`CaptureUnsupported` when the
enrollment is missing, belongs to another namespace or enrollment id, any capture trigger is
missing or altered (a table rebuild, a restore of an older or foreign file, a hand edit), or an
acknowledged generation is newer than the board's revision (the file went back in time). They
never guess past an epoch they cannot prove.
"""
from __future__ import annotations

import contextlib
import json
import re
import sqlite3
import time
import uuid
from dataclasses import dataclass
from typing import Any, Iterable, Iterator, Optional

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_archive_read import MOVED_TABLE
from hermes_cli.kanban_comment_archive import bring_back

KINDS = ("card", "comment", "link")
CARD_COLUMNS = ("title", "body", "status", "assignee", "priority")
_NAMESPACE_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")


class CaptureError(RuntimeError):
    """Enrollment refused (bad namespace, already enrolled elsewhere, open transaction)."""


class CaptureUnsupported(CaptureError):
    """The board's capture state cannot be trusted for this caller: fail closed."""


@dataclass(frozen=True)
class Enrollment:
    namespace: str
    enrollment_id: str
    revision: int
    paused: bool


@dataclass(frozen=True)
class Item:
    kind: str
    key: str
    generation: int
    state: Optional[dict]  # None = tombstone (the logical record is gone)


@dataclass(frozen=True)
class CheckpointProjection:
    """Local source rows only; no outbound identities or confirmation receipts."""

    cards: list[tuple[str, str, str | None]]
    comments: list[tuple[int, str, str, str, int]]   # id, task_id, body, author, created_at (as stored)
    links: list[tuple[str, str, str]]
    # The card's status and priority as the record names them (informational, never an execution state).
    records: dict[str, tuple[str, int]]


def checkpoint_projection(conn: sqlite3.Connection) -> CheckpointProjection:
    """Read the source rows in bulk on the publisher's existing transaction."""
    if not conn.in_transaction:
        raise RuntimeError("checkpoint projection requires an open transaction")
    return CheckpointProjection(
        records={row[0]: (row[1], row[2]) for row in conn.execute("SELECT id,status,priority FROM tasks")},
        cards=[tuple(row) for row in conn.execute("SELECT id,title,body FROM tasks")],
        comments=[tuple(row) for row in conn.execute(
            "SELECT id,task_id,body,author,created_at FROM task_comments UNION ALL "
            "SELECT comment_id,task_id,body,author,created_at FROM kanban_capture_retained r WHERE NOT EXISTS "
            "(SELECT 1 FROM task_comments c WHERE c.id=r.comment_id)"
        )],
        links=[tuple(row) for row in conn.execute("SELECT parent_id,child_id,kind FROM task_links")],
    )


_SCHEMA = (
    "CREATE TABLE kanban_capture_meta ("
    " singleton INTEGER PRIMARY KEY CHECK (singleton = 1),"
    " namespace TEXT NOT NULL, enrollment_id TEXT NOT NULL,"
    " revision INTEGER NOT NULL, paused INTEGER NOT NULL DEFAULT 0, enrolled_at INTEGER NOT NULL)",
    "CREATE TABLE kanban_capture_dirty ("
    " kind TEXT NOT NULL CHECK (kind IN ('card','comment','link')),"
    " key TEXT NOT NULL, generation INTEGER NOT NULL, removed_kind TEXT, PRIMARY KEY (kind, key))",
    "CREATE TABLE kanban_capture_retained ("
    " comment_id INTEGER PRIMARY KEY, task_id TEXT NOT NULL, author TEXT NOT NULL,"
    " body TEXT NOT NULL, created_at INTEGER NOT NULL)",
)


_LINEAR_INACTIVE = ("done", "archived", "cancelled")   # P2: a card in one of these is not active
# Active first (t_e5c02eab): the link kinds that make a parent REQUIRED by its child, the kernel's
# ``kanban_db.GATING_LINK_KINDS`` (NULL kind = ``blocks``). Inclusion walks child -> parent over these only: a closed
# descendant, or a ``derived-from`` link alone, never admits a card.
_INACTIVE_SQL = ", ".join(repr(s) for s in _LINEAR_INACTIVE)
_REQUIRED_SQL = ", ".join(repr(s) for s in kb.GATING_LINK_KINDS)
_SEED = (f"status NOT IN ({_INACTIVE_SQL})"
         " OR id NOT IN (SELECT card FROM kanban_linear_out_excluded)")
_REQUIRED_EDGE = f"COALESCE(l.kind, {kb.DEFAULT_LINK_KIND!r}) IN ({_REQUIRED_SQL})"
# Seeds include earlier cohort members even when terminal. UNION, not UNION ALL: each id is visited once.
_COHORT = (
    "WITH RECURSIVE cohort(id) AS ("
    f" SELECT id FROM tasks WHERE {_SEED}"
    " UNION SELECT l.parent_id FROM task_links l JOIN cohort ON l.child_id = cohort.id"
    f" WHERE {_REQUIRED_EDGE}{{released}} AND EXISTS (SELECT 1 FROM tasks WHERE id = l.parent_id))")
LINEAR_EXCLUDED_SELECT = _COHORT + " SELECT x.card FROM kanban_linear_out_excluded x WHERE x.card NOT IN (SELECT id FROM cohort)"
# The point query asks the inverse question: can this candidate reach a seed over required parent -> child edges?
# This uses the parent index instead of expanding the whole board from its seeds for each point decision.
_POINT_INCLUDED = (
    "WITH RECURSIVE reachable(id) AS (SELECT ?"
    " UNION SELECT l.child_id FROM task_links l JOIN reachable ON l.parent_id = reachable.id"
    f" WHERE {_REQUIRED_EDGE}{{released}} AND EXISTS (SELECT 1 FROM tasks WHERE id = l.child_id))"
    " SELECT 1 FROM reachable JOIN tasks USING (id)"
    f" WHERE ({_SEED}) LIMIT 1")

# A card and its required parents at any distance.
_REQUIRED_BY = (
    "WITH RECURSIVE needed(id) AS (SELECT id FROM tasks WHERE id = ?"
    " UNION SELECT l.parent_id FROM task_links l JOIN needed ON l.child_id = needed.id"
    f" WHERE {_REQUIRED_EDGE}{{released}} AND EXISTS (SELECT 1 FROM tasks WHERE id = l.parent_id)) SELECT id FROM needed")


def _gating_query(sql, conn=None):
    return sql.format(released=kb.unreleased_sql(conn))


def has_linear_exclusion_table(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' "
                        "AND name = 'kanban_linear_out_excluded'").fetchone() is not None


def linear_card_included(conn: sqlite3.Connection, card: str) -> bool:
    """Read current Linear cohort membership on the caller’s snapshot; do not cache it."""
    # Most reads follow a refresh: if the card is not in the exclusion table there is no graph to walk.
    return not (has_linear_exclusion_table(conn) and conn.execute(
        "SELECT 1 FROM kanban_linear_out_excluded WHERE card = ?", (card,)).fetchone()
        and not conn.execute(_gating_query(_POINT_INCLUDED, conn), (card,)).fetchone())


def linear_excluded_cards(conn: sqlite3.Connection) -> set[str]:
    """ID-only exclusion snapshot for one bulk selection; never retained across operations."""
    return {r[0] for r in conn.execute(_gating_query(LINEAR_EXCLUDED_SELECT, conn))} if has_linear_exclusion_table(conn) else set()


def linear_included_cards(conn: sqlite3.Connection) -> set[str]:
    """Every stored card id in the Linear scope, on the caller's snapshot; the complement of the exclusions."""
    out = f" WHERE id NOT IN ({_gating_query(LINEAR_EXCLUDED_SELECT, conn)})" if has_linear_exclusion_table(conn) else ""
    return {r[0] for r in conn.execute("SELECT id FROM tasks" + out)}


LINEAR_PANEL_TABLE = "kanban_linear_out_panel"   # t_3fe03113: created by the first live panel (kanban_linear_panel)


def linear_panels_written(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                        (LINEAR_PANEL_TABLE,)).fetchone() is not None


def linear_panel_cards(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """The cards Linear is confirmed to hold: id, status, assignee, current run and remote id, by id."""
    return conn.execute("SELECT t.id, t.status, t.assignee, t.current_run_id, s.remote_id FROM tasks t"
                        " JOIN kanban_linear_out_sent s ON s.kind = 'card' AND s.key = t.id"
                        " JOIN kanban_linear_out_confirmed c ON c.kind = 'card' AND c.key = t.id ORDER BY t.id").fetchall()


def linear_panel_run(conn: sqlite3.Connection, card: str, open_run: Optional[int],
                     nobody: tuple[str, str, str]) -> Optional[sqlite3.Row]:
    """Who holds ``card`` (its ``open_run``), else who had it last: profile, host, and when that run started or ended.
    ``nobody``: the ``no_worker_class`` values of a run that never had a worker."""
    if open_run is not None:
        return conn.execute("SELECT profile, host, started_at AS at FROM task_runs WHERE id = ?", (open_run,)).fetchone()
    return conn.execute("SELECT profile, host, ended_at AS at FROM task_runs WHERE task_id = ? AND ended_at IS NOT NULL"
                        " AND COALESCE(no_worker_class, '') NOT IN (?, ?, ?) ORDER BY id DESC LIMIT 1",
                        (card, *nobody)).fetchone()


def linear_panel_block(conn: sqlite3.Connection, card: str) -> Optional[sqlite3.Row]:
    """The newest event (kind, payload) that blocked ``card``, lifted its block or gave up on its worker."""
    return conn.execute("SELECT kind, payload FROM task_events WHERE task_id = ? AND kind IN ('blocked',"
                        " 'block_loop_detected', 'unblocked', 'triage_resolved', 'gave_up') ORDER BY id DESC LIMIT 1",
                        (card,)).fetchone()


def linear_required_by(conn: sqlite3.Connection, card: str) -> list[str]:
    """``card`` and its required parents at any distance: what is in scope when ``card`` is."""
    return [r[0] for r in conn.execute(_gating_query(_REQUIRED_BY, conn), (card,))]


def _has_moved(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (MOVED_TABLE,)).fetchone() is not None


def linear_moved_due(conn: sqlite3.Connection, cards: Optional[Iterable[str]] = None) -> list[str]:
    """The included cards (of ``cards``) that need their moved comments on the board: open ones, and those whose comments
    Linear does not hold. A card moves whole, so its first comment says which kind it was (``kanban_comment_archive``)."""
    if not _has_moved(conn):
        return []
    only, args = ("", ()) if cards is None else (" AND m.task_id IN (SELECT value FROM json_each(?))", (json.dumps(list(cards)),))
    return [r[0] for r in conn.execute(
        f"SELECT m.task_id FROM {MOVED_TABLE} m JOIN tasks t ON t.id = m.task_id "
        f"WHERE m.task_id NOT IN (SELECT card FROM kanban_linear_out_excluded) AND (t.status NOT IN ({_INACTIVE_SQL}) "
        "OR NOT EXISTS (SELECT 1 FROM kanban_linear_out_confirmed c WHERE c.kind = 'comment' "
        f"AND c.key = CAST(json_extract(m.ids, '$[0]') AS TEXT))){only}", args)]


def linear_moved_cards(conn: sqlite3.Connection, keys: Iterable[str]) -> dict[str, str]:
    """``{comment key: its card}`` of those of ``keys`` that were moved, in one read of the marks."""
    wanted = [int(key) for key in keys]
    if not wanted or not _has_moved(conn):
        return {}
    return {str(cid): card for cid, card in conn.execute(
        f"SELECT j.value, m.task_id FROM {MOVED_TABLE} m, json_each(m.ids) j "
        "WHERE j.value IN (SELECT value FROM json_each(?))", (json.dumps(wanted),))}


def refresh_linear_exclusions(conn: sqlite3.Connection, cards: Optional[list[str]] = None, *, whole: bool = True) -> None:
    """Drop from the excluded table every card that is active again or a required parent, at any distance, of an
    included card (a reopen, a new prerequisite). Inside the caller's write transaction. ``cards``: decide only them,
    their children (a link lives in its child's issue) and the required parents of both, without reading the board.
    ``whole``: a card that is in now gets its moved comments back."""
    if not has_linear_exclusion_table(conn):
        return
    if cards is None:
        conn.execute(f"DELETE FROM kanban_linear_out_excluded WHERE card NOT IN ({_gating_query(LINEAR_EXCLUDED_SELECT, conn)})")
        # The runtime brings a card's moved comments back at the write that takes it in. This is for one that did not: a
        # fresh enrollment, a process on older code. Nothing of such a card is sent before it is whole.
        if whole:
            bring_back(conn, linear_moved_due(conn), required=False)
        return
    for card in cards:
        for end in (card, *(r[0] for r in conn.execute("SELECT child_id FROM task_links WHERE parent_id = ?", (card,)).fetchall())):
            if linear_card_included(conn, end):
                conn.execute(f"DELETE FROM kanban_linear_out_excluded WHERE card IN ({_gating_query(_REQUIRED_BY, conn)})", (end,))
                bring_back(conn, linear_moved_due(conn, linear_required_by(conn, end)), required=False)


def seed_linear_exclusions(conn: sqlite3.Connection, *, keep_sent: bool = False, whole: bool = True) -> None:
    """A fresh enrollment's disposition: every card starts excluded, then the active ones and, recursively, their
    required parents are taken back in. ``keep_sent`` (t_3d8f660f): a card an earlier enrollment gave a Linear id counts
    as active, closed or not. ``whole``: as in :func:`refresh_linear_exclusions`. Inside the caller's write transaction."""
    conn.execute("DELETE FROM kanban_linear_out_excluded")
    sent = " WHERE id NOT IN (SELECT key FROM kanban_linear_out_sent WHERE kind = 'card')"
    conn.execute("INSERT INTO kanban_linear_out_excluded (card) SELECT id FROM tasks" + (sent if keep_sent else ""))
    refresh_linear_exclusions(conn, whole=whole)


def linear_leave_out(conn: sqlite3.Connection, card: str) -> bool:
    """t_49153e95: a closed ``card`` that never got an issue in Linear joins the cards a fresh enrollment leaves out, and
    the ids reserved for it go. A reopen or a new prerequisite takes it back in. False, nothing written: this enrollment
    excludes none, an included card requires it, or Linear may hold a comment of it or a link that names it. Inside the
    caller's write transaction."""
    if (not has_linear_exclusion_table(conn) or linear_mapped_comments(conn, card)
            or any(card in kb.gating_parents(conn, child) and linear_card_included(conn, child) for child in kb.child_ids(conn, card))
            or conn.execute("SELECT 1 FROM kanban_linear_out_sent WHERE kind = 'link' AND "
                            "substr(key, 1, instr(key, '>') - 1) = ?", (card,)).fetchone()):
        return False
    conn.execute("INSERT OR IGNORE INTO kanban_linear_out_excluded (card) VALUES (?)", (card,))
    conn.execute("DELETE FROM kanban_linear_out_sent WHERE (kind = 'card' AND key = :card) OR "
                 "(kind = 'link' AND substr(key, instr(key, '>') + 1) = :card)", {"card": card})
    return True


def linear_left_behind(conn: sqlite3.Connection) -> dict[str, str]:
    """t_3d8f660f: ``{card: its status, or "deleted"}`` of the cards an earlier enrollment put in Linear that are out of
    this one's scope: their issues stay as they are."""
    return {card: status or "deleted" for card, status in conn.execute(
        "SELECT s.key, t.status FROM kanban_linear_out_sent s LEFT JOIN tasks t ON t.id = s.key WHERE s.kind = 'card' "
        f"AND (t.id IS NULL OR s.key IN ({_gating_query(LINEAR_EXCLUDED_SELECT, conn)})) ORDER BY s.key")}


def linear_requeue_removed_links(conn: sqlite3.Connection, stamps: dict[str, str]) -> None:
    """t_3d8f660f: a fresh enrollment's snapshot has the links there are. One that Linear holds (``stamps``:
    ``{key: "active:<kind>"}``) and that was removed since goes out as a removal of its kind."""
    for key, stamp in stamps.items():
        mode, _, kind = stamp.partition(":")
        parent, _, child = key.partition(">")
        if mode == "active" and kind in kb.VALID_LINK_KINDS:
            conn.execute(
                "INSERT OR IGNORE INTO kanban_capture_dirty (kind, key, generation, removed_kind) SELECT 'link', ?, revision, "
                "? FROM kanban_capture_meta WHERE EXISTS (SELECT 1 FROM tasks WHERE id = ?) AND NOT EXISTS (SELECT 1 FROM "
                "task_links WHERE parent_id = ? AND child_id = ?)", (key, kind, child, parent, child))


def linear_take_over_retained(conn: sqlite3.Connection, table: str) -> None:
    """Keep what an earlier enrollment's retained ``table`` holds of the sent comments that are not queued. Not one whose
    card is gone (t_c59cf230): :func:`_state` reads it as gone too, so no read-back could confirm it."""
    conn.execute("INSERT OR IGNORE INTO kanban_capture_retained SELECT r.* "
                 f'FROM "{table}" r JOIN tasks t ON t.id = r.task_id '
                 "JOIN kanban_linear_out_sent s ON s.kind = 'comment' AND s.key = CAST(r.comment_id AS TEXT) "
                 "WHERE NOT EXISTS (SELECT 1 FROM kanban_capture_dirty d WHERE d.kind = 'comment' AND d.key = s.key)")


def linear_disposition(conn: sqlite3.Connection) -> tuple[int, dict[str, int], dict[str, int], dict[str, int]]:
    """Included count, excluded by status, cross-scope links and excluded-only links (both by kind)."""
    cohort = _gating_query(_COHORT, conn) if has_linear_exclusion_table(conn) else "WITH cohort(id) AS (SELECT id FROM tasks)"
    rows = conn.execute(cohort + """,
        card_counts AS (
            SELECT c.id IS NOT NULL AS admitted, t.status, COUNT(*) AS n
            FROM tasks t LEFT JOIN cohort c ON c.id = t.id GROUP BY admitted, t.status
        ), link_counts AS (
            SELECT (cp.id IS NOT NULL) + (cc.id IS NOT NULL) AS admitted,
                   COALESCE(l.kind, ?) AS kind, COUNT(*) AS n
            FROM task_links l JOIN tasks p ON p.id = l.parent_id JOIN tasks c ON c.id = l.child_id
            LEFT JOIN cohort cp ON cp.id = p.id LEFT JOIN cohort cc ON cc.id = c.id
            WHERE cp.id IS NULL OR cc.id IS NULL GROUP BY admitted, COALESCE(l.kind, ?)
        )
        SELECT 'card', admitted, status, n FROM card_counts
        UNION ALL SELECT 'link', admitted, kind, n FROM link_counts
        ORDER BY 3
    """, (kb.DEFAULT_LINK_KIND, kb.DEFAULT_LINK_KIND))
    included_count = 0
    by_status: dict[str, int] = {}
    withheld: dict[str, int] = {}
    excluded_only: dict[str, int] = {}
    for entity, admitted, kind, count in rows:
        if entity == "card" and admitted:
            included_count += count
        else:
            counts = by_status if entity == "card" else withheld if admitted else excluded_only
            counts[kind] = count
    return included_count, by_status, withheld, excluded_only


def link_endpoints(conn: sqlite3.Connection, parent: str, child: str) -> tuple[bool, bool]:
    """Return existence of the parent and child without loading either record."""
    row = conn.execute("SELECT EXISTS (SELECT 1 FROM tasks WHERE id = ?), "
                       "EXISTS (SELECT 1 FROM tasks WHERE id = ?)", (parent, child)).fetchone()
    return bool(row[0]), bool(row[1])


def linear_dirty_in_scope(conn: sqlite3.Connection, since: int, *, sent_links: bool) -> Iterable[tuple]:
    """``(kind, key, {its cards}, {those out of scope})`` of every dirty key newer than ``since``, without the ones
    wholly out of scope: a board keeps those for good, a hundred for each key that will be sent (t_721ce4c3).
    ``sent_links``: a link out of scope is listed all the same when it was sent once."""
    out = _gating_query(LINEAR_EXCLUDED_SELECT, conn) if has_linear_exclusion_table(conn) else "SELECT NULL WHERE 0"
    is_out = "{} IN (SELECT card FROM out)".format
    ends = ("substr(key, 1, instr(key, '>') - 1)", "substr(key, instr(key, '>') + 1)")
    was_sent = "EXISTS (SELECT 1 FROM kanban_linear_out_sent s WHERE s.kind = 'link' AND s.key = keys.key)"
    for kind, key, a, b, a_out, b_out in conn.execute(
            f"WITH out(card) AS MATERIALIZED ({out}), keys AS ("
            " SELECT kind, key, key AS a, NULL AS b FROM kanban_capture_dirty WHERE kind = 'card' AND generation > :since"
            f" UNION ALL SELECT kind, key, {ends[0]}, {ends[1]} FROM kanban_capture_dirty"
            "  WHERE kind = 'link' AND generation > :since"
            " UNION ALL SELECT d.kind, d.key, c.task_id, r.task_id FROM kanban_capture_dirty d"
            "  LEFT JOIN task_comments c ON c.id = CAST(d.key AS INTEGER)"
            "  LEFT JOIN kanban_capture_retained r ON r.comment_id = CAST(d.key AS INTEGER)"
            "  WHERE d.kind = 'comment' AND d.generation > :since)"
            f" SELECT kind, key, a, b, {is_out('a')}, {is_out('b')} FROM keys WHERE COALESCE(a, b) IS NULL"
            f" OR (a IS NOT NULL AND NOT {is_out('a')}) OR (b IS NOT NULL AND NOT {is_out('b')})"
            + (f" OR (kind = 'link' AND {was_sent})" if sent_links else "") + " ORDER BY kind, key",
            {"since": since}):
        yield kind, key, {x for x in (a, b) if x is not None}, {x for x, gone in ((a, a_out), (b, b_out)) if gone}


def _comment_keys(conn: sqlite3.Connection) -> str:
    """SQL: the ids of every comment of card ``:card``, pruned and moved ones too, as Linear's tables name them."""
    return ("SELECT CAST(id AS TEXT) AS key FROM task_comments WHERE task_id = :card UNION "
            "SELECT CAST(comment_id AS TEXT) FROM kanban_capture_retained WHERE task_id = :card"
            + (f" UNION SELECT CAST(j.value AS TEXT) FROM {MOVED_TABLE} m, json_each(m.ids) j WHERE m.task_id = :card"
               if _has_moved(conn) else ""))


def linear_comment_ids(conn: sqlite3.Connection, cards: Iterable[str]) -> set[str]:
    """The ids of every comment of ``cards``, pruned and moved ones too."""
    keys = _comment_keys(conn)
    return {key for card in cards for key, in conn.execute(keys, {"card": card})}


def linear_crossing_links(conn: sqlite3.Connection) -> list[tuple]:
    """``(parent, child, kind)`` of every link with exactly one end out of scope."""
    if not has_linear_exclusion_table(conn):
        return []
    ends = [f"({end} IN (SELECT card FROM out))" for end in ("parent_id", "child_id")]
    return [tuple(r) for r in conn.execute(f"WITH out(card) AS MATERIALIZED ({_gating_query(LINEAR_EXCLUDED_SELECT, conn)}) SELECT parent_id, "
                                           f"child_id, kind FROM task_links WHERE {ends[0]} != {ends[1]}")]


def linear_history_cards(conn: sqlite3.Connection, cards: Iterable[str]) -> dict[str, tuple]:
    """``{card: (title, status, completed_at, created_at, result)}`` of those of ``cards`` that are stored."""
    return {card: tuple(row) for card in cards for row in conn.execute(
        "SELECT title, status, completed_at, created_at, result FROM tasks WHERE id = ?", (card,))}


def linear_purged_parent_removal(conn: sqlite3.Connection, parent: str, child: str) -> bool:
    """A mapped link to a purged parent, with the child present and no local edge row."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' "
                        "AND name = 'kanban_linear_out_sent'").fetchone():
        return False
    return conn.execute(
        "SELECT 1 FROM kanban_linear_out_sent WHERE kind = 'link' AND key = :key"
        " AND EXISTS (SELECT 1 FROM tasks WHERE id = :child)"
        " AND NOT EXISTS (SELECT 1 FROM tasks WHERE id = :parent)"
        " AND NOT EXISTS (SELECT 1 FROM task_links WHERE parent_id = :parent AND child_id = :child)",
        {"key": f"{parent}>{child}", "parent": parent, "child": child},
    ).fetchone() is not None


def linear_last_claim_refusal(conn: sqlite3.Connection, card: str) -> tuple[str, int]:
    """``(reason, when)`` of the card's newest claim if it was refused, else ``("", 0)``."""
    row = conn.execute("SELECT kind, payload, created_at FROM task_events WHERE task_id = ? AND kind IN "
                       "('claimed', 'claim_rejected') ORDER BY id DESC LIMIT 1", (card,)).fetchone()
    if row is None or row[0] == "claimed":
        return "", 0
    return str((json.loads(row[1] or "{}") or {}).get("reason") or ""), int(row[2])


def linear_enrollment_size(conn: sqlite3.Connection) -> tuple[int, int]:
    """Card count and largest comment count after the caller has seeded exclusions."""
    cards = conn.execute("SELECT COUNT(*) FROM tasks WHERE id NOT IN "
                         "(SELECT card FROM kanban_linear_out_excluded)").fetchone()[0]
    also = f" UNION ALL SELECT task_id, json_array_length(ids) FROM {MOVED_TABLE}" if _has_moved(conn) else ""
    most = conn.execute(f"SELECT COALESCE(MAX(n), 0) FROM (SELECT SUM(n) AS n FROM (SELECT task_id, 1 AS n FROM task_comments{also}) "
                        "WHERE task_id NOT IN (SELECT card FROM kanban_linear_out_excluded) GROUP BY task_id)").fetchone()[0]
    return cards, most


def linear_mapped_comments(conn: sqlite3.Connection, card: str, only: str = "") -> int:
    """How many comments of ``card`` have a Linear id, in Linear already or not. ``only``: one more SQL condition."""
    return conn.execute(
        f"SELECT COUNT(*) FROM kanban_linear_out_sent WHERE kind = 'comment' AND key IN ({_comment_keys(conn)}){only}",
        {"card": card}).fetchone()[0]


def linear_cards_over(conn: sqlite3.Connection, most: int, card: Optional[str] = None) -> set[str]:
    """The cards (or whether ``card`` is one) with more than ``most`` comments, pruned and moved ones too."""
    where, args = ("", ()) if card is None else (" WHERE task_id = ?", (card,))
    also = f" UNION ALL SELECT task_id, json_array_length(ids) FROM {MOVED_TABLE}{where}" if _has_moved(conn) else ""
    return {r[0] for r in conn.execute(
        f"SELECT task_id FROM (SELECT task_id, 1 AS n FROM task_comments{where} UNION ALL SELECT task_id, 1 "
        f"FROM kanban_capture_retained{where}{also}) GROUP BY task_id HAVING SUM(n) > ?", (*args * (3 if also else 2), most))}


def linear_unmapped_comments(conn: sqlite3.Connection, card: str) -> tuple[int, set[str]]:
    """``(how many comments of card have a Linear id, the ids of the others)``. A person's comment imported from Linear
    is in neither."""
    ids = dict(conn.execute(
        f"SELECT c.key, s.key IS NOT NULL FROM ({_comment_keys(conn)}) c LEFT JOIN kanban_linear_out_sent s "
        "ON s.kind = 'comment' AND s.key = c.key", {"card": card}).fetchall())
    imported = {str(r[0]) for r in conn.execute("SELECT local_id FROM linear_in_comments WHERE external = 1")} \
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'linear_in_comments'").fetchone() \
        else set()
    return sum(ids.values()), {key for key, mapped in ids.items() if not mapped} - imported


def linear_comments_past_cap(conn: sqlite3.Connection, most: int, card: Optional[str] = None,
                             ended: Iterable[str] = ()) -> dict[str, set[str]]:
    """t_e4777f23: ``{card: comment ids}`` a board keeps local (one ``card``, or every card): on a card with ``most`` comments
    that have a Linear id, every other one. Once there they stay: an id is only taken back from a comment that is not in
    Linear (refused for good, or one more than ``most``), which then is one of them. A person's comment imported from
    Linear is none of them. ``ended``: cards that take no more whatever their count."""
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if not {"kanban_linear_out_sent", "kanban_capture_retained"} <= names:
        return {}
    out: dict[str, set[str]] = {}
    for tid in sorted(linear_cards_over(conn, most, card).union(ended)):
        mapped, past = linear_unmapped_comments(conn, tid)
        if past and (mapped >= most or tid in ended):
            out[tid] = past
    return out


def _mark(kind: str, key_sql: str) -> str:
    """Trigger body statements: bump the revision, stamp ``(kind, key)`` with it."""
    return (
        "UPDATE kanban_capture_meta SET revision = revision + 1; "
        "INSERT INTO kanban_capture_dirty (kind, key, generation) "
        f"SELECT '{kind}', {key_sql}, revision FROM kanban_capture_meta WHERE 1 "
        "ON CONFLICT (kind, key) DO UPDATE SET generation = excluded.generation; "
    )


_CARD_CHANGED = " OR ".join(f"OLD.{c} IS NOT NEW.{c}" for c in CARD_COLUMNS)
_LINK_KEY_NEW = "NEW.parent_id || '>' || NEW.child_id"
_LINK_KEY_OLD = "OLD.parent_id || '>' || OLD.child_id"

_LEGACY_TRIGGERS: dict[str, str] = {
    "kanban_capture_card_insert": (
        "CREATE TRIGGER kanban_capture_card_insert AFTER INSERT ON tasks BEGIN "
        + _mark("card", "NEW.id") + "END"
    ),
    "kanban_capture_card_update": (
        f"CREATE TRIGGER kanban_capture_card_update AFTER UPDATE OF {', '.join(CARD_COLUMNS)} ON tasks "
        f"WHEN {_CARD_CHANGED} BEGIN " + _mark("card", "NEW.id") + "END"
    ),
    # A card hard delete: tombstone the card, every comment a retention move kept for it, and
    # every comment and link still referencing it.
    "kanban_capture_card_delete": (
        "CREATE TRIGGER kanban_capture_card_delete AFTER DELETE ON tasks BEGIN "
        + _mark("card", "OLD.id")
        + "UPDATE kanban_capture_meta SET revision = revision + 1; "
        "INSERT INTO kanban_capture_dirty (kind, key, generation) "
        "SELECT 'comment', CAST(r.comment_id AS TEXT), m.revision "
        "FROM kanban_capture_retained r, kanban_capture_meta m WHERE r.task_id = OLD.id "
        "ON CONFLICT (kind, key) DO UPDATE SET generation = excluded.generation; "
        "DELETE FROM kanban_capture_retained WHERE task_id = OLD.id; "
        # Comments and links still in the hot tables: a raw card delete leaves them orphaned
        # (no foreign keys), and they are logically gone with their card.
        "UPDATE kanban_capture_meta SET revision = revision + 1; "
        "INSERT INTO kanban_capture_dirty (kind, key, generation) "
        "SELECT 'comment', CAST(c.id AS TEXT), m.revision "
        "FROM task_comments c, kanban_capture_meta m WHERE c.task_id = OLD.id "
        "ON CONFLICT (kind, key) DO UPDATE SET generation = excluded.generation; "
        "UPDATE kanban_capture_meta SET revision = revision + 1; "
        "INSERT INTO kanban_capture_dirty (kind, key, generation) "
        "SELECT 'link', l.parent_id || '>' || l.child_id, m.revision "
        "FROM task_links l, kanban_capture_meta m WHERE l.parent_id = OLD.id OR l.child_id = OLD.id "
        "ON CONFLICT (kind, key) DO UPDATE SET generation = excluded.generation; END"
    ),
    "kanban_capture_comment_insert": (
        "CREATE TRIGGER kanban_capture_comment_insert AFTER INSERT ON task_comments BEGIN "
        + _mark("comment", "CAST(NEW.id AS TEXT)") + "END"
    ),
    "kanban_capture_comment_update": (
        "CREATE TRIGGER kanban_capture_comment_update AFTER UPDATE OF task_id, author, body ON task_comments "
        "WHEN OLD.task_id IS NOT NEW.task_id OR OLD.author IS NOT NEW.author OR OLD.body IS NOT NEW.body "
        "BEGIN " + _mark("comment", "CAST(NEW.id AS TEXT)") + "END"
    ),
    # Card still there: a same-source retention move. Keep the logical row; nothing is dirty.
    "kanban_capture_comment_retain": (
        "CREATE TRIGGER kanban_capture_comment_retain AFTER DELETE ON task_comments "
        "WHEN EXISTS (SELECT 1 FROM tasks WHERE id = OLD.task_id) BEGIN "
        "INSERT OR REPLACE INTO kanban_capture_retained (comment_id, task_id, author, body, created_at) "
        "VALUES (OLD.id, OLD.task_id, OLD.author, OLD.body, OLD.created_at); END"
    ),
    # Card already gone (hard delete removes the card row first): a logical delete.
    "kanban_capture_comment_delete": (
        "CREATE TRIGGER kanban_capture_comment_delete AFTER DELETE ON task_comments "
        "WHEN NOT EXISTS (SELECT 1 FROM tasks WHERE id = OLD.task_id) BEGIN "
        + _mark("comment", "CAST(OLD.id AS TEXT)") + "END"
    ),
    "kanban_capture_link_insert": (
        "CREATE TRIGGER kanban_capture_link_insert AFTER INSERT ON task_links BEGIN "
        + _mark("link", _LINK_KEY_NEW) + "END"
    ),
    "kanban_capture_link_update": (
        "CREATE TRIGGER kanban_capture_link_update AFTER UPDATE ON task_links "
        "WHEN OLD.kind IS NOT NEW.kind OR OLD.parent_id IS NOT NEW.parent_id "
        "OR OLD.child_id IS NOT NEW.child_id BEGIN "
        + _mark("link", _LINK_KEY_OLD) + _mark("link", _LINK_KEY_NEW) + "END"
    ),
    "kanban_capture_link_delete": (
        "CREATE TRIGGER kanban_capture_link_delete AFTER DELETE ON task_links BEGIN "
        + _mark("link", _LINK_KEY_OLD) + "END"
    ),
}


class LinkEdited(Exception):
    """The link was written since :func:`link_at`; nothing was changed."""


_LINK_AT = ("coalesce((SELECT generation FROM kanban_capture_dirty WHERE kind = 'link' AND key = {0}parent_id || '>' ||"
            " {0}child_id), 0) || ' ' || coalesce((SELECT max(id) FROM task_events WHERE task_id = {0}child_id"
            " AND kind IN ('linked', 'unlinked')), 0)")


def link_at(conn: sqlite3.Connection, parent: str, child: str) -> str:
    """Differs after any write of the link: capture has each change of it, the events a second link of the same kind."""
    return conn.execute(f"SELECT {_LINK_AT.format('p.')} FROM (SELECT ? AS parent_id, ? AS child_id) p",
                        (parent, child)).fetchone()[0]


@contextlib.contextmanager
def link_unedited(conn: sqlite3.Connection, at: str) -> Iterator[None]:
    """t_51c4e13b: the link verb inside checks in its own transaction that :func:`link_at` is still ``at``, else
    :class:`LinkEdited`. (A verb opens its transaction itself and takes no condition.)"""
    for name, on, row in (("insert", "INSERT", "NEW."), ("delete", "DELETE", "OLD.")):
        conn.execute(f"CREATE TEMP TRIGGER linear_link_{name} BEFORE {on} ON main.task_links WHEN "
                     f"{_LINK_AT.format(row)} <> '{at}' BEGIN SELECT RAISE(ABORT, 'linear_link_edited'); END")
    try:
        yield
    except sqlite3.IntegrityError as exc:
        if "linear_link_edited" in str(exc):
            raise LinkEdited from None
        raise
    finally:
        for name in ("insert", "delete"):
            conn.execute(f"DROP TRIGGER IF EXISTS temp.linear_link_{name}")


def _mark_link(key_sql: str, removed_kind: str = "NULL", *, when: str = "1") -> str:
    # Re-adding (including changing a kind in place) clears any prior removal on the same dirty key.
    return (
        "UPDATE kanban_capture_meta SET revision = revision + 1; "
        "INSERT INTO kanban_capture_dirty (kind, key, generation, removed_kind) "
        f"SELECT 'link', {key_sql}, revision, {removed_kind} FROM kanban_capture_meta WHERE {when} "
        "ON CONFLICT (kind, key) DO UPDATE SET generation = excluded.generation, "
        "removed_kind = excluded.removed_kind; "
    )


# Keep the exact former SQL above so only an intact legacy enrollment is eligible for upgrade.
CAPTURE_TRIGGERS = {
    **_LEGACY_TRIGGERS,
    "kanban_capture_link_insert": (
        "CREATE TRIGGER kanban_capture_link_insert AFTER INSERT ON task_links BEGIN "
        + _mark_link(_LINK_KEY_NEW) + "END"
    ),
    "kanban_capture_link_update": (
        "CREATE TRIGGER kanban_capture_link_update AFTER UPDATE ON task_links "
        "WHEN OLD.kind IS NOT NEW.kind OR OLD.parent_id IS NOT NEW.parent_id "
        "OR OLD.child_id IS NOT NEW.child_id BEGIN "
        + _mark_link(_LINK_KEY_OLD, "OLD.kind", when="OLD.parent_id IS NOT NEW.parent_id OR OLD.child_id IS NOT NEW.child_id")
        + _mark_link(_LINK_KEY_NEW) + "END"
    ),
    "kanban_capture_link_delete": (
        "CREATE TRIGGER kanban_capture_link_delete AFTER DELETE ON task_links BEGIN "
        + _mark_link(_LINK_KEY_OLD, "OLD.kind") + "END"
    ),
}

_SNAPSHOT = (
    "INSERT INTO kanban_capture_dirty (kind, key, generation) SELECT 'card', id, 1 FROM tasks",
    "INSERT INTO kanban_capture_dirty (kind, key, generation) "
    "SELECT 'comment', CAST(id AS TEXT), 1 FROM task_comments "
    "WHERE task_id IN (SELECT id FROM tasks)",   # one a raw card delete orphaned is gone (see _state), nothing to send
    "INSERT INTO kanban_capture_dirty (kind, key, generation) "
    "SELECT 'link', parent_id || '>' || child_id, 1 FROM task_links",
)


def _meta(conn: sqlite3.Connection) -> Optional[Enrollment]:
    has = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'kanban_capture_meta'"
    ).fetchone()
    if not has:
        return None
    row = conn.execute(
        "SELECT namespace, enrollment_id, revision, paused FROM kanban_capture_meta WHERE singleton = 1"
    ).fetchone()
    if row is None:
        return None
    return Enrollment(str(row[0]), str(row[1]), int(row[2]), bool(row[3]))


def _has_removed_kind(conn: sqlite3.Connection) -> bool:
    return any(r[1] == "removed_kind" for r in conn.execute("PRAGMA table_info(kanban_capture_dirty)"))


def _capture_triggers(conn: sqlite3.Connection) -> dict[str, str]:
    return dict(conn.execute("SELECT name, sql FROM sqlite_master WHERE type = 'trigger'").fetchall())


def _triggers_intact(conn: sqlite3.Connection) -> list[str]:
    """Accept intact pre-upgrade capture on read; it has no removal-kind evidence."""
    have = _capture_triggers(conn)
    expected = CAPTURE_TRIGGERS if _has_removed_kind(conn) else _LEGACY_TRIGGERS
    return sorted(n for n, sql in expected.items() if have.get(n) != sql)


def upgrade_link_capture(conn: sqlite3.Connection, *, namespace: str, enrollment_id: str) -> None:
    """Install link evidence on an existing enrollment before new writes. No backfill or epoch reset."""
    if _has_removed_kind(conn):
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        _verify(conn, namespace, enrollment_id)
        _upgrade_link_capture_in_txn(conn)
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _upgrade_link_capture_in_txn(conn: sqlite3.Connection) -> None:
    if _has_removed_kind(conn):
        return
    conn.execute("ALTER TABLE kanban_capture_dirty ADD COLUMN removed_kind TEXT")
    for name, sql in CAPTURE_TRIGGERS.items():
        if sql != _LEGACY_TRIGGERS[name]:
            conn.execute(f'DROP TRIGGER "{name}"')
            conn.execute(sql)


def pending_removed_kind(conn: sqlite3.Connection, key: str, generation: Optional[int] = None) -> Optional[str]:
    """Read evidence from the current dirty link row, optionally for an exact snapshot generation."""
    if not _has_removed_kind(conn):
        return None
    row = conn.execute("SELECT removed_kind FROM kanban_capture_dirty WHERE kind = 'link' AND key = ? "
                       "AND (? IS NULL OR generation = ?)", (key, generation, generation)).fetchone()
    return row[0] if row and row[0] in kb.VALID_LINK_KINDS else None


def enrollment(conn: sqlite3.Connection) -> Optional[Enrollment]:
    """The board's enrollment, or None when it is not enrolled. Read only."""
    return _meta(conn)


def enroll(conn: sqlite3.Connection, namespace: str) -> Enrollment:
    """Enroll the board under ``namespace``: schema, triggers and snapshot in one transaction.

    Re-enrolling under the same namespace preserves the existing enrollment and upgrades intact
    legacy link capture in place. A different namespace is refused: one board, one stable namespace.
    """
    if conn.in_transaction:
        raise CaptureError("enroll needs a connection with no open transaction")
    conn.execute("BEGIN IMMEDIATE")
    try:
        enr = enroll_in_txn(conn, namespace)
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return enr


def enroll_in_txn(conn: sqlite3.Connection, namespace: str) -> Enrollment:
    """:func:`enroll` inside the caller's write transaction."""
    if not isinstance(namespace, str) or not _NAMESPACE_RE.match(namespace):
        raise CaptureError(f"capture namespace must match {_NAMESPACE_RE.pattern}: {namespace!r}")
    existing = _meta(conn)
    if existing is not None:
        if existing.namespace != namespace:
            raise CaptureError(
                f"board already enrolled under namespace {existing.namespace!r}, not {namespace!r}"
            )
        _verify(conn, namespace, existing.enrollment_id)
        _upgrade_link_capture_in_txn(conn)
        return existing
    for sql in _SCHEMA:
        conn.execute(sql)
    for sql in CAPTURE_TRIGGERS.values():
        conn.execute(sql)
    enrollment_id = uuid.uuid4().hex
    conn.execute(
        "INSERT INTO kanban_capture_meta (singleton, namespace, enrollment_id, revision, paused, enrolled_at) "
        "VALUES (1, ?, ?, 1, 0, ?)",
        (namespace, enrollment_id, int(time.time())),
    )
    for sql in _SNAPSHOT:
        conn.execute(sql)
    return Enrollment(namespace, enrollment_id, 1, False)


def _verify(conn: sqlite3.Connection, namespace: str, enrollment_id: str) -> Enrollment:
    meta = _meta(conn)
    if meta is None:
        raise CaptureUnsupported("board is not enrolled for capture")
    if meta.namespace != namespace or meta.enrollment_id != enrollment_id:
        raise CaptureUnsupported(
            f"capture enrollment is {meta.namespace!r}/{meta.enrollment_id}, "
            f"not {namespace!r}/{enrollment_id} (replaced or foreign board file)"
        )
    broken = _triggers_intact(conn)
    if broken:
        raise CaptureUnsupported(f"capture triggers missing or altered: {', '.join(broken)}")
    return meta


def set_paused(conn: sqlite3.Connection, paused: bool, *, namespace: str, enrollment_id: str) -> None:
    """Set the sender pause flag. Capture continues while paused; nothing is skipped or cleared."""
    if conn.in_transaction:
        raise CaptureError("set_paused needs a connection with no open transaction")
    conn.execute("BEGIN IMMEDIATE")
    try:
        _verify(conn, namespace, enrollment_id)
        conn.execute("UPDATE kanban_capture_meta SET paused = ? WHERE singleton = 1", (1 if paused else 0,))
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _state(conn: sqlite3.Connection, kind: str, key: str) -> Optional[dict]:
    if kind == "card":
        row = conn.execute(
            f"SELECT id, {', '.join(CARD_COLUMNS)} FROM tasks WHERE id = ?", (key,)
        ).fetchone()
        return None if row is None else dict(zip(("id", *CARD_COLUMNS), tuple(row)))
    if kind == "comment":
        row = conn.execute(
            "SELECT id, task_id, author, body, created_at FROM task_comments WHERE id = ?", (int(key),)
        ).fetchone()
        retained = False
        if row is None:
            row = conn.execute(
                "SELECT comment_id, task_id, author, body, created_at FROM kanban_capture_retained "
                "WHERE comment_id = ?", (int(key),)
            ).fetchone()
            retained = row is not None
        if row is None or not conn.execute("SELECT 1 FROM tasks WHERE id = ?", (row[1],)).fetchone():
            return None  # gone, or orphaned by a raw card delete
        state = dict(zip(("id", "task_id", "author", "body", "created_at"), tuple(row)))
        state["retained"] = retained
        return state
    parent_id, _, child_id = key.partition(">")
    row = conn.execute(
        "SELECT parent_id, child_id, kind FROM task_links WHERE parent_id = ? AND child_id = ?",
        (parent_id, child_id),
    ).fetchone()
    if row is None or conn.execute(
        "SELECT count(*) FROM tasks WHERE id IN (?, ?)", (parent_id, child_id)
    ).fetchone()[0] != 2:
        return None  # gone, or an endpoint card was deleted under it
    return dict(zip(("parent_id", "child_id", "kind"), tuple(row)))


def read_batch(
    conn: sqlite3.Connection, *, namespace: str, enrollment_id: str, limit: int = 100,
) -> tuple[int, list[Item]]:
    """``(revision, items)``: up to ``limit`` dirty keys, oldest generation first, each with the
    state committed at its generation, all from ONE read transaction. Writes nothing."""
    if conn.in_transaction:
        raise CaptureError("read_batch needs a connection with no open transaction")
    conn.execute("BEGIN")
    try:
        meta = _verify(conn, namespace, enrollment_id)
        rows = conn.execute(
            "SELECT kind, key, generation FROM kanban_capture_dirty ORDER BY generation, kind, key LIMIT ?",
            (int(limit),),
        ).fetchall()
        items = [Item(str(k), str(key), int(g), _state(conn, str(k), str(key))) for k, key, g in rows]
    finally:
        if conn.in_transaction:
            conn.execute("COMMIT")
    return meta.revision, items


def ack(
    conn: sqlite3.Connection, delivered: Iterable[Any], *, namespace: str, enrollment_id: str,
) -> int:
    """Clear each delivered ``(kind, key, generation)`` only if that generation is still current.

    Returns how many keys were cleared. A key re-dirtied after the read keeps its newer
    generation. A generation newer than the board's revision raises :class:`CaptureUnsupported`
    (the file is older than what was delivered) and clears nothing.
    """
    triples = [
        (d.kind, d.key, d.generation) if isinstance(d, Item) else (str(d[0]), str(d[1]), int(d[2]))
        for d in delivered
    ]
    if conn.in_transaction:
        raise CaptureError("ack needs a connection with no open transaction")
    conn.execute("BEGIN IMMEDIATE")
    try:
        cleared = ack_in_txn(conn, triples, namespace=namespace, enrollment_id=enrollment_id)
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return cleared


def ack_in_txn(
    conn: sqlite3.Connection, delivered: Iterable[Any], *, namespace: str, enrollment_id: str,
) -> int:
    """:func:`ack` inside the caller's OPEN write transaction, so the delivery record the caller writes and the
    cleared capture row commit together (a crash between them would leave two views of what is unsent)."""
    if not conn.in_transaction:
        raise CaptureError("ack_in_txn needs an open write transaction")
    triples = [
        (d.kind, d.key, d.generation) if isinstance(d, Item) else (str(d[0]), str(d[1]), int(d[2]))
        for d in delivered
    ]
    meta = _verify(conn, namespace, enrollment_id)
    ahead = [t for t in triples if t[2] > meta.revision]
    if ahead:
        raise CaptureUnsupported(
            f"delivered generation {max(t[2] for t in ahead)} is newer than board revision "
            f"{meta.revision} (restored or replaced board file)"
        )
    cleared = 0
    for kind, key, generation in triples:
        cleared += conn.execute(
            "DELETE FROM kanban_capture_dirty WHERE kind = ? AND key = ? AND generation = ?",
            (kind, key, generation),
        ).rowcount
    return cleared
