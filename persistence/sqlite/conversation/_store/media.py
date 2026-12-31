"""Retired media and spillover candidates recorded inside the deletion fence."""


import hashlib
import json
from pathlib import Path


PREFIX = 'gateway.media.retired.v1.'


SPILLOVER_PREFIX = 'gateway.spillover.retired.v1.'


#: On a message dict that ``drop_gone_files`` changed: the live message it was made from is to change too.
FILES_TAKEN_OUT = '_files_taken_out'


def retire_media(conn, payload, request_id='', *, media_root):
    from session_rules.media import admission_media_references, hosted_document_references
    hosted = hosted_document_references(request_id, payload, media_root) if media_root is not None else []
    references = [*admission_media_references(payload), *hosted,
                  *payload.get('api_turn_v1', {}).get('media', [])]
    for reference in references:
        # A stored payload can name a path with a lone surrogate; a strict encode would abort the delete.
        key = PREFIX + hashlib.sha256(reference['path'].encode('utf-8', 'surrogatepass')).hexdigest()
        conn.execute('INSERT OR IGNORE INTO state_meta(key,value) VALUES(?,?)',
                     (key, json.dumps(reference)))


def archives_named(conn, where, value):
    """The archives (spillover and prune originals) that the messages picked by *where* point at."""
    from persistence.sqlite.conversation._store.rules import SPILLOVER_SQL_FILTER
    from session_rules.media import retirement_candidates_in_text
    names = set()
    for texts in conn.execute(f"SELECT content, api_content FROM messages WHERE {where} AND {SPILLOVER_SQL_FILTER}", (value,)):
        names |= retirement_candidates_in_text(*(text for text in texts if isinstance(text, str)))  # not a damaged row's bytes
    return names


def drop_gone_files(message, home):
    """For one message about to be copied from a chat that was deleted first: its files may be gone, and a copy names none
    that is. *home* is the profile's. A file that is there stays: from the write on, the copy's message names it."""
    from session_rules.media import without_gone_files

    def exists(path):
        return (Path(home) / path).exists()

    def inputs(digest):
        folders = (Path(home) / documents / 'native-inputs' / digest for documents in ('cache/documents', 'document_cache'))
        return [file.name for folder in folders if folder.is_dir() for file in folder.iterdir()]

    for field in ('content', 'api_content'):
        if message.get(field) and (left := without_gone_files(message[field], exists, inputs)) != message[field]:
            message[field] = left
            message[FILES_TAKEN_OUT] = True


def note_archives(conn, names):
    """Record them as durable candidates (#126351), inside the transaction that deletes the messages or says they are."""
    conn.executemany('INSERT OR IGNORE INTO state_meta(key,value) VALUES(?,?)',
                     [(SPILLOVER_PREFIX + n, json.dumps(n)) for n in names])


def retire_spillover(conn, message_id):
    """For one doomed message: the pointers vanish with the row."""
    note_archives(conn, archives_named(conn, "id=?", message_id))
