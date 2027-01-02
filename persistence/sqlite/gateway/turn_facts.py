"""Gateway turn facts. Transaction helpers never commit or acquire another connection."""

from __future__ import annotations

import logging
import secrets
import sqlite3
import time

from persistence.authority.admissions import QueuedRow, moved_places, overtakes_hold
from persistence.gateway.turn_facts import TurnFacts

from .._backend import SQLiteStore, register_repository, translated
from ..authority._queue_hold import add_held, held_requests
from ..conversation._store.terminal import ADMISSION_PREFIX


logger = logging.getLogger("hermes_state")

#: Fact writes this process gave up on (``best_effort``); the first is logged as a warning.
write_failures = 0


def best_effort(conn, what, write):
    """``write()``'s answer, inside the caller's transaction. A failure undoes only itself (savepoint) and answers None:
    the message or the turn it describes matters more. When SQLite already ended the whole transaction (a full disk), the
    rollback raises and the caller's write fails as it would without facts."""
    global write_failures
    answer = None
    conn.execute("SAVEPOINT turn_facts")
    try:
        answer = write()
    except Exception as exc:  # health: allow BLE001 -- a turn never fails for its record
        conn.execute("ROLLBACK TO turn_facts")
        write_failures += 1
        logger.log(logging.WARNING if write_failures == 1 else logging.DEBUG,
                   "Turn facts not written (%s): %r; %d since this process started, later ones log at debug",
                   what, exc, write_failures, exc_info=write_failures == 1)
    conn.execute("RELEASE turn_facts")
    return answer


#: Queue reads that ran without ``admission_facts``; the first is logged as a warning.
read_failures = 0

#: What every queue read joins. All name the same columns, so a lost one fails them all and they agree on the order: a
#: claim checks the head and the batch in separate reads, and two orders would refuse the same batch forever.
_FACTS = "(SELECT admission_id, author_kind, coalesce_key, rank, created_at AS admitted_at FROM admission_facts)"
#: What stands in for it while it cannot be read: no row has facts, as with the switch off.
_NO_FACTS = ("(SELECT NULL AS admission_id, NULL AS author_kind, NULL AS coalesce_key, NULL AS rank, "
             "NULL AS admitted_at WHERE 0)")


def with_facts(read):
    """``read(facts)``'s answer, *facts* being what a queue read joins for who wrote each row. A lost or misshapen table
    costs the queue its order (it runs as admitted), never its claims. *read* fetches all it needs before it returns.
    A damaged page is the file's problem, not this table's: it is raised, and the store halts its writes on it."""
    global read_failures
    try:
        return read(_FACTS)
    except sqlite3.OperationalError as exc:
        if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_ERROR:  # that is "no such table" or "no such column"
            raise
        answer = read(_NO_FACTS)  # raises when the queue itself is what cannot be read
        read_failures += 1
        logger.log(logging.WARNING if read_failures == 1 else logging.DEBUG,
                   "Queue read without who wrote its rows, in admission order: %r; %d since this process started, "
                   "later ones log at debug", exc, read_failures, exc_info=read_failures == 1)
        return answer


def initialize(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS admission_facts (
        admission_id TEXT PRIMARY KEY,
        author_kind TEXT NOT NULL CHECK (author_kind IN ('person','wake','goal','cron','api','plugin','resume')),
        wake_kind TEXT, coalesce_key TEXT, rank REAL, created_at REAL NOT NULL)""")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_admission_facts_coalesce ON admission_facts(coalesce_key)
                    WHERE coalesce_key IS NOT NULL""")
    conn.execute("""CREATE TABLE IF NOT EXISTS turn_facts (
        turn_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, head_admission_id TEXT NOT NULL,
        owner_epoch INTEGER NOT NULL, generation INTEGER NOT NULL, cause TEXT NOT NULL,
        resume_of TEXT, attempt INTEGER NOT NULL DEFAULT 1,
        stop_cause TEXT CHECK (stop_cause IN
            ('user_stop','user_reset','superseded','restart','timeout','crash','client_gone')),
        restart_id TEXT, user_row INTEGER, reply_row INTEGER, started_at REAL NOT NULL, ended_at REAL,
        UNIQUE(session_id, owner_epoch, generation))""")


def note_admission(conn, *, admission_id, author_kind, wake_kind=None, coalesce_key=None, rank=None):
    conn.execute("""INSERT INTO admission_facts(admission_id, author_kind, wake_kind, coalesce_key, rank, created_at)
                    VALUES (?,?,?,?,?,?) ON CONFLICT(admission_id) DO NOTHING""",
                 (admission_id, author_kind, wake_kind, coalesce_key, rank, time.time()))


def begin(conn, *, session_id, head_admission_id, owner_epoch, generation, cause, resume_of=None):
    turn_id = 'trn_' + secrets.token_hex(8)
    # REPLACE: a deleted conversation created again under its old id counts its generations from the start.
    conn.execute("""INSERT OR REPLACE INTO turn_facts(turn_id, session_id, head_admission_id, owner_epoch, generation,
                    cause, resume_of, attempt, started_at) VALUES (?,?,?,?,?,?,?,
                    COALESCE((SELECT attempt+1 FROM turn_facts WHERE turn_id=?),1),?)""",
                 (turn_id, session_id, head_admission_id, owner_epoch, generation, cause, resume_of, resume_of, time.time()))
    return turn_id


def discard(conn, *, turn_id):
    return conn.execute('DELETE FROM turn_facts WHERE turn_id=? AND ended_at IS NULL', (turn_id,)).rowcount == 1


def open_turn(conn, row):
    """The unfinished turn of *row*'s execution, or None. By session and generation, not by epoch: a surviving worker's
    execution moves to the next owner's epoch, its record keeps the one that claimed it."""
    found = conn.execute('SELECT turn_id FROM turn_facts WHERE session_id=? AND generation=? AND ended_at IS NULL '
                         'ORDER BY owner_epoch DESC LIMIT 1', (row['target_session_id'], row['generation'])).fetchone()
    return found and found[0]


def stop_turn(conn, *, turn_id, cause, restart_id=None):
    return conn.execute(
        'UPDATE turn_facts SET stop_cause=?, restart_id=? WHERE turn_id=? AND stop_cause IS NULL AND ended_at IS NULL',
        (cause, restart_id, turn_id)).rowcount == 1


def end_turn(conn, *, turn_id, user_row, reply_row):
    return conn.execute('UPDATE turn_facts SET user_row=?, reply_row=?, ended_at=? WHERE turn_id=? AND ended_at IS NULL',
                        (user_row, reply_row, time.time(), turn_id)).rowcount == 1


def prune(conn, cutoff):
    """Run after tombstone expiry. An execution may finish later than its admission expires."""
    for table, key, stamp in (('turn_facts', 'head_admission_id', 'ended_at'),
                              ('admission_facts', 'admission_id', 'created_at')):
        sql = f"""DELETE FROM {table} WHERE {stamp} < ?
            AND NOT EXISTS (SELECT 1 FROM session_admissions a WHERE a.admission_id={table}.{key})
            AND NOT EXISTS (SELECT 1 FROM state_meta WHERE key=? || {table}.{key})"""
        if table == 'admission_facts':
            sql += """ AND admission_id NOT IN (
                SELECT head_admission_id FROM turn_facts WHERE ended_at IS NULL)"""
        conn.execute(sql, (cutoff, ADMISSION_PREFIX))


#: One session's queued rows ``a`` with their facts ``f`` (NULL for a row admitted without any).
_QUEUED = """FROM session_admissions a LEFT JOIN {facts} f USING(admission_id)
             WHERE a.status='queued' AND a.target_session_id=?"""
#: ``persistence.authority.admissions.claim_order`` in SQL.
_CLAIM_ORDER = """ORDER BY a.intent='redirect' DESC, COALESCE(f.author_kind, 'person')!='person',
                 COALESCE(f.rank, a.seq), a.seq"""


def queued_rows(conn, session_id):
    """The session's queued rows in claim order."""
    return with_facts(lambda facts: [QueuedRow(*row) for row in conn.execute(
        "SELECT a.admission_id, a.request_id, a.intent, a.seq, f.author_kind, f.coalesce_key, f.rank "
        f"{_QUEUED.format(facts=facts)} {_CLAIM_ORDER}", (session_id,))])


def queue_head(conn, session_id):
    """The whole row a claim takes first, or None."""
    return with_facts(lambda facts: conn.execute(
        f"SELECT a.* {_QUEUED.format(facts=facts)} {_CLAIM_ORDER} LIMIT 1", (session_id,)).fetchone())


def set_places(conn, places):
    conn.executemany('UPDATE admission_facts SET rank=? WHERE admission_id=?', [(rank, key) for key, rank in places.items()])


def hold_overtaking(conn, session_id, before):
    """Hold what a write put ahead of a row a Stop holds (``overtakes_hold``): *before* is the order it found."""
    held = held_requests(conn, session_id)
    if held:
        add_held(conn, session_id, overtakes_hold(before, queued_rows(conn, session_id), held))


def _move(conn, admission_id, before):
    row = conn.execute("SELECT target_session_id FROM session_admissions WHERE admission_id=? AND status='queued'",
                       (admission_id,)).fetchone()
    if row is None:
        return False
    # A row without facts has nowhere to store a place, so it neither moves nor serves as the target.
    queue = queued_rows(conn, row[0])
    places = moved_places([(r.admission_id, r.order) for r in queue if r.author_kind is not None], admission_id, before)
    if places is None:
        return False
    set_places(conn, places)
    hold_overtaking(conn, row[0], queue)
    return True


class SQLiteTurnFacts:
    def __init__(self, store: SQLiteStore):
        self._store = store

    def _write(self, fn):
        with translated():
            return self._store.holder()._execute_write(fn)

    def _read(self, sql, args):
        with translated(), self._store.holder(reacquire=False)._read_ctx(reopen=False) as conn:
            return conn.execute(sql, args).fetchall()

    def move(self, *, admission_id, before):
        return self._write(lambda conn: _move(conn, admission_id, before))

    def queued_with_key(self, *, session_id, coalesce_key):
        with translated(), self._store.holder(reacquire=False)._read_ctx(reopen=False) as conn:
            row = with_facts(lambda facts: conn.execute(
                f'SELECT a.admission_id {_QUEUED.format(facts=facts)} AND f.coalesce_key=? {_CLAIM_ORDER} LIMIT 1',
                (session_id, coalesce_key)).fetchone())
        return row[0] if row else None

    def stop(self, *, turn_id, cause, restart_id=None):
        return self._write(lambda conn: stop_turn(conn, turn_id=turn_id, cause=cause, restart_id=restart_id))

    def stop_running(self, *, turns, cause, restart_id=None):
        return self._write(lambda conn: sum(
            stop_turn(conn, turn_id=open_turn(conn, {'target_session_id': session_id, 'generation': generation}),
                      cause=cause, restart_id=restart_id) for session_id, generation in turns))

    def finish(self, *, turn_id, user_row, reply_row):
        return self._write(lambda conn: end_turn(conn, turn_id=turn_id, user_row=user_row, reply_row=reply_row))

    def get(self, turn_id):
        rows = self._read('SELECT * FROM turn_facts WHERE turn_id=?', (turn_id,))
        return TurnFacts(**dict(rows[0])) if rows else None

    def execution(self, *, session_id, generation, head_admission_id):
        rows = self._read("""SELECT t.*, a.transcript_mark FROM turn_facts t JOIN session_admissions a
                             ON a.admission_id=t.head_admission_id AND a.generation=t.generation
                             AND a.target_session_id=t.session_id
                             WHERE t.session_id=? AND t.generation=? AND t.head_admission_id=?
                             ORDER BY t.owner_epoch DESC LIMIT 1""", (session_id, generation, head_admission_id))
        if not rows:
            return None
        row = dict(rows[0])
        mark = row.pop('transcript_mark')
        return TurnFacts(**row), mark

    def cut(self, *, before_epoch):
        rows = self._read("""SELECT * FROM turn_facts t WHERE ended_at IS NULL AND owner_epoch < ? AND NOT EXISTS (
                             SELECT 1 FROM session_admissions a WHERE a.admission_id=t.head_admission_id
                             AND a.status='started' AND a.owner_epoch >= ?) ORDER BY started_at, turn_id""",
                          (before_epoch, before_epoch))
        return [TurnFacts(**dict(row)) for row in rows]


register_repository('turn_facts', SQLiteTurnFacts)
