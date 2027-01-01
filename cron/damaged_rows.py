"""The text of a damaged ``job_runtime`` row, kept before a good copy replaces it.

A row nobody can parse counts as no row, so a load adopts the mirror's (older) runtime over it and a save writes its
own. ``keep`` runs in front of that write, for every job, and puts the text in ``FILE_NAME`` beside the database:
``{job_id: {"kept_at", "bytes", "text"}}``, the newest damage of each job. Nothing in Hermes reads it back."""
from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from cron import runtime_state
from utils import atomic_json_write, read_json_or_empty
from utils.files import preserve_file_owner, restore_file_owner

logger = logging.getLogger(__name__)

FILE_NAME = f"{runtime_state.DB_NAME}.damaged.json"  # that prefix: no profile export ships it (store_pair.scrub)
MAX_JOBS = 500  # the entries kept longest go first
MAX_BYTES = 64 * 1024  # of one text; the entry's "bytes" is its full size


def keep(conn: sqlite3.Connection, job_ids: Iterable[str]) -> None:
    """Keep the stored text of those of *job_ids* whose row is damaged. The caller holds the write transaction that
    replaces them, which also serializes the writers of the file. A failure is logged and does not stop that write:
    the scheduler would stand still for a text only a person can use."""
    ids = json.dumps([str(job_id) for job_id in job_ids])
    damaged = {job_id: text for job_id, fields, text in runtime_state._stored_fields(
        conn, "WHERE job_id IN (SELECT value FROM json_each(?))", (ids,)) if fields is None}
    if not damaged:
        return
    database = next(row[2] for row in conn.execute("PRAGMA database_list") if row[1] == "main")
    if not database:  # an in-memory copy: nothing is replaced
        return
    path = Path(database).with_name(FILE_NAME)
    if path.is_symlink():  # Hermes never makes one; root would read and write wherever the folder's owner points it
        logger.warning("cron runtime-state: the damaged row of job(s) %s is replaced, and its text is not kept: %s is "
                       "a link", ", ".join(sorted(damaged)), path)
        return
    kept = read_json_or_empty(path)
    now = datetime.now(timezone.utc).isoformat()
    for job_id, text in damaged.items():
        raw = text if isinstance(text, bytes) else str(text).encode()
        kept.pop(job_id, None)  # to the end: the newest
        # surrogateescape: text.encode("utf-8", "surrogateescape") gives the stored bytes back
        kept[job_id] = {"kept_at": now, "bytes": len(raw), "text": raw[:MAX_BYTES].decode("utf-8", "surrogateescape")}
    try:
        atomic_json_write(path, dict(list(kept.items())[-MAX_JOBS:]), mode=0o600, ensure_ascii=True)
        # root's first write (docker exec) would leave a file the gateway cannot read, only replace
        restore_file_owner(path, preserve_file_owner(path.parent))
    except OSError as exc:
        logger.warning("cron runtime-state: the damaged row of job(s) %s is replaced, and its text could not be kept "
                       "in %s: %s", ", ".join(sorted(damaged)), path, exc)
    else:
        logger.warning("cron runtime-state: the damaged row of job(s) %s is replaced; its text is kept in %s",
                       ", ".join(sorted(damaged)), path)
