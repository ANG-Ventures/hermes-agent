"""A person's 'blocked by' in Linear, taken over as the kanban link or answered and removed again (t_51c4e13b).

Only on a board whose owner lists people in ``kanban.linear.boards.<slug>.person_relations``. ``linear-sync`` calls
:func:`settle` between its poll and its flush. A 'blocks' set on the other issue is the same relation, seen from there.

* **Taken over**: a listed person set it and both issues are cards of this board. ``kanban_db.link_tasks`` runs as
  ``linear:<user id>``, the call the dashboard makes, so the dashboard's rules decide. When a listed person removes such
  a relation the card gets back the link it had before: none, or the ``derived-from`` one the relation replaced. A link
  written on the board since then is the board's own and stays.
* **Answered**: anything else. One transaction adds one comment (fixed sentences, issue keys and card ids: nothing a
  person or an exception wrote) and records that the relation has to go. :func:`remove`, after the flush, removes it once
  Linear holds that comment. Until then, for good on a card past its comment cap, it stays and stops claims like any
  other. A removal that does not count leaves the link and says so. A link an agent removes on the board takes its
  relation along, or it would go on stopping claims there.
* **Not seen yet**: Linear may show the history entry late. An entry older than the relation is about an earlier one and
  says nothing. After :data:`LOOKS` runs a comment says that it waits; it is never removed for that. A removal nobody is
  seen to have made then leaves the link. A circle is not answered while such a removal is open: it may be the link that
  closes it.

A relation is known by its id in Linear. Another id for the same two issues is a removal and then a new relation.

The board's link is the record: it is sent in the child's metadata as every link is, and no relation is ever created.

Requests stop at the caller's quota reserve, and the board's sync lock is held for one batch of reads or one removal at a
time, as in the flush. An issue Linear's answer does not read for is skipped and named; it holds no other card.

An issue's relations are read while ``linear_in_watermarks`` has no revision for them: the poll drops it with the cursor
step that delivers a newer one, a claim that such a relation refused drops it too, and a new key finds none. While a link
taken over still holds its card, or a relation waits in Linear, they are read again every :data:`RECHECK` seconds: it is
not known that removing a relation moves the issue's revision.
"""
from __future__ import annotations

import re
import sqlite3
import time
from dataclasses import dataclass
from typing import Any, Iterable, Iterator, NamedTuple, Optional

from hermes_cli import kanban_db as kb, kanban_db_capture as cap, kanban_linear_in as li, kanban_linear_out as lo
from hermes_cli.kanban_backend_setting import PERSON_RELATIONS_KEY
from hermes_cli.kanban_comment_archive import CommentsNotMoved

_RELEASED = "released-after-merge"  # was: a satisfied edge, not a board-owned gate
LOOKS = 5
RECHECK = 600
AUTHOR = lo.COMMENT_WORKER
CLOSED = ("done", "archived")
_KEY = re.compile(r"[A-Z][A-Z0-9_]{0,15}-[0-9]{1,9}")
# Kept across unenrol like the other linear_in_ tables. ``was``: the kind of the link the pair had before ('' = none).
_DDL = ("CREATE TABLE IF NOT EXISTS linear_in_relations (child TEXT NOT NULL, blocker TEXT NOT NULL, name TEXT NOT NULL,"
        " relation TEXT NOT NULL, created TEXT NOT NULL, parent TEXT NOT NULL DEFAULT '', was TEXT NOT NULL DEFAULT '',"
        " linked INTEGER NOT NULL DEFAULT 0, said INTEGER NOT NULL DEFAULT 0, looks INTEGER NOT NULL DEFAULT 0,"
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
    created: str          # and Linear's time of its creation
    parent: str = ""      # its card
    was: str = ""
    linked: int = 0       # the board has the link
    said: int = 0         # answered by this comment: only its removal in Linear is left to do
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
    return parent in kb.gating_parents(conn, child)


def _boards_own(conn: sqlite3.Connection, row: _Row) -> bool:
    """The link was written on the board after it was taken over: again, or as another kind."""
    made = [e for e in kb.list_events(conn, row.child) if e.kind == "linked" and (e.payload or {}).get("parent") == row.parent]
    return not made or not (made[-1].actor_profile or "").startswith("linear:")   # none: pruned while the card was closed


# --- what Linear holds -----------------------------------------------------------------------------------------------

# What blocks each issue and who last changed that. ``ab`` / ``rb`` in the history: a blocker was added / removed, named
# by its key. Not in the transport's DOCS, so no batch or memo answers it: always a fresh read.
RELATIONS_BATCH = 25   # by the page sizes below, not batch_size(): Linear prices a query by what it may return
_CARD_RELATIONS = ("query CardRelations($issues: [ID!], $n: Int!) { issues(first: $n, includeArchived: true, filter:"
                   " { id: { in: $issues } }) { nodes { id updatedAt team { id }"
                   " inverseRelations(first: 50) { nodes { id type createdAt issue { id identifier } }"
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
    archived: bool = False   # in the Archived state; only read on a board with ``person_relations``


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
    blocks: dict   # the blocking issue's id -> (relation id, that issue's key, when the relation was created)
    whole: bool    # every relation is in ``blocks``: only then is a missing one gone
    changes: dict  # an issue's key -> [(``ab`` | ``rb``, the Linear user id, '' for no person, when)], the newest first


def _leave_reserve(tr: Any) -> None:
    """Before each request, as before each batch of the flush: nothing is sent while only the reserve is left."""
    if tr.quota_hold():
        raise tr.quota_paced


def card_relations(tr: Any, issues: list) -> dict:
    """``{issue id: CardRelations}``, one request per :data:`RELATIONS_BATCH` issues. An issue that is gone or outside
    the team is left out. None for an issue whose part does not read (a blocker this app may not see is a null in it, or
    an error); an answer that does not read at all raises. Neither is ever "no relations"."""
    from hermes_cli.kanban_linear_transport import LinearError
    found: dict = {}
    parts = [issues[at:at + RELATIONS_BATCH] for at in range(0, len(issues), RELATIONS_BATCH)]
    while parts:
        part = parts.pop(0)
        _leave_reserve(tr)
        data, err, paths = tr._request("CardRelations", _CARD_RELATIONS, {"issues": part, "n": len(part)})
        if err and paths == {"issues"}:   # inside the answer: one issue's error leaves no data for any, nor says whose
            if len(part) == 1:
                found[part[0]] = None
            else:
                parts[:0] = [part[:len(part) // 2], part[len(part) // 2:]]
            continue
        try:
            if err:
                raise ValueError(err)
            for node in data["issues"]["nodes"]:
                if node["id"] not in part or (node.get("team") or {}).get("id") != tr.team_id:
                    continue
                tr.owned.add(node["id"])
                try:
                    found[node["id"]] = _card_relations(node)
                except (KeyError, TypeError):
                    found[node["id"]] = None
        except (KeyError, TypeError, ValueError):
            raise LinearError("CardRelations: read failed") from None
    return found


def _card_relations(node: dict) -> CardRelations:
    relations, changes = node["inverseRelations"], {}
    # newest first, as Linear lists them, which decides between equal times
    for entry in sorted(node["history"]["nodes"], key=lambda h: h["createdAt"], reverse=True):
        who = "" if entry["botActor"] else entry["actorId"] or ""
        for change in entry["relationChanges"] or []:
            if change["type"] in ("ab", "rb"):
                changes.setdefault(change["identifier"], []).append((change["type"], who, entry["createdAt"]))
    return CardRelations(
        node["updatedAt"], {r["issue"]["id"]: (r["id"], r["issue"]["identifier"], r["createdAt"])
                            for r in relations["nodes"] if r["type"] == "blocks"},
        relations["pageInfo"]["hasNextPage"] is False, changes)


def delete_relation(tr: Any, issue_id: str, relation_id: str) -> bool:
    """Remove a relation :func:`card_relations` read on ``issue_id``. True: it is gone."""
    from hermes_cli import linear_client as lc
    lc.check_team_pin("IssueRelationDelete", {"issueId": issue_id}, tr.team_id, tr.owned, ())
    _leave_reserve(tr)
    data, err, _ = tr._request("IssueRelationDelete", _RELATION_DELETE, {"id": relation_id})
    return "not found" in err or (not err and (data.get("issueRelationDelete") or {}).get("success") is True)


# --- the claim door ---------------------------------------------------------------------------------------------------

def stops_claim(conn: sqlite3.Connection, child: str, iid: str, blocks: Iterable[NativeBlock]) -> str:
    """'' or, for ``show``, what stops the claim of ``child`` (issue ``iid``) in Linear. A relation that is a link here and
    whose blocker is archived there does not: that releases the child here but is no completed state in Linear. The
    claim's own transaction still checks the board's parents. The next sync reads the relations of a refused card again."""
    links = {r.relation for r in _rows(conn, "child = ? AND linked = 1", child)}
    waiting = {b.blocker_id for b in blocks if not b.completed and not (b.archived and b.relation_id in links)}
    if not waiting:
        return ""
    if _has(conn):
        with kb.write_txn(conn):
            conn.execute("DELETE FROM linear_in_watermarks WHERE issue_id = ? AND field = ?", (iid, li.RELATIONS))
    cards = _cards(conn)
    return "in Linear it is blocked by " + ", ".join(
        sorted(cards.get(b, "an issue that is not a card of this board") for b in waiting))


def _cards(conn: sqlite3.Connection) -> dict:
    from hermes_cli.kanban_linear_transport import linear_id
    return {linear_id(rid): card for card, rid in conn.execute(
        "SELECT key, remote_id FROM kanban_linear_out_sent WHERE kind = 'card'")}


# --- linear-sync ------------------------------------------------------------------------------------------------------

def settle(conn: sqlite3.Connection, tr: Any, board: dict, polled: Optional[int], *, dry_run: bool = False) -> tuple:
    """Between poll and flush: ``(lines to print, how many things failed)``. Nothing without the key in ``board`` (its
    settings) or after a poll that failed (``polled`` None). ``dry_run``: say what would happen, do nothing."""
    return _run(conn, tr, board, polled, dry_run, _Run.go)


def remove(conn: sqlite3.Connection, tr: Any, board: dict, polled: Optional[int], *, dry_run: bool = False) -> tuple:
    """After the flush, as :func:`settle`: removes the answered relations whose comment Linear holds."""
    return _run(conn, tr, board, polled, dry_run, _Run.remove)


def _run(conn: sqlite3.Connection, tr: Any, board: dict, polled: Optional[int], dry_run: bool, step: Any) -> tuple:
    from hermes_cli import linear_client as lc
    from hermes_cli.kanban_linear_request import LinearError, QuotaPaced
    if PERSON_RELATIONS_KEY not in board or polled is None:
        return "", 0
    run = _Run(conn, tr, frozenset(board[PERSON_RELATIONS_KEY]), dry_run)
    paced, work, more = tr.quota_paced, step(run), True
    try:
        while more:   # the lock is held per batch, as in the flush: a claim's own flush gets in between
            with lo.board_sync_lock(conn):
                more = run.load() and next(work, False)
    except QuotaPaced:
        pass   # linear-sync says so and until when; what was not read or removed is still due
    except (LinearError, lc.TokenRefused, lc.TokenPaced, OSError, CommentsNotMoved) as exc:
        run.failed += 1
        run.lines.append(f"relations: failed: {type(exc).__name__}: {exc}")
    tr.quota_paced = tr.quota_paced or paced   # why the flush stopped: a request of ours that may go clears it
    return "".join(f"{line}\n" for line in run.lines), run.failed


class _Run:
    def __init__(self, conn: sqlite3.Connection, tr: Any, people: frozenset, dry_run: bool) -> None:
        self.conn, self.tr, self.people, self.dry_run = conn, tr, people, dry_run
        self.lines: list = []
        self.failed, self.now = 0, int(time.time())
        self.waiting = False   # a removal that cannot be seen or judged yet: its link is still on the board
        self.enrollment = cap.enrollment(conn)

    def load(self) -> bool:
        """At the start of each lock hold. False: the board was unenrolled or enrolled again since the one before."""
        now = cap.enrollment(self.conn)
        if now is None or self.enrollment is None or now.enrollment_id != self.enrollment.enrollment_id:
            return False
        with kb.write_txn(self.conn):
            self.conn.execute(_DDL)
        self.cards = _cards(self.conn)
        self.issues = {card: iid for iid, card in self.cards.items()}
        self.rows = {(r.child, r.blocker): r for r in _rows(self.conn)}
        return True

    def go(self) -> Iterator[bool]:
        due = sorted(self._due())
        for at in range(0, len(due), RELATIONS_BATCH):
            if at:
                yield True
            self._settle({card for card in due[at:at + RELATIONS_BATCH] if card in self.issues})

    def _settle(self, cards: set) -> None:
        conn = self.conn
        found: dict = {}
        self._read(cards, found)
        # A relation turned round, or a chain reordered: the poll delivers the issue that is blocked now, but the old link
        # goes first. It is on one of the cards the new blocker itself waits on, or on the blocker.
        asked = set(cards)
        while True:   # a card read here may itself have a new blocker: until no card is left to read
            above = {self.cards[b] for card, got in found.items() for b in got.blocks
                     if b in self.cards and not ((card, b) in self.rows and self.rows[card, b].linked)}
            walk = list(above)
            while walk:
                new = set(kb.parent_ids(conn, walk.pop())) - above
                above |= new
                walk += new
            more = {r.child for r in self.rows.values() if r.child in above} - asked
            if not more:
                break
            asked |= more
            self._read(more, found)
        for card, got in sorted(found.items()):
            for row in [r for r in self.rows.values() if r.child == card]:
                if got.blocks.get(row.blocker, ("",))[0] != row.relation and (got.whole or row.blocker in got.blocks):
                    self._gone(row, got)
        for card, got in sorted(found.items()):
            for blocker, (relation, name, created) in sorted(got.blocks.items()):
                row = self.rows.get((card, blocker)) or _Row(card, blocker, name, relation, created)
                if row.relation == relation:   # else the one before it is not settled yet
                    self._there(row, got)
            self._mark(card, got.updated_at)

    def remove(self) -> Iterator[bool]:
        conn, due = self.conn, []
        for row in [r for r in self.rows.values() if r.said]:
            if conn.execute("SELECT 1 FROM kanban_linear_out_confirmed WHERE kind = 'comment' AND key = ?",
                            (str(row.said),)).fetchone():
                due.append(row)
            else:
                self.lines.append(f"{_what(row)}: stays in Linear, and stops claims, until Linear holds the comment on it")
        for at in range(0, len(due), RELATIONS_BATCH):
            part, found = due[at:at + RELATIONS_BATCH], {}
            self._read({r.child for r in part if r.child in self.issues}, found)   # removed or replaced since it was judged?
            for row in part:
                got = found.get(row.child)
                if self.rows.get((row.child, row.blocker)) != row or got is None and row.child in self.issues:
                    continue   # another run had it since; or its issue is gone, and the row with it, or does not read
                if got is not None and self.dry_run:
                    self.lines.append(f"{_what(row)}: would be removed in Linear; not done")
                    continue
                if got is not None and (row.blocker in got.blocks or not got.whole):
                    if got.blocks.get(row.blocker, (row.relation,))[0] == row.relation:
                        if not delete_relation(self.tr, self.issues[row.child], row.relation):
                            self.failed += 1
                            self.lines.append(f"{_what(row)}: Linear did not remove it; the next run tries again")
                            continue
                        self.lines.append(f"{_what(row)}: removed in Linear")
                with kb.write_txn(conn):
                    _drop(conn, row)
                yield True   # one removal per lock hold

    def _due(self) -> set:
        conn = self.conn
        read = {iid for (iid,) in conn.execute("SELECT issue_id FROM linear_in_watermarks WHERE field = ?", (li.RELATIONS,))}
        sent = {card for (card,) in conn.execute("SELECT key FROM kanban_linear_out_confirmed WHERE kind = 'card'")
                if card in self.issues}
        due = {card for card in sent if self.issues[card] not in read}
        for row in self.rows.values():
            again = row.checked + RECHECK <= self.now
            if row.linked:
                again = not _gating(conn, row.child, row.parent) or again and _status(conn, row.parent) not in CLOSED
            elif not row.said and row.looks < LOOKS:
                again = True
            if again and row.child in sent:
                due.add(row.child)
        closed = {card for card in due if not lo.included(conn, card) or _status(conn, card) in CLOSED}
        for card in closed:   # reopening it moves the issue's revision
            self._mark(card, "")
        return due - closed

    def _read(self, cards: set, found: dict) -> None:
        got = card_relations(self.tr, [self.issues[card] for card in sorted(cards)]) if cards else {}
        for card in cards:
            if self.issues[card] in got:
                if got[self.issues[card]] is not None:
                    found[card] = got[self.issues[card]]
                    continue
                self.lines.append(f"relation: {card}: skipped: a relation of its issue does not read; the next run asks again")
                self.waiting = self.waiting or any(r.linked for r in self.rows.values() if r.child == card)
                continue
            self._mark(card, "")   # no such issue in this team any more: the board's links stay
            with kb.write_txn(self.conn):
                self.conn.execute("DELETE FROM linear_in_relations WHERE child = ?", (card,))

    def _mark(self, card: str, revision: str) -> None:
        with kb.write_txn(self.conn):
            self.conn.execute(
                "INSERT INTO linear_in_watermarks (issue_id, field, updated_at) VALUES (?, ?, ?) ON CONFLICT "
                "(issue_id, field) DO UPDATE SET updated_at = excluded.updated_at",
                (self.issues[card], li.RELATIONS, revision))

    # --- one relation ---------------------------------------------------------------------------------------------------
    def _gone(self, row: _Row, got: Any) -> None:
        """Linear no longer has it, or has another one in its place."""
        conn, at = self.conn, cap.link_at(self.conn, row.parent, row.child)
        if not row.linked or not _gating(conn, row.child, row.parent):   # answered and removed, or both sides agree
            with kb.write_txn(conn):
                _drop(conn, row)
            del self.rows[row.child, row.blocker]
            return
        what = f"relation: {row.child} no longer blocked by {row.parent}"
        other = got.blocks.get(row.blocker)
        changes = [c for c in got.changes.get(row.name, [])
                   if c[2] >= row.created and not (other and c[0] == "ab" and c[2] >= other[2])]   # the new relation's own
        why, who = self._who(row, changes, "rb", what)
        if why is None:
            self.waiting = True
            return
        why = why or (BOARD_LINK if row.was in kb.GATING_LINK_KINDS or _boards_own(conn, row) else "")
        if self._only_say(what, why, who):
            return
        if not why:
            try:
                with kb.event_actor(f"linear:{who}"), cap.link_unedited(conn, at):
                    if row.was == _RELEASED:
                        kb.link_tasks(conn, row.parent, row.child, kind=kb.LINK_KIND_AFTER_MERGE, _linear_overlay=True)
                    elif row.was:
                        kb.link_tasks(conn, row.parent, row.child, kind=row.was)
                    else:
                        kb.unlink_tasks(conn, row.parent, row.child)
            except cap.LinkEdited:
                return self._gone(row, got)
            except CommentsNotMoved:
                raise   # no rule: the next run judges it again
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
        row = row._replace(parent=row.parent or self.cards.get(row.blocker, ""), checked=self.now)
        what = _what(row)
        if row.said or row.linked and _gating(conn, row.child, row.parent):
            with kb.write_txn(conn):
                _save(conn, row._replace(looks=0))
            return
        if row.linked:
            why = "the board has no such link any more"
            text = (f"The card no longer waits on {_shown(row)} on the board, so 'blocked by' is removed in Linear too, "
                    "once this comment is there.")
        else:
            changes = [c for c in got.changes.get(row.name, []) if c[2] >= row.created]   # an older one: not this relation's
            why, who = self._who(row, changes, "ab", what) if row.parent else (NOT_HERE, "")
            if why is None or self._only_say(what, why, who):
                return
            why = why or self._link(row, who)
            if why == CIRCLE and self.waiting:   # ``_link`` saved the row: the next run reads it again
                self.lines.append(f"{what}: waits until it is known who removed the other relation")
                return
            if not why:
                self.lines.append(f"{what}: applied as linear:{who}")
                return
            text = (f"'Blocked by {_shown(row)}', set in Linear, was not taken over. {why} It is removed again in Linear "
                    "once this comment is there.")
        if self.dry_run:
            self.lines.append(f"{what}: would be removed in Linear; not done")
            return
        with kb.write_txn(conn):
            _save(conn, row._replace(linked=0, looks=0, said=kb.add_comment(conn, row.child, AUTHOR, text)))
        self.lines.append(f"{what}: not taken over: {why}")

    def _link(self, row: _Row, who: str) -> str:
        """The dashboard's call. '' or why the board refused it. ``link_tasks`` commits on its own, so what the pair had
        before is written first: a run killed after the link finds that row (no looks, not linked) and keeps it."""
        conn, at = self.conn, cap.link_at(self.conn, row.parent, row.child)
        was = dict(kb.parent_links(conn, row.child)).get(row.parent, "")
        gates = _gating(conn, row.child, row.parent)
        if was == kb.LINK_KIND_AFTER_MERGE and not gates:
            was = _RELEASED
        if gates and (row.child, row.blocker) in self.rows and not row.looks:
            was = row.was
        row = row._replace(was=was, looks=0)
        with kb.write_txn(conn):
            _save(conn, row)
        if not gates:
            try:
                with kb.event_actor(f"linear:{who}"), cap.link_unedited(conn, at):
                    kb.link_tasks(conn, row.parent, row.child, _linear_overlay=was == _RELEASED)
            except cap.LinkEdited:
                return self._link(row, who)
            except CommentsNotMoved:
                raise
            except ValueError:
                if _status(conn, row.child) == "running":
                    return RUNNING
                return CIRCLE if kb._would_cycle(conn, row.parent, row.child) else RULES
        with kb.write_txn(conn):
            _save(conn, row._replace(linked=1))
        return ""

    def _who(self, row: _Row, changes: list, code: str, what: str) -> tuple:
        """``(reason, Linear user id)``: '' when a listed person made the change, the reason when it does not count,
        None to look again in a later run. ``changes``: only what this relation's own history can be."""
        seen, who = changes[0][:2] if changes else ("", "")
        if seen == code:
            return ("" if who in self.people else NOT_LISTED), who
        looks = min(row.looks + 1, LOOKS)
        if code == "rb" and looks == LOOKS:
            return UNSEEN, ""
        with kb.write_txn(self.conn):
            if looks == LOOKS > row.looks and not self.dry_run:
                kb.add_comment(self.conn, row.child, AUTHOR, f"'Blocked by {_shown(row)}', set in Linear, is not taken "
                                                             f"over: {UNSEEN} It stays in Linear, and the card cannot "
                                                             "start before it is removed there or set again.")
            _save(self.conn, row._replace(looks=looks))
        self.lines.append(f"{what}: who did it is not visible yet (run {looks} of {LOOKS})" if looks < LOOKS else
                          f"{what}: stays in Linear, and stops claims: it is not visible who did it")
        return None, ""

    def _only_say(self, what: str, why: str, who: str) -> bool:
        if self.dry_run:
            self.lines.append(f"{what}: would {f'be refused: {why}' if why else f'be applied as linear:{who}'}; not applied")
        return self.dry_run


def _what(row: _Row) -> str:
    return f"relation: {row.child} blocked by {row.parent or 'an issue that is not a card of this board'}"


def _shown(row: _Row) -> str:
    key = row.name if _KEY.fullmatch(row.name) else "another issue"
    return f"{key} ({row.parent})" if row.parent else key
