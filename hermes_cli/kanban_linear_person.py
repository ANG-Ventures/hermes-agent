"""What a person does in Linear to a card this board also writes (t_5ec46d74). Only on a board whose owner set
``kanban.linear.boards.<slug>.person_edits: true``; without the key only :func:`edits`, the collision check, runs.

* **Merge by field.** A person changed one field and an agent another: both stand (:func:`merge`), and nothing is held.
  Only a title or description both of them changed, to different text, is held, and a text of the person's that the board
  cannot take, or took and may not send beside an agent's (:data:`UNTAKEN`), until they correct it in Linear
  (:func:`take_corrected`).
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

from hermes_cli import kanban_db as kb, kanban_db_capture as cap, kanban_linear_mask as km, kanban_linear_out as lo
from hermes_cli import kanban_linear_parts as pt, linear_client as lc
from hermes_cli.kanban_linear_unarchive import ISSUE_ID_OPS

MOVED = "newer_write"                     # the card changed on the board while a person's edit was being taken
DURING_SEND = "person_edit_during_send"   # the next flush merges it
REFUSED = "linear_comment_put_back_refused"   # the event of :func:`give_up`
# The last word of a hold's reason: only the person changed the text, and the board cannot take it (or send it: _stuck).
UNTAKEN = "untaken"
RELEASE_REFUSED = "linear_release_strands"
# The capture generation at which :func:`put_back` made a comment unsent. While that is its newest one, nothing else did.
PUT_BACK = "kanban_linear_out_put_back"
_PUT_BACK_SCHEMA = f"CREATE TABLE IF NOT EXISTS {PUT_BACK} (comment TEXT PRIMARY KEY, generation INTEGER NOT NULL)"
_UNSAID = "unsaid:"                       # + the id of a hold's comment Linear has not confirmed (+ ":" + the digest of
                                          # the text it refused)
_SHOWN = 6000                             # characters of a board text shown in a hold's comment
_PLACES = ("query CommentPlaces($comments: [ID!], $n: Int!) { comments(first: $n, includeArchived: true, filter: { id: {"
           " in: $comments } }) { nodes { id archivedAt issue { id archivedAt } } } }")
_NAMES = {"title": "title", "body": "description"}   # as Linear calls them
_ACK = {"title": ("title_hash", 0), "body": ("body_hash", 1), "status": ("status", 2), "priority": ("priority", 3)}


@dataclass(frozen=True)
class CommentChanges:
    """What a read of an issue shows of its known comments."""
    withdrawn: tuple = ()   # Linear ids of people's comments that are gone
    ours: tuple = ()        # (local id, what Linear holds) of comments of ours that no longer hold what we sent

    def __bool__(self) -> bool:
        return bool(self.withdrawn or self.ours)


# --- fields -----------------------------------------------------------------------------------------------------------

def _guards(conn: sqlite3.Connection, card: str, values: dict) -> dict:
    """Two texts that differ only in what a mask hides are the same text in Linear (``kanban_linear_mask.as_sent``)."""
    return km.as_sent(conn, card, {f: lo._guard(f, values[f]) for f in lo.GUARDED})


def _stored(conn: sqlite3.Connection, card: str) -> tuple[dict, dict]:
    """The guards of the confirmed fields and of our last send, comparable with :func:`_guards`."""
    rows = lo._rows(conn, card)
    conf, sent = (km.as_sent(conn, card, {f: rows.get(f, (None, None))[i] for f in lo.GUARDED}) for i in (0, 1))
    return conf, sent


def edits(conn: sqlite3.Connection, rev: lo.Revision, remote: Optional[dict]) -> list:
    """B3, the one collision check on the guarded tuple: the guarded fields a person changed in Linear (empty: none).
    The (title, description) pair is compared as a whole against the confirmed pair and the pair of our own last
    send (a mix of the two was written by nobody here); priority, by bucket, against the confirmed, the sent and the
    local one, and only when the local priority moved off the confirmed one (unmoved, nothing of it is sent and
    inbound imports Linear's). On a collision every field Linear holds off the confirmed tuple is named. Cards with a
    confirmed pair only."""
    if rev.kind == "card" and (remote or {}).get("ack_issue"):
        return remote["ack_changes"]  # a split receipt supersedes the draft and old record for collision checks
    found = lo._guarded(remote)
    if found is None or rev.kind != "card":
        return []
    conf, sent = _stored(conn, rev.key)
    if None in (conf[f] for f in lo.TEXT_FIELDS):
        return []
    # H1: Linear's text, without exactly the local header put on it by this side; never a line of Linear's own
    live = _guards(conn, rev.key, lo._text_values(found, rev.payload["state"].get("body"), remote=True))
    mine = lo._guard("priority", rev.payload["state"].get("priority"))
    pair = tuple(live[f] for f in lo.TEXT_FIELDS)
    text = pair not in (tuple(conf[f] for f in lo.TEXT_FIELDS), tuple(sent[f] for f in lo.TEXT_FIELDS))
    priority_base = _priority_base(conf, remote or {})
    prio = conf["priority"] is not None and mine != conf["priority"] and live["priority"] not in (
        priority_base, sent["priority"], mine)
    if not (text or prio):
        return []
    return [f for f in lo.GUARDED if conf[f] is not None and live[f] != (priority_base if f == "priority" else conf[f])
            and not (f == "priority" and live[f] == mine)]


def _priority_base(conf: dict, remote: dict) -> Optional[str]:
    """The bucket Linear held before a person moved it: a native record's own first one until the board sent another."""
    if "initial_priority" in remote and conf["priority"] == lo._guard("priority", remote["record_priority"]):
        return remote["initial_priority"]
    return conf["priority"]


def _sides(conn: sqlite3.Connection, card: str, remote: dict, theirs: dict, ours: dict) -> tuple[set, set]:
    """The guarded fields a person changed in Linear and the ones the board changed, since both last held the same. Each
    field on its own: one that holds what an unproven send carried says nothing of the others (:func:`_landed`)."""
    conf, sent = _stored(conn, card)
    base = {f: sent[f] if theirs[f] == sent[f] else conf[f] for f in lo.GUARDED}
    # Also one the board moved off its own last send: that send may have landed, so its older text is an edit again.
    agent = {f for f in lo.GUARDED if ours[f] != base[f] or sent[f] not in (None, ours[f])}
    if remote.get("ack_issue"):   # a split receipt: what Linear answered to our write
        return set(remote["ack_changes"]) & set(lo.GUARDED), agent
    person = {f for f in lo.TEXT_FIELDS if theirs[f] != base[f]}
    if conf["priority"] is not None and theirs["priority"] not in (_priority_base(conf, remote), sent["priority"]):
        person.add("priority")
    return person, agent


def _landed(conn: sqlite3.Connection, rev: lo.Revision) -> None:
    """Linear accepted the send of ``rev`` and its read-back did not confirm it: a person's edit is from now on measured
    against what was sent, so a field they set back to its older value is a change too."""
    guarded = lo._guarded(rev.payload)
    if rev.kind == "card" and guarded is not None:
        with lo._txn(conn):
            lo._set_texts(conn, rev.key, lo._text_values(guarded), "hash")


def landed_unread(conn: sqlite3.Connection, transport: Any, rev: lo.Revision, raised: bool) -> None:
    """``rev`` was sent and its read-back failed."""
    if not raised and getattr(transport, "person_edits", False):
        _landed(conn, rev)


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
    conf, sent = (guards["body"] for guards in _stored(conn, rev.key))
    ours = km.sent_form(conn, "card", rev.key, "body", lo._text_values(lo._guarded(rev.payload) or {})["body"])
    body, known, values = km.sent_form(conn, "card", rev.key, "body", body), True, {}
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


def decide(conn: sqlite3.Connection, transport: Any, rev: lo.Revision, remote: Optional[dict],
           comments: Any) -> tuple[lo.Revision, Optional[dict], Optional[tuple[str, str]]]:
    """``lo._before_send``, on a ``person_edits`` board after what a person changed in Linear is merged into the card:
    ``(revision to send, its pre-read, decision)``. Our comment that a person edited is sent, to put its text back."""
    if getattr(transport, "person_edits", False):
        if rev.kind == "comment" and remote and "comment_edited" in remote:
            return rev, remote, None
        if rev.kind == "comment" and remote is None and _confirmed_once(conn, rev.key):
            if transport.sent_as_it_is(rev):
                lo._confirm(conn, rev)   # deleted in Linear before its text was put back: t_45676716 looks for those
                return rev, remote, (lo.CONFIRMED, "")
            if _issue_gone(transport, rev):
                return rev, remote, (lo.CONFLICT, f"comment {rev.key}: comment_issue_gone; it was changed on the board, and its "
                                     "issue is no longer in Linear. To have the issue made again with all its comments: "
                                     f"linear-unenrol --name {rev.payload['state']['task_id']}, then linear-sync")
        rev, remote, stop = merge(conn, transport, rev, remote)
        if stop == (lo.CONFLICT, UNTAKEN):
            lo._hold(conn, rev, remote, f"{lo._hold_reason(rev, remote, edits(conn, rev, remote))} {UNTAKEN}", comments)
            stop = lo.CONFLICT, "person_edit"
        why, stuck = _stuck(conn, transport, rev) if stop is None and rev.kind == "card" else ("", [])
        if why and (remote is None or not stuck or _only_record_differs(conn, rev, remote)):
            stop = lo.PENDING, why
        if stop is not None:
            return rev, remote, stop
        return rev, remote, lo._before_send(conn, rev, remote, comments, [*stuck, UNTAKEN] if stuck else ())
    return rev, remote, lo._before_send(conn, rev, remote, comments)


def _refused(conn: sqlite3.Connection, transport: Any, card: str, state: dict) -> dict:
    """``{field: (why, whether Linear holds exactly this text)}`` of the texts in ``state`` a send of ``card`` refuses, as
    they are masked by now. Read only."""
    rows = lo._rows(conn, card)
    return {f: (f"card {card}: {code}:{f}", rows.get(f, (None,))[0] == digest)
            for f, code, digest in transport.refused_texts("card", card, state, True)}


def _stuck(conn: sqlite3.Connection, transport: Any, rev: lo.Revision) -> tuple[str, list]:
    """``(why the send filter refuses the card, its texts at fault)``, ``("", [])`` when it does not. The texts are named
    only when Linear holds every one of them as it is here: a person's that was taken into the card before the agent
    changed another. Correcting it in Linear is then enough. Else ``why`` is of a text that has to change on the board."""
    from hermes_cli.kanban_linear_transport import TransportRefused
    why = lo._refusal(conn, transport, rev)
    try:
        found = _refused(conn, transport, rev.key, rev.payload["state"]) if why else {}
    except TransportRefused:
        return why, []
    if why not in [text for text, _ in found.values()]:   # not refused for a text
        return why, []
    own = [text for text, there in found.values() if not there]
    return (why if why in own or not own else own[0]), [] if own else list(found)


def refused_card(conn: sqlite3.Connection, transport: Any, rev: lo.Revision, why: str) -> tuple[str, Any]:
    """The answer of ``lo._next`` for a card the send filter refuses: it stops there, with nothing read. On a
    ``person_edits`` board one that is :func:`_stuck` on a text in Linear is read: :func:`decide` takes what the person
    corrected since, or holds the card, and never lets it be sent as it is."""
    if getattr(transport, "person_edits", False):
        why, stuck = _stuck(conn, transport, rev)
        if stuck:
            return "send", rev
    return "stop", (lo.PENDING, why)


def merge(conn: sqlite3.Connection, transport: Any, rev: lo.Revision, remote: Optional[dict]) -> tuple:
    """Before ``rev`` is judged against the pre-read ``remote``: ``(revision, pre-read, None)`` to go on with, or
    ``(rev, remote, (status, reason))`` to stop. What only a person changed is taken into the card, and so is their
    priority; what both sides now agree on becomes the confirmed baseline. A field both changed stays as it is on both
    sides, for the caller to hold; so does one the board cannot take, with ``(CONFLICT, UNTAKEN)``."""
    from hermes_cli.kanban_linear_transport import LinearError, TransportRefused
    same = rev, remote, None
    found, mine = lo._guarded(remote), lo._guarded(rev.payload)
    if rev.kind != "card" or not remote or found is None or mine is None or lo._matches(remote, rev.payload) \
            or remote.get("status_request") not in (None, lo.write_back(conn, rev.key)):   # it is held for its status
        return same
    state = rev.payload["state"]
    live = lo._text_values(found, state["body"], remote=True)
    if not _adopt_first_send(conn, transport, rev, remote, live["body"]):
        return same
    named = edits(conn, rev, remote)
    if not set(named) <= set(lo.GUARDED) or lo.origin_in_linear(found["body"], state["body"]):
        return same
    theirs, ours = _guards(conn, rev.key, live), _guards(conn, rev.key, lo._text_values(mine))
    person, agent = _sides(conn, rev.key, remote, theirs, ours)
    if not person and not named:
        return same
    clash = {f for f in lo.TEXT_FIELDS if f in person & agent and theirs[f] != ours[f]}
    take = {f: found[f] for f in lo.GUARDED if f in person - clash and theirs[f] != ours[f]}
    untaken = same if clash or not named else (rev, remote, (lo.CONFLICT, UNTAKEN))   # a collision is held as one
    if take:
        take = km.imported(conn, rev.key, take, state["body"])
        if take is None:
            return untaken   # a mark was changed: what it hid cannot be put back, so it is held
        live = {**live, **lo._text_values({f: take.get(f, found[f]) for f in lo.GUARDED}, state["body"], remote=True)}
        try:
            if any(theirs[f] != ours[f] for f in lo.TEXT_FIELDS if f not in take) \
                    and not take.keys().isdisjoint(_refused(conn, transport, rev.key, {**state, **take})):
                return untaken   # once taken, a text the send filter refuses keeps the agent's from ever leaving
            if not _take(conn, rev.key, state, take, getattr(transport, "editors", {}).get(rev.remote_id, "unknown")):
                return rev, remote, (lo.PENDING, MOVED)
        except (ValueError, TransportRefused):
            return untaken   # the board may not hold this text: both stay where they are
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
    refused, stuck = _stuck(conn, transport, rev)   # a person's text goes into our record: judged like any other
    if refused and not stuck:
        return rev, remote, (lo.PENDING, refused)
    try:
        return rev, transport.read(rev.kind, rev.remote_id), None   # the same reply, against the card as it is now
    except (LinearError, OSError):
        return rev, remote, (lo.PENDING, "read_failed")


def edited_during_send(conn: sqlite3.Connection, rev: lo.Revision, remote: Optional[dict], raised: bool) -> bool:
    """The read-back of a sent card, not what Linear held before, has another title, description or priority than was
    sent: the next flush judges it."""
    found, mine = lo._guarded(remote), lo._guarded(rev.payload)
    if rev.kind != "card" or not remote or found is None or mine is None \
            or not set(remote.get("ack_changes") or ()) <= set(lo.GUARDED):
        return False
    theirs, ours, loose = _guards(conn, rev.key, found), _guards(conn, rev.key, mine), lo._loose(conn, rev)
    edited = any(theirs[f] != ours[f] for f in lo.GUARDED if f not in loose)
    if edited and not raised:
        _landed(conn, rev)
    return edited


def _same_texts(conn: sqlite3.Connection, rev: lo.Revision, remote: dict) -> bool:
    """The issue has the title and description of the card ``rev``, whatever our record on the issue says."""
    found, mine = lo._guarded(remote), lo._guarded(rev.payload)
    if found is None or mine is None:
        return False
    theirs = _guards(conn, rev.key, lo._text_values(found, rev.payload["state"]["body"], remote=True))
    ours = _guards(conn, rev.key, lo._text_values(mine))
    return all(theirs[f] == ours[f] for f in lo.TEXT_FIELDS)


def _only_record_differs(conn: sqlite3.Connection, rev: lo.Revision, remote: dict) -> bool:
    """Linear does not confirm the card ``rev``, but no text is left to settle with a person, nor anything else they
    changed: a hold would ask them for nothing. What is unsent waits for the send filter."""
    return not (remote.get("status_request") not in (None, lo.write_back(conn, rev.key))
                or lo._matches(remote, rev.payload, lo._loose(conn, rev))
                or edits(conn, rev, remote)) and _same_texts(conn, rev, remote)


def _both_changed(conn: sqlite3.Connection, rev: lo.Revision, remote: dict) -> bool:
    """A text of the card ``rev`` was changed on both sides, to different text."""
    found, mine = lo._guarded(remote), lo._guarded(rev.payload)
    if found is None or mine is None:
        return False
    theirs = _guards(conn, rev.key, lo._text_values(found, rev.payload["state"]["body"], remote=True))
    ours = _guards(conn, rev.key, lo._text_values(mine))
    person, agent = _sides(conn, rev.key, remote, theirs, ours)
    return any(f in person & agent and theirs[f] != ours[f] for f in lo.TEXT_FIELDS)


def take_corrected(conn: sqlite3.Connection, transport: Any) -> None:
    """At the end of a poll: a hold that is :data:`UNTAKEN` ends once the person corrected the text in Linear, or wrote there
    what the board has. It is taken into the card like any other edit of theirs, and the flush that follows sends the
    agent's. A text the board still cannot take or send changes nothing. One the agent changed too by now is a collision:
    that flush holds it as one and says so. One read for all such cards, none without one or below the caller's share of
    the quota. Caller holds the board sync lock."""
    from hermes_cli.kanban_linear_transport import LinearError, TransportRefused
    enr = cap.enrollment(conn) if getattr(transport, "person_edits", False) else None
    if enr is None:
        return
    rows = conn.execute(
        "SELECT c.key, s.remote_id FROM kanban_linear_out_conflict c JOIN kanban_linear_out_sent s ON s.kind = c.kind AND "
        "s.key = c.key WHERE c.kind = 'card' AND c.reason LIKE ? ORDER BY c.key", (f"person_edit % {UNTAKEN}",)).fetchall()
    size = transport.batch_size()
    revs = [lo.Revision("card", card, snap[0], rid, snap[1]) for card, rid in rows
            if (snap := lo._snapshot(conn, enr, "card", card)) is not None]
    try:
        for at in range(0, len(revs), size):
            if transport.quota_hold():
                return
            transport.prefetch(revs[at:at + size])
            for rev in revs[at:at + size]:
                rev, remote, stop = merge(conn, transport, rev, transport.read("card", rev.remote_id))
                if stop is None and remote and (
                        _same_texts(conn, rev, remote) or _both_changed(conn, rev, remote)
                        or not (edits(conn, rev, remote) or _stuck(conn, transport, rev)[1])):
                    _refused(conn, transport, rev.key, rev.payload["state"])   # raises while the secret stores cannot be read
                    with kb.write_txn(conn):
                        conn.execute("DELETE FROM kanban_linear_out_conflict WHERE kind = 'card' AND key = ?", (rev.key,))
    except (LinearError, TransportRefused, OSError):
        return   # still held: the next poll asks again
    finally:
        transport.end_batch()


def before_release(conn: sqlite3.Connection, transport: Any, card: str, stays: Optional[dict]) -> tuple[Optional[str], bool]:
    """``(the card's body, whole)`` before the transaction of a release, with the masks a send of it would make by now:
    :func:`_refuse_to_strand` judges the agent's text in the form it leaves in. Only the card's own texts get one: Linear
    holds the person's in full. ``whole``: ``stays``, the texts of the issue where the release lets them stand, has the
    card's description in full too. None is made of that one: with a mask of it here, Linear's would read as a person's
    edit. Nor does the mark of an older one stand for anything in it."""
    state = cap._state(conn, "card", card)
    if state is None or not getattr(transport, "person_edits", False):
        return (state or {}).get("body"), False
    whole = _in_full(conn, card, state, stays)
    if not whole:
        transport.refusal(lo.Revision("card", card, 0, "", lo._payload("card", card, state)))
    return state.get("body"), whole


def _in_full(conn: sqlite3.Connection, card: str, state: dict, found: Optional[dict]) -> bool:
    """``found``, read from Linear, has exactly the description of the card's ``state``, and no masked form of it is known."""
    if found is None:
        return False
    body = lo._text_values(state)["body"]
    return lo._text_values(found, state["body"], remote=True)["body"] == body == km.sent_form(conn, "card", card, "body", body)


def _refuse_to_strand(conn: sqlite3.Connection, transport: Any, card: str, local: dict, texts: dict,
                      agreed: Any = ()) -> None:
    """``linear-release`` would leave ``texts`` on the card, one of them unsent. Beside a text the send filter refuses that
    one can never leave, and without a hold no later edit in Linear is read: refused, still held. ``texts`` is ``local``
    itself for ``--stands agent``: refused only for a text that Linear has too. Not refused for the fields ``agreed``, that
    were held as a collision and are the same on both sides by now: the next flush holds the card for one that may not be
    sent as :data:`UNTAKEN`, which a correction in Linear ends."""
    from hermes_cli.kanban_linear_transport import TransportRefused
    try:
        refused = {f: v for f, v in _refused(conn, transport, card, {**local, **texts}).items() if f not in agreed}
    except TransportRefused as exc:
        raise lo.LinearOutRefused(RELEASE_REFUSED, f"refused: {card}'s texts cannot be judged ({exc.code}); nothing "
                                  "changed") from None
    if not refused or (texts is local and not any(there for _, there in refused.values())):
        return
    mine = [_NAMES[f] for f, (_, there) in refused.items() if texts[f] == local[f] and not there]
    both = " and ".join(_NAMES[f] for f in refused if texts[f] == local[f])
    if both and not mine:
        raise lo.LinearOutRefused(RELEASE_REFUSED, f"refused: this board may not send the {both} of {card}, the same here and "
                                  "in Linear, so the agent's unsent text could not leave beside it. Correct it in Linear, or "
                                  "change it here with 'hermes kanban edit': the next linear-sync then ends the hold. Nothing "
                                  "changed")
    if mine:
        raise lo.LinearOutRefused(RELEASE_REFUSED, f"refused: the board's own {' and '.join(mine)} of {card} may not be "
                                  "sent; change it with 'hermes kanban edit', then release again. Nothing changed")
    names = " and ".join(_NAMES[f] for f in refused)
    raise lo.LinearOutRefused(RELEASE_REFUSED, f"refused: this board may not send the {names} that {card} has in Linear, so "
                              f"the agent's unsent text could not leave beside it. Correct the {names} in Linear; if the card is "
                              "still held after the next linear-sync, release again. Or let the agent's text stand (--stands "
                              "agent). Nothing changed")


def _refuse_to_overwrite(card: str, seen: Optional[str], local: dict, texts: dict) -> None:
    """``linear-release`` would write ``texts`` over a description that an agent changed since the release judged ``seen``."""
    if seen != local.get("body") != texts["body"]:
        raise lo.LinearOutRefused("linear_conflict_unstable", f"refused: the description of {card} was changed on the board "
                                  "during this release. That change stands and the card is still held. Read it, then release "
                                  "again: with --stands person, Linear's description may replace it")


def release(conn: sqlite3.Connection, transport: Any, card: str, reason: str, found: dict, local: dict, baseline: dict,
            stands: str, seen: Optional[str]) -> tuple[dict, dict]:
    """``linear-release`` by field: ``(texts of the card, baseline)``. ``person`` takes Linear's text of a held field and
    of one a person changed; what only an agent changed stays. ``agent`` settles the held fields only, so what a person
    changed besides them is merged by the next flush. A read-back mismatch names no field: all of it is decided.
    Refused where it would strand the agent's text (:func:`_refuse_to_strand`): ``agent`` only where the card has the
    person's text already, so that nothing would be released. ``seen``: the card's description that Linear had in full
    before the transaction, else the one it has now (:func:`_refuse_to_overwrite`)."""
    if reason == "readback_mismatch":
        _refuse_to_overwrite(card, seen, local, found)
        return found, baseline
    held = set(reason.split()) & set(lo.GUARDED)
    if stands == "agent":
        if reason.endswith(f" {UNTAKEN}"):
            _refuse_to_strand(conn, transport, card, local, local)
        return found, {f: v for f, v in baseline.items() if f in held} if held else baseline
    rows = lo._rows(conn, card)
    texts = {f: found[f] if f in held or lo._guard(f, baseline[f]) not in rows.get(f, ()) else local[f]
             for f in lo.TEXT_FIELDS}
    _refuse_to_overwrite(card, seen, local, texts)
    if any(lo._guard(f, text) != lo._guard(f, baseline[f]) for f, text in lo._text_values(texts).items()):
        own = lo._text_values({f: local[f] for f in lo.TEXT_FIELDS})
        _refuse_to_strand(conn, transport, card, local, texts, () if reason.endswith(f" {UNTAKEN}") else
                          [f for f, text in own.items() if lo._guard(f, text) == lo._guard(f, baseline[f])])
    return texts, baseline


# --- a hold is said in Linear -----------------------------------------------------------------------------------------

def _hold_text(conn: sqlite3.Connection, transport: Any, card: str, rid: str, reason: str) -> str:
    fields = [f for f in lo.TEXT_FIELDS if f in reason.split()]
    untaken = reason.endswith(f" {UNTAKEN}")
    if untaken:
        what = (f"The kanban board cannot take the {' and the '.join(_NAMES[f] for f in fields)} of this issue as written "
                "here. Correct that here, and the hold ends at the board's next sync.")
    elif fields:
        what = (f"The {' and the '.join(_NAMES[f] for f in fields)} here in Linear and on the kanban board are not the same, "
                "and both sides were edited since they last were.")
    else:
        what = "The text of this issue is not the text the kanban board sent."
    state = cap._state(conn, "card", card)
    rev = lo.Revision("card", card, 0, rid, lo._payload("card", card, state))
    refused, stuck = _stuck(conn, transport, rev) if fields and state is not None else ("", [])
    if untaken and stuck:   # the board has that text too: there is no other to let stand
        other = "".join(f" --{f} ..." for f in stuck)
        ours = f"- write another one on the board, for its next sync to send: `hermes kanban edit {card}{other}`"
    else:
        ours = f"- use the board's text: `hermes kanban linear-release {card} --stands agent`"
    text = (f"On hold: {what} Nothing was overwritten: this issue keeps its text and the board keeps its own. Until the "
            f"hold is released, changes on the board to {card} do not reach this issue.\n\n"
            "To release it, run one of these on the board's host:\n\n"
            f"- keep the text in this issue{', once it is corrected' if untaken else ''}: `hermes kanban linear-release {card} --stands person`\n"
            f"{ours}")
    if not fields or state is None:
        return text
    if refused or transport.refusal(rev):   # the second judges a confirmed text as well
        return text   # the board's text may not leave the board
    texts = lo._text_values(lo._texts(transport._wired(rev).payload) or {})
    for f in fields:
        value = texts[f] or "(empty)"
        text += f"\n\nThe board's {_NAMES[f]}{'' if len(value) <= _SHOWN else f' (first {_SHOWN} characters)'}:\n\n{value[:_SHOWN]}"
    return text


def announce(conn: sqlite3.Connection, transport: Any) -> None:
    """At the end of a flush, on a ``person_edits`` board. Not by a caller without a share to leave (a claim's reserve
    is 0): its requests are the quota kept for claims, and the hold comments wait for linear-sync. A dry run has no share
    either, but it sends nothing and counts what linear-sync would: outside a batch only its ``_collect`` is a list."""
    if getattr(transport, "person_edits", False) and (transport.reserve or transport._collect is not None):
        with lo.board_sync_lock(conn):
            _say_holds(conn, transport)


def _say_holds(conn: sqlite3.Connection, transport: Any) -> None:
    """Each held card without its comment gets it: one for each hold, because a release deletes the hold's row. A
    comment that did not go out is tried again by the next flush, one that Linear refused only when its text changed.
    None goes out below the caller's share of the quota. Caller holds the board sync lock."""
    from hermes_cli.kanban_linear_transport import LinearError, TransportRefused
    rows = conn.execute(
        "SELECT c.key, c.reason, c.comment_handle, s.remote_id FROM kanban_linear_out_conflict c JOIN "
        "kanban_linear_out_sent s ON s.kind = c.kind AND s.key = c.key WHERE c.kind = 'card' ORDER BY c.key").fetchall()
    for card, reason, handle, rid in rows:
        if not reason.startswith(("person_edit", "readback_mismatch")) or (handle and not handle.startswith(_UNSAID)):
            continue   # not a collision, or said
        cid, _, refused = handle.removeprefix(_UNSAID).partition(":") if handle else (str(uuid.uuid4()), "", "")
        text = _hold_text(conn, transport, card, rid, reason)
        if refused == _digest(text):
            continue
        if transport.quota_hold():
            return

        def store(value: str, card: str = card) -> None:
            with kb.write_txn(conn):
                conn.execute("UPDATE kanban_linear_out_conflict SET comment_handle = ? WHERE kind = 'card' AND key = ?",
                             (value, card))
        if not handle:
            store(_UNSAID + cid)
        try:
            if transport.say(rid, cid, text):
                store(cid)
        except (LinearError, TransportRefused, lc.TeamPinViolation, lc.TokenRefused, lc.TokenPaced, OSError):
            if "commentCreate" in transport.refused:
                store(f"{_UNSAID}{cid}:{_digest(text)}")
            # else still unsaid: the next flush sends it under the same id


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
                 f"Withdrawn in Linear: comment {seen[cid][0]}") for cid in it.comment_changes.withdrawn
                if cid in seen and seen[cid][2] != "withdrawn"]   # each issue of the card may say so
    for cid, author, now, text in changed:
        try:
            note = li.RemoteComment(f"{cid}:{seen[cid][3] + 1}:{now}", author, text)
            report.comments.append((card, cid, li._add_comment(conn, enr, card, note)))
        except ValueError as exc:
            report.rejected.append((card, f"comment_refused:{type(exc).__name__}"))


def _confirmed_once(conn: sqlite3.Connection, key: str) -> bool:
    return conn.execute("SELECT 1 FROM kanban_linear_out_confirmed WHERE kind = 'comment' AND key = ?", (key,)).fetchone() is not None


def put_back(conn: sqlite3.Connection, card: str, ours: tuple) -> None:
    """Our confirmed comments that a person edited are unsent again, so the next flush writes their text back. Not over
    a text Linear refused to let go once (:func:`give_up`)."""
    if not ours or not lo.included(conn, card):
        return
    from hermes_cli import kanban_linear_checkpoint as cp
    refused = {(e.payload["comment_id"], e.payload["found"]) for e in kb.list_events(conn, card)
               if e.kind == REFUSED and e.payload}
    with kb.write_txn(conn):
        for key, found in ours:
            if (int(key), found) in refused or not _confirmed_once(conn, key) \
                    or conn.execute("SELECT 1 FROM kanban_capture_dirty WHERE kind = 'comment' AND key = ?", (key,)).fetchone():
                continue
            conn.execute("UPDATE kanban_capture_meta SET revision = revision + 1")
            conn.execute("INSERT INTO kanban_capture_dirty (kind, key, generation) SELECT 'comment', ?, revision "
                         "FROM kanban_capture_meta", (key,))
            conn.execute(_PUT_BACK_SCHEMA)
            conn.execute(f"INSERT OR REPLACE INTO {PUT_BACK} SELECT ?, revision FROM kanban_capture_meta", (key,))
            cp.forget(conn, "comment", [key])


def _issue_gone(transport: Any, rev: lo.Revision, trash: bool = False) -> bool:
    """The issue of comment ``rev``, or its card's own, is not in Linear (``trash``: or is in the trash). An issue that
    left the team is there. Inside a batch this asks nothing: :meth:`prefetch` has read both."""
    from hermes_cli.kanban_linear_transport import TransportRefused
    card = rev.payload["state"]["task_id"]
    try:
        issues = [transport._issue(iid) for iid in {transport._card_iid(card), transport._comment_home(card, rev.key)[1]}]
    except TransportRefused:
        return False
    return any(issue is None or (trash and issue.get("trashed")) for issue in issues)


def still_due(conn: sqlite3.Connection, transport: Any, batch: list, tally: dict) -> list:
    """``batch`` less our comments that only :func:`put_back` made unsent and whose issue is in the trash or gone: there is
    nothing to put back there, and Linear had confirmed them, so they count as confirmed again. An issue that comes back
    from the trash is read by the poll, which finds the person's text again. Their checkpoint receipts stay away, as in
    :func:`give_up`."""
    if not getattr(transport, "person_edits", False) or not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (PUT_BACK,)).fetchone():
        return batch
    due = []
    for card, rev in batch:
        if rev.kind == "comment" and conn.execute(f"SELECT 1 FROM {PUT_BACK} WHERE comment = ? AND generation = ?",
                                                  (rev.key, rev.generation)).fetchone() and _issue_gone(transport, rev, True):
            lo._confirm(conn, rev)
            tally[card][1] += 1
        else:
            due.append((card, rev))
    return due


def keep_overwritten(conn: sqlite3.Connection, rev: lo.Revision, found: str) -> None:
    """Before ``rev``, our comment, is written over a person's ``found``: their text goes into an event, once for each
    text of each put-back, also when an earlier try failed and they wrote something else since."""
    card = rev.payload["state"]["task_id"]
    event = {"comment_id": int(rev.key), "found": found, "generation": rev.generation}
    if not any(e.kind == "linear_comment_put_back" and e.payload == event for e in kb.list_events(conn, card)):
        with kb.write_txn(conn):
            kb._append_event(conn, card, "linear_comment_put_back", event)


def give_up(conn: sqlite3.Connection, transport: Any, sent: list, after: dict) -> None:
    """Of a batch ``sent`` and its read-back ``after``: where Linear refused to put our comment back, an event keeps what
    it holds and the comment counts as read back, so its card is not pending for good. Its checkpoint receipt stays
    away: Linear does not hold our text."""
    for i in getattr(transport, "put_back_refused", ()):
        rev, now = sent[i][1], after.get(i) or {}
        if "comment_edited" in now:
            with kb.write_txn(conn):
                kb._append_event(conn, rev.payload["state"]["task_id"], REFUSED,
                                 {"comment_id": int(rev.key), "found": now["comment_edited"]})
            after[i] = rev.payload


class PersonEdits:
    """Mixed into ``LinearTransport``: the reads and writes the above needs."""

    person_edits = False

    def _init_person(self: Any, on: bool) -> None:
        self.person_edits = on
        self.editors: dict = {}      # a card's remote id -> the person who last changed its issue, from this run's poll
        self._comment_on: dict = {}  # comment id -> the issue a scoped read found it on
        self._reread: Optional[dict] = None   # this batch's comments, read once more before the first is put back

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
        """``meta``: the record on issue ``n`` that indexes our comments there. ``rid``: the card's remote id when ``n`` is
        its own issue, '' for a further part: who changed that did not change the card."""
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
        gone = [cid for cid, (*_, last, _n) in _last_seen(self.conn, card).items() if cid not in there and last != "withdrawn"]
        return CommentChanges(tuple(self._not_elsewhere(card, gone)), tuple(ours))

    def _not_elsewhere(self: Any, card: str, missing: list) -> list:
        """Of people's comments that an issue of ``card`` does not list, those on none of its issues. The board does not know
        which part (kanban_linear_parts) a person wrote on, so a card with parts asks Linear for them by id."""
        from hermes_cli.kanban_linear_transport import PAGE, LinearError
        if not missing or pt.last_part(self.conn, card) == 1:
            return missing
        there: set = set()
        for at in range(0, len(missing), PAGE):
            ids = missing[at:at + PAGE]
            data, err, _ = self._request("CommentPlaces", _PLACES, {"comments": ids, "n": len(ids)})
            nodes = (data.get("comments") or {}).get("nodes")
            if err or not isinstance(nodes, list):
                raise LinearError("CommentPlaces: read failed")
            # An archived comment is gone, unless its issue is archived too: Linear does that to a done part by itself.
            there |= {c["id"] for c in nodes if not c.get("archivedAt") or (c.get("issue") or {}).get("archivedAt")}
        return [cid for cid in missing if cid not in there]

    def _comment_edited(self: Any, node: dict, key: str, cid: str, card: str, body: str) -> bool:
        """``node``, our comment, held exactly ``body`` once (its index entry is written on that proof alone)."""
        from hermes_cli.kanban_linear_transport import TransportRefused
        try:
            index = self._home_index(node["issue"], self._comment_home(card, key)[0])
        except TransportRefused:
            return False
        return self._entry_holds(index.get(key) if isinstance(index, dict) else None, cid, body)

    @staticmethod
    def _entry_holds(entry: Any, cid: str, body: str) -> bool:
        """The index ``entry`` is for comment ``cid`` with exactly ``body``, whatever author label it carries."""
        from hermes_cli.kanban_linear_transport import COMMENT_EXACT_V1, _comment_digest
        return isinstance(entry, dict) and (entry.get("id"), entry.get(COMMENT_EXACT_V1)) == (cid, _comment_digest(body))

    def _put_back_due(self: Any, entry: Any, cid: str, body: str) -> bool:
        node = self._comment(cid) if self._entry_holds(entry, cid, body) else None
        return node is not None and node.get("body") != body

    def recorded_body(self: Any, rev: lo.Revision) -> Optional[str]:
        """The description our record on the issue of card ``rev`` says we sent."""
        from hermes_cli.kanban_linear_transport import linear_id
        meta = self._card_record(self._issue(linear_id(rev.remote_id)) or {}, rev.key)
        return meta["card"]["body"] if meta else None

    def sent_as_it_is(self: Any, rev: lo.Revision) -> bool:
        """Our comment ``rev`` was on its issue once with exactly the body the board has now. False: not known, also
        when the issue has left the team."""
        from hermes_cli.kanban_linear_transport import TransportRefused, linear_id
        st = rev.payload["state"]
        body = self._comment_body(rev.key, st["body"])
        try:
            issue = self._issue(self._comment_home(st["task_id"], rev.key)[1])
        except TransportRefused:
            return False
        return issue is not None and self._comment_edited({"issue": issue}, rev.key, linear_id(rev.remote_id), st["task_id"], body)

    def _put_comment_back(self: Any, rev: lo.Revision, cid: str, iid: str, body: str) -> None:
        """Read once more, not from the batch's pre-read: what is overwritten is what goes into the event. One read for
        all of the batch, so a batch costs the same however many comments it puts back."""
        from hermes_cli.kanban_linear_transport import READ_BATCH, LinearError
        if self._reread is None:
            ids = sorted({cid, *((self._pre or {}).get("comment") or ())})
            data, err, _ = self._request("ReadBatch", READ_BATCH, {"issues": [], "comments": ids, "ni": 1, "nc": len(ids)})
            nodes = (data.get("comments") or {}).get("nodes")
            if err or not isinstance(nodes, list):
                raise LinearError("Comment: read failed")
            self._reread = {n["id"]: n for n in nodes if isinstance(n, dict) and "id" in n}
        node = self._reread.get(cid)
        if node is None:
            raise LinearError("Comment: read failed")
        self._verify_comment({**node, "body": body}, cid, iid, body)   # ours, on this card's issue, in the team
        if node.get("body") == body:
            return   # the person put it back
        keep_overwritten(self.conn, rev, node.get("body") or "")
        self._comment_on[cid] = iid
        self._mutate("CommentUpdate", {"id": cid, "input": {"body": body}})
