"""Card close conditions (D1). No row means merge; these writers never close the card."""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sqlite3
import time
from collections import Counter
from collections.abc import Iterable
from contextlib import closing, nullcontext
from dataclasses import dataclass, replace

from hermes_cli import kanban_records as rec, kanban_sign_grants as grants
from hermes_cli import kanban_close_on_guard as guard, kanban_journal

_CHOICES = '--close-when merge, manual, or "evidence: <observation>"'
_DONE = re.compile(r"^[ \t#>*_-]*done[ \t]+when\b", re.I | re.M)
# Scheduler job ids, not caller-supplied actor names (review-merge-pass and review-card-closer).
_CLOSERS = {"c6c86efd0ac8", "1cd274c546db"}
JOURNAL_KIND = "close_condition"
EVENT_KIND = "close_record"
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
    """Give the row its next ``seq``: later than its last one, whatever the clock says."""
    conn.execute("UPDATE close_conditions SET seq=max(?, coalesce(seq, 0) + 1) WHERE task_id=?", (time.time_ns(), tid))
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


def _event(text: str | None) -> dict | None:
    """The payload of an event row. None when it cannot be read."""
    try:
        payload = json.loads(text or "{}")
    except (TypeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _marked(payload: dict) -> dict:
    """To compare events: with the mark that a recovery puts on some of those it brings back."""
    return {**payload, "replayed": True}


class Replay:
    """Puts the journaled rows back on a restored board, for :mod:`hermes_cli.kanban_journal_replay`. A gate is ordered
    by comment id and a close event covers comments up to an id, so ids keep their meaning: a comment comes back under
    its own, and no id in ``entries``, the whole journal, is given to another one, now or later. An odd line costs
    only itself: a recovery restores everything it can read."""

    def __init__(self, conn: sqlite3.Connection, entries: Iterable[dict]) -> None:
        self._conn = conn
        self._columns = [r[1] for r in conn.execute("PRAGMA table_info(close_conditions)")]
        # Read before the replay adds anything: a line is compared with what the snapshot had.
        self._had = dict(conn.execute("SELECT task_id, seq FROM close_conditions WHERE seq IS NOT NULL").fetchall()
                         if "seq" in self._columns else ())
        self._newest, self._equal = self._newest_event()
        self._places, self._end = [], -1   # of the lines equal to the newest event; of the snapshot's last line
        self._own: set[int] = set()   # comments that have the id their journal line names
        last_id = 0
        for record in entries:
            last_id = max(last_id, self._named_id(record))
            self._look(record)
        if self._places:   # an equal line behind those the snapshot has is a later event
            self._end = max(self._end, sorted(self._places)[:self._equal][-1])
        if not conn.execute("UPDATE sqlite_sequence SET seq=max(seq, ?) WHERE name='task_comments'", (last_id,)).rowcount:
            conn.execute("INSERT INTO sqlite_sequence(name, seq) VALUES('task_comments', ?)", (last_id,))
        self._rows: dict[str, dict] = {}
        self._dropped = 0
        self._had_events = Counter((r[0], r[1], str(r[2]), _id(r[3])) for r in conn.execute(
            "SELECT task_id, created_at, json_extract(payload, '$.action'), json_extract(payload, '$.through_comment') "
            "FROM task_events WHERE kind=?", (EVENT_KIND,)))

    def _newest_event(self) -> tuple[tuple, int]:
        """The snapshot's newest event, and how many equal ones it has: two events of one second can be equal."""
        row = self._conn.execute(
            "SELECT task_id, kind, created_at, payload FROM task_events ORDER BY id DESC LIMIT 1").fetchone()
        payload = _event(row[3]) if row else None
        if payload is None:
            return (), 0
        rows = self._conn.execute(
            "SELECT payload FROM task_events WHERE task_id IS ? AND kind=? AND created_at=?", tuple(row[:3]))
        newest = _marked(payload)
        return (*row[:3], newest), sum(_marked(_event(r[0]) or {}) == newest for r in rows)

    def _look(self, record: dict) -> None:
        """Find where in the file the snapshot ends, and which comments kept their id."""
        tid, kind, payload = record.get("task_id"), record.get("kind"), record.get("payload") or {}
        if not isinstance(payload, dict):
            return
        if (tid, kind) == self._newest[:2] and _marked(payload) == self._newest[3] and (
                self._newest[2] <= kanban_journal.stamp(record) < self._newest[2] + 1):
            self._places.append(record.get("pos", -1))
        elif kind == JOURNAL_KIND and isinstance(tid, str) and tid in self._had and payload.get("seq") == self._had[tid]:
            self._end = max(self._end, record.get("pos", -1))
        if kind == "comment_body" and (cid := _id(payload.get("comment_id"))):
            row = self._conn.execute("SELECT task_id, body, created_at FROM task_comments WHERE id=?", (cid,)).fetchone()
            if row and tuple(row) == (tid, payload.get("body"), payload.get("created_at") or row[2]):
                self._own.add(cid)

    def after_snapshot(self, record: dict) -> bool:
        """Was the line written after the last one the snapshot has? By its place in the file, so a clock that was set
        back does not hide it. A write that a restore without the journal took away stands before the lines of what the
        board did next, so it stays away. No answer (False) when the snapshot's newest event has no line: the journal
        was off, or something wrote past it, and then only the time is left to go by."""
        return bool(self._places) and record.get("pos", -1) > self._end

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

    def has_comment(self, payload: dict, equal: list[int]) -> bool:
        """Is the comment on the board? ``equal``: the ids of the comments with its card, author, text and second. One
        under an id that is not its own is the copy an earlier recovery renumbered, and stands for one line. One under
        its own id, by its journal line or its event, is another post, unless this line's id is not free."""
        if _id(payload.get("comment_id")) in equal:
            return True
        if copies := [cid for cid in equal if cid not in self._own and not self._posted(cid)]:
            self._own.add(copies[0])
            return True
        return bool(equal) and self.comment_id(payload) is None

    def _posted(self, cid: int) -> bool:
        """Does an event of the card say that the comment was written under this id? One posted with the journal off has
        no line. An event that a recovery brought back names the id from before it."""
        events = [_event(r[0]) or {} for r in self._conn.execute(
            "SELECT payload FROM task_events WHERE kind='commented' "
            "AND task_id=(SELECT task_id FROM task_comments WHERE id=?)", (cid,))]
        return any(e.get("comment_id") == cid and not e.get("replayed") for e in events)

    def restored(self, cid: int) -> None:
        self._own.add(cid)

    def took(self, kind: str, tid: str | None, payload: dict) -> bool:
        if kind != JOURNAL_KIND:
            return False
        if not (isinstance(payload.get("seq"), int) and payload.get("kind") in _KINDS and payload.get("state") in _STATES):
            self._drop(tid, "not a row")
        elif tid:
            self._rows[tid] = payload   # a line has the whole row: the last one is what was lost
        return True

    def _drop(self, tid: str | None, why: object) -> None:
        self._dropped += 1
        logging.getLogger(__name__).warning("journal replay: %s close condition dropped: %r", tid, why)

    def had_event(self, tid: str, payload: dict, second: int) -> bool:
        """One line for one event of the snapshot: two closes of a card in one second are two events."""
        key = (tid, second, str(payload.get("action")), _id(payload.get("through_comment")))
        self._had_events[key] -= 1
        return self._had_events[key] >= 0

    def passed(self, record: dict) -> None:
        """A line that is not replayed. It stands for its event of the snapshot, so an equal later one is another."""
        tid, payload = record.get("task_id"), record.get("payload")
        if record.get("kind") == EVENT_KIND and isinstance(tid, str) and isinstance(payload, dict):
            self.had_event(tid, payload, int(kanban_journal.stamp(record)))

    def finish(self) -> tuple[int, int]:
        """``(restored, dropped)``. A snapshot from before the table has no place for the rows. A fault of the file or
        the disk ends the recovery: it is not the row's."""
        if not self._columns:
            if self._rows:
                logging.getLogger(__name__).warning(
                    "journal replay: %d close condition(s) lost (snapshot predates close_conditions)", len(self._rows))
            return 0, len(self._rows) + self._dropped
        newer = {tid: row for tid, row in self._rows.items() if tid not in self._had or row["seq"] > self._had[tid]}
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
