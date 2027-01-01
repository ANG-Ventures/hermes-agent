"""Linear backend, OUT half (prototype, shipped OFF): pending from captured revisions, confirmed flush, claim gate.

Design v0.4 (t_dfee554a), owner ruling Q3 = option B, operator cuts S1/S3 of 2026-12-16. Nothing in the runtime
constructs a :class:`Gate` or calls :func:`enroll`, and no config key does: a board is "enrolled" for this slice only
when a caller passes a :class:`Gate` to a kanban verb (``claim_task``).
With no gate those verbs run exactly as before. No network, no credentials: the transports are injected.

* **Pending is derived (P1).** The capture triggers (:mod:`hermes_cli.kanban_db_capture`) stamp every changed
  card, comment (also one a retention move took out of ``task_comments``) and link with a generation inside the writer's own transaction. A card is pending exactly when one
  of its keys (the card, its comments, a link with the card at either end) has a captured generation newer than the
  generation this module confirmed for it. There is no pending flag to set or forget: a process killed between the
  verb's commit and the send leaves the card pending. A newer revision of a confirmed comment that does not match
  readback is reported as an append-only conflict; it stays pending without another create.
* **Flush confirms only on a matching readback (P2).** :func:`flush` holds the board sync lock (S3: one exclusive
  lock file per board, ``<board>.linear-sync.lock``) for the whole read, send, read-back and confirm, so two flushes
  never overlap. Under it, each unconfirmed key's generation and state are re-read together and only that newest
  snapshot is sent, oldest key first. A raised send, a raised or empty read leaves the card :data:`PENDING`; a read
  that differs is a :data:`CONFLICT` for a card (sticky, never resent) and stays :data:`PENDING` for a comment or
  link (append-only / outbound only: retried by the next flush). A key's remote id is derived once (uuid5) and stored
  before the first send, so an uncertain create is only ever repeated under the SAME id; every delivery reads first.
* **The claim is the one gate (P3).** :meth:`Gate.claim_refusal` names why an enrolled card may not be claimed:
  ``linear_conflict`` / ``linear_pending`` for the card, ``linear_parent_conflict`` / ``linear_parent_pending``
  for a parent over a link kind that gates readiness (``kanban_db.GATING_LINK_KINDS``, NULL kind = default), and
  ``linear_card_id`` / ``linear_parent_card_id`` for an id cold recovery refuses, also on a card already confirmed.
* **Agent text edits are written directly, with detect-and-hold (P4, Q3 option B).** Per card and field the store
  keeps ``hash`` (exact text last confirmed equal on both sides) and ``sent_hash`` (text about to be sent,
  stored before the send). A pre-send read whose (title, description) pair equals neither pair was changed by a person: nothing is sent, the card is
  held in conflict and ONE comment with the intended and the found text goes through the merged
  :class:`~hermes_cli.kanban_linear_append.AppendCoordinator`. A differing readback holds the same way; never
  retried on its own. :func:`clear_conflict` is the only way out.
* **Confirmed against Linear's own stored form (W7).** Linear's Markdown store rewrites real text (autolinks a bare
  URL, escapes ``[ ] _ ~``, inserts blank lines, re-indents list continuations); :func:`normalize` does not model it
  and is not grown to. The transport asks every create/update that carries a description (and every comment create)
  to return the stored text, keeps ``(sent hash, stored hash)`` per Linear object (``kanban_linear_out_stored``), and
  reads that exact stored text back as the text we sent. Any other text is not ours: a person's edit, held as above.
  The local body is never rewritten by a confirm. Named limit: a person's edit imported from Linear becomes the local
  body exactly as Linear returns it, so workers may see backslash escapes and ``[url](<url>)`` after one.
* **The local header is never text (H1).** A LOCAL card body whose first non-empty line begins ``origin:`` carries
  the kernel's provenance header; :func:`split_body` takes it off by ``kanban_mirror_egress.strip_origin_stamp``'s
  rule, and every baseline hash, :func:`unsent_fields`, :func:`_refusal` and the transport's projection use only the
  text part. The transport glues the card's current header onto a read; :func:`_linear_text` takes exactly those
  bytes off again. A Linear description whose first non-empty line begins ``origin:`` is an unsupported record
  (Apollo's cut, 2026-12-18): it is never imported and never applied by a release; the card is held
  :data:`ORIGIN_LINE` (nothing sent over it), ``linear-release --stands person`` on it is refused, and
  ``--stands agent`` records its own mark (:data:`RELEASE_SCHEMA`) so the next flush sends the local text. The other
  direction: a local text part led by ``origin:`` (a second ``origin:`` line under the header) is refused before any
  request, :data:`ORIGIN_LINE_EGRESS`, pending until the agent changes that line. Named limits: an agent's own body whose first line begins ``origin:`` is
  read as the header and that line is not sent; a person cannot start a Linear description with ``origin:``.
* **No hard delete (S1).** On an enrolled board ``delete_task`` and ``delete_archived_task`` are refused
  (:mod:`hermes_cli.kanban_linear_holds`, which also says why a card is held); archive is
  a status the flush sends like any other.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import sys
import uuid
from dataclasses import dataclass, replace
from typing import Any, Optional, Protocol

from hermes_cli import kanban_db as kb, kanban_db_capture as cap, kanban_linear_mask as km, kanban_linear_parts as pt
from hermes_cli import kanban_comment_archive as ca, kanban_linear_secret_release as sr, kanban_linear_switch as lsw
from hermes_cli import kanban_linear_refusal as rf
from hermes_cli.kanban_linear_identity import recoverable_task_id
from hermes_cli.kanban_linear_quota import PACED

CONFIRMED, PENDING, CONFLICT = "confirmed", "pending", "conflict"
REFUSE_PENDING, REFUSE_CONFLICT = "linear_pending", "linear_conflict"
REFUSE_PARENT_PENDING, REFUSE_PARENT_CONFLICT = "linear_parent_pending", "linear_parent_conflict"
REFUSE_HARD_DELETE = "linear_no_hard_delete"
REFUSE_ORIGIN_LINE = "linear_origin_line"   # H1: release --stands person over a Linear text led by ``origin:``
REFUSE_MARK = "linear_mask_mark"   # t_1e895c38: release --stands person over a Linear text with a changed mark
ORIGIN_LINE = "origin_line_in_linear"        # H1: the hold reason of a Linear description led by ``origin:``
LOST = " record=lost"   # ends a status hold's reason: our record names no status, so there a release may decide
REFUSE_REPAIR = "linear_needs_repair"   # enrolled for Linear, but its outbound state belongs to no live enrollment
TEXT_FIELDS = ("title", "body")  # body = the Linear description
GUARDED = (*TEXT_FIELDS, "priority")   # B3: the guarded tuple; priority is kept as its Linear bucket (0-4)
# Kept beside them for a person's own issue: Linear's bucket as last settled, off the confirmed one while it is its first.
LINEARS_PRIORITY = "linears_priority"
COMMENT_WORKER = "kanban-linear-out"
_ID_NS = uuid.UUID("0b9f3c52-7a1e-5d44-8c2f-61e0a9d4b7c3")
_BULLET = re.compile(r"^(\s*)[*+](?=\s)")

# H1: the cards ``linear-release --stands agent`` released over a Linear description led by ``origin:``: the next
# flush sends the agent's text over it. One row per card, written by that release only, cleared by the confirm after.
RELEASE_SCHEMA = "CREATE TABLE IF NOT EXISTS kanban_linear_out_agent_release (card TEXT PRIMARY KEY)"
ORIGIN_LINE_EGRESS = "egress:origin_line:body"   # H1: a local text part led by ``origin:`` never leaves
HEADER_GAP = "\n\n"   # put by ``kanban_linear_person`` between a header with no line end and Linear's text
STORED_SCHEMA = ("CREATE TABLE IF NOT EXISTS kanban_linear_out_stored (kind TEXT NOT NULL, linear_id TEXT NOT NULL,"
                 " sent_hash TEXT NOT NULL, stored_hash TEXT NOT NULL, PRIMARY KEY (kind, linear_id))")
# Large enrollment: a successful issue mutation can precede its recoverable attachment. Keep the exact
# acknowledged provider tuple separately from the latest draft and the last fully confirmed revision.
ISSUE_ACK_SCHEMA = ("CREATE TABLE IF NOT EXISTS kanban_linear_out_issue_ack (linear_id TEXT PRIMARY KEY,"
                    " title_hash TEXT NOT NULL, body_hash TEXT NOT NULL, status TEXT NOT NULL, priority INTEGER NOT NULL,"
                    " written TEXT NOT NULL)")
# E1 (t_6bc68fc2): a secret_pattern refusal, remembered per (kind, key, field) with the exact hash of the text refused.
# Written by the flush that refused it; every later flush judges that same text again (``sr._secret_remembered``). A
# different text for the field, or a text that may leave now, drops the row; unenrol keeps it live (a re-enrol of the
# same file keeps its remote id map).
SECRET_SCHEMA = ("CREATE TABLE IF NOT EXISTS kanban_linear_out_secret (kind TEXT NOT NULL, key TEXT NOT NULL,"
                 " field TEXT NOT NULL, hash TEXT NOT NULL, PRIMARY KEY (kind, key, field))")
SECRET_PATTERN_EGRESS = "egress:secret_pattern:"   # + field: kanban_linear_transport's SECRET_PATTERN refusal code
_LINK_BASELINE = ("CREATE TABLE IF NOT EXISTS kanban_linear_out_link_kind "
                  "(key TEXT PRIMARY KEY, generation INTEGER NOT NULL, kind TEXT NOT NULL)")
_SCHEMA = (
    # The remote id of a key, written before its first send and never changed.
    "CREATE TABLE IF NOT EXISTS kanban_linear_out_sent ("
    " kind TEXT NOT NULL, key TEXT NOT NULL, remote_id TEXT NOT NULL, PRIMARY KEY (kind, key))",
    # Every read-back asks for the key of a remote id: 8 ms each without this at 26,000 rows (t_e4777f23).
    "CREATE INDEX IF NOT EXISTS kanban_linear_out_sent_remote ON kanban_linear_out_sent (kind, remote_id)",
    # The newest generation of a key Linear was read back to hold.
    "CREATE TABLE IF NOT EXISTS kanban_linear_out_confirmed ("
    " kind TEXT NOT NULL, key TEXT NOT NULL, generation INTEGER NOT NULL, PRIMARY KEY (kind, key))",
    # A readback that differed, or a person edit found before a send: sticky until clear_conflict.
    "CREATE TABLE IF NOT EXISTS kanban_linear_out_conflict ("
    " kind TEXT NOT NULL, key TEXT NOT NULL, generation INTEGER NOT NULL, reason TEXT NOT NULL,"
    " comment_handle TEXT, PRIMARY KEY (kind, key))",
    # Per card and guarded field: hash confirmed equal on both sides, and hash of the value about to be sent. B3: for
    # the field 'priority' the "hash" is the Linear priority bucket (0-4, decimal); see :func:`_guard`.
    "CREATE TABLE IF NOT EXISTS kanban_linear_out_text ("
    " card TEXT NOT NULL, field TEXT NOT NULL, hash TEXT, sent_hash TEXT, PRIMARY KEY (card, field))",
    # The capture enrollment and the board these tables belong to; unenrol archives them with it, and linear_gate
    # refuses them on any other board (a board exported and imported as a new one carries them along).
    "CREATE TABLE IF NOT EXISTS kanban_linear_out_meta (singleton INTEGER PRIMARY KEY CHECK (singleton = 1),"
    " enrollment_id TEXT NOT NULL, board TEXT NOT NULL DEFAULT '')",
    # W7: per Linear object (issue description, comment body), the hash of the text our last write carried and the
    # hash of the form Linear returned for that write (its Markdown store rewrites real text). Written only from the
    # reply of a mutation that carried the text; see kanban_linear_transport.
    STORED_SCHEMA,
    RELEASE_SCHEMA,
    SECRET_SCHEMA,
    # P2: the cards a fresh enrollment left out (not active, not a required parent of an included card). Rows go on a
    # reopen or a new prerequisite. A card created later is included, until ``cap.linear_leave_out`` adds it.
    "CREATE TABLE IF NOT EXISTS kanban_linear_out_excluded (card TEXT PRIMARY KEY)",
    # t_4ddd96ba: per card, a person's status move in Linear (kanban_linear_moves): the history entry last answered and
    # the state it moved to; ``write_back``: the state the next send may overwrite, once; ``waiting``, ``runs``: a state
    # no entry explains yet and how many runs have looked.
    "CREATE TABLE IF NOT EXISTS kanban_linear_out_move (card TEXT PRIMARY KEY, entry TEXT, state TEXT,"
    " write_back TEXT, waiting TEXT, runs INTEGER NOT NULL DEFAULT 0)",
    # t_eb9d3edf: the comment index wire format this enrollment's records are written in (plain, ci2 or ci3), written
    # once in the enrollment's owner-row transaction; never changed. No row (an older enrollment): 'plain'.
    "CREATE TABLE IF NOT EXISTS kanban_linear_out_format (singleton INTEGER PRIMARY KEY CHECK (singleton = 1),"
    " comment_index TEXT NOT NULL CHECK (comment_index IN ('plain', 'ci2', 'ci3')))",
)
OUT_TABLES = ("kanban_linear_out_sent", "kanban_linear_out_confirmed", "kanban_linear_out_conflict",
              "kanban_linear_out_text", "kanban_linear_out_meta", "kanban_linear_out_excluded",
              "kanban_linear_out_stored", "kanban_linear_out_agent_release", "kanban_linear_out_secret",
              "kanban_linear_out_issue_ack", "kanban_linear_out_link_kind", "kanban_linear_out_format",
              "kanban_linear_out_move", "kanban_linear_out_history", cap.LINEAR_PANEL_TABLE, "kanban_linear_out_put_back",
              "kanban_linear_out_drift", "kanban_linear_out_drift_at",   # by the first finding (kanban_linear_drift)
              "kanban_linear_out_person_proof", "kanban_linear_out_hold_end", sr.TABLE, sr.KNOWN_TABLE, *km.TABLES)   # by their first row
REFUSE_TOO_LARGE = "linear_enrol_too_large"
REFUSE_FORMAT = "comment_index_format_mismatch"   # t_eb9d3edf


class _ExcludedSelector:
    # linear_in embeds this in its temporary trigger. Resolve the board switch at verb time, not import.
    def __str__(self):
        return cap._gating_query(cap.LINEAR_EXCLUDED_SELECT)


_EXCLUDED = _ExcludedSelector()
_has_excluded = cap.has_linear_exclusion_table
included = cap.linear_card_included
excluded_cards = cap.linear_excluded_cards
refresh_excluded = cap.refresh_linear_exclusions
disposition = cap.linear_disposition
link_endpoints = cap.link_endpoints

# A link with one end out of scope: never sent and never acknowledged (it goes once both ends are in), counted by
# :func:`disposition`. A required link with an included endpoint and a missing endpoint is refused instead.
LINK_WITHHELD = "link_withheld_cross_scope"
LINK_PARENT_MISSING = "link_parent_missing"
LINK_CHILD_MISSING = "link_child_missing"
# t_7cf15b0c: an in-scope card whose id cold recovery refuses (one such record refuses the whole board). Nothing of it
# is sent, no link naming it either, and no checkpoint is certified while it is in scope;
# neither it nor a card it gates is claimable.
CARD_ID, PARENT_CARD_ID = "linear_card_id", "linear_parent_card_id"


def unrecoverable_cards(conn: sqlite3.Connection) -> list[str]:
    """The included cards :data:`CARD_ID` refuses, whether or not anything of them is pending."""
    return sorted(card for card in cap.linear_included_cards(conn) if not recoverable_task_id(card))


def link_scope(conn: sqlite3.Connection, key: str, *, excluded: Optional[set[str]] = None,
               allow_removed: bool = False) -> str:
    """'' when both endpoints are included, or when sending a mapped removal to the surviving child.

    Links naming existing excluded work are always withheld. A required link to a missing endpoint is refused.
    """
    parent, _, child = key.partition(">")
    out_of_scope = (not included(conn, child) or not included(conn, parent)) if excluded is None else (
        child in excluded or parent in excluded)
    has_parent, has_child = link_endpoints(conn, parent, child)
    if not has_child and allow_removed and conn.execute(
            "SELECT 1 FROM kanban_linear_out_sent WHERE kind='link' AND key=?", (key,)).fetchone():
        return LINK_CHILD_MISSING
    if out_of_scope:
        if has_child and not has_parent and (child not in excluded if excluded is not None else included(conn, child)):
            if parent in _gating_parents(conn, child):
                return LINK_PARENT_MISSING
        return LINK_WITHHELD
    if has_child and has_parent:
        return ""
    if allow_removed and has_child and not has_parent and cap.linear_purged_parent_removal(conn, parent, child):
        return ""
    if has_child != has_parent and parent in _gating_parents(conn, child):
        return LINK_PARENT_MISSING if has_child else LINK_CHILD_MISSING
    return LINK_WITHHELD


# t_721ce4c3: Linear refuses the 2,001st comment on an issue and the 201st new one in a minute (read live on 2026-12-25).
# The 100 left under the first are for what people write in Linear and for a comment that landed unrecorded. Half of the
# second: two runs may fall in one minute.
MAX_ISSUE_COMMENTS, NEW_COMMENTS_PER_RUN = 1900, 100
COMMENTS_FULL, COMMENTS_WAIT = "issue_comments_full", "issue_comments_paced"   # why such a comment was not sent
LARGE_MAX_CARDS, LARGE_MAX_COMMENTS = 336, 1492   # the plain index's bytes end below Linear's limit
# t_eb9d3edf: a large enrollment whose comment index travels compact (kanban_linear_comment_index). Measured at
# the maximum body: 2,154 attributed comments with mixed labels = 237,831 metadata bytes (cap 261,077).
COMPACT_MAX_CARDS, COMPACT_MAX_COMMENTS = 675, MAX_ISSUE_COMMENTS
# t_e4777f23: its index may span attachments (kanban_linear_split_index). Cards: what a checkpoint names (cp.MAX_BYTES).
SPLIT_MAX_CARDS, SPLIT_MAX_COMMENTS = 4000, MAX_ISSUE_COMMENTS


def comment_cap(conn: sqlite3.Connection) -> int:
    """The most comments of one card this board puts in Linear, by its comment index format."""
    try:
        row = conn.execute("SELECT comment_index FROM kanban_linear_out_format").fetchone()
    except sqlite3.OperationalError:   # an enrollment from before the table
        row = None
    return {SPLIT_FORMAT: SPLIT_MAX_COMMENTS, "ci2": COMPACT_MAX_COMMENTS}.get(row and row[0], LARGE_MAX_COMMENTS)


def comments_past_cap(conn: sqlite3.Connection, card: Optional[str] = None) -> dict[str, set[str]]:
    """t_e4777f23: ``{card: comment ids}`` the board keeps local for good, the ones that came after a card's
    :func:`comment_cap`. They are not pending: the card is claimed and the board certified without them, and
    ``linear-sync``, the checkpoint, the rebuild and the rebuilt ``show`` say how many there are. A card whose next
    comment has a part to go to (:mod:`hermes_cli.kanban_linear_parts`) has none."""
    return pt.past_cap(conn, comment_cap(conn), card)


def refresh_scope(conn: sqlite3.Connection, transport: Any) -> None:
    """Before a sync lists what to send: reopened and newly linked cards are in, and it is known whether a card may get
    another part for its comments."""
    with _txn(conn):
        refresh_excluded(conn)
    pt.refresh(conn, transport, comment_cap(conn))


def disposition_text(conn) -> str:
    """P2: included cards, excluded cards by status, and withheld links by kind."""
    included, excluded, withheld, excluded_only = disposition(conn)
    per = ", ".join(f"{status}={n}" for status, n in excluded.items())
    line = f"cards: included={included} excluded={sum(excluded.values())}" + (f" ({per})" if per else "")
    if withheld:
        line += (f"\nlinks: withheld={sum(withheld.values())} ("
                 + ", ".join(f"{kind}={n}" for kind, n in withheld.items()) + ")")
    if excluded_only:
        line += (f"\nlinks: excluded-only={sum(excluded_only.values())} ("
                 + ", ".join(f"{kind}={n}" for kind, n in excluded_only.items()) + ")")
    return line


def first_ids(cards: list[str]) -> str:
    return ", ".join(cards[:20]) + (f" and {len(cards) - 20} more" if len(cards) > 20 else "")


def left_behind_text(conn: sqlite3.Connection) -> str:
    """The line ``linear-sync`` adds for :func:`left_behind`; '' when every issue follows its card."""
    left = cap.linear_left_behind(conn)
    return (f"\nissues: {len(left)} in Linear no longer follow their card, which is out of scope here: "
            + ", ".join(f"{card} ({status})" for card, status in left.items())) if left else ""


def _size_refusal(conn: sqlite3.Connection, *, large: bool = False, compact: bool = False,
                  attribution: bool = False, split: bool = False, continues: bool = False,
                  board: Optional[str] = None) -> Optional[str]:
    """Refuse a fresh enrollment over its profile's active-first count limits; what is written to count is rolled back. A card
    with more comments than Linear takes is no reason: what is past the cap stays local (:func:`comments_past_cap`)."""
    from hermes_cli import kanban_mirror_egress as eg
    conn.execute("BEGIN IMMEDIATE")
    try:
        for sql in (s for s in _SCHEMA if "kanban_linear_out_excluded" in s or "kanban_linear_out_confirmed" in s):
            conn.execute(sql)
        keep_sent = continues and bool(_unenrolled_boards(conn))
        if keep_sent:   # the comments the enrolment will write back count too, with their labels
            ca.enrol_restore(conn, board)
        cap.seed_linear_exclusions(conn, keep_sent=keep_sent, whole=compact and attribution)   # moved ones: for the labels
        cards, most = cap.linear_enrollment_size(conn)
        labels = 0
        if compact or split:
            # t_eb9d3edf: the index the compact record carries holds the included cohort's comments AND their
            # retained (locally deleted) ones; count both, per card, for the comment count and the label cap.
            # A file with no retained table gets an empty one for this count only (rolled back below).
            conn.execute("CREATE TABLE IF NOT EXISTS kanban_capture_retained (comment_id INTEGER PRIMARY KEY, "
                         "task_id TEXT NOT NULL, author TEXT NOT NULL, body TEXT NOT NULL, created_at INTEGER NOT NULL)")
            most, labels = conn.execute(
                "SELECT COALESCE(MAX(n), 0), COALESCE(MAX(a), 0) FROM (SELECT COUNT(*) AS n, COUNT(DISTINCT "
                "author) AS a FROM (SELECT task_id, author FROM task_comments UNION ALL SELECT task_id, author "
                "FROM kanban_capture_retained) WHERE task_id NOT IN (SELECT card FROM kanban_linear_out_excluded) "
                "GROUP BY task_id)").fetchone()
        without, kept = cards, []
        if keep_sent:   # what the switch adds, to say it in the refusal
            cap.seed_linear_exclusions(conn, whole=False)
            without, _ = cap.linear_enrollment_size(conn)
            kept = [card for card, status in cap.linear_left_behind(conn).items() if status != "deleted"]
    finally:
        conn.execute("ROLLBACK")
    if (compact or split) and not large:
        raise ValueError("compact comment index requires the large profile")
    card_cap, comment_cap = ((SPLIT_MAX_CARDS, SPLIT_MAX_COMMENTS) if split
                             else (COMPACT_MAX_CARDS, COMPACT_MAX_COMMENTS) if compact
                             else (LARGE_MAX_CARDS, LARGE_MAX_COMMENTS) if large else (eg.MAX_CARDS, eg.MAX_COMMENTS))
    if cards > card_cap or (most > comment_cap and not (compact or split)):
        return (f"refused ({REFUSE_TOO_LARGE}): {cards} active card(s) (cap {card_cap}) and up to {most} "
                f"comment(s) on one of them (cap {comment_cap}); nothing enrolled, nothing sent"
                + (f". Without reenrol_continues: {without}; it keeps these closed cards, which have an issue: "
                   + first_ids(kept) if kept else ""))
    if compact and attribution:
        from hermes_cli import kanban_linear_comment_index as ci
        if labels > ci.MAX_LABELS:
            return (f"refused ({REFUSE_TOO_LARGE}): up to {labels} distinct comment author label(s) on one card "
                    f"(cap {ci.MAX_LABELS}); nothing enrolled, nothing sent")
    return None


class LinearOutRefused(RuntimeError):
    """A kanban verb or operation refused on an enrolled board; ``code`` is the fixed reason, ``detail`` the
    exception behind it (class and message), when there was one."""

    def __init__(self, code: str, message: str, detail: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class Revision:
    kind: str  # card | comment | link
    key: str
    generation: int
    remote_id: str
    payload: dict  # exact source bytes; normalization is only ever applied to compare


@dataclass(frozen=True)
class Outcome:
    status: str  # CONFIRMED | PENDING | CONFLICT
    reason: str = ""
    sent: int = 0
    confirmed: int = 0


class Transport(Protocol):
    def send(self, revision: Revision) -> Any:
        """Write ``revision.payload`` under ``revision.remote_id``. The result is ignored; raising = uncertain."""

    def read(self, kind: str, remote_id: str) -> Optional[dict]:
        """The payload Linear holds for ``remote_id`` now; None = not visible (yet); raising = read outage."""


def normalize(text: Optional[str]) -> str:
    """What Linear does to a description before storing it, as far as this slice models it: CRLF/CR to LF,
    trailing spaces and tabs dropped per line, ``*``/``+`` bullets written as ``-``, outer blank lines dropped."""
    lines = (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return "\n".join(_BULLET.sub(r"\1-", line.rstrip(" \t")) for line in lines).strip("\n")


def text_hash(text: Optional[str]) -> str:
    """H1 property 4: the exact text's hash. Whether a local title or description differs from the confirmed one is
    decided on the exact bytes; Linear's own stored form of our write is recognised by the W7 stored row, never by
    :func:`normalize` (it folds real edits: ``+ x`` to ``- x`` in a fenced diff, a trailing blank line)."""
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def title_form(title: Any) -> Any:
    """t_a56ff25e: ``title`` as Linear stores it, each run of spaces one space (measured live 2026-12-31). Never a line break:
    egress reads a secret by where its line starts."""
    return re.sub(" {2,}", " ", title) if isinstance(title, str) else title


def origin_led(text: Optional[str]) -> bool:
    """H1: the first non-empty line of ``text`` begins ``origin:`` (the kernel header's form). On Linear's text this is
    the unsupported record (:data:`ORIGIN_LINE`)."""
    for line in (text or "").split("\n"):
        if line.strip():
            return line.strip().lower().startswith("origin:")
    return False


def split_body(body: Optional[str]) -> tuple[str, str]:
    """H1, THE split of a LOCAL card body into ``(header, text)``, ``header + text == body`` byte for byte: the
    kernel's ``origin:`` header by ``kanban_mirror_egress.strip_origin_stamp``'s rule (never sent), and the text Linear
    holds or is sent. Only a local body is split; Linear's text is never parsed (:func:`_linear_text`)."""
    from hermes_cli import kanban_mirror_egress as eg
    body = body or ""
    rest = eg.strip_origin_stamp(body)
    return (body[:len(body) - len(rest)], rest) if body.endswith(rest) else ("", body)


def _linear_text(remote_body: Optional[str], local_body: Optional[str]) -> str:
    """H1: Linear's text of a body read back. The transport glued the card's CURRENT local header onto it, and exactly
    those bytes come off again; nothing else is ever taken off, so a Linear text led by ``origin:`` is seen as one
    (:func:`origin_led`)."""
    body, header = remote_body or "", split_body(local_body)[0]
    if not header or not body.startswith(header):
        return body
    return body[len(header):] if header.endswith("\n") else body[len(header):].removeprefix(HEADER_GAP)


def _text_values(values: dict, local_body: Any = None, *, remote: bool = False) -> dict:
    """``values`` (guarded fields) with the body as Linear's text: a local body's text part (:func:`split_body`), or
    (with ``remote``) a body read from Linear, the local header on it taken off (:func:`_linear_text`)."""
    if "body" not in values:
        return dict(values)
    body = _linear_text(values["body"], local_body) if remote else split_body(values["body"])[1]
    return {**values, "body": body}


def _txn(conn: sqlite3.Connection):
    from hermes_cli.kanban_db import write_txn
    return write_txn(conn)


def board_path(conn: sqlite3.Connection) -> str:
    for row in conn.execute("PRAGMA database_list"):
        if row[1] == "main" and row[2]:
            return str(row[2])
    raise LinearOutRefused("linear_no_board_file", "the board connection has no named main file to lock")


def board_sync_lock(conn: sqlite3.Connection, *, yields: bool = False):
    """S3: the one exclusive per-board lock (kanban_linear_rebuild); every send, poll, rebuild and unenrol holds it."""
    from hermes_cli.kanban_linear_rebuild import board_sync_lock as lock
    return lock(board_path(conn), yields=yields)


def _owner_row(conn: sqlite3.Connection) -> Optional[tuple[str, str]]:
    """The file's own outbound owner row, ``(enrollment_id, board)`` as written at enrol. None: no OUT tables (the
    file was never enrolled for Linear). ``("", "")``: OUT tables with no owner row (an earlier prototype's schema)."""
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name IN "
                                        "('kanban_linear_out_sent', 'kanban_linear_out_meta')")}
    if not names:
        return None
    if names == {"kanban_linear_out_sent"} and _unenrolled_boards(conn):
        return None   # unenrol keeps the remote id map live; the owner rows it archived say whose it is
    row = conn.execute("SELECT enrollment_id, board FROM kanban_linear_out_meta").fetchone() \
        if "kanban_linear_out_meta" in names else None
    return (str(row[0]), str(row[1] or "")) if row else ("", "")


def _unenrolled_boards(conn: sqlite3.Connection) -> set[str]:
    """The boards named by the owner rows unenrol archived (``kanban_linear_out_unenrolled_<id>_meta``)."""
    boards: set[str] = set()
    for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
        if not (name.startswith("kanban_linear_out_unenrolled_") and name.endswith("_meta")):
            continue
        boards.update(str(r[0] or "") for r in conn.execute(f'SELECT board FROM "{name}"'))
    return boards


SPLIT_FORMAT = "ci3"


def index_format(compact: bool, split: bool = False) -> str:
    return SPLIT_FORMAT if split else "ci2" if compact else "plain"


def stored_index_format(conn: sqlite3.Connection) -> Optional[str]:
    """t_eb9d3edf: the comment index format this file's Linear records (live or retained) are in. None: the file has
    no outbound Linear state at all (a fresh enrollment may pick). An enrollment, or a remote id map unenrol kept,
    with no stored row is an older one: 'plain'. Archived rows that disagree with each other: 'conflict' (matches no
    configuration, so every bind refuses)."""
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "kanban_linear_out_format" in names:
        row = conn.execute("SELECT comment_index FROM kanban_linear_out_format").fetchone()
        if row:
            return str(row[0])
    if "kanban_linear_out_meta" in names and conn.execute("SELECT 1 FROM kanban_linear_out_meta").fetchone():
        return "plain"
    archived = {str(r[0]) for n in sorted(names)
                if n.startswith("kanban_linear_out_unenrolled_") and n.endswith("_format")
                for r in conn.execute(f'SELECT comment_index FROM "{n}"')}
    if len(archived) > 1:
        return "conflict"
    if archived:
        return archived.pop()
    if ("kanban_linear_out_sent" in names and conn.execute("SELECT 1 FROM kanban_linear_out_sent").fetchone()) \
            or _unenrolled_boards(conn):
        return "plain"
    return None


def enroll(conn: sqlite3.Connection, namespace: str, *, board: Optional[str] = None,
           large: bool = False, compact: bool = False, attribution: bool = False,
           split: bool = False, continues: bool = False) -> cap.Enrollment:
    """Create the OUT tables, then enroll capture (every card starts pending). ``board``: the slug in the owner row (default:
    the board owning the file); a file of another board, or another enrollment, is refused. ``compact`` / ``split``: the
    ci2 / ci3 comment index, stored with a fresh enrollment; a file whose records (live or retained) are in another format
    is refused before a write. ``continues``: the board's ``reenrol_continues``; refused while a sent comment is lost."""
    if conn.in_transaction:
        raise cap.CaptureError("enroll needs a connection with no open transaction")
    board = board or _board_of(conn) or ""
    with board_sync_lock(conn):
        owner = _owner_row(conn)
        current = cap.enrollment(conn)
        if owner is not None and (current is None or owner[0] != current.enrollment_id):
            raise LinearOutRefused(REFUSE_REPAIR, "refused: this board holds outbound Linear state no live enrollment "
                                   "owns (an older enrollment's); archive it before enrolling")
        if owner is not None and owner[1] != board:
            raise LinearOutRefused(REFUSE_REPAIR, f"refused: this board file is enrolled for Linear as board "
                                   f"{owner[1]!r}, not {board!r}; nothing changed")
        kept = owner is None and _unenrolled_boards(conn)
        if kept and kept != {board}:   # the remote id map unenrol kept is adopted only by the board that sent it
            raise LinearOutRefused(REFUSE_REPAIR, f"refused: this board file was enrolled for Linear as board(s) "
                                   f"{sorted(kept)!r}, not {board!r}; nothing changed")
        stored = stored_index_format(conn)
        if stored is not None and stored != index_format(compact, split):
            raise LinearOutRefused(REFUSE_FORMAT, f"refused ({REFUSE_FORMAT}): this board's Linear records use the "
                                   f"{stored} comment index, the configuration asks for {index_format(compact, split)}; "
                                   "the format of existing records never changes; nothing changed")
        if current is None and (too_large := _size_refusal(conn, large=large, compact=compact, attribution=attribution,
                                                           split=split, continues=continues, board=board)):
            raise LinearOutRefused(REFUSE_TOO_LARGE, too_large)
        with _txn(conn):   # one commit: linear_gate refuses a board whose tables are there without their owner row
            for sql in _SCHEMA:
                conn.execute(sql)
            if current is None and continues and kept:   # refuses what is neither here nor in the archive
                ca.enrol_restore(conn, board)
            enr = cap.enroll_in_txn(conn, namespace)
            conn.execute("INSERT OR IGNORE INTO kanban_linear_out_meta (singleton, enrollment_id, board) "
                         "VALUES (1, ?, ?)", (enr.enrollment_id, board))
            if owner is None:  # A new owner needs its own format row even when reusing retained IDs.
                conn.execute("INSERT OR IGNORE INTO kanban_linear_out_format (singleton, comment_index) VALUES (1, ?)",
                             (index_format(compact, split),))
            if current is None:   # P2: a fresh enrollment takes the active cards and their required parents only
                cap.seed_linear_exclusions(conn, keep_sent=continues)
                if continues and kept:
                    cap.linear_requeue_removed_links(conn, newest_link_stamps(conn))
            if current is None and conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' "
                                                "AND name = 'linear_in_comments'").fetchone():
                # a re-enrol's snapshot: a comment imported from Linear came from there; never send it back
                came_in = conn.execute(
                    "SELECT d.kind, d.key, d.generation FROM kanban_capture_dirty d JOIN linear_in_comments i "
                    "ON d.kind = 'comment' AND d.key = CAST(i.local_id AS TEXT) WHERE i.external = 1").fetchall()
                cap.ack_in_txn(conn, came_in, namespace=enr.namespace, enrollment_id=enr.enrollment_id)
        return enr


def newest_link_stamps(conn: sqlite3.Connection) -> dict[str, str]:
    """``{key: "active:<kind>" or "deleted:<kind>"}``: what Linear held of each link, by the read-back of the newest
    rolled-back enrollment that knew it."""
    newest: dict[str, tuple] = {}
    for name, in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
        old = re.fullmatch(r"kanban_capture_unenrolled_([0-9a-f]{32})_meta", name)
        stamps = f"kanban_linear_out_unenrolled_{old[1]}_link_kind" if old else ""
        if old and conn.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (stamps,)).fetchone():
            (at,) = conn.execute(f'SELECT enrolled_at FROM "{name}"').fetchone()
            for key, stamp in conn.execute(f'SELECT key, kind FROM "{stamps}"'):
                newest[key] = max(newest.get(key, (at, stamp)), (at, stamp))
    return {key: stamp for key, (_, stamp) in newest.items()}


_CARD_KEYS = (
    "WITH card_keys(kind, key, generation) AS ("
    " SELECT kind, key, generation FROM kanban_capture_dirty WHERE kind = 'card' AND key = :id"
    " UNION ALL SELECT kind, key, generation FROM kanban_capture_dirty WHERE kind = 'comment' AND key IN ("
    "  SELECT CAST(id AS TEXT) FROM task_comments WHERE task_id = :id"
    "  UNION SELECT CAST(comment_id AS TEXT) FROM kanban_capture_retained WHERE task_id = :id)"
    " UNION ALL SELECT kind, key, generation FROM kanban_capture_dirty WHERE kind = 'link'"
    "  AND (substr(key, 1, length(:id) + 1) = :id || '>' OR substr(key, -length(:id) - 1) = '>' || :id))"
    " SELECT d.kind, d.key, d.generation FROM card_keys d"
    " LEFT JOIN kanban_linear_out_confirmed c ON c.kind = d.kind AND c.key = d.key"
    " WHERE c.generation IS NULL OR c.generation < d.generation"
    " ORDER BY d.generation, d.kind, d.key"
)


def unconfirmed(conn: sqlite3.Connection, card: str) -> list[tuple[str, str, int]]:
    """``(kind, key, generation)`` of every captured revision of ``card`` Linear has not confirmed; none for a card
    the enrollment excludes (:func:`included`), no link :func:`link_scope` withholds and no comment
    :func:`comments_past_cap` names (both stay captured)."""
    if not included(conn, card):
        return []
    rows = conn.execute(_CARD_KEYS, {"id": card}).fetchall()
    past = comments_past_cap(conn, card).get(card, ()) if any(k == "comment" for k, _, _ in rows) else ()
    return [(str(k), str(key), int(g)) for k, key, g in rows
            if (k != "link" or link_scope(conn, str(key), allow_removed=True) != LINK_WITHHELD)
            and (k != "comment" or key not in past)]


def _conflicted(conn: sqlite3.Connection, card: str) -> bool:
    """Card field and workflow conflicts hold claims; comment and link mismatches stay pending."""
    return conn.execute("SELECT 1 FROM kanban_linear_out_conflict WHERE kind = 'card' AND key = ?",
                        (card,)).fetchone() is not None


def drift_stop(conn: sqlite3.Connection, card: str) -> Optional[str]:
    """The code of what somebody did to ``card``'s issue in Linear, when nothing can be sent there (kanban_linear_drift)."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'kanban_linear_out_drift'").fetchone():
        return None
    row = conn.execute("SELECT code FROM kanban_linear_out_drift WHERE card = ? AND stops", (card,)).fetchone()
    return str(row[0]) if row else None


def card_state(conn: sqlite3.Connection, card: str) -> str:
    """CONFLICT, PENDING or CONFIRMED for ``card`` on an enrolled board. Read only."""
    if _conflicted(conn, card) or drift_stop(conn, card):
        return CONFLICT
    return PENDING if unconfirmed(conn, card) else CONFIRMED


def _payload(kind: str, key: str, state: Optional[dict]) -> dict:
    if state is None:
        return {"kind": kind, "key": key, "deleted": True}  # an unlinked link; cards/comments are never deleted
    return {"kind": kind, "key": key, "state": json.loads(json.dumps(state, sort_keys=True))}


def removed_kind(key: str, record: Any) -> Optional[str]:
    """Validate a link tombstone, including the legacy pair-only shape (unknown kind)."""
    base = {"kind": "link", "key": key, "deleted": True}
    if isinstance(record, dict) and record.get("deleted") is True:
        if record == base:
            return None
        kind = record.get("removed_kind")
        if isinstance(kind, str) and kind in kb.VALID_LINK_KINDS and record == {**base, "removed_kind": kind}:
            return kind
    raise ValueError("invalid link tombstone")


def _derived_remote_id(enrollment_id: str, kind: str, key: str) -> str:
    return str(uuid.uuid5(_ID_NS, f"{enrollment_id}:{kind}:{key}"))


def retained_comment_id(conn: sqlite3.Connection, key: str) -> bool:
    """A mapped comment ID carried across re-enrollment, not an ID reserved by this enrollment."""
    enr = cap.enrollment(conn)
    row = conn.execute("SELECT remote_id FROM kanban_linear_out_sent WHERE kind = 'comment' AND key = ?",
                       (key,)).fetchone()
    return enr is not None and row is not None and row[0] != _derived_remote_id(enr.enrollment_id, "comment", key)


def _remote_id(conn: sqlite3.Connection, enrollment_id: str, kind: str, key: str, card: str = "") -> str:
    """The key's remote id: stored before its first send, reused for every later send. With a comment's goes, in the
    same transaction, the part of its ``card`` it is in."""
    known = conn.execute("SELECT remote_id FROM kanban_linear_out_sent WHERE kind = ? AND key = ?", (kind, key)).fetchone()
    if known:   # no write: the checkpoint guard fires on an INSERT OR IGNORE too, and a refused text asks every sync
        return str(known[0])
    rid = _derived_remote_id(enrollment_id, kind, key)
    with _txn(conn):
        if kind == "comment" and pt.exists(conn):
            pt.reserve(conn, card, key, comment_cap(conn), lambda name: _derived_remote_id(enrollment_id, "part", name))
        conn.execute("INSERT OR IGNORE INTO kanban_linear_out_sent (kind, key, remote_id) VALUES (?, ?, ?)",
                     (kind, key, rid))
        return str(conn.execute("SELECT remote_id FROM kanban_linear_out_sent WHERE kind = ? AND key = ?",
                                (kind, key)).fetchone()[0])


def _texts(payload: Optional[dict]) -> Optional[dict]:
    state = (payload or {}).get("state")
    return {f: state.get(f) for f in TEXT_FIELDS} if isinstance(state, dict) and "title" in state else None


def _guarded(payload: Optional[dict]) -> Optional[dict]:
    """B3: the guarded tuple (title, body, priority) of a card payload, raw values; None for any other payload."""
    texts = _texts(payload)
    return None if texts is None else {**texts, "priority": payload["state"].get("priority")}


PRIORITY_OUT = ((90, 1), (70, 2), (40, 3), (1, 4))  # local priority >= threshold -> Linear priority bucket


def priority_bucket(local: Any) -> int:
    """The Linear priority bucket (0-4) of a local priority (0-100)."""
    return next((lin for floor, lin in PRIORITY_OUT if int(local or 0) >= floor), 0)


def _guard(field: str, value: Any) -> str:
    """What the store keeps of a guarded value: the exact text's hash, or the priority's Linear bucket. Two values
    with the same guard are equal for every send, hold and import decision (a same-bucket priority is equal). A
    stored body guard is over Linear's text, never the local header (:func:`split_body`)."""
    if field == LINEARS_PRIORITY:
        return value
    if field == "priority":
        return str(priority_bucket(value))
    return text_hash(title_form(value) if field == "title" else value)


def _matches(remote: Optional[dict], sent: dict, loose: Any = ()) -> bool:
    """Guarded fields equal by :func:`_guard`, everything else exactly. ``loose``: guarded fields not compared (see
    :func:`_loose`)."""
    if remote is None or remote.get("ack_changes") or _texts(sent) is None or _texts(remote) is None:
        return remote == sent
    # A native record must confirm its attachment as well as the live fields. The remote-only baseline is
    # used for collision detection, never as a substitute for the local routing value in the payload.
    if remote.get("record_stale") or _incomplete_record(remote, sent) or ("record_priority" in remote and
            remote["record_priority"] != sent["state"]["priority"]):
        return False
    if remote.get("ack_priority"):
        loose = ()
    if remote.get("initial_priority") == _guard("priority", remote["state"]["priority"]):
        loose = (*loose, "priority")
    # The assignee never leaves the board: a read takes it from the local row, which may be newer than ``sent`` by now.
    strip = lambda p: {**p, "state": {k: v for k, v in p["state"].items()   # noqa: E731
                                      if k not in GUARDED and k != "assignee"}}
    wire = {k: v for k, v in remote.items()
            if k not in ("record_stale", "partial_record", "record_status", "initial_priority", "record_priority",
                         "ack_issue", "ack_changes", "ack_observed", "ack_priority")}
    return strip(wire) == strip(sent) and all(
        _guard(f, _guarded(remote)[f]) == _guard(f, _guarded(sent)[f]) for f in GUARDED if f not in loose)


def _incomplete_record(remote: dict, sent: dict) -> bool:
    return remote.get("partial_record", False) or ("record_status" in remote and (
        remote["record_status"] != sent["state"]["status"] or
        remote["record_priority"] != sent["state"]["priority"]))


def _own_write_unseen(conn: sqlite3.Connection, transport: Any, rev: Revision, remote: dict, loose: Any) -> bool:
    """t_e67f0ca8: the read-back ``remote`` of the accepted send ``rev`` differs from it only by lagging it: it is from before
    the write, or the issue shows all of it and only our record, which no person writes, does not yet. The card then goes on
    waiting (``WriteBatch.awaited``); any other read-back ends the wait and is judged as it is. Not on a large board, whose
    receipt says so, nor on a ``person_edits`` one."""
    from hermes_cli import kanban_linear_in as li
    seen, sent = getattr(remote, "record_seen", None), rev.payload["state"]
    if not seen or transport.large or transport.person_edits:
        return False
    live = {**{k: v for k, v in remote.items() if k not in ("record_stale", "record_priority", "status_request", "record_lost")},
            "state": {**remote["state"], "status": sent["status"]}}
    lags = transport.read_late(rev, remote) or (
        remote["state"]["status"] in (sent["status"], f"linear:{str(sent['status']).capitalize()}") and _matches(live, rev.payload, loose))
    with _txn(conn):
        li.await_record(conn, seen[0], transport.record_sent[seen[0]]) if lags else li.end_wait(conn, seen[0])
    return lags


def _rows(conn: sqlite3.Connection, card: str) -> dict:
    """``{field: (hash, sent_hash)}`` of ``card``'s guarded fields."""
    return {f: (h, s) for f, h, s in conn.execute(
        "SELECT field, hash, sent_hash FROM kanban_linear_out_text WHERE card = ?", (card,)).fetchall()}


def confirmed_guard(conn: sqlite3.Connection, card: str, field: str) -> Optional[str]:
    """The confirmed :func:`_guard` of ``card``'s ``field``; None: none yet, or a board with no outbound tables."""
    try:
        return _rows(conn, card).get(field, (None,))[0]
    except sqlite3.OperationalError:
        return None


def unsent_fields(conn: sqlite3.Connection, card: str, state: dict) -> set:
    """The guarded fields of ``state`` whose value equals the confirmed one: a send of the card leaves them out."""
    rows = _rows(conn, card)
    texts = _text_values({f: state.get(f) for f in GUARDED})
    return {f for f in GUARDED if rows.get(f, (None,))[0] == _guard(f, texts[f])}


def _loose(conn: sqlite3.Connection, rev: Revision) -> tuple:
    """``("priority",)`` when the card's local priority is the confirmed one: nothing of priority is sent, so Linear's
    (a person's, imported by inbound) is not this revision's to match. Else ``()``."""
    if rev.kind != "card" or _guarded(rev.payload) is None:
        return ()
    return ("priority",) if "priority" in unsent_fields(conn, rev.key, rev.payload["state"]) else ()


def _set_texts(conn: sqlite3.Connection, card: str, values: dict, column: str) -> None:
    """Upsert ``column`` (hash | sent_hash) per guarded field given; confirming a hash clears the sent one. ``values``
    carry the body as Linear's text (:func:`_text_values`)."""
    clear = ", sent_hash = NULL" if column == "hash" else ""
    for field, value in values.items():
        conn.execute(f"INSERT INTO kanban_linear_out_text (card, field, {column}) VALUES (?, ?, ?) "
                     f"ON CONFLICT (card, field) DO UPDATE SET {column} = excluded.{column}{clear}",
                     (card, field, _guard(field, value)))
    if column == "hash" and "priority" in values and sr.native_bound(conn, card):
        # settled: Linear had this one too, not only its own first one
        _set_texts(conn, card, {LINEARS_PRIORITY: _guard("priority", values["priority"])}, column)


def issue_ack(conn: sqlite3.Connection, iid: str) -> Optional[tuple]:
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'kanban_linear_out_issue_ack'").fetchone():
        return None
    row = conn.execute("SELECT title_hash, body_hash, status, priority, written FROM kanban_linear_out_issue_ack "
                       "WHERE linear_id = ?", (iid,)).fetchone()
    return tuple(row) if row is not None else None


def _drop_issue_ack(conn: sqlite3.Connection, iid: Optional[str]) -> None:
    if iid is not None and issue_ack(conn, iid) is not None:
        conn.execute("DELETE FROM kanban_linear_out_issue_ack WHERE linear_id = ?", (iid,))


def _confirm(conn: sqlite3.Connection, rev: Revision, remote: Optional[dict] = None) -> None:
    """Linear holds ``rev``: record it and, in the same transaction, clear its capture row if that generation is still
    current (capture's delivery contract). Every reader of ``kanban_capture_dirty`` (inbound's pending skip, rebuild's
    unenrol drain) then agrees with :func:`card_state`; a newer local write keeps its own, newer row."""
    with _txn(conn):
        conn.execute("INSERT OR REPLACE INTO kanban_linear_out_confirmed (kind, key, generation) VALUES (?, ?, ?)",
                     (rev.kind, rev.key, rev.generation))
        if evidence := getattr(remote, "checkpoint_record", None):
            from hermes_cli.kanban_linear_checkpoint import confirm
            confirm(conn, rev.kind, rev.key, rev.generation, evidence, remote)
        if rev.kind == "link" and rev.remote_id:
            conn.execute(_LINK_BASELINE)
            conn.execute("INSERT OR REPLACE INTO kanban_linear_out_link_kind VALUES (?, ?, ?)",
                         (rev.key, rev.generation, _link_stamp(rev.key, rev.payload)))
        guarded = _guarded(rev.payload)
        if guarded is not None:   # H1: the text part is the baseline
            _set_texts(conn, rev.key, _text_values(guarded), "hash")
            if "initial_priority" in (remote or {}):
                _set_texts(conn, rev.key, {LINEARS_PRIORITY: remote["initial_priority"]}, "hash")
        if rev.kind == "comment":
            pt.confirmed(conn, rev.key)
        if rev.kind != "link" and (state := rev.payload.get("state")):
            km.confirm(conn, rev.kind, rev.key, _text_values({f: state.get(f) for f in TEXT_FIELDS})
                       if rev.kind == "card" else {"comment": state.get("body")})
        if rev.kind == "card":   # H1: an agent release over an origin: line is spent by the confirm that follows
            _drop_issue_ack(conn, (remote or {}).get("ack_issue"))
            if seen := getattr(remote, "record_seen", None):
                from hermes_cli import kanban_linear_in as li
                li.end_wait(conn, seen[0])
            conn.execute("DELETE FROM kanban_linear_out_agent_release WHERE card = ?", (rev.key,))
            spend_write_back(conn, rev.key)
        enr = cap.enrollment(conn)
        if enr is not None:
            cap.ack_in_txn(conn, [(rev.kind, rev.key, rev.generation)], namespace=enr.namespace,
                           enrollment_id=enr.enrollment_id)


def accept_inbound(conn: sqlite3.Connection, card: str, values: dict, prior_body: Optional[str] = None) -> None:
    """Inbound applied a person's edit to ``card``: ``values`` are the guarded fields it passed to ``edit_task``
    (title, body, priority), now what both sides hold, so they become the confirmed baseline (and any older sent hash
    is dropped). Without this the next outbound send of the card (a status change) reads the imported value, finds it
    equal to neither the old baseline nor its own last send, and holds a false conflict. ``prior_body``: the local
    body before the import; the header the read put on Linear's text (:func:`_linear_text`) is the only part of the
    imported body that is not Linear's text. Call inside the transaction that records the import, before
    anything else records a baseline. No-op on a board with no outbound tables."""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'kanban_linear_out_text'").fetchone():
        _set_texts(conn, card, _text_values({f: v for f, v in values.items() if f in GUARDED}, prior_body,
                                                 remote=True), "hash")


def origin_in_linear(remote_body: Optional[str], local_body: Optional[str]) -> bool:
    """H1: ``remote_body`` (a description as read from Linear, the card's current local header glued on) is led by
    ``origin:``: the unsupported record, never imported and never applied."""
    return origin_led(_linear_text(remote_body, local_body))


def agent_released(conn: sqlite3.Connection, card: str) -> bool:
    """H1: ``linear-release --stands agent`` released ``card`` over a Linear description led by ``origin:`` and no
    confirm has followed (:data:`RELEASE_SCHEMA`)."""
    try:
        return conn.execute("SELECT 1 FROM kanban_linear_out_agent_release WHERE card = ?", (card,)).fetchone() is not None
    except sqlite3.OperationalError:   # a board with no outbound tables
        return False


def write_back(conn: sqlite3.Connection, card: str) -> Optional[str]:
    """t_4ddd96ba: the Linear state the next send of ``card`` may write the local status over: a person's move there
    that was answered (:mod:`kanban_linear_moves`). None: none, or a board from before the table."""
    try:
        row = conn.execute("SELECT write_back FROM kanban_linear_out_move WHERE card = ?", (card,)).fetchone()
    except sqlite3.OperationalError:
        return None
    return row[0] if row else None


def spend_write_back(conn: sqlite3.Connection, card: str) -> None:
    if write_back(conn, card) is not None:
        conn.execute("UPDATE kanban_linear_out_move SET write_back = NULL WHERE card = ?", (card,))


def status_request(conn, card, local, live, lost=False):
    """Record observed drift without applying a workflow transition or clearing a text hold. None, nothing recorded:
    the next send may write over ``live`` (:func:`write_back`). ``lost``: our record does not say whose the status is (:data:`LOST`)."""
    if live == write_back(conn, card):
        return None
    reason = f"status_request local={local} linear={live}{LOST if lost else ''}"
    with kb.write_txn(conn, allow_nested=True):
        conn.execute("INSERT INTO kanban_linear_out_conflict (kind,key,generation,reason) VALUES ('card',?,0,?) "
                     "ON CONFLICT(kind,key) DO UPDATE SET reason=excluded.reason, "
                     "comment_handle=CASE WHEN ? AND substr(reason, ?) = ? THEN comment_handle END "   # one lost record is said once
                     "WHERE instr(reason, 'status_request ') = 1 AND reason != excluded.reason", (card, reason, bool(lost), -len(LOST), LOST))
    return reason


def status_hold(conn: sqlite3.Connection, card: str) -> str:
    """The recorded status hold of ``card`` (both statuses); '' for none or a hold of another kind."""
    row = conn.execute("SELECT reason FROM kanban_linear_out_conflict WHERE kind='card' AND key=? "
                       "AND instr(reason, 'status_request ') = 1", (card,)).fetchone()
    return row[0] if row else ""


def drop_status_hold(conn: sqlite3.Connection, card: str) -> None:
    """Inside the caller's transaction; a hold of another kind stays."""
    conn.execute("DELETE FROM kanban_linear_out_conflict WHERE kind='card' AND key=? "
                 "AND instr(reason, 'status_request ') = 1", (card,))


def hold_rejected_text(conn: sqlite3.Connection, card: str, reason: str) -> None:
    """Keep the first text refusal, replacing only workflow holds. Caller owns the transaction."""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'kanban_linear_out_conflict'"
                    ).fetchone():
        # A workflow hold can clear on convergence; it must never mask a rejected description.
        conn.execute("INSERT INTO kanban_linear_out_conflict (kind, key, generation, reason) "
                     "VALUES ('card', ?, 0, ?) ON CONFLICT(kind,key) DO UPDATE SET reason=excluded.reason "
                     "WHERE instr(reason, 'status_request ') = 1", (card, reason))


def _hold_reason(rev: Revision, remote: Optional[dict], fields: list) -> str:
    """``person_edit`` and every held field; priority with both values (``local=<L> linear=<bucket>``). No field: a mismatch."""
    local = rev.payload["state"].get("priority")
    parts = [f if f != "priority" else f"priority local={local} linear={_guard(f, _guarded(remote)[f])}" for f in fields]
    return " ".join(["person_edit", *parts]) if parts else "readback_mismatch"


def _hold(conn: sqlite3.Connection, rev: Revision, remote: Optional[dict], reason: str, comments: Any) -> None:
    """Record the conflict, then append ONE comment with the intended and the found text (card revisions), a masked
    text in its masked form."""
    with _txn(conn):
        conn.execute("INSERT OR REPLACE INTO kanban_linear_out_conflict (kind, key, generation, reason) "
                     "VALUES (?, ?, ?, ?)", (rev.kind, rev.key, rev.generation, reason))
    intended, found = _texts(rev.payload), _texts(remote)
    if comments is None or intended is None:
        return

    def quoted(values: dict, texts: dict) -> dict:
        forms = {f: km.sent_form(conn, "card", rev.key, f, text) for f, text in texts.items()}
        return {f: values[f] if form == texts[f] else form for f, form in forms.items()}

    found = found or {}
    intended, found = (quoted(intended, _text_values(intended)),
                       quoted(found, _text_values(found, intended["body"], remote=True)))
    parts = [f"kanban: held ({reason}). The agent's write and the text in Linear differ; Linear is left as found."]
    for f in TEXT_FIELDS:
        label = "description" if f == "body" else f
        parts += [f"--- {label}, intended by the agent:", intended[f] or "",
                  f"--- {label}, found in Linear:", found.get(f) or ""]
    try:
        handle = getattr(comments.begin(rev.remote_id, "\n".join(parts), worker_id=COMMENT_WORKER), "handle", None)
    except Exception:
        handle = None  # never re-begun automatically: a second begin is a second comment
    if handle:
        with _txn(conn):
            conn.execute("UPDATE kanban_linear_out_conflict SET comment_handle = ? WHERE kind = ? AND key = ?",
                         (handle, rev.kind, rev.key))


def _deliver(conn: sqlite3.Connection, transport: Transport, rev: Revision, comments: Any) -> tuple[str, str, int]:
    """Read first, check for a person edit, send once under the stored id, read back. ``(status, reason, sends)``."""
    from hermes_cli import kanban_linear_checkpoint as cp, kanban_linear_person as person
    cp.before_send(conn, transport)
    try:
        remote = transport.read(rev.kind, rev.remote_id)
    except Exception:
        return PENDING, "read_failed", 0
    rev, remote, decided = person.decide(conn, transport, rev, remote, comments)
    if decided is not None:
        return (*decided, 0)
    raised = False
    receipts = cp.take_receipts(conn, transport, [rev])
    try:
        transport.send(rev)
    except Exception:
        raised = True
    try:
        after = transport.read(rev.kind, rev.remote_id)
    except Exception:
        return PENDING, "read_failed", 1
    if not raised:
        cp.put_back(conn, receipts, rev, after)
    status, reason = _after_send(conn, rev, remote, after, raised, comments, transport)
    if raised and status == PENDING and rev.kind in ("comment", "link"):
        reason = getattr(transport, "last_refusal", "") or reason
    return status, reason, 1


def _before_send(conn: sqlite3.Connection, rev: Revision, remote: Optional[dict],
                 comments: Any, verdict: Any = None) -> Optional[tuple[str, str]]:
    """The decision on the pre-read ``remote``, before any send: ``(CONFIRMED, "")`` when Linear holds it already,
    ``CONFLICT`` when a person changed the card's text or a confirmed comment has diverged, None = send it (card
    text about to be sent is stored first). ``verdict``: of ``kanban_linear_person.judge``, for a ``person_edits`` card."""
    if rev.kind == "card" and remote and remote.get("status_request"):
        if reason := status_request(conn, rev.key, rev.payload["state"]["status"], remote["status_request"], remote.get("record_lost")):
            return CONFLICT, reason
    if _matches(remote, rev.payload, _loose(conn, rev)):
        _confirm(conn, rev, remote)
        return CONFIRMED, ""
    if rev.kind == "comment" and conn.execute(
            "SELECT 1 FROM kanban_linear_out_confirmed WHERE kind = 'comment' AND key = ? AND generation < ?",
            (rev.key, rev.generation)).fetchone():
        # A confirmed mapping is not an uncertain create, even if the remote comment is now absent.
        # Leave capture dirty so a later matching read can settle it; do not use the card-text release workflow.
        return CONFLICT, (f"comment {rev.key}: comment_edit_append_only; preserve the revision as a new comment "
                          "and restore the original locally before syncing again")
    if rev.kind == "comment" and remote and remote.get("comment_refusal"):
        return PENDING, f"comment {rev.key}: {remote['comment_refusal']}"
    found = _texts(remote)
    if verdict is None and rev.kind == "card" and found is not None and origin_in_linear(
            found["body"], (rev.payload.get("state") or {}).get("body")) and not agent_released(conn, rev.key):
        _hold(conn, rev, remote, ORIGIN_LINE, comments)   # H1: an unsupported record; nothing is sent over it
        return CONFLICT, ORIGIN_LINE
    from hermes_cli import kanban_linear_person as person
    held = person.edits(conn, rev, remote) if verdict is None else person.held(conn, rev, remote, verdict)
    if held:   # B3: one hold for every field a person changed, both values of priority in the record, nothing sent
        _hold(conn, rev, remote, _hold_reason(rev, remote, list(held)), comments)
    if held or verdict and verdict.why:
        return (CONFLICT, "person_edit") if held else (PENDING, verdict.why)
    if _texts(rev.payload) is not None:
        with _txn(conn):  # before the send: a later pre-read of this text is our own write, not a person's
            found = _texts(remote)
            local = rev.payload["state"].get("body")
            sending = _text_values(_guarded(rev.payload))
            if found is not None and conn.execute(
                    "SELECT 1 FROM kanban_linear_out_text WHERE card = ? AND field IN ('title', 'body') "
                    "AND hash IS NOT NULL", (rev.key,)).fetchone():
                # The pair in Linear was recognised above (the confirmed pair or our own last send). Keep it as the
                # baseline, so a send that never writes cannot make it look like a person's edit on the next flush.
                baseline = _text_values(found, local, remote=True)
                if "initial_priority" in remote:
                    # The native record owns the provider's initial bucket; keep the distinct local guard.
                    baseline.pop("priority", None)
                _set_texts(conn, rev.key, baseline, "hash")
            _set_texts(conn, rev.key, sending, "sent_hash")
    return None


def _after_send(conn: sqlite3.Connection, rev: Revision, before: Optional[dict], remote: Optional[dict],
                raised: bool, comments: Any, transport: Any = None) -> tuple[str, str]:
    """The decision on the read-back ``remote`` of a sent revision (``raised``: the send raised, outcome unknown).
    A card of a ``person_edits`` board is judged by ``kanban_linear_person.after_send``."""
    reason = "send_uncertain" if raised else "readback_absent"
    from hermes_cli import kanban_linear_in as li, kanban_linear_person as person
    if rev.kind == "card" and remote and not raised and not _matches(remote, rev.payload, _loose(conn, rev)) and (
            _own_write_unseen(conn, transport, rev, remote, _loose(conn, rev))):
        return PENDING, person.BEHIND
    if rev.kind == "card" and remote and remote.get("status_request"):
        if not raised:   # the one write over the person's state went out: a state still off is a new request
            with _txn(conn):
                spend_write_back(conn, rev.key)
        held = status_request(conn, rev.key, rev.payload["state"]["status"], remote["status_request"], remote.get("record_lost"))
        return (CONFLICT, held) if held else (PENDING, reason)
    if _matches(remote, rev.payload, _loose(conn, rev)):
        _confirm(conn, rev, remote)
        return CONFIRMED, ""
    if rev.kind == "comment" and remote and remote.get("comment_refusal"):
        return PENDING, f"comment {rev.key}: {remote['comment_refusal']}"
    if rev.kind == "card" and remote and getattr(transport, "person_edits", False) and (
            judged := person.after_send(conn, transport, rev, before, remote, raised)):
        return judged
    if remote and remote.get("ack_changes"):
        _hold(conn, rev, remote, _hold_reason(rev, remote, remote["ack_changes"]), comments)
        return CONFLICT, "person_edit"
    if remote is None or remote.get("ack_issue") or (raised and (remote == before or _incomplete_record(remote, rev.payload))):
        return PENDING, reason  # nothing (of our accepted write) visible, or a raised send that changed nothing: not landed (yet)
    if rev.kind != "card" or li.later_save(conn, transport, rev, remote) or (   # t_608c7a7b: a person did, during a send without a text
            held := person.off_new_record(conn, rev, before, remote)) is None:
        return PENDING, "readback_mismatch"  # comments append-only, links outbound only: retried next flush
    _hold(conn, rev, remote, why := _hold_reason(rev, remote, held), comments)
    return CONFLICT, why.partition(" ")[0]


def _refusal(conn: sqlite3.Connection, transport: Transport, rev: Revision) -> str:
    """The transport's egress decision for ``rev`` with no request ('' = may leave); a transport without one: ''.
    A card whose title and description are the pair confirmed on both sides (``kanban_linear_out_text.hash``: e.g. a
    person's text from Linear that ``clear_conflict`` applied) sends no new text, so only its other fields are
    judged; the pre-read in :func:`_deliver` confirms it. ``linear-unenrol`` keeps that table live for a re-enrol of
    the same board, so the exception holds across the round trip. A remembered secret refusal (E1) still holds for it:
    any send writes the text again (the metadata record, an implicit create)."""
    texts = _texts(rev.payload) if rev.kind == "card" else None
    if texts is not None and origin_led(split_body(texts["body"])[1]):
        sr.settle(conn, rev.kind, rev.key, _text_values(texts))   # this edit voids a release too
        return f"card {rev.key}: {ORIGIN_LINE_EGRESS}"   # H1: never put an origin: line in Linear, whatever is held
    decide, wired, sent = getattr(transport, "refusal", None), getattr(transport, "_wired", None), None
    if decide is None:
        return ""

    def leaves() -> dict:   # t_1e895c38: masked first when it may be: a remembered refusal may be older than the switch
        getattr(transport, "_make_masks", lambda _: False)(rev)
        return wired(rev).payload if wired else rev.payload

    if texts is not None:
        held = dict(conn.execute("SELECT field, hash FROM kanban_linear_out_text WHERE card = ?",
                                 (rev.key,)).fetchall())
        texts = _text_values(texts)   # H1: the body as Linear's text, the local header off
        if wired:   # a card taken in from Linear is stored encoded: what leaves is the text itself
            sent = lambda: _text_values(_texts(leaves()))   # noqa: E731
        if all(held.get(f) == _guard(f, texts[f]) for f in TEXT_FIELDS):   # E1: a send still carries the text
            return sr._secret_remembered(conn, rev, texts, sent) or decide(rev, texts=False) or ""
    elif rev.kind == "comment":
        # t_d94d416c: the author label is a text too (it leaves on a comment_attribution board), so a secret_pattern
        # refusal of it is remembered and held by its hash like the body's, whatever the board's opt-in says now.
        st = rev.payload.get("state") or {}
        texts = {"comment": st.get("body"), "author": st.get("author")}
        if wired:   # t_1e895c38: a masked body leaves in its masked form
            sent = lambda: {**texts, "comment": leaves()["state"]["body"]}
    texts = texts or {}
    return sr._secret_remembered(conn, rev, texts, sent) or sr._secret_remember(conn, rev, texts, decide(rev) or "", sent)


def _link_stamp(key: str, payload: dict) -> str:
    if payload.get("deleted") is True:
        return "deleted:" + (removed_kind(key, payload) or "")
    return "active:" + str(payload["state"]["kind"])


def matches_confirmed_link(conn: sqlite3.Connection, key: str, remote: dict) -> bool:
    """Only a read-back-confirmed predecessor can supersede a different remote link record."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'kanban_linear_out_link_kind' "
                        "AND type = 'table'").fetchone():
        return False
    row = conn.execute("SELECT kind FROM kanban_linear_out_link_kind WHERE key = ?", (key,)).fetchone()
    stamp = _link_stamp(key, remote)
    return bool(row and (row[0] == stamp or stamp == f"active:{row[0]}"))


pending_removed_kind = cap.pending_removed_kind


def _snapshot(conn: sqlite3.Connection, enr: cap.Enrollment, kind: str, key: str) -> Optional[tuple[int, dict]]:
    """The key's newest unconfirmed generation, state and deletion evidence, read together."""
    conn.execute("BEGIN")
    try:
        cap._verify(conn, enr.namespace, enr.enrollment_id)
        row = conn.execute(
            "SELECT d.generation FROM kanban_capture_dirty d LEFT JOIN kanban_linear_out_confirmed c "
            "ON c.kind = d.kind AND c.key = d.key WHERE d.kind = ? AND d.key = ? "
            "AND (c.generation IS NULL OR c.generation < d.generation)", (kind, key)).fetchone()
        if row is None:
            return None
        generation = int(row[0])
        payload = _payload(kind, key, cap._state(conn, kind, key))
        if kind == "link" and payload.get("deleted"):
            prior = pending_removed_kind(conn, key, generation)
            if prior is not None:
                payload["removed_kind"] = prior
        return generation, payload
    finally:
        if conn.in_transaction:
            conn.execute("COMMIT")


def _flush_start(conn: sqlite3.Connection, enrollment_id: Optional[str],
                 cards: Optional[list] = None) -> Optional[cap.Enrollment]:
    """Under the sync lock: the live enrollment (None: not the one the transport was built for), with reopened or
    newly linked cards taken back in first (P2); ``cards``: only what a flush of those may write."""
    enr = cap.enrollment(conn)
    if enr is None:
        raise cap.CaptureUnsupported("board is not enrolled for capture")
    if enrollment_id is not None and enr.enrollment_id != enrollment_id:
        return None
    if _has_excluded(conn) and conn.execute("SELECT 1 FROM kanban_linear_out_excluded LIMIT 1").fetchone():
        with _txn(conn):   # P2: a reopened or newly linked card is in from now on, before anything is decided
            cap.refresh_linear_exclusions(conn, cards)
    return enr


def _next(conn: sqlite3.Connection, enr: cap.Enrollment, transport: Transport, card: str, kind: str,
          key: str) -> tuple[str, Any]:
    """THE local send decision for one unconfirmed key of ``card``, at send time under the lock, with no request:
    ``("stop", (status, reason))`` the card sends nothing more, ``("skip", reason)`` this key waits (pending) and the
    card's later keys still go, ``("done", None)`` nothing to send for it, ``("send", Revision)``."""
    # the card this revision writes to (a link lives in the child's issue record) and its gating parents hold no
    # conflict, as of now (an earlier send in the same run may have recorded one). :func:`sendable` is only the
    # pre-filter that avoids binding a transport.
    held = conflict_hold(conn, card)
    if held:
        return "stop", (CONFLICT, held)
    if not recoverable_task_id(card):   # before a remote id is reserved: the card never gets an issue
        return "stop", (PENDING, f"card {card}: {CARD_ID}")
    dest = key.partition(">")[2] if kind == "link" else card
    dest_held = conflict_hold(conn, dest) if dest != card else None
    if dest_held:   # only that link waits: the card's own later revisions write to an unaffected issue
        return "skip", f"link_held ({dest}: {dest_held})"
    if kind == "comment" and key in comments_past_cap(conn, card).get(card, ()):
        return "done", None   # decided here, before an id is reserved: an earlier key of this run took the last place
    snap = _snapshot(conn, enr, kind, key)
    if snap is None:
        return "done", None
    scope = link_scope(conn, key, allow_removed=snap[1].get("deleted") is True) if kind == "link" else ""
    if scope == LINK_WITHHELD:   # an end out of scope: nothing sent, nothing acknowledged; it goes once both are in
        return "done", None
    if scope:   # a required parent that does not exist: refused visibly, the card stays pending
        return "skip", f"link {key}: {scope}"
    if kind == "link" and snap[1].get("deleted") and conn.execute(
            "SELECT 1 FROM kanban_linear_out_sent WHERE kind = 'link' AND key = ?", (key,)).fetchone() is None:
        # a tombstone for a link never sent has nothing in Linear to remove: acknowledged here, with no request
        _confirm(conn, Revision(kind, key, snap[0], "", snap[1]))
        return "done", None
    if kind == "link":   # its record names both cards
        for end in key.split(">", 1):
            if not recoverable_task_id(end):
                return "skip", f"link {key}: {CARD_ID}:{end}"
    rev = Revision(kind, key, snap[0], _remote_id(conn, enr.enrollment_id, kind, key, card), snap[1])
    refused = _refusal(conn, transport, rev)
    if refused:   # W6 F1: egress decides before any request; a refused card stops the card, a comment or link only itself
        if SECRET_PATTERN_EGRESS in refused:
            getattr(transport, "secret_texts", {})[(kind, key, refused.rpartition(":")[2])] = sr.REFUSED
        from hermes_cli import kanban_linear_person as person
        return person.refused_card(conn, transport, rev, refused) if kind == "card" else ("skip", refused)
    if kind == "link" and (refused := _unsent_refusal(conn, transport, dest)):
        return "skip", f"link {key}: {refused}"   # it waits behind that card
    return "send", rev


def enrolling(conn: sqlite3.Connection, cards: list) -> bool:
    """One of ``cards`` was on the board when it was enrolled (the snapshot is generation 1) and was never sent."""
    waiting = {r[0] for r in conn.execute(
        "SELECT d.key FROM kanban_capture_dirty d WHERE d.kind = 'card' AND d.generation = 1 AND NOT EXISTS ("
        "SELECT 1 FROM kanban_linear_out_sent s WHERE s.kind = 'card' AND s.key = d.key)")}
    return not waiting.isdisjoint(cards)


def _unsent_refusal(conn: sqlite3.Connection, transport: Any, card: str) -> str:
    """t_96dcb9ca: the code that refuses ``card`` while it has no issue in Linear, else ''. A comment or link of it can
    only wait then: its send would have to create that issue. A card that may have one (text of it was about to go out
    once, or its id is not the one reserved here: taken in from Linear, or kept across an unenrol) says ''."""
    enr, state = cap.enrollment(conn), cap._state(conn, "card", card)
    if enr is None or state is None or _rows(conn, card):
        return ""
    rid = _derived_remote_id(enr.enrollment_id, "card", card)
    known = conn.execute("SELECT remote_id FROM kanban_linear_out_sent WHERE kind = 'card' AND key = ?", (card,)).fetchone()
    if known and known[0] != rid:
        return ""
    return _refusal(conn, transport, Revision("card", card, 0, rid, _payload("card", card, state))).partition(": ")[2]


def note_first_send(conn: Any, rev: Revision) -> None:
    """A comment or link is about to create the issue of card ``rev`` before the card's own turn: noted before the send,
    like :func:`_before_send` does, so :func:`_unsent_refusal` never takes that card for one with no issue."""
    with _txn(conn):
        _set_texts(conn, rev.key, _text_values(_guarded(rev.payload) or {}), "sent_hash")


def _flush_keys(conn: sqlite3.Connection, card: str, transport: Any) -> list:
    keys = unconfirmed(conn, card)
    if getattr(transport, "pending_issue_ack", lambda _: False)(card) or write_back(conn, card) is not None:
        # Repair the issue/attachment pair before an older comment can write the same attachment. A released status too:
        # beside a bare record a large board writes no comment, and a batch of those would stop the card before its turn.
        keys.sort(key=lambda item: item[0] != "card")
    elif keys and keys[0][0] != "card" and _unsent_refusal(conn, transport, card):
        # The refused card stops its queue before the comments and links that would write to its issue. An older link
        # from it to another card writes to that card's issue: it keeps its place.
        keys.sort(key=lambda item: item[0] == "comment" or item[1].endswith(f">{card}"))
    return [(kind, key) for kind, key, _ in keys]


def flush(conn: sqlite3.Connection, card: str, transport: Transport, *, comments: Any = None,
          enrollment_id: Optional[str] = None) -> Outcome:
    """Send ``card``'s unconfirmed revisions, oldest key first, under the board sync lock; stop at the first one not
    confirmed. A revision the transport's egress refuses (``transport.refusal``) costs no request: a refused card
    revision stops the card (PENDING with the reason); a refused comment or link stays pending with its reason and
    the card's later revisions still go. Checked at send time, per revision: when ``card`` or a gating parent holds
    a recorded conflict, nothing more is sent (CONFLICT with that hold); a link whose child (the issue it writes to)
    is held that way is skipped, stays pending, and the card's other revisions still go (PENDING ``link_held`` at the
    end). ``comments``: the append coordinator that carries the one hold comment (None: hold, no comment).
    ``enrollment_id``: the enrollment ``transport`` was built for; any other one under the lock sends nothing."""
    sent = done = 0
    skipped = ""
    with board_sync_lock(conn):
        enr = _flush_start(conn, enrollment_id, [card])
        if enr is None:
            return Outcome(PENDING, "enrollment_changed")
        if _conflicted(conn, card):
            return Outcome(CONFLICT, "conflict_recorded")
        for kind, key in _flush_keys(conn, card, transport):
            what, got = _next(conn, enr, transport, card, kind, key)
            if what == "stop":
                return Outcome(*got, sent, done)
            if what == "skip":
                skipped = skipped or got
            if what != "send":
                continue
            status, reason, sends = _deliver(conn, transport, got, comments)
            sent += sends
            if status != CONFIRMED:
                return Outcome(status, reason, sent, done)
            done += 1
        if skipped:
            return Outcome(PENDING, skipped, sent, done)
        # A write committed after a snapshot leaves a newer generation: still pending.
        return Outcome(PENDING if unconfirmed(conn, card) else CONFIRMED, "", sent, done)


def _begin_cards(conn: sqlite3.Connection, transport: Any, cards: list, todo: dict, tally: dict) -> dict[str, Outcome]:
    """:func:`flush_cards`, first batch: the keys and the tally of each card; the outcome of one already in conflict."""
    pace = NEW_COMMENTS_PER_RUN if getattr(transport, "paced", True) else sys.maxsize
    pending_ack = getattr(transport, "pending_issue_ack", None)
    if pending_ack:
        cards.sort(key=lambda key: not pending_ack(key))
    out = {}
    for card in cards:
        if _conflicted(conn, card):
            out[card] = Outcome(CONFLICT, "conflict_recorded")
        else:
            todo[card] = _flush_keys(conn, card, transport)
            tally[card] = [0, 0, "", set(), False, pace, "", todo[card]]
    return out


def flush_cards(conn: sqlite3.Connection, cards: Any, transport: Transport, *, comments: Any = None,
                enrollment_id: Optional[str] = None, yields: bool = False) -> dict[str, Outcome]:
    """B1: :func:`flush` for many cards at O(revisions / batch) requests, the sync lock held for each batch. The cards'
    unconfirmed keys, each card's oldest first, are taken through :func:`_next` (the same local decision) into
    batches of ``transport.batch_size()``. Per batch: ONE read of all of them (``transport.prefetch``); per revision, in
    order, the conflict checks again and :func:`_before_send` (a person edit is held before anything of it is
    queued); ONE aliased mutation request for the rest (``transport.send_batch``); ONE read-back request, retried as
    a whole while a revision still differs; then :func:`_after_send` per revision. Each revision confirms only on its
    own matching read-back, so one failed alias leaves only its revision (and its card) pending; a request with no
    reply leaves the whole batch pending, resent next time under the same ids. A card stops at its first revision
    not confirmed, as in :func:`flush`. When a reply named an alias error, a card stopped without one of its own (a
    server that stops executing a request at its first failed alias) is taken once more in a later batch. At most
    :data:`NEW_COMMENTS_PER_RUN` comments of a card are created; those, or a limit Linear names, end the card's comments
    for this run and nothing else of it (PENDING :data:`COMMENTS_WAIT`: later runs go on with them). Asked before each
    batch, ``transport.quota_hold`` ends the run for every card not done yet (PENDING :data:`PACED`).
    ``{card: Outcome}``; a transport without ``send_batch`` is flushed card by card. ``yields``: a claim's or a verb's
    flush: it costs what its cards cost, whatever the size of the board, and lets linear-sync go first."""
    cards = list(dict.fromkeys(cards))
    if not hasattr(transport, "send_batch"):
        return {c: flush(conn, c, transport, comments=comments, enrollment_id=enrollment_id) for c in cards}
    out: dict[str, Outcome] = {}
    todo: dict[str, list] = {}
    # card -> [sent, confirmed, first skip reason, keys left pending, rolled back by another, comments it may still
    # create, the limit that ended them, its queue in ``todo``]
    tally: dict = {}
    again: set = set()

    def stop(card: str, status: str, reason: str) -> None:
        paced = getattr(transport, "quota_paced", None)
        if paced and reason == "read_failed":
            reason = str(paced)   # not read because nothing is sent now
        if card not in out:
            out[card] = Outcome(status, reason, *tally.get(card, (0, 0))[:2])
        todo.pop(card, None)

    first = True
    while first or todo:
        # Both held per batch, not for the whole run: a claim's flush gets in between, and a credential an agent reads
        # and writes on a card while a long run is under way is known to the batch that would send it.
        with board_sync_lock(conn, yields=yields), sr.one_store_reading():
            enr = _flush_start(conn, enrollment_id, cards if yields else None)
            if enr is None:
                for card in [*todo] if not first else cards:
                    stop(card, PENDING, "enrollment_changed")
                break
            if first:
                first = False
                out.update(_begin_cards(conn, transport, cards, todo, tally))
            _stop_for_quota(transport, todo, stop)
            batch: list = []   # (card, Revision)
            # A rolled-back retry drains in batches of its own, never behind untried work whose own failed alias
            # could roll it back a second time (Prism a1d46460fda0, round 3).
            for card in [c for c in todo if c in again] or list(todo):
                queue = todo[card]
                while queue and len(batch) < transport.batch_size() and card not in out:
                    kind, key = queue.pop(0)
                    if any(rev.kind == kind and rev.key == key for _, rev in batch):
                        continue   # a link is a key of both its cards: once per batch (settled by the read-back)
                    if kind == "comment" and tally[card][5] <= 0:   # before an id is reserved for it
                        tally[card][3].add(key)
                        continue
                    if kind != "card" and getattr(transport, "pending_issue_ack", lambda _: False)(
                            key.partition(">")[2] if kind == "link" else card):
                        if batch:
                            queue.insert(0, (kind, key))
                            break   # read back the card before a dependent write can use its refreshed record
                        dest = key.partition(">")[2] if kind == "link" else card
                        tally[card][2] = tally[card][2] or f"card_record_unverified:{dest}"
                        tally[card][3].add(key)
                        continue
                    what, got = _next(conn, enr, transport, card, kind, key)
                    if what == "stop":
                        stop(card, *got)
                    elif what == "skip":
                        tally[card][2] = tally[card][2] or got
                        tally[card][3].add(key)
                    elif what == "send":
                        batch.append((card, got))
                if len(batch) >= transport.batch_size():
                    break
            alias_error = _send_batch(conn, transport, batch, comments, tally, stop) if batch else False
            for card in dict.fromkeys(c for c, _ in batch):
                done = out.get(card)
                if (done is not None and alias_error and card not in again and done.status == PENDING
                        and tally[card][4] and card not in tally[card][3]):
                    again.add(card)   # stopped behind another revision's failed alias: once more
                    del out[card]
                    todo[card] = tally[card][7] = [(k, key) for k, key in _flush_keys(conn, card, transport)
                                                   if key not in tally[card][3]]
            for card in [c for c in todo if not todo[c]]:   # after the read-back: a link it shares is settled
                stop(card, *_settled(conn, card, tally[card][2], tally[card][5] <= 0, tally[card][6]))
    from hermes_cli import kanban_linear_person as person
    person.announce(conn, transport)
    return out


def _stop_for_quota(transport: Any, todo: dict, stop: Any) -> None:
    """Before a batch: while the transport may send nothing more, every card left in ``todo`` waits for a later run."""
    hold = getattr(transport, "quota_hold", lambda: "")() if todo else ""
    for card in [*todo] if hold else ():
        stop(card, PENDING, hold)


def _settled(conn: sqlite3.Connection, card: str, skipped: str, ended: bool = False, limit: str = "") -> tuple[str, str]:
    """A card with nothing left to send: pending with its first skip reason, pending for comments that wait for a later
    run (``ended``: this one created no more; ``limit``: why) or for a write committed after its snapshot (a newer
    generation), else confirmed."""
    if skipped:
        return PENDING, skipped
    left = unconfirmed(conn, card)
    waiting = sum(kind == "comment" for kind, _, _ in left) if ended else 0
    if waiting and limit == COMMENTS_FULL:
        return PENDING, f"{COMMENTS_FULL}: Linear takes no more on this card's issue; {waiting} comment(s) not sent"
    if waiting:
        return PENDING, f"{COMMENTS_WAIT}: {waiting} comment(s) go out in later runs"
    return (PENDING if left else CONFIRMED), ""


def _read_back(conn: sqlite3.Connection, transport: Any, sent: list, unsent: set) -> dict:
    """``{index in sent: what Linear holds}`` after a batch, read again while a revision not in ``unsent`` differs. For
    one its card's refused text turned away nothing went out: its pre-read stands. One that still differed when the
    reads were cut short is left out: an old read is no proof of a conflict."""
    after: dict = {i: sent[i][2] for i in getattr(transport, "turned_away", ())}
    waiting = [i for i in range(len(sent)) if i not in after]
    for attempt in range(transport.read_attempts()):
        try:
            transport.prefetch([sent[i][1] for i in waiting], attempt=attempt)
        except Exception:   # health: allow BLE001 -- whatever stopped the read, the caller says read_failed
            for i in waiting:
                after.pop(i, None)
            break
        still = []
        for i in waiting:
            rev = sent[i][1]
            try:
                after[i] = transport.read(rev.kind, rev.remote_id)
            except Exception:   # health: allow BLE001 -- the same
                after.pop(i, None)
            if i not in unsent and not _matches(after.get(i), rev.payload, _loose(conn, rev)):
                still.append(i)
        waiting = still
        if not waiting:
            break
    return after


def _written_card(card: str, rev: Revision) -> str:
    """The card whose issue ``rev``, a revision of ``card``, writes to: a link lives on its child's."""
    return rev.key.partition(">")[2] if rev.kind == "link" else card


def _restore_archived(transport: Any, batch: list) -> dict:
    """t_f80c0382: each open card's archived issue is restored before anything is decided on it: ``{card: why not}``."""
    return getattr(transport, "restore_archived", lambda _: {})([_written_card(*item) for item in batch])


def _send_batch(conn: sqlite3.Connection, transport: Any, batch: list, comments: Any, tally: dict, stop: Any) -> bool:
    """One batch of :func:`flush_cards`: read, decide, send, read back. True when the reply named an alias error."""
    from hermes_cli import kanban_linear_checkpoint as cp, kanban_linear_person as person
    cp.before_send(conn, transport)
    try:
        try:
            transport.prefetch([rev for _, rev in batch])
            archived = _restore_archived(transport, batch)
        except Exception:
            for card, _ in batch:
                stop(card, PENDING, "read_failed")
            return False
        to_send: list = []   # (card, Revision, pre-read)
        held: set = set()
        over: dict = {}   # see kanban_linear_parts.no_place

        def blocked(card: str, rev: Revision) -> bool:
            """A hold recorded by now (an earlier revision of this batch may have recorded one) stops it, and so does
            an issue that stays archived."""
            hold = conflict_hold(conn, card)
            dest = _written_card(card, rev)
            dest_hold = archived.get(dest) or (conflict_hold(conn, dest) if dest != card else None)
            if hold or (dest_hold and dest == card):
                held.add(card)
                stop(card, *((CONFLICT, hold) if hold else (PENDING, dest_hold)))
            elif dest_hold:
                tally[card][2] = tally[card][2] or f"link_held ({dest}: {dest_hold})"
                tally[card][3].add(rev.key)
            return bool(hold or dest_hold)

        for card, rev in person.still_due(conn, transport, batch, tally):
            if card in held or blocked(card, rev):
                continue
            try:
                remote = transport.read(rev.kind, rev.remote_id)
            except Exception:
                held.add(card)
                stop(card, PENDING, "read_failed")
                continue
            rev, remote, decided = person.decide(conn, transport, rev, remote, comments)
            if decided is None and rev.kind == "comment" and remote is None:   # it will be created
                if pt.no_place(conn, transport, card, rev.key, over, tally[card]):
                    continue
                if tally[card][5] <= 0:
                    tally[card][3].add(rev.key)
                    continue
                tally[card][5] -= 1
            if decided is None:
                to_send.append((card, rev, remote))
            elif decided[0] == CONFIRMED:
                tally[card][1] += 1
            else:
                held.add(card)
                stop(card, *decided)
        # a hold found later in the batch (a gating parent's person edit read after its child was queued) stops
        # what was queued before it: nothing is sent for a card held as of the send
        to_send = [t for t in to_send if not blocked(t[0], t[1])]
        if not to_send:
            return False
        alias_error = False
        own: set = set()   # revisions that failed on their own (their alias, or a refusal): not resent this flush
        receipts, answered = cp.take_receipts(conn, transport, [rev for _, rev, _ in to_send]), True
        try:
            raised, alias_error = transport.send_batch([rev for _, rev, _ in to_send])
            own = set(raised)
        except Exception as exc:   # no usable reply: every revision of the batch is uncertain
            answered = False
            raised = {i: f"send_uncertain: {type(exc).__name__}" for i in range(len(to_send))}
        limited = {i: code for i in own if (code := getattr(transport, "comment_limited", lambda _: "")(raised[i]))}
        unsent = {i for i in own if i in limited or getattr(transport, "size_refused", lambda _: False)(raised[i])}
        for card, _rev, _ in to_send:
            tally[card][0] += 1
        after = _read_back(conn, transport, to_send, unsent)
        person.give_up(conn, transport, to_send, after)
        for i, (card, rev, before) in enumerate(to_send):
            if answered and i in after:
                cp.put_back(conn, receipts, rev, after[i])
            if i in limited:
                pt.limited_comment(conn, transport, card, rev.key, limited[i], tally[card])
                continue
            if i in unsent:
                if rev.kind == "card":
                    stop(card, PENDING, raised[i])
                else:
                    tally[card][2] = tally[card][2] or raised[i]
                    tally[card][3].add(rev.key)
                continue
            if after.get(i) is None:   # not read, or a good reply without its issue: neither says anything of the send
                person.landed_unread(conn, transport, rev, i in getattr(transport, "priority_taken", ()), i in raised or alias_error)
            if i not in after:
                stop(card, PENDING, "read_failed")
                continue
            # a reply naming another alias's error may have applied none of this one (live Linear rolls the whole
            # request back; a serial server stops at the failed alias): an unchanged read-back is an unapplied write
            status, reason = _after_send(conn, rev, before, after[i], i in raised or alias_error, comments, transport)
            if status == CONFIRMED:
                tally[card][1] += 1
                continue
            if i in own and status == PENDING:   # left out of the same-flush retry; a card revision: no retry
                tally[card][2] = tally[card][2] or raised[i]
                tally[card][3].add(rev.key)
            elif alias_error and status == PENDING and reason in ("readback_absent", "send_uncertain"):
                tally[card][4] = True   # unapplied only because of another alias: retried, whatever the card's outcome
            stop(card, status, raised[i] if i in raised and status == PENDING else reason)
        return alias_error
    finally:
        transport.end_batch()


def mark_card(conn: sqlite3.Connection, card: str) -> None:
    """The next flush sends ``card`` though no captured column of it changed. Inside the caller's transaction."""
    conn.execute("UPDATE kanban_capture_meta SET revision = revision + 1")
    conn.execute("INSERT INTO kanban_capture_dirty (kind, key, generation) SELECT 'card', ?, revision "
                 "FROM kanban_capture_meta WHERE 1 ON CONFLICT (kind, key) DO UPDATE SET "
                 "generation = excluded.generation", (card,))


def clear_conflict(conn: sqlite3.Connection, card: str, transport: Transport, *, stands: str) -> dict:
    """Explicitly clear ``card``'s conflict once two reads of its Linear text agree; ``stands`` records which text
    stands. ``agent``: the next flush sends the agent's text over what was found. ``person``: the found text is
    applied to the local card and the conflict cleared in ONE local transaction; the card is then pending until a
    flush reads Linear back equal to it. H1: ``person`` over a Linear description led by ``origin:`` is refused
    (:data:`REFUSE_ORIGIN_LINE`); ``agent`` marks the card for the next flush, which sends the local text. An issue
    without our record: ``kanban_linear_person.release_unrecorded``."""
    if stands not in ("agent", "person"):
        raise ValueError("stands must be 'agent' or 'person'")
    with board_sync_lock(conn):
        if not conn.execute("SELECT 1 FROM kanban_linear_out_conflict WHERE kind = 'card' AND key = ?",
                            (card,)).fetchone():
            raise LinearOutRefused("linear_no_conflict", f"refused: {card} has no recorded conflict; nothing changed")
        row = conn.execute("SELECT remote_id FROM kanban_linear_out_sent WHERE kind = 'card' AND key = ?",
                           (card,)).fetchone()
        first, second = (transport.read("card", str(row[0])) if row else None for _ in range(2))
        reason = str(conn.execute("SELECT reason FROM kanban_linear_out_conflict WHERE kind = 'card' AND key = ?",
                                  (card,)).fetchone()[0])
        from hermes_cli import kanban_linear_moves as moves, kanban_linear_person as person
        unrecorded = person.release_unrecorded(transport, card, row and str(row[0]), reason, stands)
        if unrecorded is not None:
            first = second = unrecorded
        found = _texts(first)
        if first is None or found is None or first != second:
            raise LinearOutRefused("linear_conflict_unstable", f"refused: {card}'s Linear text is not stable or absent")
        if reason.startswith("status_request ") or first.get("status_request") not in (None, write_back(conn, card)):
            return moves.release(conn, card, reason, first, stands)
        live = _guarded(first)
        # B3: the found tuple becomes the confirmed one. Priority is a held field when the hold named it or Linear's
        # bucket is off the confirmed one now: ``person`` takes Linear's value (its bucket, read whatever it now
        # equals), ``agent`` sends the local one over it. Otherwise the local priority stands either way.
        prior = _rows(conn, card).get("priority", (None,))[0]
        prior = first.get("initial_priority", prior)
        held_priority = " priority " in f"{reason} " or (
            prior is not None and prior != _guard("priority", live["priority"]))
        if getattr(transport, "person_edits", False):
            return person.release(conn, transport, card, reason, first, stands)
        # H1: the read put the card's current local header on Linear's text; only that comes off for the baseline,
        # and ``person`` keeps it on the local body. A Linear text led by ``origin:`` is never applied.
        before = (cap._state(conn, "card", card) or {}).get("body")
        if stands == "person":   # t_1e895c38: what the mark of a masked text hides is back
            restored = found if origin_in_linear(found["body"], before) else km.imported(conn, card, found, before)
            if restored is None:
                raise LinearOutRefused(REFUSE_MARK, f"refused: the mark '{km.MARK}' in {card}'s Linear "
                                       "text was changed or removed; put it back in Linear, then release again, "
                                       "or let the agent's text stand")
            found, live = restored, {**(live or {}), **restored}
        with _txn(conn):
            local = (cap._state(conn, "card", card) or {}).get("body")   # in here: an agent's edit until now is in it
            origin = origin_in_linear(found["body"], local)
            if stands == "person" and origin:
                raise LinearOutRefused(REFUSE_ORIGIN_LINE, f"refused: {card}'s Linear description begins with an "
                                       "'origin:' line; change that first line in Linear, then release again")
            if first.get("ack_issue") and not first.get("ack_observed"):
                raise LinearOutRefused("linear_conflict_unstable", "missing issue state at release")
            baseline = _text_values(live, local, remote=True)
            if not held_priority and "initial_priority" in first:
                baseline.pop("priority", None)
            if first.get("ack_issue"):
                conn.execute("UPDATE kanban_linear_out_issue_ack SET title_hash=?, body_hash=?, status=?, priority=? "
                             "WHERE linear_id=?", (*first["ack_observed"], first["ack_issue"]))
            km.keep(conn, card, baseline)
            _set_texts(conn, card, baseline, "hash")
            if stands == "agent" and origin:   # H1: this release, and only it, lets the agent's text over the line
                conn.execute("INSERT OR IGNORE INTO kanban_linear_out_agent_release (card) VALUES (?)", (card,))
            if stands == "agent" and cap.enrollment(conn) is not None:
                mark_card(conn, card)   # sent by the next flush even when no local edit is pending (an inbound hold)
            if stands == "person":
                conn.execute("UPDATE tasks SET title = ?, body = ?, priority = CASE WHEN ? THEN ? ELSE priority END WHERE id = ?",
                             (found["title"], found["body"], held_priority and "priority" in baseline, live["priority"], card))
                kb.sync_body(conn, card, found["body"], local or "")
            conn.execute("DELETE FROM kanban_linear_out_conflict WHERE kind = 'card' AND key = ?", (card,))
    return {**found, "over": person.going_over(conn, card, unrecorded is not None)}


def _gating_parents(conn: sqlite3.Connection, task_id: str) -> list[str]:
    return [str(pid) for pid in kb.gating_parents(conn, task_id)]


def conflict_hold(conn: sqlite3.Connection, card: str) -> Optional[str]:
    """:data:`REFUSE_CONFLICT` when ``card`` holds a recorded conflict, else its :func:`drift_stop`, else
    :data:`REFUSE_PARENT_CONFLICT` when a gating parent holds a conflict, else None. Local only."""
    if _conflicted(conn, card):
        return REFUSE_CONFLICT
    if stop := drift_stop(conn, card):
        return stop
    return REFUSE_PARENT_CONFLICT if any(_conflicted(conn, p) for p in _gating_parents(conn, card)) else None


def sendable(conn: sqlite3.Connection, card: str) -> bool:
    """The local pre-filter, before any network call: ``card`` has an unconfirmed revision and neither it nor a
    gating parent holds a recorded conflict. :func:`after_verb`, the claim door's flush and ``linear-sync`` filter
    their cards through it so a transport is bound only when a card passes. It does not stop a send: :func:`flush`
    decides that per revision, under the sync lock, for the card the revision writes to."""
    return conflict_hold(conn, card) is None and bool(unconfirmed(conn, card))


@dataclass(frozen=True)
class Gate:
    """An enrolled board for this process: pass it to a kanban verb as ``linear_out=``."""

    transport: Transport
    enrollment_id: Optional[str] = None   # set by linear_gate: a flush for this gate checks it under the sync lock
    real_text: bool = False   # the board's approval: which size cap a comment has
    deferred: bool = False   # B2, the board's ``send: deferred``: a verb sends nothing; linear-sync and the claim do

    claim_snapshot: Optional[tuple] = None
    completed_blockers: tuple = ()
    claim_denied: Optional[str] = None
    claim_denied_detail: str = ""   # LinearOutRefused.detail of that refusal
    claim_denied_why: Optional[dict] = None   # kanban_linear_refusal.why of that refusal

    def _enrollment(self, conn: sqlite3.Connection) -> cap.Enrollment:
        enr = cap.enrollment(conn)
        if enr is None:
            raise cap.CaptureUnsupported("linear_out gate on a board that is not enrolled for capture")
        return cap._verify(conn, enr.namespace, enr.enrollment_id)

    def claim_refusal(self, conn: sqlite3.Connection, task_id: str) -> Optional[str]:
        """The fixed reason ``task_id`` may not be claimed, or None. Runs inside the claim's write txn. Conflicts come
        first (the card's, then a gating parent's), so a caller never flushes on a card it could not claim anyway."""
        self._enrollment(conn)
        if self.claim_denied:
            return self.claim_denied
        blocked = _blocker_refusal(conn, self.completed_blockers, self.real_text)
        if blocked:
            return blocked
        if self.claim_snapshot is not None and self.claim_snapshot != _claim_snapshot(conn, task_id):
            return "linear_observation_stale"
        held = conflict_hold(conn, task_id)
        if held:
            return held
        parents = _gating_parents(conn, task_id)
        if not recoverable_task_id(task_id):   # not only at send: an older run may have confirmed the card
            return CARD_ID
        if not all(recoverable_task_id(p) for p in parents):
            return PARENT_CARD_ID
        if rf.holds_claim(conn, task_id, self.real_text):
            return REFUSE_PENDING
        return REFUSE_PARENT_PENDING if any(rf.holds_claim(conn, p, self.real_text) for p in parents) else None

    def rejection(self, conn: sqlite3.Connection, task_id: str, refusal: str) -> dict:
        """The ``claim_rejected`` payload for ``refusal``: the fixed reason, plus the exception behind it if any, plus
        what was unsent (``kanban_linear_refusal.why``)."""
        detail, why = (self.claim_denied_detail, self.claim_denied_why) if refusal == self.claim_denied else ("", None)
        why = rf.why(conn, task_id, refusal, self.real_text) if why is None else why
        return {"reason": refusal, **({"detail": detail} if detail else {}), **why}


FLUSH_BUDGET_SECONDS = 15.0  # the total a verb or a claim waits for its flush; the local change stands either way
INLINE_CARDS = 10   # W6 F2: the most cards one verb flushes inline (its targeted card first); the rest wait for sync
LEFT_FOR_SYNC = "left_for_sync"
DEFERRED = "deferred"   # B2: a verb on a ``send: deferred`` board left its revisions for linear-sync and the claim door


class _Unavailable:
    """The transport when it cannot be built: every read raises, so a flush leaves the card pending."""

    def __init__(self, why: str) -> None:
        self.why = why

    def send(self, revision: Revision) -> Any:
        raise RuntimeError(self.why)

    def read(self, kind: str, remote_id: str) -> Optional[dict]:
        raise RuntimeError(self.why)


def _board_of(conn: sqlite3.Connection) -> Optional[str]:
    """The board that owns ``conn``'s file (enrol only: the slug written in the owner row), or None."""
    from hermes_cli.kanban_db_board_registry import board_for_conn
    return board_for_conn(conn)


def _board_file(board: str) -> Optional[str]:
    """The layout file of ``board`` (the pin's file for the pinned slug), or None."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_board_registry import PINNED_SLUG, raw_db_pin
    if board == PINNED_SLUG:
        return raw_db_pin() or None
    try:
        slug = kb._normalize_board_slug(board)
    except ValueError:
        return None
    return str(kb._board_db_path_ignoring_pin(slug)) if slug else None


def _same_file(conn: sqlite3.Connection, path: Optional[str]) -> bool:
    """``conn``'s OPEN file (its recorded identity; else the identity of its path now) is the file at ``path``, under
    the same name: a hard link is the same inode with its own WAL, SHM and sync lock, so a file with more than one
    link must also resolve to the same path (a symlink does; case and firmlink aliases need a single link)."""
    import os
    from pathlib import Path
    from hermes_cli import kanban_db as kb
    if not path:
        return False
    here = getattr(conn, "_hermes_open_identity", None) or kb._path_identity(Path(board_path(conn)))
    if here is None or here != kb._path_identity(Path(path)):
        return False
    try:
        return os.path.realpath(board_path(conn)) == os.path.realpath(path) or os.stat(path).st_nlink == 1
    except OSError:
        return False


def linear_settings(conn: sqlite3.Connection) -> Optional[tuple[str, dict, cap.Enrollment]]:
    """THE check whether the file ``conn`` has open is a Linear board, decided by the file itself. No outbound owner
    row (``kanban_linear_out_meta``, written at enrol), or one of a board ``linear-off`` switched off: not one, None. A row: ``(board, settings,
    enrollment)`` with the settings of the STORED board from the board owner's effective config, else refused as
    :data:`REFUSE_REPAIR`, never treated as unset: OUT tables of no live enrollment, no complete linear config for
    the stored board, a namespace other than the capture's, or a file that is not the stored board's own file (an
    imported copy, a moved board)."""
    from hermes_cli.kanban_backend_setting import linear_enrollment
    owner = _owner_row(conn)
    if owner is None or lsw.off(owner[1]):
        return None
    enrollment_id, board = owner

    def repair(why: str) -> LinearOutRefused:
        return LinearOutRefused(REFUSE_REPAIR, f"refused ({REFUSE_REPAIR}): this board file is enrolled for Linear"
                                f"{f' as {board}' if board else ''} but {why}; it needs repair (unenrol, then enroll)")

    enr = cap.enrollment(conn)
    if not enrollment_id or enr is None or enr.enrollment_id != enrollment_id:
        raise repair("its outbound state belongs to no live enrollment of this file")
    try:
        settings = linear_enrollment(board, strict=True) if board else None
    except ValueError as exc:
        raise LinearOutRefused(REFUSE_REPAIR, f"refused: kanban.linear.boards.{board}.{exc}") from exc
    if settings is None:
        raise repair(f"kanban.backend.boards.{board or '<none>'} is not linear with a complete kanban.linear entry")
    if settings["namespace"] != enr.namespace:
        raise repair(f"its capture namespace is not kanban.linear.boards.{board}.namespace")
    if not _same_file(conn, _board_file(board)):
        raise repair(f"the open file is not board {board}'s own file (a copy or a moved board)")
    return board, settings, enr


def linear_gate(conn: sqlite3.Connection, *, build: Any = None) -> Optional[Gate]:
    """The gate of the board file ``conn`` has open, None if never enrolled for Linear; refused by :func:`linear_settings` and
    ``person.refuse_claim``. ``build``: for tests. A failing build is a transport whose reads raise (cards stay pending)."""
    from hermes_cli import kanban_linear_person as person
    if (found := linear_settings(conn)) is None:
        return None
    board, settings, enr = found
    person.refuse_claim(conn, settings)
    try:
        cap.upgrade_link_capture(conn, namespace=enr.namespace, enrollment_id=enr.enrollment_id)
    except cap.CaptureUnsupported as exc:
        raise LinearOutRefused(REFUSE_REPAIR, str(exc)) from exc
    try:
        if build is None:
            from hermes_cli.kanban_linear_transport import build
        transport = build(settings)
        transport.board, transport.waits = board, False   # a claim or an inline verb never sleeps, ``bind``'s viewer query included
    except Exception as exc:
        transport = _Unavailable(f"transport_unavailable: {type(exc).__name__}")
    return Gate(transport, enr.enrollment_id, bool(settings.get("real_text")), settings.get("send") == "deferred")


def _flush_bounded(path: str, gate: Gate, cards: Any, limit: Optional[int] = None) -> list[tuple[str, str]]:
    """Flush the :func:`sendable` ones of ``cards`` (in the order given) on a connection of its own, for ``gate``'s
    enrollment only, for at most :data:`FLUSH_BUDGET_SECONDS` in total. Returns ``(status, reason)`` for every card
    not confirmed: a held card as ``(CONFLICT, "<card>: <hold>")`` with nothing sent, ``(PENDING, "timeout")`` when
    the budget ran out. ``limit``: at most that many cards are flushed; each sendable card past it is returned as
    ``(PENDING, "<card>: LEFT_FOR_SYNC")`` with nothing sent."""
    import contextvars
    import threading
    from pathlib import Path
    from hermes_cli import kanban_db_connect as kbc
    found: list[tuple[str, str]] = []

    def run() -> None:
        try:
            conn = kbc.connect(Path(path))
        except Exception as exc:
            found.append((PENDING, f"board_unreadable: {type(exc).__name__}"))
            return
        try:
            todo = []
            for card in dict.fromkeys(cards):   # local decision first: a held or confirmed card reaches no transport
                held = conflict_hold(conn, card)
                if held:
                    found.append((CONFLICT, f"{card}: {held}"))
                elif sendable(conn, card):
                    todo.append(card)
            if limit is not None and len(todo) > limit:   # W6 F2: the rest wait for linear-sync and the claim door
                found.extend((PENDING, f"{card}: {LEFT_FOR_SYNC}") for card in todo[limit:])
                todo = todo[:limit]
            if not todo:
                return
            # the real transport works on the board's OUT tables: bound to THIS connection, only when there is work
            bind = getattr(gate.transport, "bind", None)
            transport: Any = bind(conn) if bind else gate.transport
            outs = flush_cards(conn, todo, transport, enrollment_id=gate.enrollment_id, yields=True)   # B1: in batches
            for card in todo:
                out = outs[card]
                if out.status != CONFIRMED:
                    found.append((out.status, f"{card}: {out.reason or 'newer_write'}"))
        except Exception as exc:
            found.append((PENDING, str(exc) if getattr(exc, "code", "") == PACED else f"flush_failed: {type(exc).__name__}"))
        finally:
            conn.close()

    ctx = contextvars.copy_context()   # the caller's delegated-child fence follows the flush onto its thread
    worker = threading.Thread(target=ctx.run, args=(run,), name="kanban-linear-flush", daemon=True)
    worker.start()
    worker.join(FLUSH_BUDGET_SECONDS)
    if worker.is_alive():
        return [(PENDING, "timeout"), *(f for f in list(found) if f[1].endswith(f": {LEFT_FOR_SYNC}"))]
    return found


def _claim_snapshot(conn, task_id):
    return conn.execute(
        "SELECT m.enrollment_id, s.key, s.remote_id, c.generation FROM kanban_linear_out_meta m "
        "JOIN kanban_linear_out_sent s ON s.kind='card' AND s.key=? "
        "JOIN kanban_linear_out_confirmed c ON c.kind=s.kind AND c.key=s.key", (task_id,)
    ).fetchone()


def _blocker_refusal(conn, blockers, real_text) -> Optional[str]:
    """Remote Done alone cannot release work. Resolve native v4 and projected v5 IDs under the claim transaction.
    The resolved card is a gating parent like a linked one, so the card id rule holds for it too."""
    for iid in blockers:
        projected = str(uuid.UUID(iid, version=5))
        rows = conn.execute("SELECT key FROM kanban_linear_out_sent WHERE kind='card' AND remote_id IN (?, ?)",
                            (iid, projected)).fetchall()
        if len(rows) != 1:
            return "linear_native_blocked"
        parent = rows[0][0]
        if not recoverable_task_id(parent):
            return PARENT_CARD_ID
        if (cap._state(conn, "card", parent) or {}).get("status") != "done" or conflict_hold(conn, parent) \
                or rf.holds_claim(conn, parent, real_text):
            return "linear_native_blocked"
    return None


def _observe_claim(conn, task_id, gate):
    """Read outside the write txn; recheck the local binding and generation in the atomic claim."""
    from hermes_cli import kanban_linear_relations as relations, kanban_linear_unarchive as unarchive
    from hermes_cli.kanban_linear_transport import linear_id
    snapshot = _claim_snapshot(conn, task_id)
    if not snapshot or snapshot[0] != gate.enrollment_id:
        raise LinearOutRefused(REFUSE_PENDING, f"cannot claim {task_id}: {REFUSE_PENDING}")
    try:
        tr = gate.transport.bind(conn)
        obs = tr.observe_native(linear_id(snapshot[2]))
        if not obs.complete and obs.reason == unarchive.ISSUE_ARCHIVED:   # t_f80c0382: restored when ours, then read again
            stays = tr.restore_archived([task_id])
            if stays:
                raise LinearOutRefused("linear_native_unknown", stays[task_id])
            obs = tr.observe_native(linear_id(snapshot[2]))
    except Exception as exc:
        if getattr(exc, "code", "") == PACED:
            raise LinearOutRefused(PACED, f"cannot claim {task_id}: {exc}", getattr(exc, "detail", "")) from exc
        from agent.redact import redact_sensitive_text  # the detail reaches task events, the log and the inbox
        # Redact before flattening: some of the redactor's rules match only at the start of a line.
        message = " ".join(redact_sensitive_text(str(exc), force=True, redact_url_credentials=True).split())
        detail = f"{type(exc).__name__}: {message[:160]}"
        raise LinearOutRefused("linear_native_unknown", "linear_native_unknown", detail) from exc
    if not obs.complete or obs.blocked_by is None:
        raise LinearOutRefused("linear_native_unknown", "linear_native_unknown")
    if waits := relations.stops_claim(conn, task_id, linear_id(snapshot[2]), obs.blocked_by):   # t_51c4e13b
        raise LinearOutRefused("linear_native_blocked", "linear_native_blocked", waits if tr.relations else "")
    local = cap._state(conn, "card", task_id)
    if not local or obs.state_name != local["status"].capitalize():
        raise LinearOutRefused("linear_status_request", "linear_status_request")
    return replace(gate, claim_snapshot=snapshot, completed_blockers=tuple(b.blocker_id for b in obs.blocked_by if b.completed))


def gated_claim(conn: sqlite3.Connection, task_id: str, claim: Any, *, build: Any = None, **kw) -> Any:
    """The one claim door on a linear board (reached through ``kanban_db.gated_claim``). In order: a recorded conflict
    on the card, then on a gating parent, refuses with no flush started; unconfirmed revisions (the card's, a gating
    parent's) are flushed once, bounded, so a revision the caller itself just wrote is confirmed before the claim is
    judged; then ``claim`` runs with the gate. A refusal raises :class:`LinearOutRefused` with its typed reason;
    :data:`PACED` (and until when) says that Linear's request quota held it, and a later dispatch tick asks again."""
    gate = linear_gate(conn, build=build)
    if gate is None:
        return claim(conn, task_id, **kw)
    from hermes_cli.kanban_db import _assert_not_delegated_child_mutation
    _assert_not_delegated_child_mutation(board_path(conn))  # no pre-claim I/O from a fenced caller
    paced, left = "", None
    if gate.claim_refusal(conn, task_id) in (REFUSE_PENDING, REFUSE_PARENT_PENDING):
        cards = [c for c in (task_id, *_gating_parents(conn, task_id)) if card_state(conn, c) == PENDING]
        left = _flush_bounded(board_path(conn), gate, cards)
        paced = next((why.partition(f"{PACED}: ")[2] for _, why in left if f"{PACED}: " in why), "")
    refusal, detail = gate.claim_refusal(conn, task_id), ""
    why = rf.why(conn, task_id, refusal, gate.real_text, left)
    if paced and refusal in (REFUSE_PENDING, REFUSE_PARENT_PENDING):
        refusal, detail = PACED, paced
    if not refusal:
        try:
            gate = _observe_claim(conn, task_id, gate)
        except LinearOutRefused as exc:
            refusal, detail = exc.code, exc.detail
    if refusal:  # keep the rejection event in the normal atomic claim, even if a concurrent sync settles
        gate = replace(gate, claim_denied=refusal, claim_denied_detail=detail, claim_denied_why=why)
    task = claim(conn, task_id, linear_out=gate, **kw)
    refusal = None if task is not None else gate.claim_refusal(conn, task_id)
    if refusal:
        raise LinearOutRefused(refusal, f"cannot claim {task_id}: {refusal}" + (f" {detail}" if refusal == PACED else ""),
                               detail)
    return task


@dataclass(frozen=True)
class VerbMark:
    path: str
    gate: Optional[Gate]
    revision: int
    error: str = ""   # the board cannot be flushed (REFUSE_REPAIR): reported as pending, never skipped


def verb_marks(target: Optional[str] = None) -> list[VerbMark]:
    """Before a verb: for every board the owner's config writes ``linear`` (opened by slug, aliases followed) and the
    board file the verb targets (``target``, configured or not), when :func:`linear_gate` finds the opened FILE is a
    Linear board: its file, Gate (or repair error) and capture revision, one mark per file. The verb may write any
    of them (a parent-routed create); the cards to flush come from capture, not from arguments."""
    import contextlib
    from pathlib import Path
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    marks: dict[Any, VerbMark] = {}
    for slug, file in [*((slug, None) for slug in kb.linear_backend_boards()), *([(None, target)] if target else [])]:
        try:
            # The file itself, not board_exists(): that reports ``default`` as existing always, and the writable
            # connect below would create an empty execution DB in a config-only recovery home.
            if not (kb.kanban_db_path(slug) if slug else Path(file)).exists():
                continue
            with contextlib.closing(kbc.connect(board=slug) if slug else kbc.connect(Path(file))) as conn:
                path = board_path(conn)
                try:
                    gate, error = linear_gate(conn), ""
                except LinearOutRefused as exc:
                    gate, error = None, exc.code
                if gate is not None or error:   # a repair mark keeps its revision: reported only if the verb wrote there
                    rev = conn.execute("SELECT revision FROM kanban_capture_meta").fetchone()[0]
                    key = getattr(conn, "_hermes_open_identity", None) or kb._path_identity(Path(path)) or path
                    marks.setdefault(key, VerbMark(path, gate, int(rev), error))
        except Exception:
            continue    # the verb's own error is the one shown
    return list(marks.values())


def _verb_cards(conn: sqlite3.Connection, since: int, targets: Any) -> list[str]:
    """The cards with a captured generation newer than ``since``: the verb's ``targets`` among them first, then the
    rest by the generation the verb first wrote them at."""
    from hermes_cli.kanban_linear_rebuild import unconfirmed as dirty
    gens = {f"{k}:{key}": int(g) for k, key, g in conn.execute(
        "SELECT kind, key, generation FROM kanban_capture_dirty WHERE generation > ?", (since,))}
    first: dict[str, int] = {}
    for ref, cards in dirty(conn, since=since).items():
        for c in cards:
            first[c] = min(first.get(c, gens.get(ref, 0)), gens.get(ref, 0))
    lead = [t for t in dict.fromkeys(targets or ()) if t in first]
    return lead + sorted((c for c in first if c not in lead), key=lambda c: (first[c], c))


def after_verb(marks: list[VerbMark], targets: Any = ()) -> Optional[dict]:
    """After the verb committed: on each marked board whose capture revision moved since the mark (the verb wrote
    there), flush the cards whose captured generation is newer than the mark, and nothing else: at most
    :data:`INLINE_CARDS` of them per board, the verb's ``targets`` (the card ids it was given) first. The others stay
    pending for ``linear-sync`` and the claim door. A returned card id
    is not a reason to flush: an idempotent retry that changes nothing (a create replayed by its idempotency key)
    sends nothing and returns no receipt, even when that card is still pending; the claim door confirms such a card
    before any claim of it, and ``linear-sync`` confirms it on demand. B2: on a ``send: deferred`` board
    (``Gate.deferred``) nothing is flushed and no request is made; a written card still unconfirmed is reported as
    ``(PENDING, DEFERRED)`` (a held one as its conflict), and ``linear-sync`` and the claim door send it. The receipt
    ``{"status": "pending"|"conflict", "reason": ..., "left": <cards left for linear-sync, when any>}``, or None
    when all are confirmed."""
    import contextlib
    from pathlib import Path
    from hermes_cli import kanban_db_connect as kbc
    found: list[tuple[str, str]] = []
    for mark in marks:
        try:
            with contextlib.closing(kbc.connect(Path(mark.path))) as conn:
                enr = cap.enrollment(conn)   # None: the verb unenrolled this board (linear-unenrol), nothing to send
                if enr is None or enr.revision == mark.revision:
                    continue
                cards = _verb_cards(conn, mark.revision, targets)
                if mark.gate is not None and mark.gate.deferred:   # B2: the local decision only, nothing is sent
                    held = [(CONFLICT, f"{c}: {h}") for c in cards for h in [conflict_hold(conn, c)] if h]
                    found += held + ([(PENDING, DEFERRED)] if any(sendable(conn, c) for c in cards) else [])
                    continue
        except Exception as exc:
            found.append((PENDING, f"board_unreadable: {type(exc).__name__}"))
            continue
        if mark.gate is None:   # needs repair: pending, but only for a verb that wrote a card there
            found += [(PENDING, mark.error)] if cards else []
            continue
        found += _flush_bounded(mark.path, mark.gate, cards, limit=INLINE_CARDS)
    if not found:
        return None
    left = sum(1 for f in found if f[1].endswith(f": {LEFT_FOR_SYNC}"))
    other = [f for f in found if not f[1].endswith(f": {LEFT_FOR_SYNC}")]
    status, reason = next((f for f in other if f[0] == CONFLICT), other[0] if other else (
        PENDING, f"{LEFT_FOR_SYNC}: past the inline cap of {INLINE_CARDS} cards"))
    return {"status": status, "reason": reason, **({"left": left} if left else {})}
