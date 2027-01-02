"""Card close conditions (D1). No row means merge; these writers never close the card."""
from __future__ import annotations

import argparse
import json
import logging
import math
import os
import re
import secrets
import sqlite3
import time
from collections.abc import Iterable
from contextlib import closing, nullcontext
from dataclasses import dataclass, replace

from hermes_cli import kanban_journal, kanban_records as rec, kanban_sign_grants as grants
from hermes_cli import kanban_close_on_guard as guard

_CHOICES = '--close-when merge, manual, or "evidence: <observation>"'
_DONE = re.compile(r"^[ \t#>*_-]*done[ \t]+when\b", re.I | re.M)
# Scheduler job ids, not caller-supplied actor names (review-merge-pass and review-card-closer).
_CLOSERS = {"c6c86efd0ac8", "1cd274c546db"}
JOURNAL_KIND = "close_condition"
EVENT_KIND = "close_record"
_NEWEST_EVENTS = 10_000   # among so many of a snapshot's newest events replay looks for one that has a journal line
_KINDS, _STATES = ("merge", "manual", "evidence"), ("open", "met", "waived")
# What one odd row can raise: a constraint, a value SQLite cannot take, text that is not UTF-8 (a ValueError). Anything
# else is a fault of the file or the disk.
_ODD_ROW = (sqlite3.IntegrityError, sqlite3.DataError, sqlite3.InterfaceError, sqlite3.ProgrammingError, OverflowError,
            ValueError)


@dataclass(frozen=True)
class CloseCondition:
    task_id: str
    kind: str
    detail: str | None
    state: str
    evidence: str | None
    set_by: str
    proof: str
    set_at: int
    settled_by: str | None
    settled_at: int | None
    comment_id: int | None
    board: str
    seq: int | None = None   # a board no writer has opened since the column came


def close_condition(task_id: str) -> CloseCondition | None:
    from hermes_cli import kanban_db as kb

    rows = rec.read_everywhere(CloseCondition, "close_conditions", "WHERE task_id = ?", (task_id,))
    if not rows:
        return None
    if len(rows) != 1:
        raise rec.RecordsUnreadable(f"multiple boards have a condition for {task_id}")
    row = rows[0]
    if row.proof in {"imported", "rebuilt"}:
        return replace(row, state="open", settled_by=None, settled_at=None)
    if row.proof == "grant":
        with rec._reading(task_id):
            path = dict(rec._layout())[row.board]
            with closing(kb.connect_readonly(path)) as conn:
                conn.row_factory = sqlite3.Row
                by, gid = grants.parse_granted_author(row.settled_by) or ("", "")
                # Expiry ends the right to settle, not a settlement made in time. A revocation still voids it.
                grant = grants.get(conn, gid, task_id)
                if not (grants.enabled() and row.settled_at and grants._grant_live(grant, by, row.settled_at)):
                    raise rec.RecordsUnreadable(f"{task_id}: close grant revoked, unknown or expired when it settled")
    return row


@dataclass(frozen=True)
class _Gate:
    kind: str
    detail: str | None
    who: str
    proof: str
    review_run: int | None = None


def _parse(value: str) -> tuple[str, str | None]:
    if isinstance(value, str):
        if value in ("manual", "merge"):
            return value, None
        if value.startswith("evidence:") and (detail := value.partition(":")[2].strip()):
            return "evidence", detail
    raise ValueError(f"choose {_CHOICES}")


def for_create(body: str | None, value: str | None) -> _Gate | None:
    choice = _parse(value) if value is not None else None

    def read():
        if choice:
            return _Gate(*choice, *rec.caller_proof())
        if _DONE.search(body or ""):
            if rec.record_switch.mode("close") == "on":
                raise ValueError(f"Done when requires {_CHOICES}")
            return _Gate("", None, "", "")
        return None
    return rec.prepare("close", read)


def for_comment(conn, tid, author: str, body: str, run_id: int | None, grant_id: str | None = None) -> _Gate | None:
    def read():
        if "close-on" not in body.lower() and "close_on" not in body:
            return None
        # A run may be the operator's own CLI review claim. Verify the binding
        # under the comment write lock before accepting any such gate.
        from gateway.session_context import is_cron_session  # kanban show loads this file: no gateway at import
        from hermes_cli.kanban_identity import CRON_JOB_ID_ENV

        proof = rec.comment_proof(author, run_id=None, grant_id=grant_id)
        from gateway.session_context import is_cron_session   # here: `kanban show` loads no gateway code
        if proof != "operator" or os.environ.get(CRON_JOB_ID_ENV) or is_cron_session():
            return None
        authors = guard._load("our_authors")
        machine = authors.is_machine(body) if authors else body.lstrip().startswith("[review-merge-pass]")
        if machine:
            return None
        posted, _ = rec.coverage_lines(body)
        if any(p.record.get("operator_kind") == "machine" for p in posted):
            return None
        gates = [str(p.record["close_on"]).strip() for p in posted if p.prose and p.record.get("close_on")]
        if not gates:
            lines = guard.without_followup_answers(conn, tid, body).split("\n")
            gates = [m["gate"].strip() for i in sorted(rec._prose(lines))
                     if (m := guard._LINE_RE_FALLBACK.fullmatch(lines[i]))]
        # The release reader keeps the first directive at equal timestamps.
        if not gates or not (gate := gates[0]):
            return None
        if re.fullmatch(r"merged\.?", gate.strip(" *_`"), re.I):
            return _Gate("merge", None, author, proof, run_id)
        if gate.lower().startswith("manual:"):
            return _Gate("manual", gate.partition(":")[2].strip(), author, proof, run_id)
        return _Gate("evidence", gate, author, proof, run_id)
    return rec.prepare("close", read)


def _set(conn, tid, gate, now, cid=None):
    conn.execute("INSERT INTO close_conditions(task_id, kind, detail, state, set_by, proof, set_at, comment_id) "
                 "VALUES(?,?,?,'open',?,?,?,?) ON CONFLICT(task_id) DO UPDATE SET kind=excluded.kind, "
                 "detail=excluded.detail, state='open', evidence=NULL, set_by=excluded.set_by, proof=excluded.proof, "
                 "set_at=excluded.set_at, settled_by=NULL, settled_at=NULL, comment_id=excluded.comment_id "
                 "WHERE excluded.comment_id IS NULL OR close_conditions.comment_id IS NULL "
                 "OR excluded.comment_id > close_conditions.comment_id",
                 (tid, gate.kind, gate.detail, gate.who, gate.proof, now, cid))


def _version(conn, tid):
    """Give the row its next ``seq``: later than its last one, whatever the clock says. With the clock behind that one
    the step is random: a board restored without its journal goes on from the same ``seq`` a second time, and two equal
    settlements must not become one and the same row (f48e47653003)."""
    conn.execute("UPDATE close_conditions SET seq=CASE WHEN seq >= ?1 THEN seq + ?2 ELSE ?1 END WHERE task_id=?3",
                 (time.time_ns(), 1 + secrets.randbelow(10**9), tid))
    return conn.execute("SELECT seq FROM close_conditions WHERE task_id=?", (tid,)).fetchone()[0]


def _journal(conn, tid):
    """The row as this transaction leaves it: no event or comment carries all of it, and a restored board needs it.
    ``seq`` is stamped with the journal off, too: replay must know a snapshot row newer than the last line. The line
    waits for the commit on a rollback-journal board as well: replay installs it, so it must not outlive a rollback."""
    from hermes_cli import kanban_db as kb

    # A reconstruction migrates nothing: a board from before the column gets its row without a version or a line.
    if rec._replay_proof.get() and not conn.execute(
            "SELECT 1 FROM pragma_table_info('close_conditions') WHERE name='seq'").fetchone():
        return
    _version(conn, tid)
    cur = conn.execute("SELECT * FROM close_conditions WHERE task_id=?", (tid,))
    row = dict(zip([c[0] for c in cur.description], cur.fetchone()))
    at_commit = rec._AT_COMMIT.set(True)
    try:
        kb._journal_append(conn, tid, JOURNAL_KIND, row, seq=row["seq"])
    finally:
        rec._AT_COMMIT.reset(at_commit)


def _id(value: object) -> int | None:
    """A comment id out of a journal line; anything SQLite could not have given a comment is no id."""
    return value if type(value) is int and 1 <= value < 2**63 else None


class Replay:
    """Puts the journaled rows back on a restored board, for :mod:`hermes_cli.kanban_journal_replay`. A gate is ordered
    by comment id and a close event covers comments up to an id, so ids keep their meaning: a comment comes back under
    its own, and no id in ``entries``, the whole journal, is given to another one, now or later. An odd line costs
    only itself: a recovery restores everything it can read."""

    def __init__(self, conn: sqlite3.Connection, entries: Iterable[dict]) -> None:
        self._conn = conn
        self._columns = [r[1] for r in conn.execute("PRAGMA table_info(close_conditions)")]
        # Read before the replay adds anything: a line is compared with what the snapshot had.
        rows = conn.execute("SELECT * FROM close_conditions WHERE seq IS NOT NULL") if "seq" in self._columns else ()
        self._had = {row["task_id"]: row for row in (dict(zip(self._columns, r)) for r in rows)}
        self._keeps_lines = bool(conn.execute(
            "SELECT 1 FROM pragma_table_info('task_events') WHERE name='line_id'").fetchone())
        self._line = "line_id" if self._keeps_lines else "NULL"
        newest = conn.execute(f"SELECT id, {self._line}, created_at FROM task_events ORDER BY id DESC LIMIT ?",
                              (_NEWEST_EVENTS,)).fetchall()
        self._last_event, _, self._newest_at = newest[0] if newest else (0, None, 0)
        self._lined = {line: event_id for event_id, line, _ in newest if line is not None}
        self._matched: set[int] = set()   # close events of the snapshot that have found their line
        self.restored_comments: set[int | None] = set()
        self._posted = {(tid, cid) for tid, *ids in conn.execute(
            "SELECT task_id, json_extract(payload, '$.comment_id'), json_extract(payload, '$.journal_comment_id') "
            "FROM task_events WHERE kind='commented' AND json_valid(payload)") for cid in ids}
        self._post_events: dict[tuple, int | None] = {}   # the restored event of a post whose text has yet to come
        self._anchor: tuple[int, dict] = (0, {})     # the snapshot's newest event that has a line, and that line
        self._row_lines: dict[str, dict] = {}        # the lines of the snapshot's close rows
        last_id = 0
        for record in entries:
            last_id = max(last_id, self._named_id(record))
            self._look(record)
        self._end = self._anchor[1]     # the last line the snapshot has
        for line in self._row_lines.values():
            if self._end and self._follows(line, self._end):
                self._end = line
        if not conn.execute("UPDATE sqlite_sequence SET seq=max(seq, ?) WHERE name='task_comments'", (last_id,)).rowcount:
            conn.execute("INSERT INTO sqlite_sequence(name, seq) VALUES('task_comments', ?)", (last_id,))
        self._rows: dict[str, tuple[dict, dict]] = {}    # the row, and its line
        self._dropped = 0

    def _look(self, record: dict) -> None:
        """Find where in the file the snapshot ends."""
        tid, payload, line = record.get("task_id"), record.get("payload"), record.get("line_id")
        event_id = self._lined.get(line, 0) if isinstance(line, str) else 0
        if event_id > self._anchor[0]:
            self._anchor = event_id, record
        elif (record.get("kind") == JOURNAL_KIND and isinstance(payload, dict) and isinstance(tid, str)
              and self._is_had(tid, payload)):
            earlier = self._row_lines.get(tid)
            if earlier is None or self._follows(record, earlier):
                self._row_lines[tid] = record

    def _is_had(self, tid: str, row: dict) -> bool:
        """Is it the snapshot's row? The whole row says so: after a restore without the journal another close can get
        the same ``seq``."""
        had = self._had.get(tid)
        return had is not None and "seq" in row and all(row[c] == had[c] for c in had.keys() & row.keys())

    @staticmethod
    def _follows(record: dict, end: dict) -> bool:
        """Was ``record`` written after ``end``? Without ``mono`` there is only the place in the file, and a line can
        reach the file before an older one."""
        gap = kanban_journal.mono_gap(record, end)
        return record.get("pos", -1) > end.get("pos", -1) if gap is None else gap > 0

    def after_snapshot(self, record: dict, later: bool, since: float | None = None) -> bool:
        """Was the line written after the last one the snapshot has? ``later``: its time says so. A clock that was set
        back does not hide a line, and a write that a restore without the journal took away stays away: it came before
        what the board did next. The time decides alone when none of the snapshot's newest events has a line, and when
        the caller gave it, ``since``."""
        anchor_id, anchor = self._anchor
        if since is not None or not anchor:
            return later
        certain = kanban_journal.mono_gap(record, self._end) is not None
        follows = self._follows(record, self._end)
        if anchor_id == self._last_event or (certain and not follows):
            return follows or (later and not certain)
        # Events without a line came after the anchor (raw SQL, an older build, the journal off), and the line can be from
        # before or after them. Their second is known: what did the clock say at this line, had nobody set it since the
        # anchor? No answer when it was set back before those events (their second is then from another clock), nor across
        # a reboot: of two boots only the order is known.
        at = kanban_journal.stamp(anchor, "wall") or kanban_journal.stamp(anchor)    # ``ts`` can be before its ``mono``
        gap = kanban_journal.mono_gap(record, anchor)
        return later or (gap is not None and gap < math.inf and int(at) <= self._newest_at < at + gap / 10**9)

    def had_event(self, record: dict, kind: str, second: int) -> bool:
        """Is the event on the board? ``line_id`` says so. A line without one, or a board without the column, has only
        card, kind and second to go by. Two closes of a card in one second are two events, so there each event of the
        snapshot also has to have the same payload, and stands for one line."""
        rows = self._conn.execute(f"SELECT id, payload, {self._line} FROM task_events WHERE task_id=? AND kind=? "
                                  "AND created_at=?", (record["task_id"], kind, second)).fetchall()
        if self._keeps_lines and isinstance(record.get("line_id"), str):
            return any(line == record["line_id"] for _, _, line in rows)
        if kind != EVENT_KIND:
            return bool(rows)
        for event_id, payload, line in rows:
            if (event_id <= self._last_event and event_id not in self._matched and line is None
                    and json.loads(payload or "{}") == record.get("payload")):
                self._matched.add(event_id)
                return True
        return False

    def keep_line(self, record: dict, event_id: int | None) -> None:
        """Give a restored event its ``line_id``, so the recovered board can be a snapshot too."""
        if record["kind"] == "commented" and (cid := self._named_id(record)):
            self._post_events[record["task_id"], cid] = event_id
        if self._keeps_lines and isinstance(record.get("line_id"), str):
            self._conn.execute("UPDATE task_events SET line_id=? WHERE id=?", (record["line_id"], event_id))

    @staticmethod
    def _named_id(record: dict) -> int:
        kind, payload = record.get("kind"), record.get("payload")
        if not (isinstance(kind, str) and isinstance(payload, dict)):
            return 0
        field = {"commented": "comment_id", "comment_body": "comment_id", JOURNAL_KIND: "comment_id",
                 EVENT_KIND: "through_comment"}.get(kind)
        return _id(payload.get(field)) or 0

    def comment_id(self, payload: dict) -> int | None:
        """The id to restore a comment under. None, the next free one, when a comment has it: this one, or one of
        another history of the board, which was then restored without its journal."""
        cid = _id(payload.get("comment_id"))
        return None if self._conn.execute("SELECT 1 FROM task_comments WHERE id=?", (cid,)).fetchone() else cid

    def post_event(self, tid: str | None, payload: dict) -> int | None:
        """The restored event of the post whose text this line has: its line comes just before."""
        return self._post_events.pop((tid, _id(payload.get("comment_id"))), None)

    def restored_comment(self, new_id: int | None, payload: dict, event_id: int | None) -> None:
        """A comment that came back under another id takes its event along: the old id is another comment's.
        ``journal_comment_id`` keeps the old one, by which the next replay knows the post."""
        self.restored_comments.add(new_id)
        if event_id is not None and new_id != payload["comment_id"]:
            self._conn.execute("UPDATE task_events SET payload=json_set(payload, '$.comment_id', ?, "
                               "'$.journal_comment_id', ?) WHERE id=?", (new_id, payload["comment_id"], event_id))

    def has_comment(self, tid: str | None, payload: dict, rows: Iterable) -> bool:
        """Is the comment on the board? ``rows``: the ids of the comments with its card, author, text and second. One
        under another id is this comment when an earlier recovery renumbered it: the snapshot has the event of this
        post, or, as a send-back's event names no id, this line's id is not free and no event names the other one."""
        cid, equal = _id(payload.get("comment_id")), [r[0] for r in rows]
        if cid is None or cid in equal or (tid, cid) in self._posted:
            return bool(equal)
        return self.comment_id(payload) is None and any(
            i not in self.restored_comments and (tid, i) not in self._posted for i in equal)

    def took(self, kind: str, tid: str | None, payload: dict, line: dict) -> bool:
        if kind != JOURNAL_KIND:
            return False
        if not (isinstance(payload.get("seq"), int) and payload.get("kind") in _KINDS and payload.get("state") in _STATES):
            self._drop(tid, "not a row")
        elif tid:
            self._rows[tid] = payload, line   # a line has the whole row: the last one is what was lost
        return True

    def _is_newer(self, tid: str, row: dict, line: dict) -> bool:
        """Is it newer than the snapshot's row? The two lines say so. ``seq`` does only where that row has no line, or
        one has no ``mono``: after a restore without the journal and with the clock set back, a newer row can have the
        lower ``seq``."""
        if tid not in self._had or self._is_had(tid, row):
            return tid not in self._had
        gap = kanban_journal.mono_gap(line, self._row_lines.get(tid, {}))
        return row["seq"] >= self._had[tid]["seq"] if gap is None else gap > 0

    def _drop(self, tid: str | None, why: object) -> None:
        self._dropped += 1
        logging.getLogger(__name__).warning("journal replay: %s close condition dropped: %r", tid, why)

    def finish(self) -> tuple[int, int]:
        """``(restored, dropped)``. A snapshot from before the table has no place for the rows. A fault of the file or
        the disk ends the recovery: it is not the row's."""
        if not self._columns:
            if self._rows:
                logging.getLogger(__name__).warning(
                    "journal replay: %d close condition(s) lost (snapshot predates close_conditions)", len(self._rows))
            return 0, len(self._rows) + self._dropped
        newer = {tid: row for tid, (row, line) in self._rows.items() if self._is_newer(tid, row, line)}
        restored = 0
        for tid, row in newer.items():
            self._conn.execute("SAVEPOINT close_row")
            try:
                self._conn.execute(f"INSERT OR REPLACE INTO close_conditions({', '.join(self._columns)}) "
                                   f"VALUES({', '.join('?' * len(self._columns))})",
                                   [{**row, "task_id": tid}.get(c) for c in self._columns])
                restored += 1
            except _ODD_ROW as exc:
                self._conn.execute("ROLLBACK TO close_row")
                self._drop(tid, exc)
            self._conn.execute("RELEASE close_row")
        return restored, self._dropped


def created(conn, tid, gate, now):
    if gate is None:
        return

    def write():
        if not gate.kind:
            logging.getLogger(__name__).warning("%s: would refuse Done when without %s", tid, _CHOICES)
        elif not conn.execute("SELECT 1 FROM close_conditions WHERE task_id=?", (tid,)).fetchone():
            _set(conn, tid, gate, now)
            _journal(conn, tid)
    rec.write(conn, "close", write, journals=True)


def commented(conn, tid, gate, cid, now):
    if gate is None:
        return
    if gate.review_run is not None:
        from hermes_cli.kanban import _operator_review_run_id

        if rec.prepare("close", lambda: _operator_review_run_id(conn, tid)) != gate.review_run:
            return

    def write():
        # Shadow callbacks can arrive after an explicit set or settlement.
        # Use the comment sequence, not timestamps (same-second writes).
        latest = conn.execute("SELECT json_extract(payload, '$.through_comment') FROM task_events "
                              "WHERE task_id=? AND kind='close_record' ORDER BY id DESC LIMIT 1", (tid,)).fetchone()
        if latest and cid <= latest[0]:
            return
        # A restatement advances the watermark without losing an offer or settlement.
        if not conn.execute("UPDATE close_conditions SET comment_id=? WHERE task_id=? AND kind=? "
                            "AND detail IS ? AND (comment_id IS NULL OR comment_id<?)",
                            (cid, tid, gate.kind, gate.detail, cid)).rowcount:
            _set(conn, tid, gate, now, cid)
        _journal(conn, tid)
    rec.write(conn, "close", write, journals=True)


def setup_parser(sub):
    close = sub.add_parser("close", help="Record what closes a card, not a change of status")
    verbs = close.add_subparsers(dest="close_action", required=True)
    for verb in ("set", "met", "waive"):
        p = verbs.add_parser(verb)
        p.add_argument("task_id", metavar="CARD")
        p.add_argument("value", metavar="CONDITION" if verb == "set" else "EVIDENCE_OR_REASON",
                       help=_CHOICES if verb == "set" else "Observation or reason for waiver")
        if verb != "set":
            p.add_argument("--grant", help="Live signing grant with release authority")
        else:
            p.set_defaults(grant=None)
        p.set_defaults(records_switch="close", records_off_rc=1, records_run=_command)


def _authority(conn, args, now):
    from gateway.session_context import is_cron_session
    from hermes_cli.kanban_identity import CRON_JOB_ID_ENV, cron_comment_receipt

    if args.grant:
        row = grants.get(conn, args.grant, args.task_id)
        if row is None:
            raise ValueError("no such grant for this card")
        by = row["by_author"]
        condition = conn.execute("SELECT kind, detail FROM close_conditions WHERE task_id=? AND state='open'",
                                 (args.task_id,)).fetchone()
        if not condition:
            raise ValueError(f"{args.task_id}: no open condition")
        gate = " ".join((condition[1] or condition[0]).splitlines())
        grants.validate_comment(conn, args.grant, args.task_id, by, f"close-on: {gate}", caller_session_ref=None,
                                now=now)
        return grants.granted_author(by, args.grant), "grant"
    who, proof = rec.caller_proof()
    # Gateway ancestry alone also covers scheduled scripts. Only a receipt can authorize those.
    if proof != "worker_run":
        receipt = cron_comment_receipt()
        if receipt and receipt[0] in _CLOSERS:
            return receipt[0], "machine"
        from gateway.session_context import is_cron_session   # here: `kanban show` loads no gateway code
        if receipt or os.environ.get(CRON_JOB_ID_ENV) or is_cron_session():
            return who, None
    if proof == "operator":
        return who, proof
    return who, None


def _command(args: argparse.Namespace) -> int:
    from hermes_cli import kanban_db as kb

    tid, verb, value = args.task_id, args.close_action, args.value.strip()
    if not value:
        raise ValueError("give a condition, observation or reason")
    if args.grant and (not kb._is_delegated_child() or verb not in ("met", "waive")):
        raise ValueError("only the delegate child can settle under its grant")
    with (kb.connect_closing() as conn,
          kb.delegated_child_write(conn) if args.grant else nullcontext(),
          kb.write_txn(conn)):
        kb._require_task(conn, tid)
        now = int(time.time())   # the grant is judged at the time the row records
        who, proof = _authority(conn, args, now)
        if not proof:
            if verb == "met" and rec.own_run(conn, tid) and conn.execute(
                    "UPDATE close_conditions SET evidence=? WHERE task_id=? AND state='open' AND kind='evidence'",
                    (value, tid)).rowcount:
                _journal(conn, tid)
                print(f"{tid}: evidence offered; condition still open")
                return 1
            raise ValueError("only an operator, live release grant or verified closer can change a condition")
        if verb == "set":
            if proof != "operator":
                raise ValueError("only an operator can replace a condition")
            _set(conn, tid, _Gate(*_parse(value), who, proof), now)
            state = "open"
        else:
            state = "met" if verb == "met" else "waived"
            if not conn.execute("UPDATE close_conditions SET state=?, evidence=?, settled_by=?, settled_at=?, proof=? "
                                "WHERE task_id=? AND state='open'", (state, value, who, now, proof, tid)).rowcount:
                raise ValueError(f"{tid}: no open condition")
        through = conn.execute("SELECT coalesce(max(id), 0) FROM task_comments WHERE task_id=?", (tid,)).fetchone()[0]
        kb._append_event(conn, tid, EVENT_KIND, {"action": verb, "through_comment": through}, seq=_version(conn, tid))
        _journal(conn, tid)
    print(f"{tid}: {state}")
    return 0
