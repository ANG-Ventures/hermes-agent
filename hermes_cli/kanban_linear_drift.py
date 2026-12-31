"""What somebody did in Linear to an issue or comment of ours that the inbound poll cannot see (t_45676716).

The poll lists the team's changed issues. An issue that was deleted, trashed, archived or moved to another team is not in
that list, and a deleted comment is no change of the board's. Without this check the sync stays green while the card
cannot be claimed and a cold rebuild refuses the whole board.

Off unless the board's config says ``drift_check: true``. Turned off again, nothing new is looked for, but a card it held
stays held (:func:`hold`, ``kanban_linear_out.drift_stop``) until it is on and finds the issue in order, and an issue or
comment it had begun to send again is still sent: it is in the board's outbound queue, and :func:`settle` ends the repair.

``linear-sync`` asks for up to :data:`WINDOW` of the board's issues and as many of its comments by id, inside its first
``Issues`` request: no request more than without it. A bigger board is walked a window a run. Only when something is
missing or in another team does it read once more (``DriftRead``), because a read can lag a write.

- An issue that is gone is sent again under its old id with its comments and links; so is a comment. The old id means
  that an issue we merely cannot see is never doubled: Linear refuses the create and the card stays pending.
- An issue in another team is moved back when it is provably ours (created by this app, carrying this card's record).
- An issue in the trash is held, not created again. For 30 days a person can restore it with its history, and until then
  its id is taken; a copy under another id would leave two issues for one card after a restore. A rebuild still reads it.
  Once Linear has emptied the trash it is an issue that is gone.
- An archived issue of an open card is restored (kanban_linear_unarchive); a closed card's stays archived. Of a card that
  is about to be sent, a reopened one say, the flush does that and it is no finding.
- A person's own issue that the board took in is never created, moved, restored or written here: the card is held.
- A comment is checked whatever became of its issue, because a rebuild reads the comments of an archived or trashed one
  too. One that cannot be sent there leaves its card unconfirmed, so no checkpoint promises it.
- A comment on a further part of its card (kanban_linear_parts) is sent again there like any other. On a board with
  ``comment_parts`` the part's own issue is asked about too. Archived or in the trash it is held under its own name
  (:data:`PART_ARCHIVED`) until somebody restores it, and an archived mark on its comments is then no finding; its card
  goes on. Deleted, it is missed by its comments, and the flush names it (``comment_part_missing``). Nothing else that is
  done to a part is noticed. Without ``comment_parts`` no archived mark on a comment there is a finding.
- A pause for Linear's request quota ends the check where it is (``Found.paced``). That is no finding and no failure: the
  same window is looked at again in the next run, and until then no checkpoint is certified.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from typing import Any, Optional

from hermes_cli import kanban_db_capture as cap, kanban_linear_checkpoint as cp, kanban_linear_out as lo
from hermes_cli import kanban_comment_archive as ca, kanban_linear_parts as pt, linear_client as lc
from hermes_cli.kanban_linear_request import LinearError, QuotaPaced

WINDOW = 250   # the most ids of one kind in a request (Linear's page limit)
DELETED, TRASHED = "linear_issue_deleted", "linear_issue_trashed"
MOVED, ARCHIVED = "linear_issue_moved", "linear_issue_archived"
COMMENT_DELETED = "linear_comment_deleted"
PART_ARCHIVED = "comment_part_archived"   # said and kept under the part's name, <card>/part-<n>
SENTENCES = {
    DELETED: "The card's issue is gone from Linear.",
    TRASHED: "The card's issue is in Linear's trash, so nothing is sent to it and the card cannot be claimed until somebody "
             "restores the issue there.",
    MOVED: "The card's issue is in another Linear team.",
    ARCHIVED: "The card's issue was archived in Linear while the card is open.",
    COMMENT_DELETED: "A comment of ours was deleted in Linear; it is sent again.",
    PART_ARCHIVED: "An issue with more of the card's comments was archived in Linear or is in its trash; it is left as it is "
                   "until somebody restores it there.",
}
# ``stops``: nothing is sent to the card's issue and it cannot be claimed (``kanban_linear_out.conflict_hold``).
SCHEMA = ("CREATE TABLE IF NOT EXISTS kanban_linear_out_drift (card TEXT PRIMARY KEY, code TEXT NOT NULL,"
          " stops INTEGER NOT NULL)",
          "CREATE TABLE IF NOT EXISTS kanban_linear_out_drift_at (kind TEXT PRIMARY KEY, key TEXT NOT NULL)")
# A comment that is archived itself is as good as gone: a rebuild does not list it. Unless its issue is archived or in the
# trash: whether Linear then marks the comments too is not known, and it is no finding (:func:`_look_again`).
_ASK = (" driftIssues: issues(first: $ni, includeArchived: true, filter: { id: { in: $driftIssues } })"
        " { nodes { id archivedAt trashed team { id } } }"
        " driftComments: comments(first: $nc, includeArchived: true, filter: { id: { in: $driftComments } })"
        " { nodes { id archivedAt } }"
        # what Linear does to the team's issues by itself (:func:`report`)
        " driftTeam: team(id: $driftTeam) { autoArchivePeriod autoClosePeriod autoCloseParentIssues autoCloseChildIssues } }")
_ASK_VARS = "$driftIssues: [ID!], $driftComments: [ID!], $ni: Int!, $nc: Int!, $driftTeam: String!, "
_READ = ("query DriftRead($issues: [ID!], $comments: [ID!], $ni: Int!, $nc: Int!) {"
         " issues(first: $ni, includeArchived: true, filter: { id: { in: $issues } }) {"
         " nodes { id archivedAt trashed team { id } creator { id }"
         " attachments(first: 50) { nodes { id url metadata creator { id } } pageInfo { hasNextPage endCursor } } } }"
         " comments(first: $nc, includeArchived: true, filter: { id: { in: $comments } }) { nodes { id archivedAt } } }")


@dataclass
class Window:
    """What one run asks about, and Linear's answer."""

    issues: dict     # card -> issue id
    comments: dict   # comment key -> comment id
    after: dict      # card | comment | held | part -> the key the next run starts behind ('' = from the start)
    reply: Optional[tuple] = None   # ({issue id: node}, {comment id: archivedAt}) as read
    unread: str = ""   # why Linear did not answer this part of the request
    team: dict = field(default_factory=dict)   # the team's settings, as read
    parts: dict = field(default_factory=dict)   # <card>/part-<n> -> issue id, on a board with ``comment_parts``


@dataclass
class Found:
    lines: dict = field(default_factory=dict)   # card, or <card>/part-<n> -> (pending | conflict, code)
    unread: str = ""
    paced: Optional[QuotaPaced] = None   # the quota pause that ended the check
    team: dict = field(default_factory=dict)

    def outcome(self, held: int, paced: Optional[QuotaPaced], polled: Optional[int]) -> tuple:
        """``linear-sync``'s ``(held, paced, polled)`` with this check counted. What was not checked is never certified
        (``polled`` None); that Linear did not answer is a failure of the run, a pause is not."""
        if self.unread:
            return held + 1, paced, None
        return (held, self.paced, None) if self.paced else (held, paced, polled)


def _known(conn: sqlite3.Connection) -> dict:
    """``{card: (code, stops)}`` as last seen."""
    try:
        return {card: (code, stops) for card, code, stops in conn.execute(
            "SELECT card, code, stops FROM kanban_linear_out_drift")}
    except sqlite3.OperationalError:   # nothing was ever found on this board
        return {}


def _note(conn: sqlite3.Connection, card: str, code: str = "", stops: bool = False) -> None:
    """Remember ``code`` for ``card``; '' forgets it."""
    if _known(conn).get(card, ("", 0)) == (code, int(stops)):
        return
    with lo._txn(conn):
        for sql in SCHEMA:
            conn.execute(sql)
        conn.execute("DELETE FROM kanban_linear_out_drift WHERE card = ?", (card,))
        if code:
            conn.execute("INSERT INTO kanban_linear_out_drift VALUES (?, ?, ?)", (card, code, int(stops)))


def _closed(conn: sqlite3.Connection, card: str) -> bool:
    return (cap._state(conn, "card", card) or {}).get("status") in cap._LINEAR_INACTIVE


def hold(conn: sqlite3.Connection, card: str) -> Optional[tuple[str, str]]:
    """``(code, sentence)`` of what the last sync found wrong with ``card``'s issue, for ``show`` and ``list``; None when
    nothing is. Local read, no request."""
    known = _known(conn)
    code = known.get(card, ("", 0))[0]
    if code and not (code == ARCHIVED and _closed(conn, card)):
        return code, SENTENCES[code]
    part = min((name for name in known if name.startswith(f"{card}/")), default=None)
    return (f"{PART_ARCHIVED}:{part}", SENTENCES[PART_ARCHIVED]) if part else None


def window(conn: sqlite3.Connection, parts: bool = False) -> Optional[Window]:
    """The confirmed issues and comments this run asks about, and the cards with a finding: all of them in every run, or
    in turns when they are more than half a window. ``parts``: the cards' further parts too, a quarter of a window at most.
    None: none."""
    from hermes_cli.kanban_linear_transport import linear_id
    known, picked, after = _known(conn), {}, {}
    try:
        starts = dict(conn.execute("SELECT kind, key FROM kanban_linear_out_drift_at"))
    except sqlite3.OperationalError:
        starts = {}
    # An archived issue of a closed card is no finding: it takes its turn, or a team's old cards would fill the window.
    held = [c for c, (code, _) in sorted(known.items())
            if "/" not in c and c > starts.get("held", "") and (code != ARCHIVED or not _closed(conn, c))]
    watched = held[:WINDOW // 2]
    after["held"] = watched[-1] if len(held) > len(watched) > 0 else ""
    further = pt.further(conn) if parts else {}
    names = sorted(name for name in further if name > starts.get("part", ""))
    asked = names[:WINDOW // 4]
    if further:
        after["part"] = asked[-1] if len(names) > len(asked) > 0 else ""
    room = {"card": WINDOW - len(watched) - len(asked), "comment": WINDOW}
    for kind, most in room.items():
        rows = conn.execute(
            "SELECT s.key, s.remote_id FROM kanban_linear_out_sent s JOIN kanban_linear_out_confirmed c "
            "ON c.kind = s.kind AND c.key = s.key WHERE s.kind = ? AND s.key > ? ORDER BY s.key LIMIT ?",
            (kind, starts.get(kind, ""), most + 1)).fetchall()
        more = len(rows) > most
        rows = rows[:-1] if more else rows
        after[kind], picked[kind] = rows[-1][0] if more and rows else "", {key: linear_id(rid) for key, rid in rows}
    for card in watched:
        if (row := conn.execute("SELECT remote_id FROM kanban_linear_out_sent WHERE kind = 'card' AND key = ?",
                                (card,)).fetchone()):
            picked["card"][card] = linear_id(row[0])
    out = lo.excluded_cards(conn)
    found = Window({c: i for c, i in picked["card"].items() if c not in out}, picked["comment"], after,
                   parts={name: linear_id(further[name]) for name in asked if name.partition("/")[0] not in out})
    return found if found.issues or found.comments else None


class DriftRead:
    """Mixed into ``LinearTransport``: the request of an inbound page, with the :class:`Window` in the first of a run."""

    drift: Optional[Window] = None   # set by linear-sync before its poll, on a board with ``drift_check``

    def _first_page(self: Any, doc: str, variables: dict) -> tuple[dict, str]:
        """The page, with the window's question in the same request the first time. When Linear refuses that request (it
        is bigger than the plain one) the plain one is sent, so a refused check never stops the poll."""
        w = self.drift
        if w is not None and w.reply is None and not w.unread:
            issues = sorted([*w.issues.values(), *w.parts.values()])
            asked = {"driftIssues": issues, "driftComments": sorted(w.comments.values()),
                     "ni": max(1, len(issues)), "nc": max(1, len(w.comments)), "driftTeam": self.team_id}
            try:
                data, err, _ = self._request("Issues", doc.replace("query Issues(", f"query Issues({_ASK_VARS}", 1)
                                             .rstrip().removesuffix("}") + _ASK, {**variables, **asked})
            except LinearError as exc:
                if "(HTTP 4" not in str(exc):   # no answer at all: the plain request would get none either
                    raise
                data, err = {}, "refused"
            if not err:
                try:
                    w.reply, w.team = _nodes(data, "driftIssues", "driftComments"), data.get("driftTeam") or {}
                except LinearError:
                    w.unread = "no answer to the check"
                return data, err
            w.unread = "request refused"
        return self._request("Issues", doc, variables)[:2]


def _nodes(data: dict, issues: str, comments: str) -> tuple[dict, dict]:
    found = []
    for name in (issues, comments):
        nodes = (data.get(name) or {}).get("nodes")
        if not isinstance(nodes, list) or not all(isinstance(n, dict) for n in nodes):
            raise LinearError("DriftRead: read failed")
        found.append(nodes)
    return {n.get("id"): n for n in found[0]}, {n.get("id"): n.get("archivedAt") for n in found[1]}


def _code(node: Optional[dict], team: str) -> str:
    if node is None:
        return DELETED
    if node.get("trashed"):
        return TRASHED
    if (node.get("team") or {}).get("id") != team:
        return MOVED
    return ARCHIVED if node.get("archivedAt") else ""


def _shelved(node: Optional[dict]) -> bool:
    """Is that issue archived or in the trash?"""
    return bool(node and (node.get("archivedAt") or node.get("trashed")))


def _look_again(conn: sqlite3.Connection, tr: Any, w: Window, reply: tuple) -> tuple[dict, dict]:
    """``({issue id: node}, {missing comment key: its card})``. What the first read did not show, or showed in another
    team, is read a second time, with what proves an issue ours."""
    from hermes_cli import kanban_linear_transport as lt
    nodes, there = reply
    known = _known(conn)

    def gone(key: str, card: str) -> bool:
        if w.comments[key] not in there or not there[w.comments[key]]:
            return w.comments[key] not in there
        if pt.part_of(conn, key) > 1:
            return tr.comment_parts and not _shelved(nodes.get(tr._comment_home(card, key)[1]))
        return not {known.get(card, ("", 0))[0], _code(nodes.get(tr._card_iid(card)), tr.team_id)} & {ARCHIVED, TRASHED}

    doubt = {iid for iid in w.issues.values() if _code(nodes.get(iid), tr.team_id) in (DELETED, MOVED)}
    absent = {key: (cap._state(conn, "comment", key) or {}).get("task_id") for key, cid in w.comments.items()
              if cid not in there or there[cid]}
    absent |= cap.linear_moved_cards(conn, [key for key, card in absent.items() if not card])
    lost = {key: card for key, card in absent.items() if card and gone(key, card)}
    doubt |= {iid for card in lost.values() if (iid := tr._card_iid(card))}
    if tr.comment_parts:
        doubt |= {iid for key, card in lost.items() if (iid := tr._comment_home(card, key)[1])}
    if not doubt:
        return nodes, {}
    nodes = {iid: node for iid, node in nodes.items() if iid not in doubt}
    tr.sleep(lt.READ_DELAYS[-1])
    issues, comments, there = sorted(doubt), [w.comments[key] for key in lost], {}
    for at in range(0, max(len(issues), len(comments)), lt.PAGE):
        i, c = issues[at:at + lt.PAGE], comments[at:at + lt.PAGE]
        data, err, _ = tr._request("DriftRead", _READ, {"issues": i, "comments": c, "ni": max(1, len(i)),
                                                        "nc": max(1, len(c))})
        if err:
            raise LinearError("DriftRead: read failed")
        got = _nodes(data, "issues", "comments")
        nodes.update(got[0])
        there.update(got[1])
    return nodes, {key: card for key, card in lost.items() if gone(key, card)}


def _send_again(conn: sqlite3.Connection, card: str, keys: list) -> None:
    """Take back the confirmation of ``keys`` and capture them as new, in this order: the flush after this sends what
    Linear does not hold, under the ids they have. One that is not confirmed is on its way already. A comment edited here
    since keeps its confirmation, by which the flush refuses the new text under the old id; that stops its card, so it
    goes last. Its checkpoint receipt goes all the same: Linear no longer holds what that proved. Moved comments of
    ``card`` are brought back first: only their text on the board can be sent."""
    def has(table: str, key: tuple) -> bool:
        return conn.execute(f"SELECT 1 FROM {table} WHERE kind = ? AND key = ?", key).fetchone() is not None

    with lo._txn(conn):
        if any(kind == "comment" for kind, _ in keys):
            ca.bring_back(conn, [card], required=False)
        keys = [k for k in keys if has("kanban_linear_out_confirmed", k)]
        edited = [k for k in keys if k[0] == "comment" and has("kanban_capture_dirty", k)]
        again = [k for k in keys if k not in edited]
        cp.forget(conn, "comment", [key for _, key in edited])
        conn.executemany("DELETE FROM kanban_linear_out_confirmed WHERE kind = ? AND key = ?", again)
        for kind, key in again and again + edited:
            conn.execute("UPDATE kanban_capture_meta SET revision = revision + 1")
            conn.execute("INSERT INTO kanban_capture_dirty (kind, key, generation) SELECT ?, ?, revision "
                         "FROM kanban_capture_meta WHERE 1 ON CONFLICT (kind, key) DO UPDATE SET "
                         "generation = excluded.generation", (kind, key))


def _links(conn: sqlite3.Connection, card: str, *, removed: bool) -> list:
    """The confirmed links in ``card``'s record: the live ones, or the removed ones."""
    return [key for key, in conn.execute("SELECT key FROM kanban_linear_out_confirmed WHERE kind = 'link' ORDER BY key")
            if key.partition(">")[2] == card and (cap._state(conn, "link", key) is None) == removed]


def _move_back(tr: Any, card: str, iid: str, node: dict) -> bool:
    """Move ``card``'s issue back to the board's team, in the state its record names. False: it is not provably ours, or
    Linear did not do it."""
    from hermes_cli import kanban_linear_transport as lt
    meta = tr._meta(node)
    if (meta is None or "native" in meta or (node.get("creator") or {}).get("id") != tr.me
            or not tr._comment_attachment(node, card)):
        return False
    state = tr._states.get(str((meta.get("card") or {}).get("status")).capitalize())
    variables = {"id": iid, "input": {"teamId": tr.team_id, **({"stateId": state} if state else {})}}
    lc.check_team_pin("IssueUpdate", variables, tr.team_id, {iid}, ("IssueUpdate",))
    try:
        data, err, _ = tr._request("IssueUpdate", lt.DOCS["IssueUpdate"], variables)
    except QuotaPaced:
        raise   # not sent, which is not "not moved": :func:`check` ends here
    except LinearError:
        return False   # not known: the next run looks again
    return not err and (data.get("issueUpdate") or {}).get("success") is True


def _stays_archived(tr: Any, card: str) -> bool:
    try:
        return bool(tr.restore_archived([card]))
    except QuotaPaced:
        raise
    except LinearError:
        return True   # not known: the next run looks again


def _handle(conn: sqlite3.Connection, tr: Any, card: str, iid: str, node: Optional[dict], code: str) -> str:
    """Repair or hold ``card`` for ``code``: the status its line starts with, '' for no line."""
    if code == ARCHIVED:
        closed = _closed(conn, card)
        if closed or lo.unconfirmed(conn, card):   # reopened since, or written to: the flush restores it, or says why not
            _note(conn, card, code if closed else "")
            return ""
        stays = tr._native_issue(card) is not None or _stays_archived(tr, card)   # a person's own: theirs to restore
        _note(conn, card, code if stays else "")
        return lo.CONFLICT if stays else lo.PENDING
    if code == TRASHED:
        _note(conn, card, code, stops=True)
        return lo.CONFLICT
    ours = tr._native_issue(card) is None
    if code == DELETED and ours:
        comments = sorted(cap.linear_comment_ids(conn, [card]), key=int)
        _send_again(conn, card, [("card", card), *(("comment", key) for key in comments),
                           *(("link", key) for key in _links(conn, card, removed=False))])
        _note(conn, card, code)   # until :func:`settle`
        return lo.PENDING
    back = code == MOVED and ours and node is not None and _move_back(tr, card, iid, node)
    # Unconfirmed also when nothing can be sent: a checkpoint must not promise a card a rebuild will not find.
    _send_again(conn, card, [("card", card)])
    _note(conn, card, "" if back else code, stops=not back)
    return lo.PENDING if back else lo.CONFLICT


def check(conn: sqlite3.Connection, tr: Any) -> Found:
    """After the poll, before the flush: compare the :class:`Window` with the board, repair or hold, and say which."""
    from hermes_cli import kanban_linear_transport as lt
    w = tr.drift
    if w is None:
        return Found()
    found = Found(unread=w.unread, team=w.team)
    if w.reply is None:
        return found
    with lo.board_sync_lock(conn):
        try:
            nodes, lost = _look_again(conn, tr, w, w.reply)
        except QuotaPaced as exc:
            found.paced = exc
            return found
        except (LinearError, lt.TransportRefused, lc.TokenRefused, lc.TokenPaced, OSError) as exc:
            found.unread = f"{type(exc).__name__}: {exc}"
            return found
        known, out = _known(conn), lo.excluded_cards(conn)
        # with the issue of a missing comment, which another run's window may hold
        parents = {card: iid for card in lost.values() if card not in out and (iid := tr._card_iid(card))}
        for card, iid in sorted({**parents, **w.issues}.items()):
            if cap._state(conn, "card", card) is None:
                continue
            code = _code(nodes.get(iid), tr.team_id)
            if code:
                try:
                    status = _handle(conn, tr, card, iid, nodes.get(iid), code)
                except QuotaPaced as exc:
                    found.paced = exc
                    return found
                if status:
                    found.lines[card] = status, code
            elif known.get(card, (DELETED, 0)) != (DELETED, 0):
                _note(conn, card)
        for name, iid in w.parts.items():
            if _shelved(nodes.get(iid)):
                _note(conn, name, PART_ARCHIVED)
                found.lines[name] = lo.CONFLICT, PART_ARCHIVED
            elif name in known:
                _note(conn, name)
        for key, card in sorted(lost.items(), key=lambda kv: int(kv[0])):
            if _code(nodes.get(tr._card_iid(card)), tr.team_id) != DELETED:   # else it goes with its issue
                _send_again(conn, card, [("comment", key)])
                if tr.comment_parts and pt.part_of(conn, key) > 1:
                    part = nodes.get(tr._comment_home(card, key)[1])
                    if part is None or part.get("trashed"):   # not sent: the flush refuses it and names the part
                        continue
                found.lines.setdefault(card, (lo.PENDING, COMMENT_DELETED))
        if any(w.after.values()) or conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'kanban_linear_out_drift_at'"
                                                 ).fetchone():
            with lo._txn(conn):
                conn.execute(SCHEMA[1])
                conn.executemany("INSERT OR REPLACE INTO kanban_linear_out_drift_at VALUES (?, ?)", w.after.items())
    return found


def settle(conn: sqlite3.Connection, tr: Any) -> bool:
    """After the flush, before the checkpoint: an issue that was sent again has a new record, without the marks of links
    removed before. The board forgets those too, or its checkpoint would promise marks no rebuild can find, and a removal
    still to be sent would wait for ever for the link it removes. False: a new record could not be read (a pause for the
    quota, say), so no checkpoint may be certified yet; the next run goes on."""
    from hermes_cli import kanban_linear_transport as lt
    done = True
    for card, (code, stops) in _known(conn).items():
        if code != DELETED or stops:
            continue
        with lo.board_sync_lock(conn):
            removed, waits = _links(conn, card, removed=True), lo.unconfirmed(conn, card)
            if any(kind != "link" or key not in removed for kind, key, _ in waits):
                continue
            if removed:
                try:
                    record = tr._meta(tr._issue(tr._card_iid(card)))
                except (LinearError, lt.TransportRefused):
                    record = None
                if record is None:
                    done = False
                    continue
                removed = [key for key in removed if key not in record["links"]]
            with lo._txn(conn):
                conn.executemany("DELETE FROM kanban_capture_dirty WHERE kind = ? AND key = ? AND generation = ?",
                                 [item for item in waits if item[1] in removed])
                for table in ("kanban_linear_out_sent", "kanban_linear_out_confirmed"):
                    conn.executemany(f"DELETE FROM {table} WHERE kind = 'link' AND key = ?", [(key,) for key in removed])
            _note(conn, card)
    return done


def report(found: Found) -> str:
    """What ``linear-sync`` prints: per card one ``pending|conflict <card>: <code>`` line, which the scheduled job reads,
    and what it means; whether the check was not answered; what the team's settings change by themselves."""
    lines = []
    for name, (status, code) in sorted(found.lines.items()):
        card, part, _ = name.partition("/")
        lines += [f"{status} {card}: {code}{part and f':{name}'}", f"drift: {card}: {SENTENCES[code]}"]
    if found.unread:
        lines.append(f"drift: not checked: {found.unread}")
    team = found.team
    by_itself = [text for on, text in (
        (team.get("autoArchivePeriod"), f"archives closed issues after {team.get('autoArchivePeriod')} month(s)"),
        (team.get("autoClosePeriod"), f"closes idle issues after {team.get('autoClosePeriod')} month(s)"),
        (team.get("autoCloseParentIssues"), "closes a parent with its last sub-issue"),
        (team.get("autoCloseChildIssues"), "closes sub-issues with their parent")) if on]
    if by_itself:
        lines.append(f"team settings: Linear by itself {'; '.join(by_itself)}")
    return "".join(f"{line}\n" for line in lines)
