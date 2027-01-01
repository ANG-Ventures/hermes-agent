"""``workspaces``: one row per card directory on one host (ontology D3, slice D3-05; switch ``records.workspaces``).

:func:`place`, :func:`move`, :func:`set_state` and :func:`current` are the store. The board's writers call the moments
below them, each before it changes the board: :func:`placed`, :func:`carrying`, :func:`carried`, :func:`dropped`,
:func:`transferred`, :func:`held`. The readers of custody (``kanban_worker_hosts.carried_host`` and its neighbours) ask
through :func:`read`.

* A row says where files should be. Only a probe proves that they are there: no row allows a delete.
* A row is carried when its ``source_id`` row is on another host.
* ``holder_run_id`` is the last run that worked in the directory. None: no run is known to have.
* A card with a row of its own has all of them: the first writer that meets a card without one first writes what the
  events say (:func:`replay`, :func:`_seed`). Time spent in ``off`` breaks that, so run ``backfill`` after it.
* No row means "none recorded": a card from before the switch, or a board rebuilt from Linear (rows are local to one
  machine). The readers then use the events, which are still written.
* A table that cannot be read holds the workspace: every reader gives the answer that keeps the files.
* Custody of a carried directory lasts as long as the directory, whatever becomes of the card. Closing the card does
  not end it. It ends when Kanban removes the directory on its host (:func:`removed`: the row is ``gone``), and passes
  on when the card gives the directory to another (:func:`transferred`). A directory removed by anything else keeps
  its row: a carry that is refused costs less than one that overwrites.

``python -m hermes_cli.kanban_workspaces backfill|compare [--board SLUG]`` works on the open cards, and on the closed
ones that have rows or carried a directory.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import secrets
import sqlite3
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

from hermes_cli import kanban_records as rec
from hermes_cli import record_switch

NAME = "workspaces"
CARRIED_EVENT = "workspace_carried"
REMOVED_EVENT = "workspace_removed"   # its id orders a removal among the carries and runs of the same second
STUDIO = "studio"


class _NotRecorded:
    def __repr__(self) -> str:
        return "not recorded"


NOT_RECORDED: Any = _NotRecorded()
UNREADABLE_HOST = "workspace-record-unreadable"   # no pool host has this name: a card bound to it waits
_HERE = "state NOT IN ('moved','gone')"
_CARRIED = "source_id IN (SELECT s.id FROM workspaces s WHERE s.host <> workspaces.host)"
# The rows of the directories at a path that a card (other than one) carried, and of the cards they went to from there
_CARRIED_LINE = ("WITH RECURSIVE line(id) AS (SELECT id FROM workspaces WHERE path = ? AND owner_task_id <> ? "
                 f"AND {_CARRIED} UNION SELECT n.id FROM workspaces n JOIN line ON n.source_id = line.id) "
                 "SELECT id FROM line")
UNPLACED_CHAIN = 0   # no run has this id
_BROKEN_CHAIN = "its --continues chain names no transfer"
_SAID_MAX = 4096

_log = logging.getLogger(__name__)
_SAID: dict[tuple, str] = {}   # (board file, key, field) -> what was last logged: the readers run on every tick


@dataclass(frozen=True)
class Workspace:
    id: str
    owner_task_id: str
    host: str
    path: str
    kind: str
    state: str
    holder_run_id: Optional[int]
    source_id: Optional[str]
    created_at: int
    updated_at: int


# --- store ----------------------------------------------------------------------------------------

@contextlib.contextmanager
def _txn(conn: sqlite3.Connection) -> Iterator[None]:
    from hermes_cli.kanban_db_connect import write_txn

    with write_txn(conn, allow_nested=True):
        yield


def _key(path: str) -> str:
    """The spelling ``resolve_workspace`` persists."""
    return str(Path(path).expanduser())


def _select(conn: sqlite3.Connection, tail: str, args: tuple) -> list[Workspace]:
    try:
        cur = conn.execute(f"SELECT * FROM workspaces {tail}", args)
        names = [c[0] for c in cur.description]
        return [Workspace(**dict(zip(names, row))) for row in cur]
    except sqlite3.Error as exc:
        raise rec.RecordsUnreadable(f"kanban records: {NAME}: {exc}") from exc


def _insert(conn: sqlite3.Connection, **row: Any) -> str:
    now = int(time.time())
    row = {"id": "ws_" + secrets.token_hex(6), **row, "created_at": now, "updated_at": now}
    conn.execute(f"INSERT INTO workspaces ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", tuple(row.values()))
    return row["id"]


def _at(conn: sqlite3.Connection, host: str, path: str) -> Optional[Workspace]:
    return next(iter(_select(conn, f"WHERE host = ? AND path = ? AND {_HERE}", (host.lower(), _key(path)))), None)


def place(conn: sqlite3.Connection, *, task_id: str, host: str, path: str, kind: str,
          run_id: Optional[int] = None) -> str:
    """The id of the directory at ``host:path``. A second card placed in a shared directory gets the same row, and the
    first card stays its owner. ``run_id`` makes it live and names the holder."""
    with _txn(conn):
        have = _at(conn, host, path)
        if have is None:
            return _insert(conn, owner_task_id=task_id, host=host.lower(), path=_key(path), kind=kind,
                           state="placeholder" if run_id is None else "live", holder_run_id=run_id)
        if run_id is not None:
            set_state(conn, have.id, "live", holder_run_id=run_id)
        return have.id


def move(conn: sqlite3.Connection, workspace_id: str, *, host: str, path: str, owner: Optional[str] = None,
         run_id: Optional[int] = None) -> str:
    """The files are now at ``host:path``: a new row, and the old one becomes ``moved``. One of two callers that move
    the same workspace gets ``LookupError``; ``sqlite3.IntegrityError`` when another workspace is already there.
    ``owner`` and ``run_id`` default to those of the old row."""
    with _txn(conn):
        if not set_state(conn, workspace_id, "moved"):   # the compare-and-set: only a present row can move
            raise LookupError(f"no present workspace {workspace_id}")
        old = _select(conn, "WHERE id = ?", (workspace_id,))[0]
        return _insert(conn, owner_task_id=owner or old.owner_task_id, host=host.lower(), path=_key(path),
                       kind=old.kind, state="live", holder_run_id=run_id or old.holder_run_id, source_id=workspace_id)


def set_state(conn: sqlite3.Connection, workspace_id: str, state: str, *, holder_run_id: Optional[int] = None) -> bool:
    """False: no present row (one that is ``moved`` or ``gone`` stays so). Without ``holder_run_id`` the last holder
    is kept."""
    return conn.execute(f"UPDATE workspaces SET state = ?, holder_run_id = COALESCE(?, holder_run_id), updated_at = ? "
                        f"WHERE id = ? AND {_HERE}",
                        (state, holder_run_id, int(time.time()), workspace_id)).rowcount == 1


def _chain(conn: sqlite3.Connection, task_id: str) -> list[tuple[str, Optional[str]]]:
    """``(card, workspace_path)`` of the card, then along ``workspace_of`` to the card that owns the directory."""
    out: list[tuple[str, Optional[str]]] = []
    nxt: Optional[str] = task_id
    while nxt and nxt not in [t for t, _ in out]:
        row = conn.execute("SELECT workspace_of, workspace_path FROM tasks WHERE id = ?", (nxt,)).fetchone()
        if row is None:
            break
        out.append((nxt, row[1]))
        nxt = row[0]
    return out


def current(conn: sqlite3.Connection, task_id: str) -> Optional[Workspace]:
    """The directory the card works in, its own or the one it borrows by ``tasks.workspace_of``. Where its path has a
    row on more than one host: the host of its last run, else the newest holder. Another card's directory counts only
    on the host of this card's last run: the same path on another host is not this card's."""
    chain = _chain(conn, task_id)
    path = next((p for _, p in chain if p), None)
    if path is None:
        return None
    from hermes_cli.kanban_placement_reasons import RUN_HOST_SQL

    last = conn.execute(f"SELECT LOWER({RUN_HOST_SQL}) FROM task_runs r WHERE r.task_id = ? AND {RUN_HOST_SQL} "
                        "IS NOT NULL ORDER BY r.id DESC LIMIT 1", (task_id,)).fetchone()
    cards, host = [t for t, _ in chain], last[0] if last else None
    found = _select(conn, f"WHERE path = ? AND {_HERE} AND (host = ? OR owner_task_id IN "
                          f"({', '.join('?' * len(cards))})) ORDER BY host IS ? DESC, "
                          "COALESCE(holder_run_id, 0) DESC, rowid DESC LIMIT 1", (_key(path), host, *cards, host))
    return found[0] if found else None


def _own(conn: sqlite3.Connection, task_id: str) -> list[Workspace]:
    return _select(conn, "WHERE owner_task_id = ? ORDER BY rowid", (task_id,))


# --- what the events say --------------------------------------------------------------------------

@dataclass(frozen=True)
class Leave:
    """The moment a card gave up ``path`` and started again in a fresh one."""
    event_id: int
    path: str
    host: str                    # a drop: the host the files stay on; "" for a transfer
    taker: Optional[str]         # a transfer: the card that has the directory now


def _leaves(conn: sqlite3.Connection, task_id: str, path: Optional[str] = None, before: int = 2**62) -> Iterator[Leave]:
    """Newest first, for as long as they explain the card's path (or ``path``, which it had up to the event ``before``):
    ``_fresh_path`` names the new directory after the old one. A card that an operator re-pointed since has none."""
    path = path or _where(conn, task_id)[0]
    for event_id, kind, payload in conn.execute(
            "SELECT id, kind, payload FROM task_events WHERE task_id = ? AND kind IN "
            "('origin_dropped','workspace_transferred') AND id < ? ORDER BY id DESC", (task_id, before)).fetchall():
        try:
            doc = json.loads(payload or "{}")
            taker = str(doc["to"]) if kind == "workspace_transferred" else None
            host = "" if taker else str(doc["host"])
        except (TypeError, ValueError, KeyError):
            return
        old, mark, tag = (path or "").rpartition(f".after-{taker}" if taker else ".fresh-")
        if not mark or not (tag == "" if taker else tag.isdigit()):
            return
        yield Leave(event_id, old, host, taker)
        path = old


def same_path(a: Optional[str], b: Optional[str]) -> bool:
    return bool(a and b) and (a == b or os.path.normpath(_key(a or "")) == os.path.normpath(_key(b or "")))


def _stays(conn: sqlite3.Connection, task_id: str, path: str) -> list[tuple[str, Optional[tuple[int, int]]]]:
    """The card, and each card that ``path`` was given to, with the event ids between which it held ``path``. None:
    the events do not say that it ever held it. A transfer names the path, so it counts also when the card's own path
    leads to it no more (a card opened again without its fresh directory has none), or is that same path again. The
    card's last stay comes after those of the cards it gave ``path`` to before."""
    until, taker, held, last = 2**62, None, _where(conn, task_id)[0], None
    for leave in (*_leaves(conn, task_id), None):
        if same_path(held, path):
            last = (leave.event_id if leave else 0, until)
            break
        if leave:
            until, taker, held = leave.event_id, leave.taker, leave.path
    out: list[tuple[str, Optional[tuple[int, int]]]] = []
    for event_id, gave, to, since in conn.execute(
            "SELECT id, json_extract(payload, '$.path'), json_extract(payload, '$.to'), COALESCE((SELECT MAX(b.id) "
            "FROM task_events b WHERE b.task_id = e.task_id AND b.id < e.id AND b.kind IN "
            "('origin_dropped','workspace_transferred')), 0) FROM task_events e WHERE task_id = ? "
            "AND kind = 'workspace_transferred' ORDER BY id", (task_id,)).fetchall():
        if to and same_path(gave, path) and not (last and to == taker):
            out += [*([] if last else [(task_id, (since, event_id))]), *_stays(conn, to, path)]
    if last:
        out += [(task_id, last), *(_stays(conn, taker, path) if taker else ())]
    return out or [(task_id, None)]


def _away(conn: sqlite3.Connection, task_id: str, path: str) -> str:
    """The card's runs, as an SQL list, that are known not to have worked at ``path`` although the card is back there:
    all their events are between the drop or transfer that took it off ``path`` and the reset that took it off the
    fresh directory. A run that was claimed before such a reset and went on after it is not one of them."""
    out: list[int] = []
    for reset, fresh in conn.execute(
            "SELECT id, json_extract(payload, '$.previous_path') FROM task_events WHERE task_id = ? "
            "AND kind = 'workspace_reset'", (task_id,)).fetchall():
        left = next((x for x in _leaves(conn, task_id, fresh, reset) if same_path(x.path, path)), None) if fresh else None
        if left:
            out += [run for run, in conn.execute(
                "SELECT run_id FROM task_events WHERE task_id = ? AND run_id IS NOT NULL GROUP BY run_id "
                "HAVING MIN(id) > ? AND MAX(id) < ?", (task_id, left.event_id, reset))]
    return ", ".join(map(str, out))


def last_run_at(conn: sqlite3.Connection, task_id: str, path: str) -> tuple[bool, Optional[int]]:
    """``(known, run)``: the last run of the card while it held ``path``, or of the card it gave ``path`` to. Not
    known: the events do not say that it ever held it. A run is placed by its first event."""
    stays = _stays(conn, task_id, path)
    for card, stay in reversed(stays):
        if stay == (0, 2**62):
            last = conn.execute("SELECT MAX(id) FROM task_runs WHERE task_id = ?", (card,)).fetchone()
        else:
            last = stay and conn.execute(
                "SELECT run_id FROM task_events WHERE task_id = ? AND run_id IS NOT NULL GROUP BY run_id "
                "HAVING MIN(id) > ? AND MIN(id) < ? ORDER BY run_id DESC LIMIT 1", (card, *stay)).fetchone()
        if last and last[0]:
            return True, last[0]
    return any(card == task_id and stay for card, stay in stays), None


def _last_run_on(conn: sqlite3.Connection, task_id: str, host: str, path: str) -> Optional[int]:
    """The card's last run on ``host`` up to the last one at ``path``, also when it has left ``path`` since."""
    return conn.execute("SELECT MAX(id) FROM task_runs WHERE task_id = ? AND LOWER(host) = ? AND id <= ?",
                        (task_id, host.lower(), last_run_at(conn, task_id, path)[1] or 0)).fetchone()[0]


@dataclass(frozen=True)
class Replay:
    """Where a card's files are, from the board as it is without this table."""
    task_id: str
    path: Optional[str]
    kind: str
    studio_run: Optional[int]    # a run that worked at ``path`` on the Studio
    pool: Optional[str]          # ``tasks.origin_host``
    pool_run: Optional[int]
    carried: Optional[str]
    unplaced: str                # why no row can be written; "" = one can
    left: Optional[Leave] = None      # the drop or transfer that ``path`` began with
    left_run: Optional[int] = None    # a drop: the last run on the host the files stay on


def carried_host_by_event(conn: sqlite3.Connection, task_id: str, workspace_path: Optional[str]) -> Optional[str]:
    """The newest carry event counts, and only while the card still points at that workspace (an operator who
    re-pointed it has moved it on)."""
    row = conn.execute("SELECT payload FROM task_events WHERE task_id=? AND kind=? ORDER BY id DESC LIMIT 1",
                       (task_id, CARRIED_EVENT)).fetchone()
    if row is None:
        return None
    try:
        doc = json.loads(row[0] or "{}")
    except (TypeError, ValueError):
        return None
    host = doc.get("host")
    # Either spelling the carry recorded counts: the stored path at carry time and the path the claim then
    # persisted (Prism 34bd0265a601: the persisted one is what the row holds on every later run).
    if not isinstance(host, str) or not host or workspace_path is None \
            or workspace_path not in (doc.get("workspace"), doc.get("path")):
        return None
    return host.lower()


def carried_by_another_event(conn: sqlite3.Connection, task_id: str, workspace_path: str) -> bool:
    """Whether another card's carry event names ``workspace_path``."""
    return any(_carries(conn, "task_id<>? AND instr(payload, ?) > 0", (task_id, json.dumps(workspace_path)),
                        workspace_path))


@dataclass(frozen=True)
class Carry:
    task_id: str
    path: str
    host: str     # "": the event does not say
    at: int
    event_id: int


def _carries(conn: sqlite3.Connection, where: str, args: tuple, path: Optional[str] = None) -> Iterator[Carry]:
    """The carry events, one for each path an event names, or only for ``path``. One that cannot be read counts."""
    for task_id, payload, at, event_id in conn.execute(
            f"SELECT task_id, payload, created_at, id FROM task_events WHERE kind = ? AND {where} ORDER BY id",
            (CARRIED_EVENT, *args)):
        try:
            doc = json.loads(payload or "{}")
            named, host = {doc.get("workspace"), doc.get("path")}, doc.get("host")
        except (TypeError, ValueError, AttributeError):
            named, host = {path or "?"}, None
        for one in sorted(p for p in named if isinstance(p, str) and p and path in (None, p)):
            yield Carry(task_id, one, host.lower() if isinstance(host, str) else "", at, event_id)


def _no_row(conn: sqlite3.Connection, carries: Iterator[Carry]) -> list[Carry]:
    """The last of ``carries`` to each place that no row tells of."""
    return [c for c in {(c.task_id, c.host, c.path): c for c in carries}.values() if not _told(conn, c)]


def _emptied(conn: sqlite3.Connection, host: str, path: str, run_id: Optional[int]) -> bool:
    """The removal of the directory at ``host:path`` was recorded, and neither this run nor a carry came after it."""
    removal, at = conn.execute(
        "SELECT id, created_at FROM task_events WHERE kind = ? AND json_extract(payload, '$.host') = ? "
        "AND json_extract(payload, '$.path') = ? ORDER BY id DESC LIMIT 1",
        (REMOVED_EVENT, host.lower(), _key(path))).fetchone() or (None, None)
    return removal is not None and conn.execute(
        "SELECT 1 FROM task_runs r WHERE id = ? AND COALESCE((SELECT MIN(e.id) FROM task_events e WHERE e.run_id = r.id "
        "AND e.task_id = r.task_id) > ?, started_at > ?)", (run_id, removal, at)).fetchone() is None and not any(
            c.host == host.lower() and same_path(c.path, path) for c in _carries(conn, "id > ?", (removal,)))


def _told(conn: sqlite3.Connection, c: Carry) -> bool:
    """A row that says the directory is gone, or was given away, tells of what was there before that. So does the event
    of a removal by the card, by one that it gave the directory to, or by the owner of a row there that is gone and
    those it gave the directory to (:func:`removed` writes no row where the board does not settle the carry).
    Neither tells of a later carry, or of files that a later run of those cards made there.
    The event alone does not tell while any card has a row there: no row of the carry leads to those files.
    Later than a removal is by event id; by the clock only where the events that would say so were pruned."""
    place = (c.host, _key(c.path))
    there = _select(conn, "WHERE host = ? AND path = ?", place)
    here = any(w.state not in ("moved", "gone") for w in there)
    stays = _stays(conn, c.task_id, c.path)
    for owner in {w.owner_task_id for w in there if w.state == "gone"} - {card for card, _ in stays}:
        stays += _stays(conn, owner, c.path)
    cards = {card for card, _ in stays}
    removal, removed_at = conn.execute(
        f"SELECT id, created_at FROM task_events WHERE task_id IN ({', '.join('?' * len(cards))}) AND kind = ? "
        "AND json_extract(payload, '$.host') = ? AND json_extract(payload, '$.path') = ? ORDER BY id DESC LIMIT 1",
        (*cards, REMOVED_EVENT, *place)).fetchone() or (None, None)
    row = _select(conn, f"WHERE owner_task_id = ? AND host = ? AND path = ? AND {_CARRIED} AND ({_HERE} OR "
                        "COALESCE(CASE state WHEN 'gone' THEN ? > ? END, updated_at >= ?)) ORDER BY rowid DESC LIMIT 1",
                  (c.task_id, *place, removal, c.event_id, c.at))
    if row and (here or all(w.state == "moved" for w in there)):
        return True
    if not row and (here or (removal or 0) <= c.event_id):
        return False
    since = max(w.updated_at for w in there) if row else removed_at
    for card, stay in stays:   # not known when: any run on that host can have been there
        if conn.execute("SELECT 1 FROM (SELECT started_at, (SELECT MIN(e.id) FROM task_events e WHERE e.run_id = r.id "
                        "AND e.task_id = r.task_id) AS first FROM task_runs r WHERE task_id = ? AND LOWER(host) = ? "
                        f"AND id NOT IN ({_away(conn, card, c.path)})) "
                        "WHERE COALESCE(first > ? AND first < ?, 1) AND COALESCE(first > ?, started_at > ?) LIMIT 1",
                        (card, c.host, *(stay or (0, 2**62)), removal, since)).fetchone():
            return False
    return True


def _own_no_row(conn: sqlite3.Connection, task_id: str) -> list[Carry]:
    return _no_row(conn, _carries(conn, "task_id = ?", (task_id,)))


def carried_without_a_row(conn: sqlite3.Connection, task_id: str, path: str) -> list[Carry]:
    """The carries to ``path`` by other cards that only an event tells of: what :func:`carried_by_another` misses."""
    return _no_row(conn, _carries(conn, "task_id<>? AND instr(payload, ?) > 0", (task_id, json.dumps(path)), path))


def studio_run_by_event(conn: sqlite3.Connection, task_id: str) -> Optional[int]:
    """The newest run on the Studio of a card that held the current path while it ran, None when there is none,
    :data:`UNPLACED_CHAIN` when the chain cannot be placed.

    The path is held from the card's latest ``origin_dropped`` or outgoing
    ``workspace_transferred`` (both leave the card on a fresh path) to now,
    and back through the ``--continues`` chain: each source held it up to its
    ``workspace_transferred`` event (Prism e641269822db), and from its
    previous drop or transfer (Prism f98378c58467). Run order against those events is by event id, so a run
    in the same second as the event is placed exactly (Prism c920880fe89d);
    a run with no events falls back to ``started_at`` and a tie counts
    (fail closed: the stranded refusal stays). Runs with a NULL host never
    spawned (or predate host recording) and are not counted.
    """
    card, upper, seen = task_id, None, set()
    while card and card not in seen and len(seen) < 32:
        seen.add(card)
        lower = conn.execute(
            "SELECT id, created_at FROM task_events WHERE task_id=?"
            " AND kind IN ('origin_dropped','workspace_transferred')"
            " AND id<? ORDER BY id DESC LIMIT 1",
            (card, upper[0] if upper else 2**62),
        ).fetchone()
        for run_id, started in conn.execute(
            "SELECT id, COALESCE(started_at, 0) FROM task_runs WHERE task_id=? AND LOWER(host)=? ORDER BY id DESC",
            (card, STUDIO),
        ).fetchall():
            first = conn.execute(
                "SELECT MIN(id) FROM task_events WHERE task_id=? AND run_id=?", (card, run_id),
            ).fetchone()[0]
            after = lower is None or (first > lower[0] if first is not None else started >= lower[1])
            before = upper is None or (first < upper[0] if first is not None else started <= upper[1])
            if after and before:
                return run_id
        if lower is not None:
            return None  # the path began at that drop/transfer; earlier holders used another dir
        cont = conn.execute(
            "SELECT payload FROM task_events WHERE task_id=? AND kind='continues' ORDER BY id DESC LIMIT 1",
            (card,),
        ).fetchone()
        try:
            parent = json.loads(cont[0]).get("parent") if cont else None
        except (TypeError, ValueError, AttributeError):
            parent = None
        if not parent:
            return None
        upper = conn.execute(
            "SELECT id, created_at FROM task_events WHERE task_id=? AND kind='workspace_transferred'"
            " AND json_extract(payload, '$.to')=? ORDER BY id DESC LIMIT 1",
            (parent, card),
        ).fetchone()
        if upper is None:
            return UNPLACED_CHAIN  # keep the refusal
        card = parent
    return None


def replay(conn: sqlite3.Connection, task_id: str) -> Replay:
    row = conn.execute("SELECT workspace_path, workspace_kind, origin_host FROM tasks WHERE id = ?",
                       (task_id,)).fetchone() or (None, None, None)
    path, kind, origin = row[0], row[1] or "scratch", row[2] or ""
    studio_run = studio_run_by_event(conn, task_id)
    carried = carried_host_by_event(conn, task_id, path)
    at = origin or carried or ""   # closing a card clears its origin host; its files stay where they were carried
    pool = at.lower() if at.lower() not in ("", STUDIO) else None
    pool_run = conn.execute("SELECT MAX(id) FROM task_runs WHERE task_id = ? AND host = ? "   # one spelling: a run
                            f"AND id NOT IN ({_away(conn, task_id, path or '')})",            # sets both columns
                            (task_id, at)).fetchone()[0] if pool else None
    left = next(_leaves(conn, task_id), None)
    left_run = _last_run_on(conn, task_id, left.host, left.path) if left and left.host else None
    why = ""
    if not path:
        why = "no workspace path"
    elif studio_run == UNPLACED_CHAIN:
        why = _BROKEN_CHAIN
    elif not (studio_run or pool or carried or left):
        why = "no run and no origin host at this path"
    return Replay(task_id, path, kind, studio_run or None, pool, pool_run, carried, why, left, left_run)


def _givers(conn: sqlite3.Connection, task_id: str, path: str) -> list[str]:
    """The cards that gave the directory at ``path`` to this one by ``--continues``, the nearest first."""
    out: list[str] = []
    card = task_id
    while True:
        row = conn.execute(
            "SELECT t.task_id FROM task_events c JOIN task_events t ON t.task_id = json_extract(c.payload, '$.parent') "
            "AND t.kind = 'workspace_transferred' AND json_extract(t.payload, '$.to') = c.task_id "
            "AND json_extract(t.payload, '$.path') = ? WHERE c.task_id = ? AND c.kind = 'continues' LIMIT 1",
            (path, card)).fetchone()
        if row is None or row[0] in (task_id, *out):
            return out
        card = row[0]
        out.append(card)


def _theirs(conn: sqlite3.Connection, task_id: str, host: str, path: str) -> Optional[Workspace]:
    """The present row at ``host:path`` when it is of a card that did not give the directory to this one."""
    there = _at(conn, host, path)
    return there if there and there.owner_task_id not in (task_id, *_givers(conn, task_id, path)) else None


def _left_behind(conn: sqlite3.Connection, task_id: str, path: str) -> list[Workspace]:
    """The rows at ``path`` of a card that gave the directory to this one, when no row recorded that. An owner that
    only works elsewhere now (a drop) keeps its row: its files are still there."""
    return [w for giver in _givers(conn, task_id, path) if _key(_where(conn, giver)[0] or "") != _key(path)
            for w in _own(conn, giver) if w.path == _key(path) and w.state not in ("moved", "gone")]


def _not_held(conn: sqlite3.Connection, seen: Replay) -> list[Workspace]:
    """The card's rows of the directory it dropped that do not say so. A later run there is another card's."""
    if not (seen.left and seen.left.host):
        return []
    return [w for w in _own(conn, seen.task_id) if w.path == _key(seen.left.path)
            and w.state not in ("held", "moved", "gone") and (w.holder_run_id or 0) <= (seen.left_run or 0)]


def _drop_unknown(conn: sqlite3.Connection, seen: Replay) -> bool:
    """No row says that the files of a dropped directory are on the host they stayed on, and they were not removed."""
    return bool(seen.left and seen.left.host) and not any(
        (w.holder_run_id or 0) >= (seen.left_run or 0)
        for w in _select(conn, "WHERE host = ? AND path = ?", (seen.left.host.lower(), _key(seen.left.path)))
    ) and not _emptied(conn, seen.left.host, seen.left.path, seen.left_run)


def _lacks(conn: sqlite3.Connection, seen: Replay) -> list[str]:
    """What the events say about the card's directory and the rows do not. Rows that say more are right: an event can
    be gone. A run counts as known when its host has a row there with that holder or a later one."""
    if seen.unplaced or not seen.path:
        return []
    rows = _select(conn, "WHERE path = ?", (_key(seen.path),))

    def known(host: str, run_id: Optional[int]) -> bool:
        return any(w.host == host and (run_id is None or (w.holder_run_id or 0) >= run_id) for w in rows)
    return [name for name, lacking in (
        ("owner", bool(_left_behind(conn, seen.task_id, seen.path))),
        ("studio", bool(seen.studio_run) and not known(STUDIO, seen.studio_run)),
        ("carried", bool(seen.carried) and (any(
            c.host == seen.carried and same_path(c.path, seen.path) for c in _own_no_row(conn, seen.task_id)) or (
                _carried_to(conn, seen.task_id, seen.path) != seen.carried
                and not _theirs(conn, seen.task_id, seen.carried or "", seen.path)))),   # theirs: it was carried over
        ("pool", bool(seen.pool) and not known(seen.pool or "", seen.pool_run)
         and not _emptied(conn, seen.pool or "", seen.path, seen.pool_run)),
        ("dropped", _drop_unknown(conn, seen) or bool(_not_held(conn, seen))),
        ("fresh", bool(seen.left) and not (rows or seen.studio_run or seen.carried or seen.pool))) if lacking]


def _carry_is_over(conn: sqlite3.Connection, seen: Replay) -> bool:
    """The directory that the card carried was removed, by the card it was given to, and nothing is there since."""
    return bool(seen.carried and seen.path) and _at(conn, seen.carried or "", seen.path or "") is None and not any(
        c.host == seen.carried and same_path(c.path, seen.path) for c in _own_no_row(conn, seen.task_id))


def _past(conn: sqlite3.Connection, seen: Replay, host: str, path: str, run_id: Optional[int]) -> str:
    """The card's time at a place where another card's row is now: a finished row of its own. The other one stays."""
    return _insert(conn, owner_task_id=seen.task_id, host=host.lower(), path=_key(path), kind=seen.kind, state="moved",
                   holder_run_id=run_id)


def _put(conn: sqlite3.Connection, seen: Replay, host: str, path: str, run_id: Optional[int]) -> None:
    """:func:`place` for what the events say of the past."""
    if _theirs(conn, seen.task_id, host, path):
        _past(conn, seen, host, path, run_id)
    else:
        place(conn, task_id=seen.task_id, host=host, path=path, kind=seen.kind, run_id=run_id)


def _seed(conn: sqlite3.Connection, seen: Replay) -> bool:
    """Add what the rows of the card's directory lack. No row is deleted, and no row of another card is written but of
    one that gave this card the directory. False: the card cannot be placed."""
    if seen.unplaced or not seen.path:
        return False
    lacks = _lacks(conn, seen)
    taken = seen.carried and _theirs(conn, seen.task_id, seen.carried, seen.path)
    if taken and "carried" in lacks:
        return False
    if "owner" in lacks:
        for w in _left_behind(conn, seen.task_id, seen.path):
            move(conn, w.id, host=w.host, path=w.path, owner=seen.task_id)
    redo = bool(seen.carried) and ("carried" in lacks or "studio" in lacks)   # the Studio run was before the carry
    if redo and _carry_is_over(conn, seen):   # the row must not hold the place again
        _ended(conn, seen, seen.carried, seen.path, seen.pool_run if seen.pool == seen.carried else None)
        lacks = [name for name in lacks if name != "studio" and (name != "pool" or seen.pool != seen.carried)]
    elif redo:
        if taken or _theirs(conn, seen.task_id, STUDIO, seen.path):
            source = _past(conn, seen, STUDIO, seen.path, seen.studio_run)
            if "carried" in lacks:
                _arrive(conn, source, seen.task_id, seen.carried, None)
        else:
            if "studio" in lacks:
                _put(conn, seen, STUDIO, seen.path, seen.studio_run)
            _carry(conn, seen.task_id, seen.carried, seen.path, seen.kind, None)
    elif "studio" in lacks:
        _put(conn, seen, STUDIO, seen.path, seen.studio_run)
    if seen.pool and "pool" in lacks:
        _put(conn, seen, seen.pool, seen.path, seen.pool_run)
    if seen.left and "dropped" in lacks:
        if _drop_unknown(conn, seen):
            _put(conn, seen, seen.left.host, seen.left.path, seen.left_run)
        for w in _not_held(conn, seen):
            set_state(conn, w.id, "held")
    if "fresh" in lacks:
        place(conn, task_id=seen.task_id, host=STUDIO, path=seen.path, kind=seen.kind)
    return True


def _carry(conn: sqlite3.Connection, owner: str, host: str, path: str, kind: str, run_id: Optional[int]) -> None:
    there = _at(conn, host, path)
    if there is not None and _at(conn, STUDIO, path) is None and _select(
            conn, f"WHERE id = ? AND owner_task_id = ? AND {_CARRIED}", (there.id, owner)):
        set_state(conn, there.id, "live", holder_run_id=run_id)
        return
    source = place(conn, task_id=owner, host=STUDIO, path=path, kind=kind)
    set_state(conn, source, "moved")
    _arrive(conn, source, owner, host, run_id)


def _arrive(conn: sqlite3.Connection, source_id: str, owner: str, host: str, run_id: Optional[int]) -> None:
    source = _select(conn, "WHERE id = ?", (source_id,))[0]
    there = _at(conn, host, source.path)
    if there is not None:   # an earlier run left a directory there: the carry was merged over it
        set_state(conn, there.id, "moved")
        run_id = run_id or there.holder_run_id
    _insert(conn, owner_task_id=owner, host=host.lower(), path=source.path, kind=source.kind, state="live",
            holder_run_id=run_id or source.holder_run_id, source_id=source_id)


def _ended(conn: sqlite3.Connection, seen: Replay, host: str, path: str, run_id: Optional[int]) -> None:
    """The card's carry to ``host`` that only its event told of, and its end: finished rows of its own. On another host
    only the card's own Studio row is written, which the carry came from."""
    source = _at(conn, STUDIO, path)
    if source and source.owner_task_id == seen.task_id:
        set_state(conn, source.id, "moved", holder_run_id=max(source.holder_run_id or 0, seen.studio_run or 0) or None)
        source_id = source.id
    else:
        source_id = _past(conn, seen, STUDIO, path, seen.studio_run)
    there = _at(conn, host, path)
    if there and not _theirs(conn, seen.task_id, host, path):   # the carry was merged over it
        set_state(conn, there.id, "moved")
    _insert(conn, owner_task_id=seen.task_id, host=host, path=_key(path), kind=seen.kind, state="gone",
            holder_run_id=run_id, source_id=source_id)


# --- the writers' moments -------------------------------------------------------------------------

def _record(conn: sqlite3.Connection, task_id: str, rows: Callable[[str], object]) -> None:
    """Run ``rows(owner)`` under the switch, once the owner of the card's directory has the rows the events give it.
    Called before the board changes: the events are read now, and in ``shadow`` the rows follow the commit."""
    if record_switch.mode(NAME) == "off":
        return

    def before() -> Replay:
        chain = _chain(conn, task_id)
        owner = chain[-1][0] if chain and chain[-1][1] == chain[0][1] else task_id   # an owner that moved on: not its
        return replay(conn, owner)
    seen = rec.prepare(NAME, before)
    if seen is None:
        return

    def write() -> None:
        if not _own(conn, seen.task_id) and not _seed(conn, seen) and seen.unplaced == _BROKEN_CHAIN:
            return   # a row would say that no run worked here on the Studio; the events cannot rule that out
        rows(seen.task_id)
    rec.write(conn, NAME, write)


def _where(conn: sqlite3.Connection, task_id: str) -> tuple[Optional[str], str]:
    row = conn.execute("SELECT workspace_path, workspace_kind FROM tasks WHERE id = ?", (task_id,)).fetchone()
    return (row[0], row[1] or "scratch") if row else (None, "scratch")


def placed(conn: sqlite3.Connection, task_id: str, run_id: int, host: Optional[str]) -> None:
    """A run is about to start in the card's directory on ``host`` (None: the Studio)."""
    path, kind = _where(conn, task_id)
    if path:
        _record(conn, task_id, lambda owner: place(conn, task_id=owner, host=host or STUDIO, path=path, kind=kind,
                                                   run_id=run_id))


def carrying(conn: sqlite3.Connection, task_id: str, path: str, *, ended: bool = False) -> None:
    """The Studio's copy is being copied to a pool host; ``ended``: that copy was given up."""
    kind = _where(conn, task_id)[1]

    def rows(owner: str) -> None:
        source = _at(conn, STUDIO, path)
        if ended:
            if source is not None and source.state == "carrying":
                set_state(conn, source.id, "live" if source.holder_run_id else "placeholder")
            return
        set_state(conn, place(conn, task_id=owner, host=STUDIO, path=path, kind=kind), "carrying")
    _record(conn, task_id, rows)


def carried(conn: sqlite3.Connection, task_id: str, run_id: Optional[int], host: str, path: str) -> None:
    """The copy on ``host`` is the card's workspace from now on."""
    kind = _where(conn, task_id)[1]
    _record(conn, task_id, lambda owner: _carry(conn, owner, host, path, kind, run_id))


def dropped(conn: sqlite3.Connection, task_id: str, host: str, fresh: Optional[str]) -> None:
    """The card starts again in ``fresh``; its files stay behind, on ``host``, and keep their row."""
    path, kind = _where(conn, task_id)
    if not path or not fresh:
        return

    def rows(owner: str) -> None:
        place(conn, task_id=owner, host=host, path=path, kind=kind)
        for w in _own(conn, task_id):
            if w.path == _key(path):
                set_state(conn, w.id, "held")
        place(conn, task_id=task_id, host=STUDIO, path=fresh, kind=kind)
    _record(conn, task_id, rows)


def transferred(conn: sqlite3.Connection, parent_id: str, child_id: str, fresh: str) -> None:
    """``child_id`` takes over the directory of ``parent_id``, which starts again in ``fresh``."""
    path, kind = _where(conn, parent_id)

    def rows(_owner: str) -> None:
        for w in _own(conn, parent_id):
            if path and w.path == _key(path) and w.state not in ("moved", "gone"):
                move(conn, w.id, host=w.host, path=w.path, owner=child_id)
        place(conn, task_id=parent_id, host=STUDIO, path=fresh, kind=kind)
    _record(conn, parent_id, rows)


def removed(conn: Optional[sqlite3.Connection], task_id: Optional[str], host: str, path: str) -> bool:
    """The directory at ``host:path`` was removed. That ends the custody of a carry, also of one that only an event of
    the card, or of one that gave it the directory, told of until now: a later backfill must not bring it back. Where
    the board does not settle such a carry the event alone says so (:func:`_told`). It says nothing of another host, or
    of the row of a card that did not give this one the directory. A row that no carry led to ends here only when a
    carry to this place was removed before: that one stays held while there is a row (:func:`_told`).
    True always: the files are gone, also when the row cannot be written. It then stays, and holds the path."""
    if conn is None:
        return True
    from hermes_cli import kanban_db

    host = host.lower()

    def rows() -> None:
        with _txn(conn):
            seen = replay(conn, task_id) if task_id else None
            here = seen if seen and same_path(seen.path, path) else None
            told_by_event = {c.task_id for card in (task_id, *_givers(conn, task_id, path))
                             for c in _own_no_row(conn, card) if c.host == host and same_path(c.path, path)
                             } if task_id else set()
            there = None if task_id and _theirs(conn, task_id, host, path) else _at(conn, host, path)
            ran = max((here.pool_run if here and here.pool == host else None) or 0,   # also one in ``off``: it is over
                      (_last_run_on(conn, task_id, host, path) if task_id else None) or 0) or None
            by = task_id if told_by_event else None
            if here and task_id in told_by_event and here.carried == host and not here.unplaced:
                _ended(conn, here, host, path, ran)
            elif there and (told_by_event or _emptied(conn, host, path, None) or _select(
                    conn, f"WHERE id IN ({_CARRIED_LINE}) AND host = ? LIMIT 1", (_key(path), "", host))):
                set_state(conn, there.id, "gone", holder_run_id=max(ran or 0, there.holder_run_id or 0) or None)
                by = there.owner_task_id
            if by:
                kanban_db._append_event(conn, by, REMOVED_EVENT, {"host": host, "path": _key(path)})
    try:
        rec.write(conn, NAME, rows)
    except (sqlite3.Error, rec.RecordsUnreadable) as exc:
        rec.failed(NAME, exc, "on")
    return True


def held(conn: sqlite3.Connection, task_id: str) -> None:
    """A delete of the card's directory was refused."""
    path, kind = _where(conn, task_id)
    if not path:
        return
    last = conn.execute("SELECT host FROM task_runs WHERE task_id = ? AND host IS NOT NULL ORDER BY id DESC LIMIT 1",
                        (task_id,)).fetchone()

    def rows(owner: str) -> None:
        now = current(conn, task_id)
        if now is None and _select(conn, f"WHERE owner_task_id = ? AND path = ? AND state = 'gone' AND {_CARRIED} LIMIT 1",
                                   (owner, _key(path))):
            return   # removed on its host: what is refused now is the Studio's placeholder
        set_state(conn, now.id if now else place(conn, task_id=owner, host=last[0] if last else STUDIO, path=path,
                                                 kind=kind), "held")
    _record(conn, task_id, rows)


# --- read -----------------------------------------------------------------------------------------

def _carried_to(conn: sqlite3.Connection, task_id: str, path: str) -> Optional[str]:
    # One that is gone still counts: the Studio's copy is no more the card's work than before the removal.
    found = _select(conn, f"WHERE owner_task_id = ? AND path = ? AND state <> 'moved' AND {_CARRIED} "
                          "ORDER BY rowid DESC LIMIT 1", (task_id, _key(path)))
    return found[0].host if found else None


def carried_to(conn: sqlite3.Connection, task_id: str, path: str) -> Any:
    """The pool host the card's directory at ``path`` was carried to, None, or :data:`NOT_RECORDED`."""
    return _carried_to(conn, task_id, path) or (None if _own(conn, task_id) else NOT_RECORDED)


def carried_by_another(conn: sqlite3.Connection, task_id: str, path: str) -> bool:
    """Whether a directory that another card carried to ``path`` is still there: its row, or the row of the card it was
    given to, is not ``gone``, or a card has worked at that place since. A card that was given such a directory gets
    True as well: a carry of its Studio copy would overwrite the files it was given."""
    return bool(_select(
        conn, f"w WHERE id IN ({_CARRIED_LINE}) AND CASE state "
              "WHEN 'gone' THEN EXISTS (SELECT 1 FROM workspaces h WHERE h.host = w.host AND h.path = w.path "
              "AND h.state NOT IN ('moved','gone')) "
              "WHEN 'moved' THEN NOT EXISTS (SELECT 1 FROM workspaces n WHERE n.source_id = w.id) ELSE 1 END LIMIT 1",
        (_key(path), task_id)))


def carry_shared(conn: sqlite3.Connection, task_id: str, path: str) -> bool:
    """Whether another card carried the directory at ``path``. In ``on`` the rows answer. A carry that has none (its
    card is from before the switch, and no backfill was run) is still answered by its event, with one log line each
    time: with none of those lines the events are not needed here."""
    mode = record_switch.mode(NAME)
    if mode == "on":
        try:
            if carried_by_another(conn, task_id, path):
                return True
            lost = carried_without_a_row(conn, task_id, path)
        except rec.RecordsUnreadable as exc:
            _say(conn, task_id, "carry_path_shared",
                 f"kanban records: {NAME} of {task_id} unreadable, its workspace is held ({exc})")
            return True
        if lost:
            _log.warning("record_fallback name=%s key=%s field=carry_path_shared path=%s carried_by=%s", NAME, task_id,
                         path, ",".join(sorted({c.task_id for c in lost})))
        return bool(lost)
    answer = carried_by_another_event(conn, task_id, path)
    if mode == "shadow":
        from hermes_cli.kanban_db_connect import on_commit

        def compare() -> None:
            try:
                old, new = _carry_answers(conn, task_id, path)
            except rec.RecordsUnreadable as exc:
                _say(conn, "", "", f"kanban records: {NAME} not compared ({exc})")
                return
            if old != new:
                _say(conn, task_id, "carry_path_shared", f"record_mismatch name={NAME} key={task_id} "
                                                         f"field=carry_path_shared old={old!r} new={new!r}")
        on_commit(conn, compare)
    return answer


def _carry_answers(conn: sqlite3.Connection, task_id: str, path: str) -> tuple[bool, Any]:
    """The events' answer and the rows', :data:`NOT_RECORDED` for a carry that only an event tells of. An event does
    not know that its directory was removed: where a row says so, that is no difference."""
    if carried_by_another(conn, task_id, path):
        return carried_by_another_event(conn, task_id, path), True
    return (True, NOT_RECORDED) if carried_without_a_row(conn, task_id, path) else (False, False)


def ran_on_studio(conn: sqlite3.Connection, task_id: str) -> Any:
    """Whether a run is known to have worked in the card's current directory on the Studio: from the card's rows there
    and those they came from. Another card's row does not say whose run it was (two cards can share a directory, or
    have the same path on two hosts): :data:`NOT_RECORDED`."""
    path = _key(_where(conn, task_id)[0] or "")
    there = "host = ? AND path = ? AND holder_run_id IS NOT NULL"
    # The holder can also be a run of a card that reads the directory: that one is not the card's.
    if _select(conn, f"WHERE {there} AND id IN (WITH RECURSIVE line(id) AS (SELECT id FROM workspaces "
                     "WHERE owner_task_id = ? AND path = ? UNION SELECT w.source_id FROM workspaces w "
                     "JOIN line ON w.id = line.id WHERE w.source_id IS NOT NULL) SELECT id FROM line) "
                     "AND (SELECT task_id FROM task_runs WHERE id = holder_run_id) = owner_task_id LIMIT 1",
               (STUDIO, path, task_id, path)):
        return True
    own = _own(conn, task_id)
    if not own or _select(conn, f"WHERE {there} LIMIT 1", (STUDIO, path)):
        return NOT_RECORDED
    # A path that changed without a drop or a transfer (a worktree card ported to a pool host): its directory is
    # neither held nor given away, and the card's work there still counts.
    kept = {w.path for w in own if w.state in ("live", "carrying")} - {path}
    if any(w.host == STUDIO and w.holder_run_id and w.path in kept for w in own):
        return NOT_RECORDED
    return False


def bound_to(conn: sqlite3.Connection, task_id: str, path: str) -> Any:
    """The host of the directory at ``path`` that the card held before and has left: of its own row there, or of the
    card it gave the directory to."""
    found = _select(conn, "WHERE path = ? AND " + _HERE + " AND owner_task_id IN (WITH RECURSIVE who(t) AS ("
                    "SELECT ? UNION SELECT n.owner_task_id FROM who JOIN workspaces o ON o.owner_task_id = who.t "
                    "AND o.path = ? JOIN workspaces n ON n.source_id = o.id AND n.path = o.path) SELECT t FROM who) "
                    "ORDER BY COALESCE(holder_run_id, 0) DESC, rowid DESC LIMIT 1", (_key(path), task_id, _key(path)))
    return found[0].host if found else NOT_RECORDED


def worked_here(conn: sqlite3.Connection, task_id: str, path: str, host: str, run_id: int) -> Any:
    """Whether the card's last run, on ``host``, worked in its current directory at ``path``. False: that was in a
    directory the card has dropped or given away."""
    ran = "host = ? AND holder_run_id >= ?"
    if _select(conn, f"WHERE path = ? AND {ran} LIMIT 1", (_key(path), host, run_id)):
        return True
    own = _own(conn, task_id)
    if any(w.path == _key(path) for w in own) and any(
            w.path != _key(path) and w.host == host and (w.holder_run_id or 0) >= run_id
            and w.state in ("held", "moved") for w in own):
        return False
    return NOT_RECORDED if next(_leaves(conn, task_id), None) else True


def _say(conn: sqlite3.Connection, key: str, field: str, text: str) -> None:
    from hermes_cli.kanban_db_connect import _main_db_file

    at = (_main_db_file(conn), key, field)
    if _SAID.get(at) != text:
        if len(_SAID) >= _SAID_MAX:
            _SAID.clear()
        _SAID[at] = text
        _log.warning("%s", text)


def read(conn: sqlite3.Connection, task_id: str, field: str, *, old: Callable[[], Any], new: Callable[[], Any],
         unreadable: Any) -> Any:
    """``old()``, today's answer, or in ``on`` the rows' answer ``new()`` where there is one. ``unreadable`` is the
    answer that keeps the files, for when the table cannot be read. ``shadow`` compares, after the caller's commit."""
    mode = record_switch.mode(NAME)
    if mode == "on":
        try:
            found = new()
        except rec.RecordsUnreadable as exc:
            _say(conn, task_id, field, f"kanban records: {NAME} of {task_id} unreadable, its workspace is held ({exc})")
            return unreadable
        return old() if found is NOT_RECORDED else found
    answer = old()
    if mode == "shadow":
        from hermes_cli.kanban_db_connect import on_commit

        def compare() -> None:
            try:
                found = new()
            except rec.RecordsUnreadable as exc:
                _say(conn, "", "", f"kanban records: {NAME} not compared ({exc})")
                return
            if found is not NOT_RECORDED and found != answer:
                _say(conn, task_id, field, f"record_mismatch name={NAME} key={task_id} field={field} "
                                           f"old={answer!r} new={found!r}")
        on_commit(conn, compare)
    return answer


# --- backfill and compare -------------------------------------------------------------------------

def differences(conn: sqlite3.Connection, task_id: str) -> list[tuple[str, Any, Any]]:
    """``(reader, the events' answer, the rows' answer)`` of every reader that would answer differently in ``on``, or
    that says True only because an event does."""
    from hermes_cli import kanban_db_workspace as kbw

    path = _where(conn, task_id)[0]
    pairs: list[tuple[str, Any, Any]] = [   # a carry of its own without a row: what another card at that path is told
        (f"carry_path_shared:{c.path}", True, NOT_RECORDED) for c in _own_no_row(conn, task_id)]
    pairs += [   # of the card, and of the cards whose directory it reads
        ("bind_host" if t == task_id else f"bind_host:{t}", kbw.bind_host_by_event(conn, t, path),
         kbw.bind_host_by_run(conn, t, path)) for t, _ in _chain(conn, task_id)]
    if path:
        pairs += [("carried_host", carried_host_by_event(conn, task_id, path), carried_to(conn, task_id, path)),
                  ("carry_path_shared", *_carry_answers(conn, task_id, path)),
                  ("ran_on_studio", studio_run_by_event(conn, task_id) is not None,
                   ran_on_studio(conn, task_id))]
    return [p for p in pairs if p[1] != p[2] and (p[2] is not NOT_RECORDED or p[1] is True)]


def _cards(conn: sqlite3.Connection) -> list[str]:
    """The open cards, and closed ones that have rows or carried a directory: one can be opened again, and what it
    carried is still there."""
    return [r[0] for r in conn.execute(
        "SELECT id FROM tasks WHERE status NOT IN ('done','archived') UNION SELECT owner_task_id FROM workspaces "
        "UNION SELECT task_id FROM task_events WHERE kind = ? ORDER BY 1", (CARRIED_EVENT,))]


def _undecided(conn: sqlite3.Connection, seen: Replay) -> list[tuple[Carry, str]]:
    """The card's carries without a row that :func:`_seed` cannot write, each with the reason."""
    out = []
    for c in _own_no_row(conn, seen.task_id):
        there = _theirs(conn, c.task_id, c.host, c.path)
        if seen.unplaced:
            why = seen.unplaced
        elif not same_path(c.path, seen.path):
            why = f"the card works in {seen.path} now"
        elif c.host != seen.carried:
            why = f"its newest carry is to {seen.carried}"
        elif there:
            why = f"that directory has a row of {there.owner_task_id}"
        else:
            continue
        out.append((c, why))
    return out


def backfill(conn: sqlite3.Connection, *, apply: bool) -> dict[str, list[str]]:
    """Give each card without rows (:func:`_cards`) the rows its events describe, and add to the others what a time in
    ``off`` left out. No row is deleted: the events may be gone. A carry that the events do not settle is listed as
    ``undecided`` and not written. Safe to repeat. One short transaction per card."""
    out: dict[str, list[str]] = {"written": [], "repaired": [], "kept": [], "unplaced": [], "undecided": []}
    for task_id in _cards(conn):
        with _txn(conn) if apply else contextlib.nullcontext():
            seen, own = replay(conn, task_id), _own(conn, task_id)
            lacks = _lacks(conn, seen)
            unsettled = _undecided(conn, seen)
            out["undecided"] += [f"{c.task_id} carried={c.host} path={c.path} why={why}" for c, why in unsettled]
            if any(c.host == seen.carried and same_path(c.path, seen.path) for c, _ in unsettled):
                continue   # such as one where another card has a row: that is not overwritten
            if not lacks and (own or not seen.unplaced):
                out["kept"].append(task_id)
                continue
            line = (f"{task_id} path={seen.path} studio_run={seen.studio_run} pool={seen.pool} carried={seen.carried}"
                    + (f" why={seen.unplaced}" if seen.unplaced else f" lacks={','.join(lacks)}"))
            if apply:
                _seed(conn, seen)
            out["unplaced" if seen.unplaced else "repaired" if own else "written"].append(line)
    return out


def _hosts_disagree(conn: sqlite3.Connection, task_id: str) -> Optional[str]:
    """The card's two host fields, when they differ, with the row that settles it."""
    origin, last = conn.execute(
        "SELECT LOWER(origin_host), (SELECT LOWER(host) FROM task_runs WHERE task_id = t.id AND host IS NOT NULL "
        "ORDER BY id DESC LIMIT 1) FROM tasks t WHERE id = ?", (task_id,)).fetchone() or (None, None)
    if last is None or origin == (None if last == STUDIO else last):
        return None
    now = current(conn, task_id)
    return f"{task_id} origin_host={origin} last_run_host={last} row={f'{now.host}:{now.path}' if now else None}"


def main(argv: Optional[list[str]] = None) -> int:
    from hermes_cli import kanban_db as kb

    p = argparse.ArgumentParser(prog="python -m hermes_cli.kanban_workspaces")
    p.add_argument("verb", choices=("backfill", "compare"))
    p.add_argument("--board", default=None)
    p.add_argument("--apply", action="store_true", help="backfill: write the rows (without it: print them)")
    args = p.parse_args(argv)
    if args.apply and record_switch.mode(NAME) == "off":
        print(f"records.{NAME} is off: set it to 'shadow' first, or what happens after the backfill is not recorded",
              file=sys.stderr)
        return 2
    with contextlib.closing(kb.connect(board=args.board, readonly=not args.apply)) as conn:
        if args.verb == "backfill":
            done = backfill(conn, apply=args.apply)
            for kind in ("written", "repaired", "unplaced", "undecided"):
                for line in done[kind]:
                    print(f"{kind}: {line}")
            print(("" if args.apply else "dry run: ") + " ".join(f"{k}={len(v)}" for k, v in done.items()))
            return 0
        cards = _cards(conn)
        found = [(t, *d) for t in cards for d in differences(conn, t)]
        for task_id, field, old, new in found:
            print(f"differs: {task_id} {field} old={old!r} new={new!r}")
        split = [line for t in cards if (line := _hosts_disagree(conn, t))]
        for line in split:
            print(f"hosts disagree: {line}")
        bare = sum(not _own(conn, t) for t in cards)
        print(f"cards={len(cards)} without_a_row={bare} differences={len(found)} hosts_disagree={len(split)}")
        return 1 if found else 0


if __name__ == "__main__":
    from hermes_cli import kanban_workspaces   # the copy the readers import: NOT_RECORDED is one object

    sys.exit(kanban_workspaces.main())
