"""Which messages name which retained input (``native-inputs/<sha256>/<name>``: images, documents): what a delete asks before
it removes one another chat may still need.

``message_inputs`` has a row for each (digest, message) pair, so the answer is an index lookup. SQL has no cheap test for a
digest in a text, so nothing is noted when a message is added: what is read is a range of ids, and the lookup itself reads
the messages above it. ``index_inputs`` moves its upper end up to the newest message, and its lower end down to the first in
a store that is older than the table; until it is there, the answer is "not known" and every file stays. Triggers note,
under the empty name, a message that changes or gets an id that is not above all there ever were, whoever writes it.

Not in ``message_archives``: a release that has only that table takes back every note there, and every name of a message
that changes, and keeps only the archives.
"""

from __future__ import annotations

import json
import re
import time
from typing import Collection, Mapping, NamedTuple, Optional, Sequence

from persistence.sqlite._schema_ddl import NOT_DELETED_ROW_SQL
from persistence.sqlite.conversation._store import archive_names

__all__ = ["begin_if_empty", "index_inputs", "inputs_named"]

#: Under these names, which no digest is: minus the id the reading of older messages goes on at, 0 when it is through, and
#: minus the id up to which newer ones are read. Negative, so that no message's own rows are meant by them.
_AT, _TOP = "*", "^"
#: A text with each hex digit as ``0``, each separator as ``/`` and the rest blank: a digest before a separator is then one
#: fixed string, which is found 30 times as fast as by a regular expression.
_KINDS = bytes(ord("0") if c in b"0123456789abcdef" else ord("/") if c in b"/\\" else ord(" ") for c in range(256))
_DIGEST_THEN_SEPARATOR = b"0" * 64 + b"/"
_DIGEST = re.compile(r"[0-9a-f]{64}")


class _Read(NamedTuple):
    at: Optional[int]  # None when the reading of older messages has not begun
    top: Optional[int]


def _read_so_far(conn) -> _Read:
    rows = dict(conn.execute("SELECT name, -message_id FROM message_inputs WHERE name IN (?, ?)", (_AT, _TOP)))
    return _Read(rows.get(_AT), rows.get(_TOP))


def _set(conn, **read: int) -> None:
    for end, value in read.items():
        name = {"at": _AT, "top": _TOP}[end]
        conn.execute("DELETE FROM message_inputs WHERE name=?", (name,))
        conn.execute("INSERT INTO message_inputs(name, message_id) VALUES(?,?)", (name, -value))


def begin_if_empty(cursor) -> None:
    """A store without messages has nothing to read. Asked first: the write alone would take the lock at every open."""
    if cursor.execute("SELECT 1 FROM messages LIMIT 1").fetchone() is None and None in _read_so_far(cursor):
        # One statement: the connection commits each, and one end without the other says nothing.
        cursor.execute("INSERT OR IGNORE INTO message_inputs(name, message_id) VALUES(?, 0), (?, 0)", (_AT, _TOP))


def _digests(text: Optional[bytes]) -> set[str]:
    """Each digest in *text* that a separator follows."""
    found: set[str] = set()
    if text is None:
        return found
    kinds, at = text.translate(_KINDS), -1
    while (at := kinds.find(_DIGEST_THEN_SEPARATOR, at + 1)) >= 0:
        found.add(text[at:at + 64].decode("ascii"))
    return found


def _add(conn, pairs: Collection[tuple[str, int]]) -> None:
    conn.executemany("INSERT OR IGNORE INTO message_inputs(name, message_id) VALUES(?,?)", pairs)


def _read_noted(conn) -> None:
    """The digests in noted messages, for a step, inside the caller's write, like ``archive_names._read_noted``."""
    deadline = time.monotonic() + archive_names.STEP_S
    while (noted := conn.execute("SELECT message_id FROM message_inputs WHERE name='' LIMIT 1").fetchone()) is not None:
        row = conn.execute("SELECT CAST(content AS BLOB) FROM messages WHERE id=?", noted).fetchone()
        conn.execute("DELETE FROM message_inputs WHERE name='' AND message_id=?", noted)
        _add(conn, [(digest, noted[0]) for digest in _digests(row and row[0])])
        if time.monotonic() >= deadline:
            return


def _page(holder, which: str, bound: int) -> tuple[list[tuple[str, int]], Optional[int], bool]:
    """One read of the messages *which* picks, for ``READ_S`` seconds -> the digests they name, the last id read, and
    whether there was none after it."""
    pairs, last, deadline = [], None, time.monotonic() + archive_names.READ_S
    with holder._read_ctx() as conn:
        cursor = conn.execute(f"SELECT id, CAST(content AS BLOB) FROM messages WHERE {which}", (bound,))
        try:
            for last, text in cursor:
                pairs += [(digest, last) for digest in _digests(text)]
                if time.monotonic() >= deadline:
                    return pairs, last, False
        finally:
            cursor.close()  # ends the read
    return pairs, last, True


def _step(holder) -> bool:
    """One read or write of what is not read yet; False when there was nothing. A message that changes between a page and
    the write of what it names has its own note, so a digest found here can only be one too many, which keeps a file."""
    with holder._read_ctx() as conn:
        noted = conn.execute("SELECT 1 FROM message_inputs WHERE name='' LIMIT 1").fetchone() is not None
        at, top = _read_so_far(conn)
        newest = conn.execute("SELECT COALESCE(MAX(id), 0) FROM messages").fetchone()[0]
    if noted:
        archive_names.write_step(holder, _read_noted)
        return True
    if at is None or top is None:
        at = top = newest
    elif at == 0:
        if newest <= top:
            return False
        pairs, last, _ = _page(holder, "id > ? ORDER BY id", top)
        ends = {"top": top if last is None else last}
        holder._execute_write(lambda conn: (_add(conn, pairs), _set(conn, **ends)), patience_s=archive_names.PATIENCE_S)
        return True
    pairs, last, through = _page(holder, "id <= ? ORDER BY id DESC", at)
    ends = {"at": 0 if through or last is None else last - 1, "top": top}
    holder._execute_write(lambda conn: (_add(conn, pairs), _set(conn, **ends)), patience_s=archive_names.PATIENCE_S)
    return True


def index_inputs(holder, deadline: float) -> bool:
    """Read the digests that are not read yet until about *deadline* -> whether none is left. A read when so."""
    return archive_names.run_steps(lambda: _step(holder), deadline)


#: The first row says that older messages are still to be read, in the statement that also takes the upper end: of two
#: readers that began together, one may write its ends over those of the one that was through.
_NAMED_SQL = f"""
SELECT -1, NULL WHERE (SELECT message_id FROM message_inputs WHERE name = '{_AT}') IS NOT 0
    OR NOT EXISTS (SELECT 1 FROM message_inputs WHERE name = '{_TOP}')
UNION ALL SELECT asked.key, NULL FROM json_each(?) asked WHERE EXISTS (
    SELECT 1 FROM message_inputs a CROSS JOIN messages m ON m.id = a.message_id CROSS JOIN json_each(asked.value, '$[1]') needle
    WHERE a.name = json_extract(asked.value, '$[0]') AND instr(m.content, needle.value) > 0 AND m.{NOT_DELETED_ROW_SQL})
UNION ALL SELECT NULL, CAST(m.content AS BLOB) FROM message_inputs a CROSS JOIN messages m ON m.id = a.message_id
    WHERE a.name = '' AND m.{NOT_DELETED_ROW_SQL}
UNION ALL SELECT NULL, CAST(m.content AS BLOB) FROM messages m
    WHERE m.id > (SELECT -message_id FROM message_inputs WHERE name = '{_TOP}') AND m.{NOT_DELETED_ROW_SQL}"""


def inputs_named(conn, asked: Mapping[str, tuple[str, Sequence[str]]]) -> Optional[set[str]]:
    """Those keys of *asked*, each with its digest and the spellings of ``<digest>/<name>``, of which a message that is not
    a deleted chat's has a spelling; None while that is not known: older messages are still to be read, or those not read
    yet took longer than ``READ_S``. ONE statement, as in ``archive_names.archives_named``."""
    keys, by_digest = list(asked), {}
    for key, (digest, _needles) in asked.items():
        by_digest.setdefault(digest, []).append(key)
    named = {key for key in keys if not _DIGEST.fullmatch(asked[key][0])}  # of such a one the table says nothing
    deadline = time.monotonic() + archive_names.READ_S
    if not keys:
        at, top = _read_so_far(conn)
        return None if at != 0 or top is None else named
    cursor = conn.execute(_NAMED_SQL, (json.dumps(list(asked.values())),))
    try:
        for index, text in cursor:
            if index == -1:
                return None
            if index is not None:
                named.add(keys[index])
                continue
            if time.monotonic() >= deadline:
                return None
            if here := [key for digest in _digests(text) for key in by_digest.get(digest, ())]:
                said = text.decode("utf-8", "replace")
                named.update(key for key in here if any(needle in said for needle in asked[key][1]))
    finally:
        cursor.close()  # ends the read
    return named
