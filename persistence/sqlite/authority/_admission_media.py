"""The admission ledger's media reads and writes: the held paths, the transcript mentions, the settled media lists
and the durable retirement candidates. File checks and unlinks stay with the owner, after these return.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from persistence.sqlite._schema_ddl import NOT_DELETED_ROW_SQL
from persistence.sqlite._session_router import each_file, has_files
from persistence.sqlite._state.keys import prefix_range
from persistence.sqlite.conversation._store.input_names import inputs_named
from session_rules.media import hosted_document_references

__all__ = [
    "drop_retired_candidates",
    "history_mentions",
    "record_retired_media",
    "retired_candidates",
    "settled_media",
    "unheld_media",
]


# The paths still held: each live admission's media and hosted documents, and every API turn's images.
def _held_media_paths(conn, media_root):
    # Project only references, not potentially large inline-image/history payloads; a live hosted
    # row's prompt is projected too, because its documents are held by text, not by a reference.
    # The prompt comes back as bytes: a stored payload keeps a lone surrogate as a JSON escape, which
    # json_extract decodes to bytes that are not UTF-8, so a TEXT column would fail the whole read.
    rows = conn.execute("""SELECT status, request_id, json_extract(payload_json,
            '$.attachments_v1.media', '$.native_text_v1.media', '$.api_turn_v1.media'),
            CASE WHEN status!='terminal' AND request_id LIKE 'hosted:%'
                 THEN CAST(json_extract(payload_json, '$.text') AS BLOB) END
            FROM session_admissions WHERE status!='terminal'
            OR json_type(payload_json, '$.api_turn_v1.media') IS NOT NULL""").fetchall()
    held = set()
    for status, request_id, encoded, prompt in rows:
        attachments, native, api = json.loads(encoded)
        text = None if prompt is None else bytes(prompt).decode('utf-8', 'surrogatepass')
        # API images remain canonical history context after the turn completes.
        references = list(api or ())
        if status != 'terminal':
            references.extend(attachments or ())
            references.extend(native or ())
            references.extend(hosted_document_references(request_id, {'text': text}, media_root))
        held.update(reference['path'] for reference in references)
    return held


# The digests are ONE bound JSON array, never one ``instr`` term each: the statement's size
# must not grow with the candidate count (SQLite's expression-depth limit fails at ~1000 terms).
# The rows a deleted chat left behind (``deleted_rows``) mention nothing.
_MENTIONS_SQL = ('WITH digests(value) AS MATERIALIZED (SELECT value FROM json_each(?)) SELECT CAST(content AS BLOB) FROM messages '
                 f'WHERE id>? AND {NOT_DELETED_ROW_SQL} AND EXISTS (SELECT 1 FROM digests WHERE instr(content, digests.value))')
# In a session's file no row is a deleted chat's.
_MENTIONS_IN_FILE_SQL = _MENTIONS_SQL.replace(f'AND {NOT_DELETED_ROW_SQL} ', '')


def _needles(reference):
    """How a message can mention *reference*: by the content-addressed tail ``<sha256>/<name>`` with either separator, raw
    or JSON-escaped, so every spelling a note can carry (the host path, a sandbox backend's
    ``to_agent_visible_cache_path``) counts."""
    tails = [reference['sha256'] + sep + Path(reference['path']).name for sep in ('/', '\\')]
    return sorted({*tails, *(json.dumps(tail)[1:-1] for tail in tails)})


def _mentioned_after(conn, references, after_id, sql=_MENTIONS_SQL):
    """The paths that a message with an id above *after_id* mentions. SQL picks the messages on the literal text before each
    candidate's digest directory, so only rows that could name a candidate reach the exact test."""
    digests = json.dumps(sorted({reference['sha256'] for reference in references}))
    needles = {needle: reference['path'] for reference in references for needle in _needles(reference)}
    mentioned = set()
    for (content,) in conn.execute(sql, (digests, after_id)):
        text = content.decode('utf-8', 'replace')
        mentioned.update(raw for needle, raw in needles.items() if needle in text)
    return mentioned


def _named_in_history(conn, references):
    return inputs_named(conn, {reference['path']: (reference['sha256'], _needles(reference)) for reference in references})


def history_mentions(holder, references):
    """``(watermark, mentioned)``: the highest ``messages.id`` and the paths a message up to it mentions, an index lookup
    (``input_names``); None while the store cannot tell. A message that comes to mention a path meanwhile has a higher id, or
    an admission holds the path."""
    with holder._read_ctx() as conn:
        in_files = [_mentioned_after(rows, references, 0, _MENTIONS_IN_FILE_SQL) for _sid, rows in each_file(holder, conn)]
        last_id = conn.execute('SELECT coalesce(max(id), 0) FROM messages').fetchone()[0]
        named = _named_in_history(conn, references)
    return None if named is None else (last_id, named.union(*in_files))


def unheld_media(holder, references, *, after_id, retain_history, media_root):
    """``(candidates, held)`` under the writer: a new admission cannot commit while the held set is computed."""
    def collect(conn):
        held = _held_media_paths(conn, media_root)
        if retain_history:
            held |= _mentioned_after(conn, references, after_id)
            held = held.union(*(_mentioned_after(rows, references, 0, _MENTIONS_IN_FILE_SQL) for _sid, rows in each_file(holder, conn)))
            # A row folded since ``after_id`` has an id below it. Not known: every path is held.
            if has_files(holder) and conn.execute('SELECT 1 FROM session_id_blocks LIMIT 1').fetchone() is not None:
                named = _named_in_history(conn, references)
                held |= {reference['path'] for reference in references} if named is None else named
        return [reference for reference in references if reference['path'] not in held], held
    return holder._execute_write(collect)


# Each settled admission's attachment and native media, one list per row.
def settled_media(holder):
    with holder._read_ctx() as conn:
        rows = conn.execute("""SELECT json_extract(payload_json, '$.attachments_v1.media', '$.native_text_v1.media')
            FROM session_admissions WHERE status='terminal' AND (json_type(payload_json, '$.attachments_v1.media')
            IS NOT NULL OR json_type(payload_json, '$.native_text_v1.media') IS NOT NULL)""").fetchall()
    media = []
    for (encoded,) in rows:
        attachments, native = json.loads(encoded)
        media.append((attachments or []) + (native or []))
    return media


# Records the references as durable retirement candidates, read back by ``retired_candidates``.
def record_retired_media(holder, references):
    from ..conversation._store.media import retire_media
    # No request id names a hosted prompt, so the media root is never read.
    holder._execute_write(lambda conn: retire_media(conn, {'attachments_v1': {'media': list(references)}}, media_root=None))


def retired_candidates(holder, kind):
    from ..conversation._store.media import PREFIX, SPILLOVER_PREFIX
    with holder._read_ctx() as conn:
        # Primary-key range, not LIKE: the common no-candidate case costs one index probe.
        rows = conn.execute('SELECT key,value FROM state_meta WHERE key>=? AND key<?',
                            prefix_range(PREFIX if kind == 'media' else SPILLOVER_PREFIX)).fetchall()
    return [(key, json.loads(raw)) for key, raw in rows]


def drop_retired_candidates(holder, keys):
    done = [(key,) for key in keys]
    holder._execute_write(lambda conn: conn.executemany('DELETE FROM state_meta WHERE key=?', done))
