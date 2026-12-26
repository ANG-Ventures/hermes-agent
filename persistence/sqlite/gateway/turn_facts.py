"""Gateway turn facts. Transaction helpers never commit or acquire another connection."""

from __future__ import annotations

import secrets
import time

from persistence.gateway.turn_facts import TurnFacts

from .._backend import SQLiteStore, register_repository, translated
from ..conversation._store.terminal import ADMISSION_PREFIX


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


def note_admission(conn, *, admission_id, author_kind, wake_kind=None, coalesce_key=None):
    conn.execute("""INSERT INTO admission_facts(admission_id, author_kind, wake_kind, coalesce_key, created_at)
                    VALUES (?,?,?,?,?) ON CONFLICT(admission_id) DO NOTHING""",
                 (admission_id, author_kind, wake_kind, coalesce_key, time.time()))


def begin(conn, *, session_id, head_admission_id, owner_epoch, generation, cause, resume_of=None):
    turn_id = 'trn_' + secrets.token_hex(8)
    conn.execute("""INSERT INTO turn_facts(turn_id, session_id, head_admission_id, owner_epoch, generation,
                    cause, resume_of, attempt, started_at) VALUES (?,?,?,?,?,?,?,
                    COALESCE((SELECT attempt+1 FROM turn_facts WHERE turn_id=?),1),?)""",
                 (turn_id, session_id, head_admission_id, owner_epoch, generation, cause, resume_of, resume_of, time.time()))
    return turn_id


def discard(conn, *, turn_id):
    return conn.execute('DELETE FROM turn_facts WHERE turn_id=? AND ended_at IS NULL', (turn_id,)).rowcount == 1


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


_QUEUE = """FROM session_admissions a JOIN admission_facts f USING(admission_id)
            WHERE a.status='queued' AND a.target_session_id=?"""
_ORDER = ' ORDER BY COALESCE(f.rank, a.seq), a.seq'


def _move(conn, admission_id, before):
    row = conn.execute("SELECT target_session_id FROM session_admissions WHERE admission_id=? AND status='queued'",
                       (admission_id,)).fetchone()
    if row is None:
        return False
    ids = [r[0] for r in conn.execute('SELECT a.admission_id ' + _QUEUE + _ORDER, (row[0],))]
    if admission_id not in ids or (before is not None and before not in ids):
        return False
    if before != admission_id:
        ids.remove(admission_id)
        ids.insert(len(ids) if before is None else ids.index(before), admission_id)
        # Dense ranks avoid losing the gap after repeated moves to the same position.
        conn.executemany('UPDATE admission_facts SET rank=? WHERE admission_id=?', enumerate(ids, 1))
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
        rows = self._read('SELECT a.admission_id ' + _QUEUE + ' AND f.coalesce_key=?' + _ORDER + ' LIMIT 1',
                          (session_id, coalesce_key))
        return rows[0][0] if rows else None

    def stop(self, *, turn_id, cause, restart_id=None):
        return self._write(lambda conn: conn.execute(
            'UPDATE turn_facts SET stop_cause=?, restart_id=? WHERE turn_id=? AND stop_cause IS NULL AND ended_at IS NULL',
            (cause, restart_id, turn_id)).rowcount == 1)

    def finish(self, *, turn_id, user_row, reply_row):
        return self._write(lambda conn: conn.execute(
            'UPDATE turn_facts SET user_row=?, reply_row=?, ended_at=? WHERE turn_id=? AND ended_at IS NULL',
            (user_row, reply_row, time.time(), turn_id)).rowcount == 1)

    def get(self, turn_id):
        rows = self._read('SELECT * FROM turn_facts WHERE turn_id=?', (turn_id,))
        return TurnFacts(**dict(rows[0])) if rows else None

    def cut(self, *, before_epoch):
        rows = self._read('SELECT * FROM turn_facts WHERE ended_at IS NULL AND owner_epoch < ? ORDER BY started_at, turn_id',
                          (before_epoch,))
        return [TurnFacts(**dict(row)) for row in rows]


register_repository('turn_facts', SQLiteTurnFacts)
