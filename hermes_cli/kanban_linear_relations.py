"""A person's 'blocked by' in Linear, taken over as the kanban link or answered and removed again (t_51c4e13b).

Only on a board whose owner lists people in ``kanban.linear.boards.<slug>.person_relations``. ``linear-sync`` calls
:func:`settle` between its poll and its flush. A 'blocks' set on the other issue is the same relation, seen from there.

* **Taken over**: a listed person set it and both issues are cards of this board. ``kanban_db.link_tasks`` runs as
  ``linear:<user id>``, the call the dashboard makes, so the dashboard's rules decide. When a listed person removes such
  a relation the card gets back the link it had before: none, or the ``derived-from`` one the relation replaced. A link
  written on the board since then is the board's own and stays.
* **Answered**: anything else. One transaction adds one comment (fixed sentences, issue keys and card ids: nothing a
  person or an exception wrote) and records that the relation has to go; then it is removed in Linear. A run killed in
  between only removes it. A removal that does not count leaves the link and says so. A link an agent removes on the
  board takes its relation along, or it would go on stopping claims there.
* **Not seen yet**: Linear may show the history entry late. After :data:`LOOKS` runs the change is answered. A circle
  is not answered while such a removal is open: it may be the link that closes it.

A relation is known by its id in Linear. Another id for the same two issues is a removal and then a new relation.

The board's link is the record: it is sent in the child's metadata as every link is, and no relation is ever created.

An issue's relations are read when the poll delivered a newer revision of it than the last read, once for every open card
when the key is first set, and after a claim that such a relation refused. While a link taken over still holds its card
they are read again every :data:`RECHECK` seconds: it is not known that removing a relation moves the issue's revision.
"""
from __future__ import annotations

import re
import sqlite3
import time
from dataclasses import dataclass
from typing import Any, Iterable, NamedTuple, Optional

from hermes_cli import kanban_db as kb, kanban_linear_out as lo

LOOKS = 5
RECHECK = 600
AUTHOR = lo.COMMENT_WORKER
CLOSED = ("done", "archived")
FIELD = "relations"   # of linear_in_watermarks: the revision of an issue whose relations were read last
_KEY = re.compile(r"[A-Z][A-Z0-9_]{0,15}-[0-9]{1,9}")
# Kept across unenrol like the other linear_in_ tables. ``was``: the kind of the link the pair had before ('' = none).
_DDL = ("CREATE TABLE IF NOT EXISTS linear_in_relations (child TEXT NOT NULL, blocker TEXT NOT NULL, name TEXT NOT NULL,"
        " relation TEXT NOT NULL, parent TEXT NOT NULL DEFAULT '', was TEXT NOT NULL DEFAULT '',"
        " linked INTEGER NOT NULL DEFAULT 0, refused INTEGER NOT NULL DEFAULT 0, looks INTEGER NOT NULL DEFAULT 0,"
        " checked INTEGER NOT NULL DEFAULT 0,"
        " PRIMARY KEY (child, blocker))")

UNSEEN = "Kanban could not see who did it."
NOT_LISTED = "Only a listed person's own change counts on this board, not another person's or an automation's."
NOT_HERE = "The other issue is not a card of this board."
RUNNING = "The card is being worked on, and a running card cannot be made to wait."
CIRCLE = "It would make a circle: the other card already waits on this one."
RULES = "The board's rules refused the link."
BOARD_LINK = "That link was made on the board and has to be removed there."


class _Row(NamedTuple):
    child: str
    blocker: str          # the blocking issue's id
    name: str             # its key in Linear
    relation: str         # the relation's id
    parent: str = ""      # its card
    was: str = ""
    linked: int = 0       # the board has the link
    refused: int = 0      # answered: only its removal in Linear is left to do
    looks: int = 0        # runs that could not see who did it
    checked: int = 0


def _has(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'linear_in_relations'"
                        ).fetchone() is not None


def _rows(conn: sqlite3.Connection, where: str = "1", *args: Any) -> list:
    return [_Row(*r) for r in conn.execute(f"SELECT {', '.join(_Row._fields)} FROM linear_in_relations WHERE {where} "
                                           "ORDER BY child, blocker", args)] if _has(conn) else []


def _save(conn: sqlite3.Connection, row: _Row) -> None:
    conn.execute(f"INSERT OR REPLACE INTO linear_in_relations ({', '.join(_Row._fields)}) "
                 f"VALUES ({', '.join('?' * len(row))})", row)


def _drop(conn: sqlite3.Connection, row: _Row) -> None:
    conn.execute("DELETE FROM linear_in_relations WHERE child = ? AND blocker = ?", (row.child, row.blocker))


def _status(conn: sqlite3.Connection, card: str) -> str:
    task = kb.get_task(conn, card)
    return task.status if task else ""


def _gating(conn: sqlite3.Connection, child: str, parent: str) -> bool:
    return dict(kb.parent_links(conn, child)).get(parent) in kb.GATING_LINK_KINDS


def _boards_own(conn: sqlite3.Connection, row: _Row) -> bool:
    """The link was written on the board after it was taken over: again, or as another kind."""
    last = conn.execute("SELECT actor_profile FROM task_events WHERE task_id = ? AND kind = 'linked' AND json_extract("
                        "payload, '$.parent') = ? ORDER BY id DESC LIMIT 1", (row.child, row.parent)).fetchone()
    return last is not None and not (last[0] or "").startswith("linear:")


# --- what Linear holds -----------------------------------------------------------------------------------------------

# What blocks each issue and who last changed that. ``ab`` / ``rb`` in the history: a blocker was added / removed, named
# by its key. Not in the transport's DOCS, so no batch or memo answers it: always a fresh read.
RELATIONS_BATCH = 25   # by the page sizes below, not batch_size(): Linear prices a query by what it may return
_CARD_RELATIONS = ("query CardRelations($issues: [ID!], $n: Int!) { issues(first: $n, includeArchived: true, filter:"
                   " { id: { in: $issues } }) { nodes { id updatedAt team { id }"
                   " inverseRelations(first: 50) { nodes { id type issue { id identifier } }"
                   " pageInfo { hasNextPage } } history(first: 50) { nodes { createdAt actorId botActor { id }"
                   " relationChanges { identifier type } } } } } }")
_RELATION_DELETE = "mutation IssueRelationDelete($id: String!) { issueRelationDelete(id: $id) { success } }"


@dataclass(frozen=True)
class NativeBlock:
    """One native ``blocks`` relation INTO the observed issue: ``blocker_id`` blocks ``blocked_id`` (the observed
    issue). Directed as Linear holds it: the relation's ``issue`` is the blocker, its ``relatedIssue`` the blocked."""
    relation_id: str
    blocker_id: str
    blocker_team_id: str
    blocked_id: str
    completed: bool = False


@dataclass(frozen=True)
class NativeObservation:
    """What :meth:`LinearTransport.observe_native` saw, nothing decided. ``complete`` False: ``reason`` names why and
    ``blocked_by`` is None; a private workflow-only read can still retain the validated state name.
    ``complete`` True: ``blocked_by`` is the full set of incoming native blocks (empty only when Linear reported
    none on a single, untruncated page)."""
    issue_id: str
    complete: bool
    reason: str = ""
    team_id: Optional[str] = None
    state_id: Optional[str] = None
    state_name: Optional[str] = None
    blocked_by: Optional[tuple] = None


@dataclass(frozen=True)
class CardRelations:
    """What :func:`card_relations` read of one issue, nothing decided."""
    updated_at: str
    blocks: dict   # the blocking issue's id -> (relation id, that issue's key)
    whole: bool    # every relation is in ``blocks``: only then is a missing one gone
    changes: dict  # an issue's key -> [(``ab`` | ``rb``, the Linear user id, '' for no person)], the newest first


def card_relations(tr: Any, issues: list) -> dict:
    """``{issue id: CardRelations}``, one request per :data:`RELATIONS_BATCH` issues. An issue that is gone or outside
    the team is left out. An answer that does not read raises: it is never "no relations"."""
    from hermes_cli.kanban_linear_transport import LinearError
    found: dict = {}
    for at in range(0, len(issues), RELATIONS_BATCH):
        part = issues[at:at + RELATIONS_BATCH]
        data, err, _ = tr._request("CardRelations", _CARD_RELATIONS, {"issues": part, "n": len(part)})
        try:
            if err:
                raise ValueError(err)
            for node in data["issues"]["nodes"]:
                if node["id"] not in part or (node.get("team") or {}).get("id") != tr.team_id:
                    continue
                relations, changes = node["inverseRelations"], {}
                # newest first, as Linear lists them, which decides between equal times
                for entry in sorted(node["history"]["nodes"], key=lambda h: h["createdAt"], reverse=True):
                    who = "" if entry["botActor"] else entry["actorId"] or ""
                    for change in entry["relationChanges"] or []:
                        if change["type"] in ("ab", "rb"):
                            changes.setdefault(change["identifier"], []).append((change["type"], who))
                found[node["id"]] = CardRelations(
                    node["updatedAt"], {r["issue"]["id"]: (r["id"], r["issue"]["identifier"])
                                        for r in relations["nodes"] if r["type"] == "blocks"},
                    relations["pageInfo"]["hasNextPage"] is False, changes)
                tr.owned.add(node["id"])
        except (KeyError, TypeError, ValueError):
            raise LinearError("CardRelations: read failed") from None
    return found


def delete_relation(tr: Any, issue_id: str, relation_id: str) -> bool:
    """Remove a relation :func:`card_relations` read on ``issue_id``. True: it is gone."""
    from hermes_cli import linear_client as lc
    lc.check_team_pin("IssueRelationDelete", {"issueId": issue_id}, tr.team_id, tr.owned, ())
    data, err, _ = tr._request("IssueRelationDelete", _RELATION_DELETE, {"id": relation_id})
    return "not found" in err or (not err and (data.get("issueRelationDelete") or {}).get("success") is True)


# --- the claim door ---------------------------------------------------------------------------------------------------

def released(conn: sqlite3.Connection, child: str) -> set:
    """The issues whose relation into ``child`` was taken over and whose card is archived. That releases the child here
    but is no completed state in Linear; the claim's own transaction still checks the parents."""
    return {r.blocker for r in _rows(conn, "child = ? AND linked = 1", child) if _status(conn, r.parent) == "archived"}


def blocked(conn: sqlite3.Connection, iid: str, blockers: Iterable[str]) -> str:
    """What a claim refused by relations in Linear records for ``show``. The next sync reads them again."""
    if _has(conn):
        with kb.write_txn(conn):
            conn.execute("DELETE FROM linear_in_watermarks WHERE issue_id = ? AND field = ?", (iid, FIELD))
    cards = _cards(conn)
    return "in Linear it is blocked by " + ", ".join(
        sorted(cards.get(b, "an issue that is not a card of this board") for b in blockers))


def _cards(conn: sqlite3.Connection) -> dict:
    from hermes_cli.kanban_linear_transport import linear_id
    return {linear_id(rid): card for card, rid in conn.execute(
        "SELECT key, remote_id FROM kanban_linear_out_sent WHERE kind = 'card'")}


# --- linear-sync ------------------------------------------------------------------------------------------------------

def settle(conn: sqlite3.Connection, tr: Any, people: Iterable[str], *, dry_run: bool = False) -> tuple:
    """``(lines to print, how many things failed)``. ``dry_run``: say what would happen and do nothing."""
    from hermes_cli import linear_client as lc
    from hermes_cli.kanban_linear_transport import LinearError
    run = _Run(conn, tr, frozenset(people), dry_run)
    try:
        with lo.board_sync_lock(conn):
            with kb.write_txn(conn):
                conn.execute(_DDL)
            run.go()
    except (LinearError, lc.TokenRefused, lc.TokenPaced, OSError) as exc:
        run.failed += 1
        run.lines.append(f"relations: failed: {type(exc).__name__}: {exc}")
    return run.lines, run.failed


class _Run:
    def __init__(self, conn: sqlite3.Connection, tr: Any, people: frozenset, dry_run: bool) -> None:
        self.conn, self.tr, self.people, self.dry_run = conn, tr, people, dry_run
        self.lines: list = []
        self.failed, self.now = 0, int(time.time())
        self.waiting = False   # a removal whose history entry is not visible yet: its link is still on the board

    def go(self) -> None:
        conn = self.conn
        self.cards = _cards(conn)
        self.issues = {card: iid for iid, card in self.cards.items()}
        self.rows = {(r.child, r.blocker): r for r in _rows(conn)}
        found: dict = {}
        due = self._due()
        with kb.write_txn(conn):   # a run that dies below reads them again: the poll delivers a revision once
            conn.executemany("DELETE FROM linear_in_watermarks WHERE issue_id = ? AND field = ?",
                             [(self.issues[card], FIELD) for card in sorted(due)])
        self._read(due, found)
        # A relation turned round, or a chain reordered: the poll delivers the issue that is blocked now, but the old link
        # goes first. It is on one of the cards the new blocker itself waits on, or on the blocker.
        above = {self.cards[b] for card, got in found.items() for b in got.blocks
                 if b in self.cards and (card, b) not in self.rows}
        walk = list(above)
        while walk:
            new = set(kb.parent_ids(conn, walk.pop())) - above
            above |= new
            walk += new
        self._read({r.child for r in self.rows.values() if r.child in above} - set(found), found)
        for card, got in sorted(found.items()):
            for row in [r for r in self.rows.values() if r.child == card]:
                if got.blocks.get(row.blocker, ("",))[0] != row.relation and (got.whole or row.blocker in got.blocks):
                    self._gone(row, got)
        for card, got in sorted(found.items()):
            for blocker, (relation, name) in sorted(got.blocks.items()):
                row = self.rows.get((card, blocker)) or _Row(card, blocker, name, relation)
                if row.relation == relation:   # else the one before it is not settled yet
                    self._there(row, got)
            self._mark(card, got.updated_at)

    def _due(self) -> set:
        conn = self.conn
        read = dict(conn.execute("SELECT issue_id, updated_at FROM linear_in_watermarks WHERE field = ?", (FIELD,)))
        sent = {card for (card,) in conn.execute("SELECT key FROM kanban_linear_out_confirmed WHERE kind = 'card'")
                if card in self.issues}
        due = {card for card in sent if self.issues[card] not in read
               or self.tr.delivered.get(self.issues[card], "") > read[self.issues[card]]}
        for row in self.rows.values():
            if row.child in sent and (row.refused or row.looks or not _gating(conn, row.child, row.parent) or (
                    row.checked + RECHECK <= self.now and _status(conn, row.parent) not in CLOSED)):
                due.add(row.child)
        closed = {card for card in due if not lo.included(conn, card) or _status(conn, card) in CLOSED}
        for card in closed:   # reopening it moves the issue's revision
            self._mark(card, self.tr.delivered.get(self.issues[card], ""))
        return due - closed

    def _read(self, cards: set, found: dict) -> None:
        got = card_relations(self.tr, [self.issues[card] for card in sorted(cards)]) if cards else {}
        for card in cards:
            if self.issues[card] in got:
                found[card] = got[self.issues[card]]
                continue
            self._mark(card, "")   # no such issue in this team any more: the board's links stay
            with kb.write_txn(self.conn):
                self.conn.execute("DELETE FROM linear_in_relations WHERE child = ?", (card,))

    def _mark(self, card: str, revision: str) -> None:
        with kb.write_txn(self.conn):
            self.conn.execute(
                "INSERT INTO linear_in_watermarks (issue_id, field, updated_at) VALUES (?, ?, ?) ON CONFLICT "
                "(issue_id, field) DO UPDATE SET updated_at = excluded.updated_at", (self.issues[card], FIELD, revision))

    # --- one relation ---------------------------------------------------------------------------------------------------
    def _gone(self, row: _Row, got: Any) -> None:
        """Linear no longer has it, or has another one in its place."""
        conn = self.conn
        if not row.linked or not _gating(conn, row.child, row.parent):   # answered and removed, or both sides agree
            with kb.write_txn(conn):
                _drop(conn, row)
            del self.rows[row.child, row.blocker]
            return
        what = f"relation: {row.child} no longer blocked by {row.parent}"
        changes = got.changes.get(row.name, [])
        if row.blocker in got.blocks and changes[:1] and changes[0][0] == "ab":   # that one is the new relation's
            changes = changes[1:]
        why, who = self._who(row, changes, "rb", what)
        if why is None:
            self.waiting = True
            return
        why = why or (BOARD_LINK if row.was in kb.GATING_LINK_KINDS or _boards_own(conn, row) else "")
        if self._only_say(what, why, who):
            return
        if not why:
            with kb.event_actor(f"linear:{who}"):
                try:
                    if row.was:
                        kb.link_tasks(conn, row.parent, row.child, kind=row.was)
                    else:
                        kb.unlink_tasks(conn, row.parent, row.child)
                except ValueError:
                    why = RUNNING if _status(conn, row.child) == "running" else RULES
        del self.rows[row.child, row.blocker]
        with kb.write_txn(conn):
            _drop(conn, row)
            if why:
                kb.add_comment(conn, row.child, AUTHOR, f"'Blocked by {_shown(row)}' was removed in Linear, but the card "
                                                        f"still waits on it. {why}")
        self.lines.append(f"{what}: {f'not taken over: {why}' if why else f'applied as linear:{who}'}")

    def _there(self, row: _Row, got: Any) -> None:
        """Linear has it."""
        conn = self.conn
        parent = row.parent or self.cards.get(row.blocker, "")
        what = f"relation: {row.child} blocked by {parent or 'an issue that is not a card of this board'}"
        if row.linked and _gating(conn, row.child, parent):
            with kb.write_txn(conn):
                _save(conn, row._replace(looks=0, checked=self.now))
            return
        why = text = ""
        if row.linked:
            why = "the board has no such link any more"
            text = f"The card no longer waits on {_shown(row)} on the board, so 'blocked by' is removed in Linear too."
        elif not row.refused:
            row = row._replace(parent=parent, checked=self.now)
            why, who = self._who(row, got.changes.get(row.name, []), "ab", what) if parent else (NOT_HERE, "")
            if why is None or self._only_say(what, why, who):
                return
            why = why or self._link(row, who)
            if why == CIRCLE and self.waiting:   # ``_link`` saved the row: the next run reads it again
                self.lines.append(f"{what}: waits until it is known who removed the other relation")
                return
            if not why:
                self.lines.append(f"{what}: applied as linear:{who}")
                return
            text = f"'Blocked by {_shown(row)}', set in Linear, was not taken over. {why} It is removed again in Linear."
        if self.dry_run:
            self.lines.append(f"{what}: would be removed in Linear; not done")
            return
        if text:
            with kb.write_txn(conn):
                kb.add_comment(conn, row.child, AUTHOR, text)
                _save(conn, row._replace(linked=0, refused=1, looks=0))
            self.lines.append(f"{what}: removed in Linear: {why}")
        if delete_relation(self.tr, self.issues[row.child], row.relation):
            with kb.write_txn(conn):
                _drop(conn, row)
        else:
            self.failed += 1
            self.lines.append(f"{what}: Linear did not remove it; the next run tries again")

    def _link(self, row: _Row, who: str) -> str:
        """The dashboard's call. '' or why the board refused it. ``link_tasks`` commits on its own, so what the pair had
        before is written first: a run killed after the link finds that row (no looks, not linked) and keeps it."""
        conn = self.conn
        was = dict(kb.parent_links(conn, row.child)).get(row.parent, "")
        gates = was in kb.GATING_LINK_KINDS
        if gates and (row.child, row.blocker) in self.rows and not row.looks:
            was = row.was
        row = row._replace(was=was, looks=0)
        with kb.write_txn(conn):
            _save(conn, row)
        if not gates:
            try:
                with kb.event_actor(f"linear:{who}"):
                    kb.link_tasks(conn, row.parent, row.child)
            except ValueError:
                if _status(conn, row.child) == "running":
                    return RUNNING
                return CIRCLE if kb._would_cycle(conn, row.parent, row.child) else RULES
        with kb.write_txn(conn):
            _save(conn, row._replace(linked=1))
        return ""

    def _who(self, row: _Row, changes: list, code: str, what: str) -> tuple:
        """``(reason, Linear user id)``: '' when a listed person made the change, the reason when it does not count,
        None to look again next run."""
        seen, who = changes[0] if changes else ("", "")
        if seen == code:
            return ("" if who in self.people else NOT_LISTED), who
        if row.looks + 1 >= LOOKS:
            return UNSEEN, ""
        with kb.write_txn(self.conn):
            _save(self.conn, row._replace(looks=row.looks + 1))
        self.lines.append(f"{what}: who did it is not visible yet (run {row.looks + 1} of {LOOKS})")
        return None, ""

    def _only_say(self, what: str, why: str, who: str) -> bool:
        if self.dry_run:
            self.lines.append(f"{what}: would {f'be refused: {why}' if why else f'be applied as linear:{who}'}; not applied")
        return self.dry_run


def _shown(row: _Row) -> str:
    key = row.name if _KEY.fullmatch(row.name) else "another issue"
    return f"{key} ({row.parent})" if row.parent else key
