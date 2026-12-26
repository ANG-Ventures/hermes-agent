"""What a person does in Linear to a card this board also writes (t_5ec46d74). Only on a board whose owner set
``kanban.linear.boards.<slug>.person_edits: true``; without the key nothing here runs.

* **Merge by field.** A person changed one field and an agent another: both stand (:func:`merge`), and nothing is held.
  Only a title or description both of them changed, to different text, is held.
* **Priority.** The person's value wins; the event ``linear_priority_kept`` has both.
* **A hold is said in Linear**, in one comment on the issue (:func:`announce`). Its id is stored before the send, so a
  lost reply is sent again under the same id and there is never a second one.
* **Comments.** A person's edit or deletion of their own comment becomes a note on the card (:func:`note_changes`). Our
  comment that a person edited gets its text back (:func:`put_back`, then the ordinary flush). A deleted comment of ours
  is not looked for here (t_45676716).
"""
from __future__ import annotations

import hashlib
import sqlite3
import uuid
from dataclasses import dataclass
from typing import Any, Optional

from hermes_cli import kanban_db as kb, kanban_db_capture as cap, kanban_linear_out as lo
from hermes_cli import linear_client as lc
from hermes_cli.kanban_linear_unarchive import ISSUE_ID_OPS

MOVED = "newer_write"                     # the card changed on the board while a person's edit was being taken
DURING_SEND = "person_edit_during_send"   # the next flush merges it
REFUSED = "linear_comment_put_back_refused"   # the event of :func:`give_up`
_UNSAID = "unsaid:"                       # + the id of a hold's comment that Linear has not confirmed
_SHOWN = 6000                             # characters of a board text shown in a hold's comment
_ACK = {"title": ("title_hash", 0), "body": ("body_hash", 1), "status": ("status", 2), "priority": ("priority", 3)}


@dataclass(frozen=True)
class CommentChanges:
    """What a read of an issue shows of its known comments."""
    withdrawn: tuple = ()   # Linear ids of people's comments that are gone
    ours: tuple = ()        # (local id, what Linear holds) of comments of ours that no longer hold what we sent


# --- fields -----------------------------------------------------------------------------------------------------------

def _guards(values: dict) -> dict:
    return {f: lo._guard(f, values[f]) for f in lo.GUARDED}


def _sides(conn: sqlite3.Connection, card: str, remote: dict, theirs: dict, ours: dict) -> tuple[set, set]:
    """The guarded fields a person changed in Linear and the ones the board changed, since both last held the same. Each
    field on its own: one that holds what an unproven send carried says nothing of the others (:func:`landed`)."""
    rows = lo._rows(conn, card)
    conf = {f: rows.get(f, (None, None))[0] for f in lo.GUARDED}
    sent = {f: rows.get(f, (None, None))[1] for f in lo.GUARDED}
    base = {f: sent[f] if theirs[f] == sent[f] else conf[f] for f in lo.GUARDED}
    agent = {f for f in lo.GUARDED if ours[f] != base[f]}
    if remote.get("ack_issue"):   # a split receipt: what Linear answered to our write
        return set(remote["ack_changes"]) & set(lo.GUARDED), agent
    person = {f for f in lo.TEXT_FIELDS if theirs[f] != base[f]}
    if conf["priority"] is not None and theirs["priority"] not in (lo._priority_base(conf, remote), sent["priority"]):
        person.add("priority")
    return person, agent


def landed(conn: sqlite3.Connection, rev: lo.Revision) -> None:
    """Linear accepted the send of ``rev`` and its read-back did not confirm it: a person's edit is from now on measured
    against what was sent, so a field they set back to its older value is a change too."""
    guarded = lo._guarded(rev.payload)
    if rev.kind == "card" and guarded is not None:
        with lo._txn(conn):
            lo._set_texts(conn, rev.key, lo._text_values(guarded), "hash")


def settle_ack(conn: sqlite3.Connection, remote: dict, fields: Any) -> None:
    """A split receipt takes what Linear holds now for ``fields`` only; another field a person changed still shows."""
    for field in fields:
        column, at = _ACK[field]
        conn.execute(f"UPDATE kanban_linear_out_issue_ack SET {column} = ? WHERE linear_id = ?",
                     (remote["ack_observed"][at], remote["ack_issue"]))


def _adopt_first_send(conn: sqlite3.Connection, transport: Any, rev: lo.Revision, remote: dict, body: str) -> bool:
    """A card that was never confirmed, but its issue is there: our own create wrote what we last sent, so that is the
    baseline. Linear rewrites Markdown, and without the reply to that create only a ``body`` equal to ours under
    ``normalize`` is known to be ours. False: any other one, which is held and never taken into the card."""
    conf, sent = lo._rows(conn, rev.key).get("body", (None, None))
    known, ours = True, lo._text_values(lo._guarded(rev.payload) or {})["body"]
    values = {}
    if conf is None and sent not in (None, lo.text_hash(body)) and not remote.get("ack_issue"):   # a receipt knows better
        texts = [t for t in (ours, transport.recorded_body(rev)) if lo.text_hash(t) == sent]
        if texts and lo.normalize(body) == lo.normalize(texts[0]):
            values = {"body": body}
        else:
            known = body == ours
    with lo._txn(conn):
        conn.execute("UPDATE kanban_linear_out_text SET hash = sent_hash WHERE card = ? AND hash IS NULL", (rev.key,))
        lo._set_texts(conn, rev.key, values, "hash")
    return known


def _take(conn: sqlite3.Connection, card: str, seen: dict, values: dict, actor: str) -> bool:
    """Write a person's ``values`` to ``card`` by the verb an import uses, if the card still is as ``seen``. False: it
    changed since. ValueError: a rule of the board refuses the text."""
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS linear_person_seen (title, body, priority)")
    conn.execute("DELETE FROM temp.linear_person_seen")
    conn.execute("INSERT INTO temp.linear_person_seen VALUES (?, ?, ?)", tuple(seen[f] for f in lo.GUARDED))
    conn.execute("CREATE TEMP TRIGGER linear_person_t BEFORE UPDATE ON main.tasks "
                 f"WHEN OLD.id = '{card}' BEGIN SELECT RAISE(ABORT, 'linear_person_moved') WHERE NOT EXISTS (SELECT 1 FROM "
                 "linear_person_seen s WHERE s.title IS OLD.title AND s.body IS OLD.body AND s.priority IS OLD.priority); END")
    try:
        with kb.event_actor(f"linear:{actor}"):
            return kb.edit_task(conn, card, **values)
    except sqlite3.Error as exc:
        if "linear_person_moved" in str(exc):
            return False
        raise
    finally:
        conn.execute("DROP TRIGGER IF EXISTS temp.linear_person_t")


def merge(conn: sqlite3.Connection, transport: Any, rev: lo.Revision, remote: Optional[dict]) -> tuple:
    """Before ``rev`` is judged against the pre-read ``remote``: ``(revision, pre-read, None)`` to go on with, or
    ``(rev, remote, (status, reason))`` to stop. What only a person changed is taken into the card, and so is their
    priority; what both sides now agree on becomes the confirmed baseline. A field both changed stays as it is on both
    sides, for the caller to hold."""
    same = rev, remote, None
    found, mine = lo._guarded(remote), lo._guarded(rev.payload)
    if rev.kind != "card" or not remote or found is None or mine is None or remote.get("status_request") \
            or lo._matches(remote, rev.payload):
        return same
    state = rev.payload["state"]
    live = lo._text_values(found, state["body"], remote=True)
    if not _adopt_first_send(conn, transport, rev, remote, live["body"]):
        return same
    edits = lo._person_edits(conn, rev, remote)
    if not set(edits) <= set(lo.GUARDED) or lo.origin_in_linear(found["body"], state["body"]):
        return same
    theirs, ours = _guards(live), _guards(lo._text_values(mine))
    person, agent = _sides(conn, rev.key, remote, theirs, ours)
    if not person and not edits:
        return same
    clash = {f for f in lo.TEXT_FIELDS if f in person & agent and theirs[f] != ours[f]}
    take = {f: found[f] for f in lo.GUARDED if f in person - clash and theirs[f] != ours[f]}
    if take:
        try:
            if not _take(conn, rev.key, state, take, getattr(transport, "editors", {}).get(rev.remote_id, "unknown")):
                return rev, remote, (lo.PENDING, MOVED)
        except ValueError:
            return same   # the board may not hold this text: both stay where they are, held
    settled = {f: live[f] for f in lo.GUARDED if f not in clash and (f in person or f in lo.TEXT_FIELDS)}
    with kb.write_txn(conn):
        lo._set_texts(conn, rev.key, settled, "hash")
        if remote.get("ack_issue"):
            settle_ack(conn, remote, person - clash)
        if "priority" in take and "priority" in agent:
            kb._append_event(conn, rev.key, "linear_priority_kept",
                             {"person": take["priority"], "agent": state["priority"]})
    enr = cap.enrollment(conn)
    snap = lo._snapshot(conn, enr, rev.kind, rev.key) if enr is not None else None
    if snap is None:
        return rev, remote, (lo.PENDING, MOVED)
    rev = lo.Revision(rev.kind, rev.key, snap[0], rev.remote_id, snap[1])
    refused = lo._refusal(conn, transport, rev)   # a person's text goes into our record: judged like any other
    if refused:
        return rev, remote, (lo.PENDING, refused)
    from hermes_cli.kanban_linear_transport import LinearError
    try:
        return rev, transport.read(rev.kind, rev.remote_id), None   # the same reply, against the card as it is now
    except (LinearError, OSError):
        return rev, remote, (lo.PENDING, "read_failed")


def edited_during_send(rev: lo.Revision, remote: Optional[dict], loose: tuple) -> bool:
    """The read-back of a sent card has another title, description or priority than was sent."""
    found, mine = lo._guarded(remote), lo._guarded(rev.payload)
    if rev.kind != "card" or not remote or found is None or mine is None \
            or not set(remote.get("ack_changes") or ()) <= set(lo.GUARDED):
        return False
    theirs, ours = _guards(found), _guards(mine)
    return any(theirs[f] != ours[f] for f in lo.GUARDED if f not in loose)


def release(conn: sqlite3.Connection, card: str, reason: str, found: dict, local: dict, baseline: dict,
            stands: str) -> tuple[dict, dict]:
    """``linear-release`` by field: ``(texts of the card, baseline)``. ``person`` takes Linear's text of a held field and
    of one a person changed; what only an agent changed stays. ``agent`` settles the held fields only, so what a person
    changed besides them is merged by the next flush. A read-back mismatch names no field: all of it is decided."""
    if reason == "readback_mismatch":
        return found, baseline
    held = set(reason.split()) & set(lo.GUARDED)
    if stands == "agent":
        return found, {f: v for f, v in baseline.items() if f in held} if held else baseline
    rows = lo._rows(conn, card)
    return {f: found[f] if f in held or lo._guard(f, baseline[f]) not in rows.get(f, ()) else local[f]
            for f in lo.TEXT_FIELDS}, baseline


# --- a hold is said in Linear -----------------------------------------------------------------------------------------

def _hold_text(conn: sqlite3.Connection, transport: Any, card: str, rid: str, reason: str) -> str:
    fields = [f for f in lo.TEXT_FIELDS if f in reason.split()]
    names = {"title": "title", "body": "description"}
    if fields:
        what = (f"The {' and the '.join(names[f] for f in fields)} changed here in Linear and on the kanban board at the "
                "same time, to different text.")
    else:
        what = "The text of this issue is not the text the kanban board sent."
    text = (f"On hold: {what} Nothing was overwritten: this issue keeps its text and the board keeps its own. Until the "
            f"hold is released, changes on the board to {card} do not reach this issue.\n\n"
            "To release it, run one of these on the board's host:\n\n"
            f"- keep the text in this issue: `hermes kanban linear-release {card} --stands person`\n"
            f"- use the board's text: `hermes kanban linear-release {card} --stands agent`")
    state = cap._state(conn, "card", card)
    if not fields or state is None:
        return text
    rev = lo.Revision("card", card, 0, rid, lo._payload("card", card, state))
    if lo._refusal(conn, transport, rev) or transport.refusal(rev):   # the second judges a confirmed text as well
        return text   # the board's text may not leave the board
    texts = lo._text_values(lo._texts(transport._wired(rev).payload) or {})
    for f in fields:
        value = texts[f] or "(empty)"
        text += f"\n\nThe board's {names[f]}{'' if len(value) <= _SHOWN else f' (first {_SHOWN} characters)'}:\n\n{value[:_SHOWN]}"
    return text


def announce(conn: sqlite3.Connection, transport: Any) -> None:
    """Each held card without its comment gets it: one for each hold, because a release deletes the hold's row. A
    comment that did not go out is tried again by the next flush. Caller holds the board sync lock."""
    from hermes_cli.kanban_linear_transport import LinearError, TransportRefused
    rows = conn.execute(
        "SELECT c.key, c.reason, c.comment_handle, s.remote_id FROM kanban_linear_out_conflict c JOIN "
        "kanban_linear_out_sent s ON s.kind = c.kind AND s.key = c.key WHERE c.kind = 'card' ORDER BY c.key").fetchall()
    for card, reason, handle, rid in rows:
        if not reason.startswith(("person_edit", "readback_mismatch")) or (handle and not handle.startswith(_UNSAID)):
            continue   # not a collision, or said
        cid = handle.removeprefix(_UNSAID) if handle else str(uuid.uuid4())

        def store(value: str, card: str = card) -> None:
            with kb.write_txn(conn):
                conn.execute("UPDATE kanban_linear_out_conflict SET comment_handle = ? WHERE kind = 'card' AND key = ?",
                             (value, card))
        if not handle:
            store(_UNSAID + cid)
        try:
            if transport.say(rid, cid, _hold_text(conn, transport, card, rid, reason)):
                store(cid)
        except (LinearError, TransportRefused, lc.TeamPinViolation, lc.TokenRefused, lc.TokenPaced, OSError):
            continue   # still unsaid: the next flush sends it under the same id


# --- comments ---------------------------------------------------------------------------------------------------------

def _digest(body: str) -> str:
    return hashlib.sha256(body.strip().encode("utf-8")).hexdigest()[:32]


def _last_seen(conn: sqlite3.Connection, card: str) -> dict:
    """``{Linear comment id: (first local id, author, what the board was last told, notes)}`` of people's comments. A note
    is a row of the same map, under ``<Linear id>:<n>:<digest of the text, or 'withdrawn'>``."""
    seen: dict = {}
    rows = conn.execute(
        "SELECT m.comment_id, m.local_id, r.author, r.body FROM linear_in_comments m LEFT JOIN kanban_capture_retained r "
        "ON r.comment_id = m.local_id WHERE m.task_id = ? AND m.external = 1 ORDER BY m.local_id", (card,)).fetchall()
    live = {c.id: (c.author, c.body) for c in kb.list_comments(conn, card)} if rows else {}
    for cid, local, *retained in rows:
        author, body = live.get(local, retained)
        first, _, note = cid.partition(":")
        if not note:
            seen[first] = (local, author, None if body is None else _digest(body), 0)
        elif first in seen:
            local, author, _, n = seen[first]
            seen[first] = (local, author, note.partition(":")[2], n + 1)
    return seen


def note_changes(conn: sqlite3.Connection, enr: Any, it: Any, card: str, report: Any) -> None:
    """One note on the card for each comment a person edited or deleted since the board last heard of it. The note is a
    comment that came from Linear: it is never sent there."""
    from hermes_cli import kanban_linear_in as li
    seen = _last_seen(conn, card)
    changed = [(c.comment_id, c.author, _digest(c.body), f"Edited in Linear: {c.body}") for c in it.comments
               if c.comment_id in seen and seen[c.comment_id][2] != _digest(c.body)]
    changed += [(cid, (seen[cid][1] or "unknown").removeprefix("linear:"), "withdrawn",
                 f"Withdrawn in Linear: comment {seen[cid][0]}") for cid in it.comment_changes.withdrawn if cid in seen]
    for cid, author, now, text in changed:
        try:
            note = li.RemoteComment(f"{cid}:{seen[cid][3] + 1}:{now}", author, text)
            report.comments.append((card, cid, li._add_comment(conn, enr, card, note)))
        except ValueError as exc:
            report.rejected.append((card, f"comment_refused:{type(exc).__name__}"))


def put_back(conn: sqlite3.Connection, card: str, ours: tuple) -> None:
    """Our confirmed comments that a person edited are unsent again, so the next flush writes their text back. Not over
    a text Linear refused to let go once (:func:`give_up`)."""
    if not ours or not lo.included(conn, card):
        return
    from hermes_cli import kanban_linear_checkpoint as cp
    refused = {(e.payload["comment_id"], e.payload["found"]) for e in kb.list_events(conn, card) if e.kind == REFUSED}
    with kb.write_txn(conn):
        for key, found in ours:
            if (int(key), found) in refused or not conn.execute("SELECT 1 FROM kanban_linear_out_confirmed WHERE kind = 'comment' AND key = ?", (key,)).fetchone() \
                    or conn.execute("SELECT 1 FROM kanban_capture_dirty WHERE kind = 'comment' AND key = ?", (key,)).fetchone():
                continue
            conn.execute("UPDATE kanban_capture_meta SET revision = revision + 1")
            conn.execute("INSERT INTO kanban_capture_dirty (kind, key, generation) SELECT 'comment', ?, revision "
                         "FROM kanban_capture_meta", (key,))
            cp.forget(conn, "comment", [key])


def keep_overwritten(conn: sqlite3.Connection, rev: lo.Revision, found: str) -> None:
    """Before ``rev``, our comment, is written over a person's ``found``: their text goes into an event, once for each
    text of each put-back, also when an earlier try failed and they wrote something else since."""
    card = rev.payload["state"]["task_id"]
    event = {"comment_id": int(rev.key), "found": found, "generation": rev.generation}
    if not any(e.kind == "linear_comment_put_back" and e.payload == event for e in kb.list_events(conn, card)):
        with kb.write_txn(conn):
            kb._append_event(conn, card, "linear_comment_put_back", event)


def give_up(conn: sqlite3.Connection, rev: lo.Revision, found: str) -> None:
    """Linear refused to put our comment ``rev`` back over ``found``: the event says so, and the comment is confirmed
    as it was, so its card is not pending for good. Its checkpoint receipt stays away: Linear does not hold our text."""
    with kb.write_txn(conn):
        kb._append_event(conn, rev.payload["state"]["task_id"], REFUSED, {"comment_id": int(rev.key), "found": found})
        conn.execute("DELETE FROM kanban_capture_dirty WHERE kind = 'comment' AND key = ? AND generation = ?",
                     (rev.key, rev.generation))


class PersonEdits:
    """Mixed into ``LinearTransport``: the reads and writes the above needs."""

    person_edits = False

    def _init_person(self: Any, on: bool) -> None:
        self.person_edits = on
        self.editors: dict = {}      # a card's remote id -> the person who last changed its issue, from this run's poll
        self._comment_on: dict = {}  # comment id -> the issue a scoped read found it on

    def _sim_CommentUpdate(self: Any, v: dict) -> tuple[dict, str]:
        node = self._call("Comment", {"id": v["id"]})[0].get("comment")
        if node is None:
            return {"commentUpdate": None}, "entity not found: comment"
        self._sim_comments[v["id"]] = {"id": v["id"], "body": v["input"]["body"], "issue": node["issue"]["id"]}
        return {"commentUpdate": {"success": True}}, ""

    def _pin(self: Any, op: str, variables: dict) -> None:
        """Refuse a mutation outside the team. A comment update names only the comment, so its issue is checked."""
        if op == "CommentUpdate":
            variables = {"issueId": self._comment_on.get(variables["id"])}
        lc.check_team_pin(op, self._wire_variables(variables, sizing=True) if self.split_index else variables,
                          self.team_id, self.owned, ISSUE_ID_OPS)   # it walks every value: not a whole index

    @staticmethod
    def _own_comments_too(doc: str, variables: dict) -> tuple[str, dict]:
        """The inbound poll as this board needs it: with this app's own comments, which a person may have edited."""
        from hermes_cli.kanban_linear_transport import _NOT_MINE
        if _NOT_MINE not in doc:
            return doc, variables
        doc = doc.replace(f", {_NOT_MINE}", "").replace(", $me: ID!", "")
        return doc, {k: v for k, v in variables.items() if k != "me"}

    def say(self: Any, remote_id: str, cid: str, body: str) -> bool:
        """One comment on an issue, under ``cid``. False: the issue is not there."""
        from hermes_cli.kanban_linear_transport import linear_id
        issue = self._issue(linear_id(remote_id))
        if issue is None:
            return False
        self._mutate("CommentCreate", {"input": {"id": cid, "issueId": issue["id"], "body": body}})
        if self.large and self._collect is not None:   # a dry run counts a large board's requests by batch; this is none
            self.recorded.append("CommentCreate")
        return True   # also when it was there already: an earlier send whose reply was lost

    def _comment_changes(self: Any, n: dict, card: str, rid: str, meta: dict, listed: list) -> CommentChanges:
        from hermes_cli.kanban_linear_transport import COMMENT_EXACT_V1, _comment_digest
        people = [h for h in (n.get("history") or {}).get("nodes") or []
                  if (h.get("actor") or {}).get("id") not in (None, self.me)]
        if people:
            self.editors[rid] = max(people, key=lambda h: h.get("createdAt") or "")["actor"]["id"]
        index = meta.get("comments")
        sent = {e["id"]: (key, e.get(COMMENT_EXACT_V1)) for key, e in (index if isinstance(index, dict) else {}).items()
                if isinstance(e, dict) and "id" in e}
        ours = []
        for c in listed:
            key, digest = sent.get(c["id"], (None, None))
            if digest and (c.get("user") or {}).get("id") == self.me and digest != _comment_digest(c.get("body") or ""):
                ours.append((key, c.get("body") or ""))
        there = {c["id"] for c in listed}
        gone = tuple(cid for cid, (*_, last, _n) in _last_seen(self.conn, card).items()
                     if cid not in there and last != "withdrawn")
        return CommentChanges(gone, tuple(ours))

    def _comment_edited(self: Any, node: dict, key: str, cid: str, card: str, body: str) -> bool:
        """``node``, our comment, held exactly ``body`` once (its index entry is written on that proof alone)."""
        from hermes_cli.kanban_linear_transport import COMMENT_EXACT_V1, TransportRefused, _comment_digest
        try:
            index = self._comment_binding(node["issue"], card).get("comments")
        except TransportRefused:
            return False
        entry = index.get(key) if isinstance(index, dict) else None
        return isinstance(entry, dict) and (entry.get("id"), entry.get(COMMENT_EXACT_V1)) == (cid, _comment_digest(body))

    def recorded_body(self: Any, rev: lo.Revision) -> Optional[str]:
        """The description our record on the issue of card ``rev`` says we sent."""
        from hermes_cli.kanban_linear_transport import linear_id
        meta = self._card_record(self._issue(linear_id(rev.remote_id)) or {}, rev.key)
        return meta["card"]["body"] if meta else None

    def _put_comment_back(self: Any, rev: lo.Revision, cid: str, iid: str, body: str) -> None:
        """Read once more, not from the batch's pre-read: what is overwritten is what goes into the event."""
        from hermes_cli.kanban_linear_transport import DOCS, LinearError
        data, err, _ = self._request("Comment", DOCS["Comment"], {"id": cid})
        node = data.get("comment")
        if err or node is None:
            raise LinearError("Comment: read failed")
        self._verify_comment({**node, "body": body}, cid, iid, body)   # ours, on this card's issue, in the team
        if node.get("body") == body:
            return   # the person put it back
        keep_overwritten(self.conn, rev, node.get("body") or "")
        self._comment_on[cid] = iid
        self._mutate("CommentUpdate", {"id": cid, "input": {"body": body}})
