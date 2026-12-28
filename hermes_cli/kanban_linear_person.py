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

import contextlib
import hashlib
import sqlite3
import uuid
from dataclasses import dataclass, field, replace
from typing import Any, Optional

from hermes_cli import kanban_db as kb, kanban_db_capture as cap, kanban_linear_mask as km, kanban_linear_out as lo
from hermes_cli import kanban_close_on_main, kanban_linear_parts as pt, kanban_ruling_citation, linear_client as lc
from hermes_cli.kanban_linear_unarchive import ISSUE_ID_OPS

MOVED = "newer_write"                     # the card, or its issue, changed while a person's edit was being taken
DURING_SEND = "person_edit_during_send"   # the next flush merges it
REFUSED = "linear_comment_put_back_refused"   # the event of :func:`give_up`
# The last word of a hold's reason: only the person changed the text, and the board cannot take it, or not send it (judge).
UNTAKEN = "untaken"
RELEASE_REFUSED = "linear_release_strands"
MISMATCH = "readback_mismatch"            # a hold: Linear took the send and does not show it, and no text says why
# The capture generation at which :func:`put_back` made a comment unsent. While that is its newest one, nothing else did.
PUT_BACK = "kanban_linear_out_put_back"
_PUT_BACK_SCHEMA = f"CREATE TABLE IF NOT EXISTS {PUT_BACK} (comment TEXT PRIMARY KEY, generation INTEGER NOT NULL)"
_UNSAID = "unsaid:"                       # + the id of a hold's comment Linear has not confirmed (+ ":" + the digest of
                                          # the text it refused)
_SHOWN = 6000                             # characters of a board text shown in a hold's comment
_PLACES = ("query CommentPlaces($comments: [ID!], $n: Int!) { comments(first: $n, includeArchived: true, filter: { id: {"
           " in: $comments } }) { nodes { id archivedAt issue { id archivedAt } } } }")
_NAMES = {"title": "title", "body": "description", "priority": "priority"}   # as Linear calls them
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


def _held_words(reason: str) -> list:
    """The fields a hold's reason names, and its :data:`UNTAKEN`."""
    return [w for w in reason.split() if w in _ACK or w == UNTAKEN]


def _unseen(conn: sqlite3.Connection, card: str) -> set:
    """The fields our last send changed, by the record made before it. Linear took it and reads as before: a person's exact
    undo, or a read that lags. Nobody can tell."""
    conf, sent = _stored(conn, card)
    return {f for f in lo.GUARDED if sent[f] not in (None, conf[f])}


def _settled_by_hand(conn: sqlite3.Connection, card: str, reason: Optional[str] = None) -> set:
    """The fields ``card`` is held for (``reason``: else the recorded one) because both sides have their own value: only the
    same one on both, or a release, ends that. Not those of a hold that waits for the person alone, or for a status."""
    if reason is None:
        row = conn.execute("SELECT reason FROM kanban_linear_out_conflict WHERE kind = 'card' AND key = ?", (card,)).fetchone()
        reason = row[0] if row else ""
    if reason == MISMATCH:   # recorded while the board had no ``person_edits``
        return _unseen(conn, card)
    words = _held_words(reason) if reason.startswith("person_edit ") else []
    return set() if UNTAKEN in words or "status" in words else set(words)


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


@dataclass(frozen=True)
class Verdict:
    """:func:`judge`'s answer."""
    held: tuple = ()                            # the fields the card is held for, then UNTAKEN if only the person can end that
    take: dict = field(default_factory=dict)    # what only the person changed and the board can take, as it goes into the card
    both: tuple = ()                            # with that taken: the texts a send refuses that Linear has as they are here
    own: tuple = ()                             # and those that only the board has: no correction in Linear helps with them
    why: str = ""                               # why a card that is not held may not be sent


def judge(conn: sqlite3.Connection, transport: Any, rev: lo.Revision, remote: Optional[dict],
          barred: bool = False, doubt: Any = ()) -> Verdict:
    """THE test on a ``person_edits`` board: is the card ``rev`` held for its texts now, and for which. Every such hold is
    made, kept and ended on its answer: by a flush before (:func:`decide`) and after a send (:func:`after_send`), by the poll
    (:func:`inbound`, :func:`take_corrected`), and a release asks it for the state it would leave. ``remote``: what Linear
    holds; None: what it was last confirmed to hold. ``barred``: a rule of the board has just refused what the last answer let
    in. ``doubt``: fields of which nobody can say whose value Linear has. A status somebody moved has a hold of its own and is
    not looked at. The card's texts are judged as they are masked by now. Raises ``TransportRefused`` while the secret stores
    cannot be read: that says nothing about a text.

    A card is held for a field both sides changed, until both have the same (:func:`_settled_by_hand`), or (:data:`UNTAKEN`)
    for a text of the person's that the board cannot take, or cannot send beside one of the agent's that is still to go. With
    no such text left there is nothing to ask of them."""
    state, remote, found = rev.payload["state"], remote or {}, lo._guarded(remote) or {}
    changes, seen = tuple(remote.get("ack_changes") or ()), remote.get("ack_observed")
    if changes and (not seen or "status" in changes and not remote.get("status_request") and not _aligned(rev, remote)):
        return Verdict(changes)   # off our receipt: not all of the issue was read, or its status is and asks for nothing
    ours, theirs = _guards(conn, rev.key, lo._text_values(lo._guarded(rev.payload) or {})), _stored(conn, rev.key)[0]
    person, clash = set(), set()
    if found and None not in (theirs[f] for f in lo.TEXT_FIELDS):   # else there is no telling who changed what
        theirs = _guards(conn, rev.key, lo._text_values(found, state["body"], remote=True))
        person, agent = _sides(conn, rev.key, remote, theirs, ours)
        both = person & agent & set(lo.TEXT_FIELDS) | set(doubt) | _settled_by_hand(conn, rev.key)
        clash = {f for f in both if theirs[f] != ours[f]}
    unsent = {f for f in lo.TEXT_FIELDS if theirs[f] != ours[f]}
    take, bad = {f: found[f] for f in lo.GUARDED if f in person - clash and theirs[f] != ours[f]}, set()
    if take:
        take, bad = ({f: v for f, v in take.items() if f == "priority"}, take.keys() & unsent) if barred \
            else _takeable(conn, transport, rev, take, unsent - take.keys())
    if clash or bad:
        # A collision first, on its own: it ends otherwise than a text only the person can correct, which is held next.
        return Verdict(tuple(f for f in lo.GUARDED if f in clash) or (*(f for f in lo.GUARDED if f in bad), UNTAKEN), take)
    unsent -= take.keys()
    refused = _refused(conn, transport, rev.key, {**state, **take})
    both, own = (tuple(f for f in refused if (f in unsent) is mine) for mine in (False, True))
    stops = own or (both if transport.large else ())   # there our record on the issue carries every text again
    return Verdict((*both, UNTAKEN) if both and unsent and not own else (), take, both, own,
                   refused[stops[0]] if stops else "")


def _aligned(rev: lo.Revision, remote: dict) -> bool:
    """The issue left the status on our split receipt for the one the card has: that is settled."""
    seen = remote.get("ack_observed")
    return bool(seen) and "status" in remote["ack_changes"] and seen[2] == str(rev.payload["state"]["status"]).capitalize()


def _takeable(conn: sqlite3.Connection, transport: Any, rev: lo.Revision, take: dict, beside: set) -> tuple[dict, set]:
    """``(take as the card gets it, {})``, or ``(its priority, the texts at fault)`` when the board cannot take one of them: a
    mark was changed, so what it hid cannot be put back; or the send filter refuses it, and once taken it would keep the
    agent's texts ``beside`` it from ever leaving (not when one of those is refused itself: then that is what stops the card).
    On an issue a person created none is taken that the filter refuses: our record there carries the texts."""
    state = rev.payload["state"]
    got = None if lo.origin_in_linear(take.get("body"), state["body"]) else km.imported(conn, rev.key, take, state["body"])
    priority = {f: v for f, v in take.items() if f == "priority"}
    if got is None:
        return priority, {"body"}
    native = transport._native_issue(rev.key) is not None
    refused = _refused(conn, transport, rev.key, {**state, **got}).keys() if beside or native else set()
    bad = got.keys() & refused if native or not beside & refused else set()
    return (priority, bad) if bad else (got, bad)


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
    """A split receipt, if there is one, takes what Linear holds now for ``fields`` only; another field a person changed
    still shows."""
    for field in fields if remote.get("ack_issue") else ():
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
        if rev.kind == "card":
            from hermes_cli.kanban_linear_transport import TransportRefused
            try:
                rev, remote, verdict = merge(conn, transport, rev, remote)
            except TransportRefused as exc:
                return rev, remote, (lo.PENDING, exc.code)
            return rev, remote, lo._before_send(conn, rev, remote, comments, verdict)
    return rev, remote, lo._before_send(conn, rev, remote, comments)


def _refused(conn: sqlite3.Connection, transport: Any, card: str, state: dict) -> dict:
    """``{field: why}`` of the texts in ``state`` a send of ``card`` refuses, as they are masked by now. Read only."""
    return {f: f"card {card}: {code}:{f}" for f, code, _ in transport.refused_texts("card", card, state, True)}


def _last_known(conn: sqlite3.Connection, transport: Any, rev: lo.Revision) -> Verdict:
    """:func:`judge` with nothing read; it says nothing while the texts cannot be judged."""
    from hermes_cli.kanban_linear_transport import TransportRefused
    try:
        return judge(conn, transport, rev, None)
    except TransportRefused:
        return Verdict()


def refused_card(conn: sqlite3.Connection, transport: Any, rev: lo.Revision, why: str) -> tuple[str, Any]:
    """The answer of ``lo._next`` for a card the send filter refuses: it stops there, with nothing read. On a
    ``person_edits`` board one that may be in Linear is read, since only that says whose the refused text is: :func:`decide`
    takes what the person corrected, or holds the card, and never lets it be sent as it is."""
    if getattr(transport, "person_edits", False) and lo._rows(conn, rev.key):
        return "send", rev
    return "stop", (lo.PENDING, why)


def _seen(conn: sqlite3.Connection, card: str, remote: Optional[dict], body: Optional[str]) -> Any:
    """What the read ``remote`` found in Linear, to compare two reads by. ``body``: the card's own at that read. Over a split
    receipt the read names it as it is; the description it shows depends on what the receipt says by then."""
    if remote and remote.get("ack_issue"):
        return remote["ack_observed"]
    found = lo._guarded(remote)
    return found and _guards(conn, card, lo._text_values(found, body, remote=True))


def _revision(conn: sqlite3.Connection, card: str, rid: str) -> Optional[lo.Revision]:
    """``card`` as it is now, also with nothing unsent."""
    enr, state = cap.enrollment(conn), cap._state(conn, "card", card)
    if enr is None or state is None:
        return None
    generation, payload = lo._snapshot(conn, enr, "card", card) or (0, lo._payload("card", card, state))
    return lo.Revision("card", card, generation, rid, payload)


def merge(conn: sqlite3.Connection, transport: Any, rev: lo.Revision, remote: Optional[dict]) -> tuple:
    """``(revision, pre-read, verdict)``: what :func:`judge` says of the card ``rev``, once what it lets in of the person's is
    in the card and what both sides now agree on is the confirmed baseline. A field that is held stays as it is on both sides.
    ``TransportRefused``: not to be told now."""
    from hermes_cli.kanban_linear_transport import LinearError, TransportRefused
    found = lo._guarded(remote)
    if remote is None or found is None or lo._matches(remote, rev.payload):
        return rev, remote, Verdict(why=lo._refusal(conn, transport, rev))
    state = rev.payload["state"]
    live = lo._text_values(found, state["body"], remote=True)
    doubt = () if _adopt_first_send(conn, transport, rev, remote, live["body"]) else ("body",)
    if remote.get("ack_issue") and not remote["ack_observed"]:   # a split receipt, and not all of what it is for was read
        return rev, remote, replace(judge(conn, transport, rev, remote), why=lo._refusal(conn, transport, rev))
    with kb.write_txn(conn):   # no edit, whoever wrote it: Linear has it in full, so no mask is made of it below
        same = {f: live[f] for f, text in lo._text_values(lo._texts(rev.payload) or {}).items() if text == live[f]}
        lo._set_texts(conn, rev.key, same, "hash")
        km.in_full(conn, rev.key, same.get("body"))
    why = lo._refusal(conn, transport, rev)   # makes the masks the card's own texts leave in
    editor = getattr(transport, "editors", {}).get(rev.remote_id, "unknown")
    for barred in (False, True):   # the second time a rule of the board has refused a text: the priority on its own
        verdict = judge(conn, transport, rev, remote, barred, doubt)
        try:
            if verdict.take and not _take(conn, rev.key, state, verdict.take, editor):
                raise TransportRefused(MOVED)
            break
        except ValueError:
            verdict = replace(verdict, take={})
    theirs, ours = _guards(conn, rev.key, live), _guards(conn, rev.key, lo._text_values(lo._guarded(rev.payload) or {}))
    person, agent = _sides(conn, rev.key, remote, theirs, ours)
    settled = {f for f in person if f in verdict.take or theirs[f] == ours[f]}
    settled |= {"status"} if _aligned(rev, remote) else set()
    if settled:
        take = verdict.take
        live = {**live, **lo._text_values(take, state["body"], remote=True)}
        with kb.write_txn(conn):
            lo._set_texts(conn, rev.key, {f: live[f] for f in lo.GUARDED if f in settled or (
                f in lo.TEXT_FIELDS and f not in person)}, "hash")
            settle_ack(conn, remote, settled)
            if "priority" in take and "priority" in agent:
                kb._append_event(conn, rev.key, "linear_priority_kept",
                                 {"person": take["priority"], "agent": state["priority"]})
        now, first = _revision(conn, rev.key, rev.remote_id), remote
        if now is None:
            raise TransportRefused(MOVED)
        rev = now
        try:
            remote = transport.read(rev.kind, rev.remote_id)   # in a batch the same reply, against the card as it is now
        except (LinearError, OSError):
            raise TransportRefused("read_failed") from None
        if _seen(conn, rev.key, first, state["body"]) != _seen(conn, rev.key, remote, rev.payload["state"]["body"]):
            raise TransportRefused(MOVED)   # the verdict is of the first read: a newer edit is judged by the next flush
        why = lo._refusal(conn, transport, rev)   # a person's text goes into our record: judged like any other
    return rev, remote, replace(verdict, why=verdict.why or why)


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


def after_send(conn: sqlite3.Connection, transport: Any, rev: lo.Revision, before: Optional[dict], remote: dict,
               raised: bool) -> tuple[str, str]:
    """``lo._after_send`` for a card of a ``person_edits`` board whose read-back is not what was sent."""
    from hermes_cli.kanban_linear_transport import TransportRefused
    if remote != before and edited_during_send(conn, rev, remote, raised):
        return lo.PENDING, DURING_SEND
    try:   # equal: nothing was sent, or Linear took it and does not show it
        verdict = judge(conn, transport, rev, remote, doubt=() if raised else _unseen(conn, rev.key))
    except TransportRefused as exc:
        return lo.PENDING, exc.code
    if verdict.held:
        _keep_hold(conn, rev, remote, verdict.held)
        return lo.CONFLICT, "person_edit"
    if raised:
        return lo.PENDING, "send_uncertain"
    _landed(conn, rev)   # the texts are the same on both sides: what is not as sent is something else of the issue
    lo._hold(conn, rev, remote, MISMATCH, None)
    return lo.CONFLICT, MISMATCH


def _keep_hold(conn: sqlite3.Connection, rev: lo.Revision, remote: dict, held: tuple) -> None:
    """The card is held for ``held``. A hold for the same fields stays as it is, and so does its comment in Linear."""
    row = conn.execute("SELECT reason FROM kanban_linear_out_conflict WHERE kind = 'card' AND key = ?", (rev.key,)).fetchone()
    if row is None or _held_words(row[0]) != list(held):
        lo._hold(conn, rev, remote, lo._hold_reason(rev, remote, list(held)), None)


def inbound(conn: sqlite3.Connection, transport: Any, it: Any, barred: bool = False) -> Optional[dict]:
    """The poll has an edit ``it`` of a card with nothing unsent, and cannot take it as it is (``barred``: a rule of the board
    refused it). None: :func:`judge` holds the card. Else what of the edit goes into the card."""
    state = cap._state(conn, "card", it.task_id) or {}
    given = {f: v for f, v in (("title", it.title), ("body", it.description), ("priority", it.priority)) if v is not None}
    rev, remote = (lo.Revision("card", it.task_id, 0, "", lo._payload("card", it.task_id, values))
                   for values in (state, {**state, **given}))
    verdict = judge(conn, transport, rev, remote.payload, barred)
    if verdict.held:
        _keep_hold(conn, rev, remote.payload, verdict.held)
        return None
    return verdict.take


def take_corrected(conn: sqlite3.Connection, transport: Any) -> None:
    """At the end of a poll: each card held for its texts is judged again (:func:`merge`), so what the person corrected in
    Linear goes into the card, and the hold ends when :func:`judge` says no. A hold for other fields takes its place and is
    said anew; the hold for a status the person set meanwhile goes before a new collision. One read for all such cards, none
    without one or below the caller's share of the quota. Caller holds the board sync lock."""
    from hermes_cli.kanban_linear_transport import LinearError, TransportRefused
    if not getattr(transport, "person_edits", False):
        return
    rows = conn.execute(
        "SELECT c.key, s.remote_id FROM kanban_linear_out_conflict c JOIN kanban_linear_out_sent s ON s.kind = c.kind "
        "AND s.key = c.key WHERE c.kind = 'card' AND instr(c.reason, 'status_request ') != 1 ORDER BY c.key").fetchall()
    size = transport.batch_size()
    cards = [rev for card, rid in rows if lo.included(conn, card) and (rev := _revision(conn, card, rid)) is not None]
    try:
        for at in range(0, len(cards), size):
            if transport.quota_hold():
                return
            transport.prefetch(cards[at:at + size])
            for rev in cards[at:at + size]:
                remote = transport.read("card", rev.remote_id)
                if remote is not None:   # else nothing of the issue is seen, which says nothing of its texts
                    _judge_again(conn, transport, rev, remote)
    except (LinearError, TransportRefused, OSError):
        return   # still held: the next poll asks again
    finally:
        transport.end_batch()


def _judge_again(conn: sqlite3.Connection, transport: Any, rev: lo.Revision, remote: dict) -> None:
    """One card of :func:`take_corrected`. A new collision beside a move waits for the move, as in ``lo._before_send``: there is
    no release while the status is asked about. One that is on record stays: it says what only a release may settle. A
    :data:`MISMATCH` stays too, until the issue reads as the card or the card is another one than was sent."""
    reason, sent = conn.execute("SELECT reason, generation FROM kanban_linear_out_conflict WHERE kind = 'card' AND key = ?",
                                (rev.key,)).fetchone()
    rev, remote, verdict = merge(conn, transport, rev, remote)
    moved = remote.get("status_request") not in (None, lo.write_back(conn, rev.key))
    if verdict.held and (UNTAKEN in verdict.held or not moved or _settled_by_hand(conn, rev.key)):
        _keep_hold(conn, rev, remote, verdict.held)
    elif moved or reason != MISMATCH or rev.generation > sent or lo._matches(remote, rev.payload, lo._loose(conn, rev)):
        with lo._txn(conn):
            conn.execute("DELETE FROM kanban_linear_out_conflict WHERE kind = 'card' AND key = ?", (rev.key,))
            if moved:   # the poll could not record it over the hold that ends here
                lo.status_request(conn, rev.key, rev.payload["state"]["status"], remote["status_request"])


def before_release(conn: sqlite3.Connection, transport: Any, card: str, stays: Optional[dict]) -> tuple[Optional[str], bool]:
    """``(the card's body, whole)`` before the transaction of a release, with the masks a send of it would make by now:
    :func:`refuse_to_strand` judges the agent's text in the form it leaves in. Only the card's own texts get one: Linear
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
    """``found``, read from Linear, has exactly the description of the card's ``state``, and no masked form of it is known.
    Never one with a mark in it, also an edited one: an agent may have copied what Linear shows, and what the mark hides is
    still to come back."""
    if found is None:
        return False
    body = lo._text_values(state)["body"]
    return not km.marked(body or "") and km.sent_form(conn, "card", card, "body", body) == body \
        == lo._text_values(found, state["body"], remote=True)["body"]


def refuse_to_strand(conn: sqlite3.Connection, transport: Any, card: str, reason: str, was: dict, stands: str) -> None:
    """At the end of the transaction of a release of the card held for ``reason``, whose state before it ``was``: refused, so
    that all of it is undone, when :func:`judge` would keep the card here for a text this release puts on it, or for the one it
    was held for. Then the agent's unsent text could not leave beside it. A ``person`` release is refused also for a text of
    the board's own. Not refused: a collision both sides settled on one text by now; what then holds the card is
    :data:`UNTAKEN`, which a correction in Linear ends."""
    from hermes_cli.kanban_linear_transport import TransportRefused
    if not getattr(transport, "person_edits", False):
        return
    now = cap._state(conn, "card", card) or {}
    title, body = (now[f] if now[f] != was[f] else None for f in lo.TEXT_FIELDS)
    try:   # the rules of ``kb.edit_task``, for what this release puts on the card
        kanban_ruling_citation.validate_fields(conn, [("title", title), ("body", body)])
        kanban_close_on_main.check_body(body, "edit")
    except ValueError as exc:
        raise lo.LinearOutRefused(RELEASE_REFUSED, f"refused: this board does not take the text {card} has in Linear "
                                  f"({exc}). Correct it there, or let the agent's text stand. Nothing changed") from None
    try:
        verdict = judge(conn, transport, lo.Revision("card", card, 0, "", lo._payload("card", card, now)), None)
    except TransportRefused as exc:
        raise lo.LinearOutRefused(RELEASE_REFUSED, f"refused: {card}'s texts cannot be judged ({exc.code}); nothing "
                                  "changed") from None
    # an agent release of a text that both sides have would let nothing stand
    same = reason.endswith(f" {UNTAKEN}") and (verdict.both if stands == "agent" else verdict.held)
    if own := [_NAMES[f] for f in verdict.own if same or stands == "person"]:
        raise lo.LinearOutRefused(RELEASE_REFUSED, f"refused: the board's own {' and '.join(own)} of {card} may not be "
                                  "sent; change it with 'hermes kanban edit', then release again. Nothing changed")
    put, names = [f for f in verdict.both if now[f] != was[f]], " and ".join(_NAMES[f] for f in verdict.both)
    if verdict.held and put:
        raise lo.LinearOutRefused(RELEASE_REFUSED, f"refused: this board may not send the {names} that {card} has in "
                                  "Linear, so the agent's unsent text could not leave beside it. Correct the "
                                  f"{names} in Linear; if the card is still held after the next linear-sync, release "
                                  "again. Or let the agent's text stand (--stands agent). Nothing changed")
    if same:
        raise lo.LinearOutRefused(RELEASE_REFUSED, f"refused: this board may not send the {names} of {card}, the same here "
                                  "and in Linear, so the agent's unsent text could not leave beside it. Correct it in Linear, or "
                                  "change it here with 'hermes kanban edit': the next linear-sync then ends the hold. Nothing "
                                  "changed")


def _refuse_to_overwrite(card: str, seen: Optional[str], local: dict, texts: dict) -> None:
    """``linear-release`` would write ``texts`` over a description that an agent changed since the release judged ``seen``."""
    if seen != local.get("body") != texts["body"]:
        raise lo.LinearOutRefused("linear_conflict_unstable", f"refused: the description of {card} was changed on the board "
                                  "during this release. That change stands and the card is still held. Read it, then release "
                                  "again: with --stands person, Linear's description may replace it")


def release(conn: sqlite3.Connection, transport: Any, card: str, reason: str, remote: dict, found: dict, local: dict,
            baseline: dict, stands: str, seen: Optional[str]) -> tuple[dict, dict]:
    """``linear-release`` by field: ``(texts of the card, baseline)``. It decides the fields the hold names. Of the others
    ``person`` takes Linear's text where only a person changed it, and keeps the board's where only the board did. What both
    changed since the hold was made, and after an ``agent`` release all that a person changed besides, is left as it is on both
    sides for the next flush to judge. ``remote``: the read ``found`` and ``baseline`` were made from. ``seen``: the card's
    description that Linear had in full before the transaction, else the one it has now (:func:`_refuse_to_overwrite`)."""
    held = _settled_by_hand(conn, card, reason) | set(_held_words(reason)) & set(lo.GUARDED)
    if reason in (km.CHANGED, lo.ORIGIN_LINE):   # recorded while the board had no ``person_edits``
        held = {"body"}
    if reason == "native_text_rejected":   # so was this one, and it does not say which
        from hermes_cli.kanban_linear_transport import TransportRefused
        with contextlib.suppress(TransportRefused):   # then :func:`refuse_to_strand` refuses the release
            held = set(_refused(conn, transport, card, {**local, **found}))
    if stands == "agent":
        return found, {f: v for f, v in baseline.items() if f in held}
    theirs = _guards(conn, card, lo._text_values(lo._guarded(remote) or {}, local.get("body"), remote=True))
    ours = _guards(conn, card, lo._text_values({f: local.get(f) for f in lo.GUARDED}))
    person, agent = _sides(conn, card, remote, theirs, ours)
    left = {f for f in lo.GUARDED if f in person & agent - held and theirs[f] != ours[f]}
    texts = {f: found[f] if f in held | person - left else local[f] for f in lo.TEXT_FIELDS}
    _refuse_to_overwrite(card, seen, local, found if "body" in left else texts)
    return texts, {f: v for f, v in baseline.items() if f not in left}


# --- a hold is said in Linear -----------------------------------------------------------------------------------------

def _hold_text(conn: sqlite3.Connection, transport: Any, card: str, rid: str, reason: str) -> str:
    fields = [f for f in lo.GUARDED if f in reason.split()]
    untaken = reason.endswith(f" {UNTAKEN}")
    if untaken:
        what = (f"The kanban board cannot take the {' and the '.join(_NAMES[f] for f in fields)} of this issue as written "
                "here. Correct that here, and the hold ends at the board's next sync.")
    elif fields:
        what = (f"The {' and the '.join(_NAMES[f] for f in fields)} here in Linear and on the kanban board are not the same, "
                "and both sides were edited since they last were.")
    else:
        what = "This issue does not show what the kanban board sent. The board sends it again when the card changes."
    state = cap._state(conn, "card", card)
    rev = lo.Revision("card", card, 0, rid, lo._payload("card", card, state))
    refused = lo._refusal(conn, transport, rev) if fields and state is not None else ""
    known = _last_known(conn, transport, rev) if untaken and refused else Verdict()
    if known.both and not known.own:   # the board has that text too: there is no other to let stand
        other = "".join(f" --{f} ..." for f in known.both)
        ours = f"- write another one on the board, for its next sync to send: `hermes kanban edit {card}{other}`"
    else:
        ours = f"- use the board's text: `hermes kanban linear-release {card} --stands agent`"
    text = (f"On hold: {what} Nothing was overwritten: this issue keeps its text and the board keeps its own."
            f"{f' Until the hold is released, changes on the board to {card} do not reach this issue.' if fields else ''}\n\n"
            "To release it, run one of these on the board's host:\n\n"
            f"- keep the text in this issue{', once it is corrected' if untaken else ''}: `hermes kanban linear-release {card} --stands person`\n"
            f"{ours}")
    if not fields or state is None:
        return text
    if refused or transport.refusal(rev):   # the second judges a confirmed text as well
        return text   # the board's text may not leave the board
    texts = lo._text_values(lo._texts(transport._wired(rev).payload) or {})
    for f in (f for f in lo.TEXT_FIELDS if f in fields):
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
