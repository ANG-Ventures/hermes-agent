"""The last save of a session: bounded, and owed on disk when lcm.db refuses it (fork-only; t_18e89bb6).

Hosts call the session-end hook from paths that must not wait, so the save gives up after 50 ms. No later turn
of that session would repeat it, so the refused rows go to ``<lcm.db>.owed/<session>.json`` and the next engine
start on this database, for any session, stores them.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List

from .sqlite_util import _is_sqlite_locked_error, _temporary_sqlite_busy_timeout

if TYPE_CHECKING:
    from .engine import LCMEngine
    from .store import MessageStore

logger = logging.getLogger(__name__)

_SESSION_END_BUSY_TIMEOUT_MS = 50
_SETTLE_BUSY_TIMEOUT_MS = 250  # an engine start waits at most this long; the rows stay owed after it


def append_rows(engine: "LCMEngine", messages: List[Dict[str, Any]], token_estimates: List[int]) -> None:
    """Store one ingest batch; until it is stored, ``engine._unsaved_batch`` holds it for :func:`_owe`."""
    engine._unsaved_batch = {
        "session_id": engine._session_id, "messages": messages, "token_estimates": token_estimates,
        "source": engine._session_platform, "conversation_id": engine._conversation_id,
    }
    engine._store._append_protected_batch(**engine._unsaved_batch)
    engine._unsaved_batch = None


def save_at_session_end(engine: "LCMEngine", session_id: str, messages: List[Dict[str, Any]]) -> None:
    """Best-effort final ingest, then lifecycle finalization; never raises for a held lock."""
    try:
        with _temporary_sqlite_busy_timeout(
            [getattr(engine._store, "_conn", None), getattr(engine._lifecycle, "_conn", None)],
            _SESSION_END_BUSY_TIMEOUT_MS,
        ):
            if _ingest(engine, messages):
                _finalize(engine, session_id)
    except KeyboardInterrupt:
        logger.warning("LCM session-end ingest/finalize interrupted before bounded flush completed")
    except Exception as exc:
        if not _is_sqlite_locked_error(exc):
            raise
        logger.warning("LCM session-end ingest/finalize skipped due to SQLite lock before bounded flush: %s", exc)


def _ingest(engine: "LCMEngine", messages: List[Dict[str, Any]]) -> bool:
    engine._unsaved_batch = None
    try:
        engine._ingest_messages(messages)
        return True
    except KeyboardInterrupt:
        logger.warning("LCM session-end raw-message ingest interrupted; %s", _owe(engine))
    except Exception as exc:
        if not _is_sqlite_locked_error(exc):
            raise
        logger.warning(
            "LCM session-end raw-message ingest skipped due to SQLite lock after short wait; %s: %s", _owe(engine), exc)
    return False


def _finalize(engine: "LCMEngine", session_id: str) -> None:
    try:
        engine._lifecycle.finalize_session(
            engine._conversation_id, session_id, frontier_store_id=engine._last_compacted_store_id)
    except KeyboardInterrupt:
        logger.warning(
            "LCM session-end lifecycle finalization interrupted; "
            "raw messages may be ingested but lifecycle state may be finalized later")
    except Exception as exc:
        if not _is_sqlite_locked_error(exc):
            raise
        logger.warning(
            "LCM session-end lifecycle finalization skipped due to SQLite lock after short wait; "
            "raw messages were ingested but lifecycle state may be finalized later: %s", exc)


def _owed_dir(store: "MessageStore") -> Path:
    return Path(f"{store.db_path}.owed")


def _last_store_id(store: "MessageStore", session_id: str) -> int:
    tail = store.get_session_tail(session_id, limit=1)
    return int(tail[-1]["store_id"]) if tail else 0


def _owe(engine: "LCMEngine") -> str:
    """Write the refused batch to disk; returns what the log line says about the final messages."""
    batch, engine._unsaved_batch = engine._unsaved_batch, None
    if batch is None:
        return "final messages may be absent from the plugin-local store"
    store = engine._store
    try:
        # An engine that goes on with this session must look at what is stored, not at its old cursor.
        engine._ingest_cursor_needs_reconcile = True
        mark = {**batch, "after_store_id": _last_store_id(store, batch["session_id"])}
        text = store._cipher.encrypt_text(json.dumps(mark, default=str), field="owed")
        directory = _owed_dir(store)
        directory.mkdir(mode=0o700, exist_ok=True)
        path = directory / f"{hashlib.sha256(batch['session_id'].encode()).hexdigest()[:32]}.json"
        partial = path.with_suffix(f".{os.getpid()}.tmp")
        fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(str(text))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(partial, path)
    except Exception:
        logger.exception("LCM could not write down the refused final save of session %s", batch["session_id"])
        return "final messages may be absent from the plugin-local store"
    return f"{len(batch['messages'])} final message(s) are owed and will be stored at the next engine start"


def settle_owed_saves(store: "MessageStore") -> None:
    """Store every owed batch of this database. One that is refused again stays owed; never raises."""
    try:
        marks = sorted(_owed_dir(store).glob("*.json"))
    except OSError:
        return
    for path in marks:
        try:
            with _temporary_sqlite_busy_timeout([store._conn], _SETTLE_BUSY_TIMEOUT_MS):
                _settle(store, path)
        except FileNotFoundError:
            continue  # another process settled it
        except Exception as exc:
            if _is_sqlite_locked_error(exc):
                logger.info("LCM owed final save still waits for the database: %s", exc)
                return
            logger.exception("LCM could not store the owed final save %s; it is kept", path)


def _settle(store: "MessageStore", path: Path) -> None:
    mark = json.loads(str(store._cipher.decrypt_text(path.read_text(encoding="utf-8-sig"), field="owed")))
    session_id = mark["session_id"]
    with store._write_lock:
        conn = store._conn
        if conn is None:
            return
        conn.execute("BEGIN IMMEDIATE")
        try:
            # Rows added since mean the session went on: its replayed transcript already brought these rows.
            # Rows gone mean it was deleted or moved. Either way storing them now would be wrong.
            current = _last_store_id(store, session_id)
            if current == mark["after_store_id"]:
                store._append_protected_batch(
                    session_id, mark["messages"], mark["token_estimates"], source=mark["source"],
                    conversation_id=mark["conversation_id"])  # commits
                logger.info("LCM stored %d owed final message(s) of session %s", len(mark["messages"]), session_id)
        finally:
            if conn.in_transaction:
                conn.rollback()
    path.unlink(missing_ok=True)
