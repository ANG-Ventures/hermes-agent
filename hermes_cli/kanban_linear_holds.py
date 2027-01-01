"""What a board enrolled in Linear refuses on every surface, and why one of its cards is held (t_88264f0a).

The refusals live under the store verbs themselves (``kanban_db.delete_task`` / ``delete_archived_task`` and
``remove_board``), so the CLI, the dashboard and any later route get the same answer without asking for it.

:func:`holds` is what ``show`` and ``list`` print. It reads the board file only: no request to Linear, no write, and no
judgement of a text of its own but for its length (it repeats what the last sync recorded). It never carries any
part of a refused text.
"""
from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Iterable, Optional

from hermes_cli import kanban_db as kb

CLOSED = frozenset({"done", "archived", "cancelled"})   # nobody claims these: only their own unsent changes matter
CLAIMABLE = frozenset({"ready", "review"})
DISPATCHER = "kanban-dispatcher"   # the author of ``kanban_db._insert_dispatcher_comment``
OVER_CAP, BODY_OVER_CAP = "linear_comment_over_cap", "linear_body_over_cap"
# A refusal of the card's own title or body that only an edit or a release ends; unreadable secret stores pass by themselves.
_TEXT_REFUSED = re.compile(r"card \S+: (egress:(?!secret_store_unreadable:)[a-z_]+:(?:title|body))")


@dataclass(frozen=True)
class Hold:
    code: str
    text: str          # one plain sentence
    detail: str = ""   # field names, statuses, card ids or a time; never card text

    def __str__(self) -> str:
        return f"{self.code}{f' ({self.detail})' if self.detail else ''}: {self.text}"

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "detail": self.detail, "text": self.text}


# --- refusals -------------------------------------------------------------------------------------------------------

def refuse_hard_delete(conn: sqlite3.Connection, task_id: str) -> None:
    """S1: cards on an enrolled board are never hard-deleted; archive is the only removal. Raises
    ``LinearOutRefused``, decided from the file alone; returns on a board never enrolled or unenrolled."""
    from hermes_cli import kanban_linear_out as lo
    if lo._owner_row(conn) is not None:
        raise lo.LinearOutRefused(lo.REFUSE_HARD_DELETE, f"refused: {task_id} is on a board enrolled in Linear, where "
                                  "cards are never hard-deleted; archive it instead")


def refuse_board_removal(slug: str, db_path: Path) -> None:
    """``ValueError`` while the file is enrolled as ``slug``: its issues would stay open in Linear with no board behind
    them. An imported copy names the board it was copied from, whose issues they are, and may be removed."""
    if not db_path.is_file():
        return
    from hermes_cli import kanban_linear_out as lo
    with kb.connect_closing(db_path=db_path) as conn:
        owner = lo._owner_row(conn) if kb.linear_board_file(conn) else None
    if owner is not None and owner[1] in ("", slug):
        raise ValueError(f"refused: board {slug!r} is enrolled in Linear, and removing it would leave its issues there "
                         f"with no board; run `hermes kanban --board {slug} linear-unenrol` first")


# --- what does not hold a claim -------------------------------------------------------------------------------------

def _masks(conn: sqlite3.Connection, card: str, settings: dict) -> bool:
    """The next send of a refused text of ``card`` makes a masked form of it, as ``MaskWire._make_masks`` decides."""
    from hermes_cli import kanban_backend_setting as kbs, kanban_linear_secret_release as sr
    return bool(settings.get(kbs.MASKED_TEXTS_KEY) and settings.get("real_text")) and not sr.native_bound(conn, card)


def _longest(text: str) -> str:
    """No masked form of ``text`` is longer: one is a start of it and the mark, which can be longer than what it hides."""
    from hermes_cli.kanban_linear_mask import MARK
    return f"{text}\n\n{MARK}"


def over_cap(conn: sqlite3.Connection, key: str, real_text: bool, masks: Optional[bool] = None) -> bool:
    """Comment ``key`` is too long for the send filter in the form a send carries, so it stays on this board only. A
    mask not made yet counts, whichever side of the cap it brings the text to: the next send makes it. ``masks``: whether
    it does (:func:`_masks`), from a caller that knows. Else the config of the board file says so, which a dry run's
    scratch copy has not (t_a92327a8)."""
    from hermes_cli import kanban_db_capture as cap, kanban_linear_mask as km, kanban_linear_out as lo
    from hermes_cli import kanban_linear_transport as lt
    state = cap._state(conn, "comment", key) or {}
    body = km.outgoing(conn, "comment", key, "comment", state.get("body"))
    if not isinstance(body, str) or not lt.over_cap("comment", _longest(body), real_text):
        return False
    if masks is None:   # only for a text near the cap: no other claim reads the config here
        masks = bool((found := lo.linear_settings(conn)) and _masks(conn, state["task_id"], found[1]))
    if masks:
        body = km.coming(conn, "comment", key, "comment", state["body"])
    return lt.over_cap("comment", body, real_text)


def body_over_cap(conn: sqlite3.Connection, card: str, settings: dict) -> Optional[tuple[int, int]]:
    """``(characters, cap)`` of the body of ``card`` in the form a send carries, when the send filter refuses it for its
    length; else None. ``settings``: the board's. A mask not made yet counts, as in :func:`over_cap`."""
    from hermes_cli import kanban_backend_setting as kbs, kanban_db_capture as cap, kanban_linear_mask as km
    from hermes_cli import kanban_linear_out as lo, kanban_linear_secret_release as sr, kanban_linear_transport as lt
    state = cap._state(conn, "card", card) or {}
    text = lo.split_body(sr._as_sent(conn, card, state.get("title"), state.get("body"))[1])[1]
    size = bool(settings.get("real_text")), kbs.ENROLLMENT_PROFILE_KEY in settings
    form = km.outgoing(conn, "card", card, "body", text)
    if lt.over_cap("body", _longest(form), *size) and _masks(conn, card, settings):
        form = km.coming(conn, "card", card, "body", text)
    return (len(form), lt.text_cap("body", *size)) if lt.over_cap("body", form, *size) else None


def claim_waits(conn: sqlite3.Connection, card: str) -> bool:
    """``card`` may still be claimed, or an open child needs it for its own claim."""
    waiting = [card, *(child for child in kb.child_ids(conn, card) if card in kb.gating_parents(conn, child))]
    return any((task := kb.get_task(conn, tid)) and task.status not in CLOSED for tid in waiting)


def body_holds_claim(conn: sqlite3.Connection, card: str, settings: dict) -> bool:
    """The unsent body of ``card`` is over the cap, and a claim waits for it: the card's own or that of an open child."""
    return body_over_cap(conn, card, settings) is not None and claim_waits(conn, card)


def comment_withheld(conn: sqlite3.Connection, key: str, real_text: bool, masks: Optional[bool] = None) -> bool:
    """The send filter withholds comment ``key`` as it stands: it is over the size cap (``masks``: as in
    :func:`over_cap`), or its exact text or author label is a recorded secret refusal the operator has not released."""
    from hermes_cli import kanban_db_capture as cap, kanban_linear_out as lo, kanban_linear_secret_release as sr
    state = cap._state(conn, "comment", key) or {}
    return over_cap(conn, key, real_text, masks) or any(
        text and not sr.released(conn, "comment", key, field, text) and (
            sr.known(conn, lo.text_hash(text)) or sr.remembered_secret(conn, "comment", key, field, lo.text_hash(text)))
        for field, text in (("comment", state.get("body")), ("author", state.get("author"))))


def comment_holds_claim(conn: sqlite3.Connection, key: str, real_text: bool) -> bool:
    """The unsent comment ``key`` holds a claim: not one the send filter withholds, and not the dispatcher's own note. A
    dispatch pass writes its collision warning seconds before it claims the card, so that note refused the pass its own
    card whenever the claim's flush ran out of time (t_01dae1d5). ``linear-sync`` sends it."""
    from hermes_cli import kanban_db_capture as cap
    author = (cap._state(conn, "comment", key) or {}).get("author")
    return author != DISPATCHER and not comment_withheld(conn, key, real_text)


# --- holds ----------------------------------------------------------------------------------------------------------

_RELEASE = "the operator chooses which side stands with linear-release"
_CONFLICT_TEXT = {
    "person_edit": "A person changed this card in Linear and it also changed here, so nothing is sent until "
                   f"{_RELEASE}.",
    "status_request": "The status was moved in Linear, so the card cannot be claimed or sent until both sides show the "
                      "same status.",
    "readback_mismatch": f"Linear stored something other than what was sent, so nothing more is sent until {_RELEASE}.",
    "origin_line_in_linear": "The description in Linear begins with an 'origin:' line, which is never imported, so the "
                             f"card is held until {_RELEASE}.",
    "native_text_rejected": "The text of the Linear issue was refused and not imported, so the card is held until the "
                            "issue's text is changed.",
}
_CONFLICT_OTHER = f"The card and its Linear issue disagree, so nothing is sent until {_RELEASE}."
_CLAIM_TEXT = {
    "linear_native_unknown": "Linear could not be read for this card at the last claim, so the claim was refused.",
    "linear_native_blocked": "Another issue blocks this one in Linear, so the last claim was refused.",
    "linear_status_request": "The status in Linear was not the status here at the last claim, so the claim was refused.",
}


def holds(conn: sqlite3.Connection, tasks: Iterable[Any]) -> dict[str, Hold]:
    """``{card id: its first hold}`` for the held ones of ``tasks``, in the order the claim door refuses them; empty on
    a board not enrolled in Linear. Records that cannot be read are said on every open card, never shown as no hold."""
    tasks = list(tasks)
    if not tasks or not kb.linear_board_file(conn):
        return {}
    from hermes_cli import kanban_linear_out as lo, kanban_linear_person as person
    try:
        found = lo.linear_settings(conn)
        if found is None:
            return {}
        if not (why := person.refusal(conn, found[1])):
            reader = _Reader(conn, found[1])
            return {t.id: held for t in tasks if (held := reader.hold(t.id, t.status))}
        whole = Hold(person.CLAIM_UNPROVEN, "It is not proven that this board never had masked texts in Linear, so no card "
                                            "on it can be claimed; linear-sync proves it or says why not.")
        if why.startswith(person.NATIVE):
            whole = Hold(f"linear_{person.NATIVE}", "This board has person_edits on and a card of an issue that a person "
                         "created in Linear, so no card on it can be claimed until the operator removes person_edits.")
    except lo.LinearOutRefused as exc:
        whole = Hold(exc.code, "This board file is enrolled for Linear but needs repair, so no card on it can be claimed "
                               "until the operator repairs it.")
    except sqlite3.Error as exc:
        whole = Hold("linear_unreadable", "The board's Linear records cannot be read, so a hold on this card may be "
                                          "missing here.", type(exc).__name__)
    return {t.id: whole for t in tasks if t.status not in CLOSED}


def field(held: Optional[Hold]) -> dict[str, Any]:
    """The ``linear_hold`` member of a JSON card; nothing when there is no hold."""
    return {"linear_hold": held.to_dict()} if held else {}


class _Reader:
    """One listing's reads: the conflicts and the unsent cards of the board once, the rest per card."""

    def __init__(self, conn: sqlite3.Connection, settings: dict) -> None:
        from hermes_cli import kanban_db_capture as cap
        self.conn, self.settings, self.real_text = conn, settings, bool(settings.get("real_text"))
        self.conflicts = dict(conn.execute("SELECT key, reason FROM kanban_linear_out_conflict WHERE kind = 'card'")
                              .fetchall())
        self.dirty: set[str] = set()
        for _kind, _key, cards, out in cap.linear_dirty_in_scope(conn, 0, sent_links=False):
            self.dirty |= cards - out
        self._unsent: dict[str, list] = {}

    def unsent(self, card: str) -> list:
        from hermes_cli import kanban_linear_out as lo
        if card not in self.dirty:
            return []
        if card not in self._unsent:
            self._unsent[card] = lo.unconfirmed(self.conn, card)
        return self._unsent[card]

    def hold(self, card: str, status: str) -> Optional[Hold]:
        """The card's hold, with the comments kept on the board for their size; those alone hold no claim."""
        from hermes_cli import kanban_linear_transport as lt
        held = self._held(card, status)
        kept = [key for kind, key, _ in self.unsent(card) if kind == "comment" and over_cap(self.conn, key, self.real_text)]
        if not kept:
            return held
        what = (f"{'comments' if len(kept) > 1 else 'comment'} {', '.join(kept)} kept on this board only, over the limit of "
                f"{lt.text_cap('comment', self.real_text):,} characters or {lt.MAX_COMMENT_BYTES:,} bytes")
        if held is not None:
            return replace(held, detail=f"{held.detail}; {what}" if held.detail else what)
        return Hold(OVER_CAP, "A comment too long for Linear is not sent and stays whole here, and it does not stop a "
                              "claim or the card's other changes.", what)

    def _held(self, card: str, status: str) -> Optional[Hold]:
        from hermes_cli import kanban_linear_drift as drift, kanban_linear_out as lo, kanban_linear_refusal as rf
        if (reason := self.conflicts.get(card)) is not None and reason.endswith(lo.LOST):
            from hermes_cli.kanban_linear_person import _command
            return Hold(lo.REFUSE_CONFLICT, "The card's record in Linear was lost, so nothing says which side moved the status, "
                        "and the card cannot be claimed or sent until both sides show the same status or "
                        f"{_command(self.conn, card, 'agent')} lets the board's stand.", reason)
        if reason is not None:
            return Hold(lo.REFUSE_CONFLICT, _CONFLICT_TEXT.get(reason.split(" ")[0], _CONFLICT_OTHER), reason)
        if (drifted := drift.hold(self.conn, card)) is not None:   # t_45676716: what the last sync found done in Linear
            return Hold(*drifted)
        parents = [] if status in CLOSED else lo._gating_parents(self.conn, card)
        if stuck := [p for p in parents if p in self.conflicts]:
            return Hold(lo.REFUSE_PARENT_CONFLICT, "A parent card is held in Linear, so this card cannot be claimed or "
                                                   "sent.", ", ".join(stuck))
        if status not in CLOSED and not lo.recoverable_task_id(card):
            return Hold(lo.CARD_ID, "Linear recovery cannot use this card's id, so the card is not sent and cannot be "
                                    "claimed.")
        unsent = self.unsent(card)
        if unsent and (withheld := self._withheld(card, unsent)):
            return withheld
        if unsent and rf.holds_claim(self.conn, card, self.real_text):
            return Hold(lo.REFUSE_PENDING, "The newest change to this card is not confirmed in Linear yet, and the card "
                                           "cannot be claimed before linear-sync or the claim itself confirms it.",
                        rf.last_claim(self.conn, card))
        if late := [p for p in parents if self.unsent(p) and rf.holds_claim(self.conn, p, self.real_text)]:
            return Hold(lo.REFUSE_PARENT_PENDING, "A parent card's newest change is not confirmed in Linear yet, so this "
                                                  "card cannot be claimed.",
                        "; ".join(filter(None, [", ".join(late), rf.last_claim(self.conn, card)])))
        return self._last_claim(card) if status in CLAIMABLE else None

    def _withheld(self, card: str, unsent: list) -> Optional[Hold]:
        """The first text of the card's unsent records that sync refused as it stands now."""
        from hermes_cli import kanban_linear_out as lo, kanban_linear_secret_release as sr
        names = [("card", card, f, f) for f in lo.TEXT_FIELDS]
        names += [("comment", key, f, f"{f}:{key}") for kind, key, _ in unsent if kind == "comment"
                  for f in ("comment", "author")]
        for kind, key, name, label in names:
            text = sr._text(self.conn, card, kind, key, name)
            if not text:
                continue
            if name == "body" and lo.origin_led(text):
                return Hold(lo.ORIGIN_LINE_EGRESS, "The card's text begins with an 'origin:' line of its own, which is "
                                                   "never sent to Linear, so the card waits until that line is changed.")
            digest = lo.text_hash(text)
            if sr.known(self.conn, digest) or (sr.remembered_secret(self.conn, kind, key, name, digest)
                                               and not self._released(kind, key, name, digest)):
                return Hold(f"{lo.SECRET_PATTERN_EGRESS}{label}", "This text looks like it holds a secret, so it is kept "
                            "out of Linear until it is edited or the operator releases a false match.")
            if name == "body" and any(k == "card" for k, _, _ in unsent) and (
                    long := body_over_cap(self.conn, card, self.settings)):
                return Hold(BODY_OVER_CAP, "The card's text is too long for Linear, so the card is not sent and cannot be "
                            "claimed until the text is shorter.",
                            f"body of {long[0]:,} characters, over the limit of {long[1]:,}")
        return None

    def _released(self, kind: str, key: str, name: str, digest: str) -> bool:
        from hermes_cli import kanban_linear_secret_release as sr
        return sr._has(self.conn, sr.TABLE) and self.conn.execute(
            f"SELECT 1 FROM {sr.TABLE} WHERE kind = ? AND key = ? AND field = ? AND hash = ?",
            (kind, key, name, digest)).fetchone() is not None

    def _last_claim(self, card: str) -> Optional[Hold]:
        """What only Linear can answer is known from the last refused claim alone; a later claim ends it."""
        from hermes_cli.kanban_db_capture import linear_last_claim_refusal
        from hermes_cli.kanban_linear_say import utc
        event, at = linear_last_claim_refusal(self.conn, card)
        code = event.get("reason")
        return Hold(code, _CLAIM_TEXT[code], f"last claim {utc(at)}") if code in _CLAIM_TEXT else None


# --- closed cards ---------------------------------------------------------------------------------------------------

def _refused_now(conn: sqlite3.Connection, transport: Any, card: str, field: str) -> bool:
    """Egress refuses ``field`` of ``card`` as of now. False while the secret stores cannot be read: the flush repeats a
    remembered refusal then, also of a text the operator released since."""
    from hermes_cli import kanban_db_capture as cap, kanban_linear_transport as lt
    try:
        return field in {f for f, *_ in transport.refused_texts("card", card, cap._state(conn, "card", card), True)}
    except lt.TransportRefused:
        return False


def _comment_waits(conn: sqlite3.Connection, transport: Any, card: str) -> bool:
    """A comment of ``card`` is not in Linear and the send filter does not withhold it. The filter is asked now, in the
    masked form a send would make: the flush stops at a refused card text, so it recorded nothing of a newer comment."""
    from hermes_cli import kanban_db_capture as cap, kanban_linear_mask as km, kanban_linear_out as lo
    from hermes_cli import kanban_linear_secret_release as sr
    masks = transport.masking and not sr.native_bound(conn, card)
    for kind, key, _ in lo.unconfirmed(conn, card):
        if kind != "comment" or comment_withheld(conn, key, transport.real_text, masks):
            continue
        state = cap._state(conn, kind, key) or {}
        if masks:
            state = {**state, "body": km.coming(conn, kind, key, "comment", state.get("body"))}
        if not transport.refused_texts(kind, key, state, True):
            return True
    return False


def let_go(conn: sqlite3.Connection, transport: Any, outs: dict) -> dict[str, str]:
    """t_49153e95: ``{card: the line linear-sync prints}`` of the flushed cards (``outs``) whose title or body is refused
    while nobody waits for them: closed, and no open card's prerequisite. They are not pending work. One that has no issue
    in Linear leaves the scope (``cap.linear_leave_out``), as a card closed before the enrollment does; another card that
    only waited to send links to such a one has no line (''): those links are out of scope too. A card that waits for one
    still in scope keeps its pending line, which names the link. So does a card whose refusal does not stand now
    (:func:`_refused_now`): the next sync tries it again. And so does one with an issue in Linear and a comment that did
    not get there (t_6ad89d5c), unless the send filter withholds it; with no issue, comments wait for the refused text."""
    from hermes_cli import kanban_db_capture as cap, kanban_linear_out as lo, kanban_linear_secret_release as sr
    lines, gone = {}, set()
    for card, out in outs.items():
        refused = _TEXT_REFUSED.fullmatch(out.reason) if out.status == lo.PENDING else None
        if not refused or claim_waits(conn, card):
            continue
        with lo.board_sync_lock(conn), sr.one_store_reading():
            if not _refused_now(conn, transport, card, refused[1].rpartition(":")[2]):
                continue
            no_issue = bool(lo._unsent_refusal(conn, transport, card))
            if not no_issue and _comment_waits(conn, transport, card):
                continue
            with lo._txn(conn):
                left_out = no_issue and not claim_waits(conn, card) and cap.linear_leave_out(conn, card)
        if left_out:
            gone.add(card)
        lines[card] = f"closed: {card} is not sent ({refused[1]}): " + (
            "it has no issue in Linear and is out of scope now; a reopen takes it back in" if left_out else
            "it has no issue in Linear" if no_issue else "its issue in Linear stays as last sent") + "\n"
    behind = [card for card, out in outs.items() if out.status == lo.PENDING and out.reason.startswith("link ") and all(
        kind == "link" and key.partition(">")[2] in gone for kind, key, _ in lo.unconfirmed(conn, card))] if gone else []
    return {**lines, **dict.fromkeys(behind, "")}
