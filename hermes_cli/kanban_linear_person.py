"""What a person does in Linear to a card this board also writes (t_5ec46d74). The title and the description only on a board
whose owner set ``kanban.linear.boards.<slug>.person_edits: true``, comments only with ``person_comments: true`` as well;
without the first only :func:`edits`, the collision check, runs.

* **One rule for the title and one for the description**, each on its own (:func:`judge`). Only the person changed it: it
  goes into the card (:func:`merge`), or is held when the board cannot take it (:data:`UNTAKEN`) until they correct it in
  Linear (:func:`take_corrected`). Both changed it: held, until both have the same or a release (:func:`release`).
* **Priority is not part of this.** It goes as on a board without the switch: the poll imports it, :func:`edits`' test holds a
  collision, and such a hold (:func:`_plain`) ends by a release alone. It waits while a text is held, whose hold names it only
  when both changed it. A release decides what its hold names: the rest is judged, or imported, as with no hold. Only here
  a release also decides a priority that was sent and never confirmed, whatever Linear shows of it.
* **A hold is said in Linear**, in one comment on the issue (:func:`announce`), and its end in another one (:func:`_end_hold`).
  Its id is stored before the send, so a lost reply is sent again under the same id and there is never a second one.
* **Comments** (``person_comments``). A person's edit or deletion of their own comment becomes a note on the card (:func:`note_changes`). Our
  comment that a person edited gets its text back (:func:`put_back`, then the ordinary flush). A deleted comment of ours
  is not looked for here (t_45676716).
* **Proven first** (t_003374ba). A person who deletes the mark of a masked text would delete the hidden rest from the card.
  So the first ``linear-sync`` with the switch on reads the whole team for a mark (:func:`prove`), once for each enrollment.
  Until that is on record nothing else is bound or claimed (:func:`refusal`).
* **Not with an issue a person created** (t_f96b8f73). A board with a card of one is refused by the same function.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import sqlite3
import time
import uuid
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Iterable, Optional

from hermes_cli import kanban_db as kb, kanban_db_capture as cap, kanban_linear_mask as km, kanban_linear_out as lo
from hermes_cli import kanban_close_on_main, kanban_linear_parts as pt, kanban_ruling_citation, kanban_studio_pin
from hermes_cli import kanban_backend_setting as settings, kanban_linear_secret_release as sr
from hermes_cli import kanban_comment_archive as ca, linear_client as lc
from hermes_cli.kanban_linear_unarchive import ISSUE_ID_OPS

MOVED = "newer_write"                     # the card, or its issue, changed while a person's edit was being taken
DURING_SEND = "person_edit_during_send"   # the next flush merges it
BEHIND = "linear_read_behind"             # the read is from before our own last write of the issue
REFUSED = "linear_comment_put_back_refused"   # the event of :func:`give_up`
# The last word of a hold's reason: only the person changed the text, and the board cannot take it (judge).
UNTAKEN = "untaken"
RELEASE_REFUSED = "linear_release_refused_text"
REFUSE_SSH_ROOT = "linear_ssh_root"   # Linear's text needs root over ssh and the card does not say so
LOST_RECORD = "linear_release_record_lost"   # only the board's side may be released: :func:`release_unrecorded`
LOST_PERSON_EDITS = "linear_release_record_lost_person_edits"
MISMATCH = "readback_mismatch"            # a hold: Linear took the send and does not show it, and no text says why
# The capture generation at which :func:`put_back` made a comment unsent. While that is its newest one, nothing else did.
PUT_BACK = "kanban_linear_out_put_back"
_PUT_BACK_SCHEMA = f"CREATE TABLE IF NOT EXISTS {PUT_BACK} (comment TEXT PRIMARY KEY, generation INTEGER NOT NULL)"
_UNSAID = "unsaid:"                       # + the id of a hold's comment Linear has not confirmed (+ ":" + the digest of
                                          # the text it refused)
_SHOWN = 6000                             # characters of a board text shown in a hold's comment
_PLACES = ("query CommentPlaces($comments: [ID!], $n: Int!) { comments(first: $n, includeArchived: true, filter: { id: {"
           " in: $comments } }) { nodes { id archivedAt issue { id archivedAt } } } }")
_EDITORS = ("query IssueEditors($id: String!) { issue(id: $id) { id team { id } history(first: 50) { nodes { createdAt"
            " actor { id } toTitle updatedDescription toPriority } } } }")
_NAMES = {"title": "title", "body": "description", "priority": "priority"}   # as Linear calls them
_LEVELS = ("No priority", "Urgent", "High", "Medium", "Low")   # and its priorities
# The comment that says that a hold ended, until it is in Linear. Its text has field names and nothing of the card.
ENDED = "kanban_linear_out_hold_end"
_ENDED_SCHEMA = f"CREATE TABLE IF NOT EXISTS {ENDED} (comment TEXT PRIMARY KEY, card TEXT NOT NULL, text TEXT NOT NULL)"
PROOF = "kanban_linear_out_person_proof"  # the enrollments for which :func:`prove` found no mark
UNPROVEN = "person_edits_unproven"
CLAIM_UNPROVEN = f"linear_{UNPROVEN}"     # every refusal of the claim door begins with ``linear_``
NATIVE = "person_edits_native"            # + ":" + a card that was taken in from a person's issue


@dataclass(frozen=True)
class CommentChanges:
    """What a read of an issue shows of its known comments."""
    withdrawn: tuple = ()   # Linear ids of people's comments that are gone
    ours: tuple = ()        # (local id, what Linear holds) of comments of ours that no longer hold what we sent

    def __bool__(self) -> bool:
        return bool(self.withdrawn or self.ours)


# --- the boards that cannot have it, and the proof that this one never had a mask ----------------------------------------

def refusal(conn: sqlite3.Connection, entry: dict) -> str:
    """Why the board with the settings ``entry`` may not be synced or claimed from yet, led by :data:`NATIVE` or
    :data:`UNPROVEN`, '' when it may: it has no ``person_edits``, or no card of a person's issue, :func:`prove` found no mark
    for this enrollment and no mask was made here since. Local only."""
    if not entry.get(settings.PERSON_EDITS_KEY):
        return ""
    if sr._has(conn, "linear_intake_receipts") and sr._has(conn, "kanban_linear_out_sent") and (native := conn.execute(
            "SELECT r.task_id FROM linear_intake_receipts r JOIN kanban_linear_out_sent s ON s.kind = 'card' "
            "AND s.key = r.task_id AND s.remote_id = r.issue_id WHERE r.purged_at IS NULL ORDER BY r.task_id").fetchone()):
        return (f"{NATIVE}:{native[0]}: a person created the issue of this card in Linear, and a board with such a card cannot "
                f"have {settings.PERSON_EDITS_KEY}. Remove {settings.PERSON_EDITS_KEY} from its entry")
    if sr._has(conn, km.TABLE):
        return (f"{UNPROVEN}: this board has had masked texts (table {km.TABLE}), and a person who deletes a mark in Linear "
                f"would delete what it hides here. Remove {settings.PERSON_EDITS_KEY} from its entry")
    enr = cap.enrollment(conn)
    if enr and sr._has(conn, PROOF) and conn.execute(
            f"SELECT 1 FROM {PROOF} WHERE enrollment_id = ?", (enr.enrollment_id,)).fetchone():
        return ""
    return (f"{UNPROVEN}: no linear-sync has read the team yet for a mark of a masked text. Run linear-sync, or remove "
            f"{settings.PERSON_EDITS_KEY} from the board's entry")


def bound(conn: Optional[sqlite3.Connection], entry: dict, proves: bool, make: Callable[[], Any]) -> Any:
    """The transport ``make`` gives for the board with the settings ``entry``. While that has a :func:`refusal` there is one
    for ``linear-sync`` alone (``proves``), and only once :func:`prove` has read the team; before a request for any other
    caller, and for every caller on a board that has had masked texts or has a card of a person's issue."""
    from hermes_cli.kanban_linear_transport import TransportRefused
    if conn is None or not (why := refusal(conn, entry)):
        return make()
    if not proves or why.startswith(NATIVE) or sr._has(conn, km.TABLE):
        raise TransportRefused(why)
    transport = make()
    prove(transport)
    return transport


def refuse_claim(conn: sqlite3.Connection, entry: dict) -> None:
    """:func:`refusal` as the claim door and an inline verb say it."""
    if why := refusal(conn, entry):
        code, _, why = why.partition(":")
        raise lo.LinearOutRefused(f"linear_{code}", f"refused (linear_{code}): {why.strip()}")


def prove(transport: Any) -> None:
    """Read every issue of the team once, archived ones too, for our mark: in its title, its description, and our record on
    it, which still has the mark when a person deleted it from the text. ``TransportRefused`` names the issues that have one;
    else :func:`keep_proof` stores that there is none. A mark that was removed and whose record was written again since
    cannot be seen."""
    from hermes_cli.kanban_linear_request import QuotaPaced
    from hermes_cli.kanban_linear_transport import URL_ROOT, LinearError, TransportRefused
    read, marked = 0, []
    try:
        for issue in transport.recovery_issues():
            read += 1
            records = [a.get("metadata") for a in transport.recovery_children(issue, "attachments")
                       if str(a.get("url")).startswith(URL_ROOT)]
            places = {"title": issue["title"], "description": issue["description"], "our record": records}
            if found := [name for name, value in places.items() if km.MARK in json.dumps(value)]:
                marked.append(f"{issue['id']} ({', '.join(found)})")
    except QuotaPaced:   # it says until when
        raise
    except (LinearError, TransportRefused) as exc:
        raise type(exc)(f"{UNPROVEN}: {exc}") from exc
    if marked:
        raise TransportRefused(f"{UNPROVEN}: {len(marked)} issue(s) of the team have the mark of a masked text: "
                               f"{lo.first_ids(marked)}. A person who deletes a mark would delete what it hides on the board. "
                               f"Remove {settings.PERSON_EDITS_KEY} from the board's entry")
    transport.proved = read


def keep_proof(conn: sqlite3.Connection, transport: Any) -> None:
    """Store what :func:`prove` found in this run, if it read the team, with the enrollment the board has now."""
    enr = cap.enrollment(conn)
    if transport.proved is not None and enr is not None:
        with kb.write_txn(conn):
            conn.execute(f"CREATE TABLE IF NOT EXISTS {PROOF} (enrollment_id TEXT PRIMARY KEY, "
                         "issues INTEGER NOT NULL, read_at INTEGER NOT NULL)")
            conn.execute(f"INSERT OR REPLACE INTO {PROOF} VALUES (?, ?, ?)",
                         (enr.enrollment_id, transport.proved, int(time.time())))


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
    pair = tuple(live[f] for f in lo.TEXT_FIELDS)
    text = pair not in (tuple(conf[f] for f in lo.TEXT_FIELDS), tuple(sent[f] for f in lo.TEXT_FIELDS))
    moved, both = _priority_moved(conn, rev, remote or {})
    if not (text or both):
        return []
    return [*(f for f in lo.TEXT_FIELDS if live[f] != conf[f]), *(["priority"] if moved else [])]


def _priority_moved(conn: sqlite3.Connection, rev: lo.Revision, remote: dict) -> tuple[bool, bool]:
    """``(Linear's priority is off the confirmed one and the board's, and it is a collision)``, as :func:`edits` says."""
    conf, sent = lo._rows(conn, rev.key).get("priority", (None, None))
    live, mine = (lo._guard("priority", p["state"].get("priority")) for p in (remote, rev.payload))
    moved = conf is not None and live not in (remote.get("initial_priority", conf), mine)
    return moved, moved and mine != conf and live != sent


def held(conn: sqlite3.Connection, rev: lo.Revision, remote: Optional[dict], verdict: "Verdict") -> tuple:
    """The fields a card of a ``person_edits`` board is held for: the texts by :func:`judge`, priority when both changed it.
    One that only the person changed is no part of a hold for a text beside it: a release would undo it (t_7967fb54)."""
    if remote is None or lo._guarded(remote) is None:
        return verdict.held
    return (*verdict.held, "priority") if _priority_moved(conn, rev, remote)[1] else verdict.held


def _priority_sent(conn: sqlite3.Connection, card: str) -> bool:
    """Our last send changed the priority and is not confirmed: only the plain path may say what becomes of it."""
    conf, sent = lo._rows(conn, card).get("priority", (None, None))
    return conf is not None and sent not in (None, conf)


def _plain(conn: sqlite3.Connection, card: str, reason: str) -> bool:
    """The hold is one of priority, which stays until a release as on any other board."""
    return reason.startswith("person_edit priority ") or reason == MISMATCH and _priority_sent(conn, card)


def texts_of_new_record(transport: Any, rev: lo.Revision, issue: dict, title: str, body: str) -> tuple[str, str]:
    """The ``(title, body)`` of the first record on a person's ``issue``: the card's own, which Linear has. Where that is not so
    our record was lost, or the card was never bound (refused). A text the board changed since goes in as Linear has it: by it
    the read-back (:func:`off_new_record`) and the next flush tell who changed what."""
    from hermes_cli.kanban_linear_transport import TransportRefused
    live, ours = issue.get("description") or "", transport._ours("card", issue["id"], issue.get("description") or "", body)
    if issue.get("title") == title and ours:
        return title, body
    if lo.confirmed_guard(transport.conn, rev.key, "title") is None:
        raise TransportRefused("native_text_differs")
    unsent = lo.unsent_fields(transport.conn, rev.key, rev.payload["state"])
    if not ours and transport._stored_is("card", issue["id"], lo.confirmed_guard(transport.conn, rev.key, "body") or "", live):
        with lo._txn(transport.conn):   # Linear's own form of the confirmed one, whose source went with the record: no edit
            lo._set_texts(transport.conn, rev.key, {"body": live}, "hash")
    return title if "title" in unsent else issue["title"], body if ours or "body" in unsent else live


def off_new_record(conn: sqlite3.Connection, rev: lo.Revision, before: Optional[dict], remote: dict) -> Optional[list]:
    """The read-back ``remote`` of a sent card is not ``rev``. Of a first record (``before``: none) the fields the card is held
    for, named for a release to decide on; none named: a mismatch. None: the record replaces a lost one and only the board
    changed a text since, so the next flush sends that. A priority the board changed is held too: whose Linear's is went with
    the lost record."""
    if before is not None:
        return []
    replaces, held = lo.confirmed_guard(conn, rev.key, "title") is not None, edits(conn, rev, remote)
    if "priority" not in (*held, *lo._loose(conn, rev)) and (replaces or lo._matches(remote, rev.payload, ("priority",))) \
            and lo._guard("priority", remote["state"]["priority"]) != lo._guard("priority", rev.payload["state"]["priority"]):
        held = [*held, "priority"]
    return held if held or not replaces else None


def _held_words(reason: str) -> list:
    """The text fields a hold's reason names, and its :data:`UNTAKEN`."""
    return [w for w in reason.split() if w in lo.TEXT_FIELDS or w == UNTAKEN] if reason.startswith("person_edit ") else []


def _named(reason: str) -> list:
    """The fields a hold's reason names, as Linear calls them; none for a :data:`MISMATCH`."""
    words = reason.split() if reason.startswith("person_edit ") else ()
    return [_NAMES[f] for f in lo.GUARDED if f in words]


def _unseen(conn: sqlite3.Connection, card: str) -> set:
    """The texts our last send changed, by the record made before it. Linear took it and reads as before: a person's exact
    undo, or a read that lags. Nobody can tell."""
    conf, sent = _stored(conn, card)
    return {f for f in lo.TEXT_FIELDS if sent[f] not in (None, conf[f])}


def _collided(conn: sqlite3.Connection, card: str) -> set:
    """The texts ``card`` is on record as held for because both sides have their own: only the same one on both, or a
    release, ends that."""
    row = conn.execute("SELECT reason FROM kanban_linear_out_conflict WHERE kind = 'card' AND key = ?", (card,)).fetchone()
    if row and row[0] == MISMATCH:   # recorded before the board had the key: with it, :func:`after_send` leaves none unseen
        return _unseen(conn, card)
    words = _held_words(row[0]) if row else []
    return set() if UNTAKEN in words else set(words)


@dataclass(frozen=True)
class Verdict:
    """:func:`judge`'s answer."""
    held: tuple = ()                            # the fields the card is held for, then UNTAKEN if only the person can end that
    take: dict = field(default_factory=dict)    # what only the person changed and the board can take, as it goes into the card
    why: str = ""                               # why a card that is not held may not be sent


def takeable(conn: sqlite3.Connection, transport: Any, card: str, field: str, text: str, state: dict) -> bool:
    """The board can have the person's ``text`` for ``field`` of ``card``, whose state is ``state``: no ``origin:`` line and no
    mark of ours in it, the rules of ``kb.edit_task`` accept it, and the send filter would let it leave again."""
    if field == "body" and (lo.origin_in_linear(text, state["body"]) or km.MARK in text):
        return False
    try:
        kanban_ruling_citation.validate_fields(conn, [(field, text)], previous_body=state["body"])
        if field == "body":
            kanban_close_on_main.check_body(text, "edit")
            kanban_studio_pin.prepare_body(text)
            if kb.ssh_root_problem(conn, card, text):
                return False
    except ValueError:
        return False
    return field not in {f for f, *_ in transport.refused_texts("card", card, {**state, field: text}, True)}


def judge(conn: sqlite3.Connection, transport: Any, rev: lo.Revision, remote: Optional[dict],
          doubt: Iterable = ()) -> Verdict:
    """THE test on a ``person_edits`` board, for the title and the description, each on its own. Only the person changed it:
    taken, or :data:`UNTAKEN` when the board cannot. Both did: a collision, until both have the same again or a release. Only
    the board did: nothing, it is sent. ``remote``: what Linear holds. ``doubt``: texts of which nobody can say whose Linear
    has; so are both of a card with no baseline. Raises ``TransportRefused`` while the secret stores cannot be read: that says
    nothing about a text."""
    state, found = rev.payload["state"], lo._guarded(remote)
    if found is None:
        return Verdict()
    conf, sent = _stored(conn, rev.key)
    ours = _guards(conn, rev.key, lo._text_values(lo._guarded(rev.payload) or {}))
    theirs = _guards(conn, rev.key, lo._text_values(found, state["body"], remote=True))
    both = {*doubt, *_collided(conn, rev.key), *(f for f in lo.TEXT_FIELDS if conf[f] is None)}
    clash, bad, take = [], [], {}
    for f in (f for f in lo.TEXT_FIELDS if theirs[f] != ours[f]):
        base = sent[f] if theirs[f] == sent[f] else conf[f]   # what both last held, by this field alone
        # Also a text the board moved off its own last send: that may have landed, so the older one is an edit again.
        mine = ours[f] != base or sent[f] not in (None, ours[f])
        if f in both or theirs[f] != base and mine:
            clash.append(f)
        elif theirs[f] != base:
            if takeable(conn, transport, rev.key, f, found[f], state):
                take[f] = found[f]
            else:
                bad.append(f)
    # A collision first, on its own: it ends otherwise than a text only the person can correct, which is held next.
    return Verdict(tuple(clash) or ((*bad, UNTAKEN) if bad else ()), take)


def _landed(conn: sqlite3.Connection, rev: lo.Revision) -> None:
    """Linear accepted the send of ``rev`` and its read-back did not confirm it: a person's edit of a text is from now on
    measured against what was sent, so one they set back to its older value is a change too."""
    texts = lo._texts(rev.payload)
    if rev.kind == "card" and texts is not None:
        with lo._txn(conn):
            lo._set_texts(conn, rev.key, lo._text_values(texts), "hash")


def landed_unread(conn: sqlite3.Connection, transport: Any, rev: lo.Revision, taken: bool, raised: bool) -> None:
    """``rev`` was sent and its read-back failed. ``taken``: Linear said that it took its priority. Then, on any board, one it
    has from now on is a person's, also the older one. ``raised``: something of the flush failed, maybe after that."""
    if not raised and getattr(transport, "person_edits", False):
        _landed(conn, rev)
    if taken and rev.kind == "card" and lo.confirmed_guard(conn, rev.key, "priority") is not None:
        with lo._txn(conn):
            lo._set_texts(conn, rev.key, {"priority": rev.payload["state"].get("priority")}, "hash")


def _own_priority(conn: sqlite3.Connection, rev: lo.Revision, remote: Optional[dict]) -> None:
    """Linear has the priority of our last send, which nothing confirmed: ours and never a person's, also once the board has
    taken it back. It becomes the confirmed one, so the board's is sent over it. A large board's receipt says so itself."""
    if rev.kind != "card" or remote is None or not lo._guarded(remote) or remote.get("ack_issue"):
        return
    theirs, (conf, sent) = remote["state"].get("priority"), lo._rows(conn, rev.key).get("priority", (None, None))
    if conf is not None and conf != sent == lo._guard("priority", theirs):
        with lo._txn(conn):
            lo._set_texts(conn, rev.key, {"priority": theirs}, "hash")


def _adopt_first_send(conn: sqlite3.Connection, transport: Any, rev: lo.Revision, remote: dict, body: str) -> bool:
    """A card that was never confirmed, but its issue is there: our own create wrote what we last sent, so that is the
    baseline. Linear rewrites Markdown, and without the reply to that create only a ``body`` equal to ours under
    ``normalize`` is known to be ours. False: any other one, which is held and never taken into the card."""
    conf, sent = (guards["body"] for guards in _stored(conn, rev.key))
    ours = km.sent_form(conn, "card", rev.key, "body", lo._text_values(lo._guarded(rev.payload) or {})["body"])
    body, known, values = km.sent_form(conn, "card", rev.key, "body", body), True, {}
    if conf is None and sent not in (None, lo.text_hash(body)):
        texts = [t for t in (ours, transport.recorded_body(rev)) if lo.text_hash(t) == sent]
        if texts and lo.normalize(body) == lo.normalize(texts[0]):
            values = {"body": body}
        else:
            known = body == ours
    with lo._txn(conn):
        conn.execute("UPDATE kanban_linear_out_text SET hash = sent_hash WHERE card = ? AND hash IS NULL "
                     "AND field IN ('title', 'body')", (rev.key,))
        lo._set_texts(conn, rev.key, values, "hash")
    return known


def _take(conn: sqlite3.Connection, card: str, seen: dict, values: dict, editor: Optional[str] = None) -> bool:
    """Write a person's ``values`` to ``card`` by the verb an import uses, if the card still is as ``seen``. False: it
    changed since. ValueError: a rule of the board refuses the text. ``editor``: who wrote it in Linear."""
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS linear_person_seen (title, body, priority)")
    conn.execute("DELETE FROM temp.linear_person_seen")
    conn.execute("INSERT INTO temp.linear_person_seen VALUES (?, ?, ?)", tuple(seen[f] for f in lo.GUARDED))
    conn.execute("CREATE TEMP TRIGGER linear_person_t BEFORE UPDATE ON main.tasks "
                 f"WHEN OLD.id = '{card}' BEGIN SELECT RAISE(ABORT, 'linear_person_moved') WHERE NOT EXISTS (SELECT 1 FROM "
                 "linear_person_seen s WHERE s.title IS OLD.title AND s.body IS OLD.body AND s.priority IS OLD.priority); END")
    try:
        with kb.event_actor(f"linear:{editor}") if editor else contextlib.nullcontext():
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
    ``(revision to send, its pre-read, decision)``. On a ``person_comments`` board our comment that a person edited is sent,
    to put its text back."""
    if rev.kind == "comment" and getattr(transport, "person_comments", False):
        if remote and "comment_edited" in remote:
            return rev, remote, None
        if remote is None and _confirmed_once(conn, rev.key):
            if transport.sent_as_it_is(rev):
                lo._confirm(conn, rev)   # deleted in Linear before its text was put back: t_45676716 looks for those
                return rev, remote, (lo.CONFIRMED, "")
            if _issue_gone(transport, rev):
                return rev, remote, (lo.CONFLICT, f"comment {rev.key}: comment_issue_gone; it was changed on the board, and its "
                                     "issue is no longer in Linear. To have the issue made again with all its comments: "
                                     f"linear-unenrol --name {rev.payload['state']['task_id']}, then linear-sync")
    if rev.kind == "card" and (waits := getattr(transport, "awaited", lambda *_: None)(rev, remote, comments)):
        return rev, remote, waits
    if remote and (remote.get("ack_behind") or getattr(transport, "read_late", lambda *_: False)(rev, remote)):
        # t_c1caab00: nothing in it is a person's, and nothing is sent on it
        return rev, remote, (lo.PENDING, BEHIND)
    _own_priority(conn, rev, remote)
    if rev.kind == "card" and getattr(transport, "person_edits", False):
        from hermes_cli.kanban_linear_transport import TransportRefused
        try:
            rev, remote, verdict = merge(conn, transport, rev, remote)
        except TransportRefused as exc:
            return rev, remote, (lo.PENDING, exc.code)
        return rev, remote, lo._before_send(conn, rev, remote, comments, verdict)
    from hermes_cli import kanban_linear_in as li
    rev, remote, decided = li.second_import(conn, transport, rev, remote)
    return rev, remote, decided or lo._before_send(conn, rev, remote, comments)


def refused_card(conn: sqlite3.Connection, transport: Any, rev: lo.Revision, why: str) -> tuple[str, Any]:
    """The answer of ``lo._next`` for a card the send filter refuses: it stops there, with nothing read. On a
    ``person_edits`` board one that may be in Linear is read, since only that says whose the refused text is: :func:`decide`
    takes what the person corrected, or holds the card, and never lets it be sent as it is."""
    if getattr(transport, "person_edits", False) and lo._rows(conn, rev.key):
        return "send", rev
    return "stop", (lo.PENDING, why)


def _seen(remote: Optional[dict], body: Optional[str]) -> Any:
    """The texts the read ``remote`` found in Linear, to compare two reads by. ``body``: the card's own at that read."""
    found = lo._texts(remote)
    return found and lo._text_values(found, body, remote=True)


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
    live, mine = lo._text_values(found, state["body"], remote=True), lo._text_values(lo._texts(rev.payload) or {})
    doubt = () if _adopt_first_send(conn, transport, rev, remote, live["body"]) else ("body",)
    with kb.write_txn(conn):   # the same on both sides is no edit, whoever wrote it
        lo._set_texts(conn, rev.key, {f: live[f] for f in lo.TEXT_FIELDS if mine[f] == live[f]}, "hash")
    verdict = judge(conn, transport, rev, remote, doubt)
    if verdict.take:
        editor, bad = getattr(transport, "editors", {}).get(rev.remote_id, "unknown"), []
        for f, value in verdict.take.items():
            try:
                if not _take(conn, rev.key, state, {f: value}, editor):
                    raise TransportRefused(MOVED)
            except ValueError:   # a rule of ``kb.edit_task`` that :func:`takeable` does not ask
                bad.append(f)
                continue
            state = {**state, f: value}
            with kb.write_txn(conn):
                lo._set_texts(conn, rev.key, {f: live[f]}, "hash")
        if bad and (not verdict.held or UNTAKEN in verdict.held):   # a collision goes first, as in :func:`judge`
            verdict = replace(verdict, held=(*(f for f in lo.TEXT_FIELDS if f in (*bad, *verdict.held)), UNTAKEN))
        now, first, body = _revision(conn, rev.key, rev.remote_id), remote, rev.payload["state"]["body"]
        if now is None:
            raise TransportRefused(MOVED)
        rev = now
        try:
            remote = transport.read(rev.kind, rev.remote_id)   # in a batch the same reply, against the card as it is now
        except (LinearError, OSError):
            raise TransportRefused("read_failed") from None
        if _seen(first, body) != _seen(remote, rev.payload["state"]["body"]):
            raise TransportRefused(MOVED)   # the verdict is of the first read: a newer edit is judged by the next flush
    return rev, remote, replace(verdict, why=lo._refusal(conn, transport, rev))


def edited_during_send(conn: sqlite3.Connection, rev: lo.Revision, remote: Optional[dict], raised: bool) -> bool:
    """The read-back of a sent card, not what Linear held before, has another title or description than was sent: the next
    flush judges it."""
    found, mine = lo._guarded(remote), lo._guarded(rev.payload)
    if rev.kind != "card" or not remote or found is None or mine is None:
        return False
    theirs, ours = _guards(conn, rev.key, found), _guards(conn, rev.key, mine)
    edited = any(theirs[f] != ours[f] for f in lo.TEXT_FIELDS)
    if edited and not raised:
        _landed(conn, rev)
    return edited


def after_send(conn: sqlite3.Connection, transport: Any, rev: lo.Revision, before: Optional[dict], remote: dict,
               raised: bool) -> Optional[tuple[str, str]]:
    """``lo._after_send`` for a card of a ``person_edits`` board whose read-back is not what was sent. None: a priority went
    with it, so the plain path decides."""
    from hermes_cli.kanban_linear_transport import TransportRefused
    if _priority_sent(conn, rev.key):
        return None
    if remote != before and edited_during_send(conn, rev, remote, raised):
        return lo.PENDING, DURING_SEND
    try:   # equal: nothing was sent, or Linear took it and does not show it
        verdict = judge(conn, transport, rev, remote, doubt=() if raised else _unseen(conn, rev.key))
    except TransportRefused as exc:
        return lo.PENDING, exc.code
    if verdict.held:
        _keep_hold(conn, rev, remote, verdict)
        return lo.CONFLICT, "person_edit"
    if raised:
        return lo.PENDING, "send_uncertain"
    _landed(conn, rev)   # the texts are the same on both sides: what is not as sent is something else of the issue
    lo._hold(conn, rev, remote, MISMATCH, None)
    return lo.CONFLICT, MISMATCH


def _keep_hold(conn: sqlite3.Connection, rev: lo.Revision, remote: dict, verdict: Verdict) -> None:
    """The card is held for ``verdict``. A hold for the same texts stays as it is, and so does its comment in Linear. Without
    one (also: recorded before the board had the key) nobody was told yet, so what it names is what is so now."""
    row = conn.execute("SELECT reason, comment_handle FROM kanban_linear_out_conflict WHERE kind = 'card' AND key = ?",
                       (rev.key,)).fetchone()
    reason = lo._hold_reason(rev, remote, list(held(conn, rev, remote, verdict)))
    if row is None or _held_words(row[0]) != _held_words(reason) or row[1] is None and row[0] != reason:
        lo._hold(conn, rev, remote, reason, None)


def leave_to_flush(conn: sqlite3.Connection, card: str) -> None:
    """The next flush reads the issue of ``card`` and judges its texts, also with nothing unsent."""
    if lo.included(conn, card):   # else no flush would ever clear the mark
        with kb.write_txn(conn):
            lo.mark_card(conn, card)


def inbound(conn: sqlite3.Connection, transport: Any, it: Any, given: dict) -> Optional[dict]:
    """The poll has an edit ``it`` of a card with nothing unsent: what of ``given``, its fields, goes into the card. A text the
    board cannot take is held (:func:`judge`). None: the poll cannot tell whose a text is, so it takes nothing and the flush
    is to judge it: the card was never confirmed (:func:`_adopt_first_send`), or its own text is another than Linear had."""
    state = cap._state(conn, "card", it.task_id) or {}
    texts = {f: v for f, v in (("title", it.title), ("body", it.description))
             if v is not None and v != (state.get(f) or "")}   # no body and an empty one are the same text
    rev, remote = (lo.Revision("card", it.task_id, 0, "", lo._payload("card", it.task_id, values))
                   for values in (state, {**state, **texts}))
    known = None not in (_stored(conn, it.task_id)[0][f] for f in lo.TEXT_FIELDS)
    verdict = judge(conn, transport, rev, remote.payload) if known else Verdict()
    if verdict.held:
        _keep_hold(conn, rev, remote.payload, verdict)
    elif texts.keys() != verdict.take.keys():
        leave_to_flush(conn, it.task_id)
        return None
    # Any other board imports nothing of an edit whose text it cannot take: a priority waits for that text here too.
    return {f: v for f, v in given.items() if (f in verdict.take if f in texts else f in lo.TEXT_FIELDS or not verdict.held)}


def take_corrected(conn: sqlite3.Connection, transport: Any) -> None:
    """At the end of a poll: each card held for its texts is judged again (:func:`merge`), so what the person corrected in
    Linear goes into the card, and the hold ends when :func:`judge` says no. A hold for other fields takes its place and is
    said anew; the hold for a status the person set meanwhile goes before a new collision. One of priority is left alone
    (:func:`_plain`). One read for all such cards, none without one or below the caller's share of the quota. Caller holds
    the board sync lock."""
    from hermes_cli.kanban_linear_transport import LinearError, TransportRefused
    if not getattr(transport, "person_edits", False):
        return
    rows = conn.execute(
        "SELECT c.key, s.remote_id, c.reason FROM kanban_linear_out_conflict c JOIN kanban_linear_out_sent s ON s.kind = c.kind "
        "AND s.key = c.key WHERE c.kind = 'card' AND instr(c.reason, 'status_request ') != 1 ORDER BY c.key").fetchall()
    size = transport.batch_size()
    cards = [rev for card, rid, reason in rows if not _plain(conn, card, reason) and lo.included(conn, card)
             and (rev := _revision(conn, card, rid)) is not None]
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
    if verdict.held and (UNTAKEN in verdict.held or not moved or _collided(conn, rev.key)):
        _keep_hold(conn, rev, remote, verdict)
    elif moved or reason != MISMATCH or rev.generation > sent or lo._matches(remote, rev.payload, lo._loose(conn, rev)):
        texts = [] if verdict.held else [_NAMES[f] for f in lo.TEXT_FIELDS if f in _held_words(reason)]
        with lo._txn(conn):
            _end_hold(conn, rev.key, f"the {' and the '.join(texts)} here in Linear and on the kanban board are the same now"
                      if texts else "nothing is left to release")
            if moved:   # the poll could not record it over the hold that ends here
                lo.status_request(conn, rev.key, rev.payload["state"]["status"], remote["status_request"],
                                  remote.get("record_lost"))


def release_unrecorded(transport: Any, card: str, rid: Optional[str], reason: str, stands: str) -> Optional[dict]:
    """The part of ``linear-release`` for a held ``card`` whose issue has no record of ours, which no flush writes for a held
    card. None: it has one, and the release goes on as ever. Else what Linear holds, once our record is there again: only
    ``agent`` may stand, for nothing says any more which of Linear's values a person set. A refusal sends nothing."""
    held = getattr(transport, "unrecorded", lambda *_: None)(rid, reason) if rid else None
    if held is None:
        return None
    if transport.person_edits:
        raise lo.LinearOutRefused(LOST_PERSON_EDITS, f"refused: {card}'s Linear issue lost our record, and a board with "
                                  f"{settings.PERSON_EDITS_KEY} has no release for that. Nothing changed")
    if stands != "agent":
        raise lo.LinearOutRefused(LOST_RECORD, f"refused: {card}'s Linear issue lost our record, so nothing says any more which "
                                  "of its values a person set. Edit the card to what should stand, then release it with "
                                  "--stands agent. Nothing changed")
    return transport.record_again(card, rid, held, reason)


def refuse_body(conn: sqlite3.Connection, card: str, text: str, local: Optional[str], origin: bool) -> None:
    """Refuse a ``linear-release --stands person`` whose Linear description ``text`` the card may not take over ``local``."""
    if origin:
        raise lo.LinearOutRefused(lo.REFUSE_ORIGIN_LINE, f"refused: {card}'s Linear description begins with an "
                                  "'origin:' line; change that first line in Linear, then release again")
    if text != local and (problem := kb.ssh_root_problem(conn, card, text)):
        raise lo.LinearOutRefused(REFUSE_SSH_ROOT, f"refused: {card}'s Linear description cannot be taken: {problem} "
                                  "Correct it in Linear or add the requirement to the card, then release again")


def release(conn: sqlite3.Connection, transport: Any, card: str, reason: str, first: dict, stands: str) -> dict:
    """``linear-release`` on a ``person_edits`` board: it settles the fields its hold names and nothing else; the next flush
    judges the rest, and a poll imports a priority that only the person changed. ``person``: Linear's go into the card,
    refused when the board cannot take one of them. ``agent``: Linear's become the baseline, so the board's go over them,
    refused when one of those may not leave the board. A refusal changes nothing. ``first``: what Linear holds. A
    :data:`MISMATCH` names no field, but it settles the priority of an unconfirmed send as well, as its comment says, also
    when Linear's never moved: else the next flush sends the board's over it."""
    from hermes_cli.kanban_linear_transport import TransportRefused

    def refuse(why: str) -> lo.LinearOutRefused:
        return lo.LinearOutRefused(RELEASE_REFUSED, f"refused: {why}. Nothing changed")
    held = _unseen(conn, card) if reason == MISMATCH else set(_held_words(reason)) - {UNTAKEN}
    if not held and reason != MISMATCH and not _plain(conn, card, reason):   # recorded before the board had the key
        raise refuse(f"run linear-sync first, it judges {card}'s hold ({reason}) anew")
    state, found = cap._state(conn, "card", card) or {}, lo._texts(first) or {}
    names = {f: _NAMES[f] for f in lo.TEXT_FIELDS if f in held and found[f] != state.get(f)}   # else both have the same
    take, theirs = {f: found[f] for f in names}, first["state"]["priority"]
    held_priority = "priority" in _named(reason) or reason == MISMATCH and _priority_sent(conn, card)
    if held_priority and theirs != state.get("priority"):
        take["priority"] = theirs
    try:
        if stands == "agent":
            own = {f for f, *_ in transport.refused_texts("card", card, state, True)}
            if stuck := [name for f, name in names.items() if f in own]:
                raise refuse(f"the board's own {' and '.join(stuck)} of {card} may not be sent, so Linear's would stay. Change "
                             "it with 'hermes kanban edit', then release again")
        elif bad := " and the ".join(name for f, name in names.items()
                                     if not takeable(conn, transport, card, f, found[f], state)):
            raise refuse(f"this board cannot take the {bad} {card} has in Linear. Correct the {bad} in Linear, or let the "
                         "agent's text stand (--stands agent)")
        elif take and not _take(conn, card, state, take, transport.editor(card, take)):
            raise refuse(f"{card} was edited on the board meanwhile. Look at it, then release again")
    except TransportRefused as exc:
        raise refuse(f"{card}'s texts cannot be judged now ({exc.code})") from None
    except ValueError as exc:   # a rule of ``kb.edit_task`` that :func:`takeable` does not ask
        raise refuse(f"this board cannot take what {card} has in Linear ({exc})") from None
    # Stopped here, both sides have the person's text, and the next poll ends the hold.
    with lo._txn(conn):
        live = lo._text_values(found, state.get("body"), remote=True)
        baseline = {f: live[f] for f in held}
        settled = lo._rows(conn, card).get("priority", (None,))[0] in (None, lo._guard("priority", theirs))
        if held_priority or settled and "initial_priority" not in first:
            baseline["priority"] = theirs
        lo._set_texts(conn, card, baseline, "hash")
        if cap.enrollment(conn) is not None:
            lo.mark_card(conn, card)   # judged by the next flush even when no local edit is pending (an inbound hold)
        whose = "the board's" if stands == "agent" else "this issue's"
        kept = " and ".join(_named(reason)) or ("text and priority" if held_priority else "text")
        _end_hold(conn, card, f"it was released with `--stands {stands}`, which keeps {whose} {kept}")
    return {**found, "over": " and ".join(_NAMES[f] for f in take)}


def going_over(conn: sqlite3.Connection, card: str, lost: bool) -> str:
    """What the flush after an agent release of ``card`` sends over Linear's, for the release to say. ``lost``: beside a lost
    record, where the priority is named always. On a ``person_edits`` board :func:`release` says what it decided."""
    mine = _guards(conn, card, lo._text_values(lo._guarded(lo._payload("card", card, cap._state(conn, "card", card))) or {}))
    conf = _stored(conn, card)[0]
    over = " and ".join(_NAMES[f] for f in lo.GUARDED if mine[f] != conf[f])
    return f"{over or 'nothing'}; the priority is the same on both sides" if lost and "priority" not in over else over


# --- a hold is said in Linear -----------------------------------------------------------------------------------------

def _command(conn: sqlite3.Connection, card: str, stands: str) -> str:
    """The release as a command that names the board, unless its file is only known by a pin."""
    board = (lo._owner_row(conn) or ("", ""))[1]
    named = "" if board in ("", kb.PINNED_SLUG) else f"--board {board} "
    return f"`hermes kanban {named}linear-release {card} --stands {stands}`"


def _hold_text(conn: sqlite3.Connection, transport: Any, card: str, rid: str, reason: str) -> str:
    if reason.endswith(lo.LOST):
        return ("On hold: The kanban board's record on this issue was lost, and the status here in Linear is not the one on the "
                "board, so nothing says which side changed it. Nothing was overwritten: this issue keeps its status and the board "
                f"keeps its own. Until the hold ends, changes on the board to {card} do not reach this issue.\n\n"
                "It ends when both sides have the same status. To use the board's status, run this on the board's host: "
                f"{_command(conn, card, 'agent')}")
    fields, untaken = [f for f in lo.TEXT_FIELDS if f in _held_words(reason)], UNTAKEN in _held_words(reason)
    named, texts = _named(reason), [_NAMES[f] for f in fields]
    unsure = reason == MISMATCH and _priority_sent(conn, card)   # a release decides the priority too
    kept, stays = named if "priority" in named else ["text"], bool(named) or unsure
    if untaken:
        what = (f"The kanban board cannot take the {' and the '.join(texts)} of this issue as written here. Correct that here, "
                "and the hold ends at the board's next sync.")
        what += " The priority was changed on both sides as well, and only a release settles that." if named != texts else ""
    elif named:
        what = (f"The {' and the '.join(named)} here in Linear and on the kanban board are not the same, and both sides were "
                "edited since they last were.")
    else:
        what = "This issue does not show what the kanban board sent."
        what += " A release decides its priority too." if unsure else " The board sends it again when the card changes."
    text = (f"On hold: {what} Nothing was overwritten: this issue keeps its {' and '.join(kept)} and the board keeps its own."
            f"{f' Until the hold is released, changes on the board to {card} do not reach this issue.' if stays else ''}\n\n"
            "To release it, run this on the board's host:\n\n"
            + ("" if untaken else f"- keep the {' and the '.join(kept)} in this issue: {_command(conn, card, 'person')}\n")
            + f"- use the board's {' and '.join(kept)}: {_command(conn, card, 'agent')}")
    state = cap._state(conn, "card", card)
    if state is None:
        return text
    if "priority" in named or unsure:
        text += f"\n\nThe board's priority: {_LEVELS[lo.priority_bucket(state['priority'])]}"
    rev = lo.Revision("card", card, 0, rid, lo._payload("card", card, state))
    if not fields or lo._refusal(conn, transport, rev) or transport.refusal(rev):   # the last judges a confirmed text as well
        return text   # the board's text may not leave the board
    if not untaken:
        text += (f"\n\nTyping the board's {' and '.join(texts)} here ends the hold too, at the board's next sync"
                 f"{'; the priority then waits for a release of its own' if named != texts else ''}. Putting back the "
                 f"{' and the '.join(texts)} from before both edits does not end it.")
        text += " Linear may reformat a description as it saves it: if the hold stays, use a command above." if "body" in fields else ""
    shown = lo._text_values(lo._texts(transport._wired(rev).payload) or {})
    for f in fields:
        value = shown[f] or "(empty)"
        text += f"\n\nThe board's {_NAMES[f]}{'' if len(value) <= _SHOWN else f' (first {_SHOWN} characters)'}:\n\n{value[:_SHOWN]}"
    return text


def _end_hold(conn: sqlite3.Connection, card: str, how: str) -> None:
    """The hold of ``card`` is over, in the caller's transaction. If its comment may be in Linear, a second one is due that
    says ``how`` it ended; the next linear-sync sends it. A hold that takes the place of another one is said by its own."""
    handle, = conn.execute("SELECT comment_handle FROM kanban_linear_out_conflict WHERE kind = 'card' AND key = ?",
                           (card,)).fetchone()
    conn.execute("DELETE FROM kanban_linear_out_conflict WHERE kind = 'card' AND key = ?", (card,))
    if handle and not handle.removeprefix(_UNSAID).partition(":")[2]:   # else never sent, or refused
        conn.execute(_ENDED_SCHEMA)
        conn.execute(f"INSERT INTO {ENDED} VALUES (?, ?, ?)", (str(uuid.uuid4()), card, f"Hold ended: {how}."))


def announce(conn: sqlite3.Connection, transport: Any) -> None:
    """At the end of a flush, on a ``person_edits`` board. Not by a caller without a share to leave (a claim's reserve
    is 0): its requests are the quota kept for claims, and the hold comments wait for linear-sync. A dry run has no share
    either, but it sends nothing and counts what linear-sync would: outside a batch only its ``_collect`` is a list."""
    if getattr(transport, "person_edits", False) and (transport.reserve or transport._collect is not None):
        with lo.board_sync_lock(conn):
            _say_holds(conn, transport)


def _say(transport: Any, rid: str, cid: str, text: str) -> str:
    """One comment, sent: ``there``, ``refused`` by Linear for good, ``gone`` (no such issue), or ``unknown``: the next flush
    sends it again under the same id."""
    from hermes_cli.kanban_linear_transport import LinearError, TransportRefused
    try:
        return "there" if transport.say(rid, cid, text) else "gone"
    except (LinearError, TransportRefused, lc.TeamPinViolation, lc.TokenRefused, lc.TokenPaced, OSError):
        return "refused" if "commentCreate" in transport.refused else "unknown"


def _say_ends(conn: sqlite3.Connection, transport: Any) -> set:
    """What :func:`_end_hold` left to say. Returns the cards of which some of it is still to be said."""
    if not sr._has(conn, ENDED):
        return set()
    for cid, card, text, rid in conn.execute(
            f"SELECT e.comment, e.card, e.text, s.remote_id FROM {ENDED} e JOIN kanban_linear_out_sent s "
            "ON s.kind = 'card' AND s.key = e.card ORDER BY e.rowid").fetchall():
        if transport.quota_hold():
            break
        if _say(transport, rid, cid, text) != "unknown":
            with kb.write_txn(conn):
                conn.execute(f"DELETE FROM {ENDED} WHERE comment = ?", (cid,))
    return {card for card, in conn.execute(f"SELECT card FROM {ENDED}")}


def _say_holds(conn: sqlite3.Connection, transport: Any) -> None:
    """Each held card without its comment gets it: one for each hold, because a release deletes the hold's row, and after the
    one that says how the hold before it ended. A comment that did not go out is tried again by the next flush, one that
    Linear refused only when its text changed. None goes out below the caller's share of the quota. Caller holds the board
    sync lock."""
    later = _say_ends(conn, transport)
    rows = conn.execute(
        "SELECT c.key, c.reason, c.comment_handle, s.remote_id FROM kanban_linear_out_conflict c JOIN "
        "kanban_linear_out_sent s ON s.kind = c.kind AND s.key = c.key WHERE c.kind = 'card' ORDER BY c.key").fetchall()
    for card, reason, handle, rid in rows:
        named = reason == MISMATCH or _named(reason) or reason.endswith(lo.LOST)
        if card in later or not named or handle and not handle.startswith(_UNSAID):
            continue   # its turn is later, there is nothing to release, or it is said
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
        said = _say(transport, rid, cid, text)
        if said in ("there", "refused"):
            store(cid if said == "there" else f"{_UNSAID}{cid}:{_digest(text)}")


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
        ca.bring_back(conn, [card], required=False)   # their text may have left the board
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
    if not getattr(transport, "person_comments", False) or not conn.execute(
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
        self.proved: Optional[int] = None   # how many issues :func:`prove` read in this run, none with a mark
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

    def editor(self: Any, card: str, taken: dict) -> str:
        """Who wrote what a release takes of ``card``'s issue: the person of the last change to each text of ``taken`` (to the
        priority, if there is none). 'unknown' when Linear does not name one, when that change is ours, or for two people."""
        from hermes_cli.kanban_linear_transport import LinearError, TransportRefused
        try:
            data, err, _ = self._request("IssueEditors", _EDITORS, {"id": self._card_iid(card)})
            rows = [] if err else (self._scoped(data.get("issue") or {}).get("history") or {}).get("nodes") or []
        except (LinearError, TransportRefused, lc.TokenRefused, lc.TokenPaced, OSError):
            rows = []
        rows = sorted(rows, key=lambda h: h.get("createdAt") or "", reverse=True)
        wrote = {"title": lambda h: h.get("toTitle") is not None, "body": lambda h: h.get("updatedDescription"),
                 "priority": lambda h: h.get("toPriority") is not None}
        last = [next((h for h in rows if wrote[f](h)), {}) for f in [f for f in lo.TEXT_FIELDS if f in taken] or taken]
        who = {(h.get("actor") or {}).get("id") or "unknown" for h in last}   # an older change is not what is taken
        return who.pop() if len(who) == 1 and self.me not in who else "unknown"

    def _note_editor(self: Any, n: dict, rid: str) -> None:
        """``n``: the own issue of the card with the remote id ``rid``. Who changed a further part did not change the card."""
        people = [h for h in (n.get("history") or {}).get("nodes") or []
                  if (h.get("actor") or {}).get("id") not in (None, self.me)]
        if people:
            self.editors[rid] = max(people, key=lambda h: h.get("createdAt") or "")["actor"]["id"]

    def _comment_changes(self: Any, n: dict, card: str, meta: dict, listed: list) -> CommentChanges:
        """``meta``: the record on issue ``n`` that indexes our comments there."""
        from hermes_cli.kanban_linear_transport import COMMENT_EXACT_V1, _comment_digest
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

    def _glued(self: Any, header: str, text: str) -> str:
        """Linear's description under the card's own ``header``. One with no line end (a card created without a body) gets a
        blank line, or the first words of ``text`` would be part of it; ``lo._linear_text`` takes that off again."""
        return header + (lo.HEADER_GAP if header and text and not header.endswith("\n") else "") + text

    def unrecorded(self: Any, rid: str, reason: str) -> Optional[dict]:
        """The issue ``rid`` of a held card when it has no record of ours, or only the empty one of :meth:`record_again`. That
        one is enough to release a hold for a status by."""
        from hermes_cli.kanban_linear_transport import TransportRefused, linear_id
        try:
            issue = self._issue(linear_id(rid))
        except TransportRefused:   # in another team: no text to release either
            return None
        record = (self._meta(issue) or {}).get("card")
        return None if record and (record.get("title") or reason.startswith("status_request ")) else issue

    def record_again(self: Any, card: str, rid: str, issue: dict, reason: str) -> dict:
        """Write a record on ``issue``, which lost ours, and return what :meth:`read` says of the issue with it. It names no text:
        the next flush sends the card and makes it whole, and until then only an agent release may follow
        (:meth:`unrecorded`). Everything that refuses comes before the write."""
        from hermes_cli.kanban_linear_transport import SCHEMA, LinearError, TransportRefused
        iid, state = issue["id"], cap._state(self.conn, "card", card) or {}
        ours, theirs = str(state.get("status")).capitalize(), self._native_values(issue)[0]
        if ours != theirs or reason.startswith("status_request "):
            raise lo.LinearOutRefused("linear_status_request", f"refused: {card}'s Linear issue lost our record, so nothing says "
                                      f"which side moved the status (Linear: {theirs}, board: {ours}). Give both the same status "
                                      "and run linear-sync; if the card is still held, release it again. Nothing changed")
        try:
            if not lo.included(self.conn, card):
                raise TransportRefused("card_not_included")
            bare, record, rest = self._recorded(issue)
            if not self._complete_attachments(bare) or record is None and self._foreign_record(bare):
                raise TransportRefused("card_attachments_unproven")   # ours may be there unread: never a new one over it
            own = {"native": iid, "native_kept": {}} if self._native_issue(card) == iid else {}
            entry = {"id": card, "title": "", "body": ""}
            if self.large:   # there no comment is written beside a record without them, and older ones would stop the card
                entry.update(status=state["status"], priority=state["priority"])
            meta = {"schema": SCHEMA, "task_id": card, **rest, **own, "card": entry}
            with_it = {"url": self._url(card), "creator": {"id": self.me}, "metadata": meta}
            self._pre = {"comment": {}, "issue": {iid: issue if record else {
                **bare, "attachments": {**bare["attachments"], "nodes": [*bare["attachments"]["nodes"], with_it]}}}}
            try:
                found = self.read("card", rid)
            finally:
                self.end_batch()
            if found is None or found.get("ack_behind") or "ack_issue" in found and not found["ack_observed"] \
                    or self._issue(iid) != issue:
                raise TransportRefused("issue_not_stable")
            if record is None:
                self._put_meta(iid, card, meta)
        except (TransportRefused, LinearError) as exc:
            raise lo.LinearOutRefused("linear_conflict_unstable", f"refused: {card} is still held. Its Linear issue lost our "
                                      f"record, and it could not be written again ({exc}); release again later") from None
        return found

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
