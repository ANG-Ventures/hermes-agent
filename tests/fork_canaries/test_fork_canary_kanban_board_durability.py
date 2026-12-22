"""Fork canary K10: what the dispatcher does for a board file, and says when the file goes bad.

* The first ``disk I/O error`` on a board leaves one diagnostic row naming the board, the error code and the
  file identities (``kanban_db_ioerr.note_board_ioerr``); without it the 2026-11-17 zero-paging had no writer.
* The dispatcher leader holds an idle connection on every live board from the moment it takes the lock
  (``kanban_board_anchor.start_if_enabled``).

The ``sidecars:`` part of the corrupt-board line (``_kba_sidecar_identity``) is asserted by
``test_kanban_core_functionality.py::test_gateway_dispatcher_disables_corrupt_board_without_traceback``.

RED: drop the ``note_board_ioerr`` call in ``_KanbanDispatcher.tick_once_for_board`` or in the live
``_tick_once_for_board``, or the ``start_if_enabled`` call in ``_run_kanban_dispatcher``.
"""
from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time

import pytest

from gateway import kanban_watchers_dispatcher as kwd
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_db_ioerr as ioerr
from hermes_cli.sqlite_safe_read import has_live_connection
from tests.fork_canaries._kanban_dispatcher_rig import one_dispatcher_tick, temp_kanban_home

ROW = "kanban board IOERR (first in this process): "


def _extracted_class_tick(_monkeypatch):
    settings = kwd._resolve_dispatcher_settings({"max_in_progress": 1}, kb)
    assert kwd._KanbanDispatcher(kb, settings).tick_once_for_board("default") is None


@pytest.mark.parametrize("tick", [pytest.param(one_dispatcher_tick, id="_live_gateway_tick"), _extracted_class_tick])
def test_first_disk_io_error_on_a_board_is_diagnosed(tmp_path, monkeypatch, caplog, tick):
    temp_kanban_home(tmp_path, monkeypatch)
    db = kb.kanban_db_path(board="default")
    monkeypatch.setattr(ioerr, "_SEEN", set())
    monkeypatch.setattr(ioerr, "_lsof_holders", lambda _db: [])  # no host-wide lsof

    def failing_dispatch(_conn, **_kw):
        exc = sqlite3.OperationalError("disk I/O error")  # what sqlite raises: the text and the extended code
        exc.sqlite_errorcode, exc.sqlite_errorname = sqlite3.SQLITE_IOERR_SHORT_READ, "SQLITE_IOERR_SHORT_READ"
        raise exc

    monkeypatch.setattr(kbd, "dispatch_once", failing_dispatch)
    with caplog.at_level(logging.WARNING):
        tick(monkeypatch)

    rows = [m.removeprefix(ROW) for m in caplog.messages if m.startswith(ROW)]
    assert len(rows) == 1, caplog.messages
    row = json.loads(rows[0])
    assert (row["where"], row["db"], row["error"]) == ("dispatcher", str(db.resolve()), "disk I/O error")
    assert (row["errorcode"], row["errorname"]) == (sqlite3.SQLITE_IOERR_SHORT_READ, "SQLITE_IOERR_SHORT_READ")
    assert row["files"]["db"]["ino"] == db.stat().st_ino
    assert any(fd["file"] == "db" and not fd["stale"] for fd in row["own_fds"])


def test_dispatcher_leader_holds_every_board_open(tmp_path, monkeypatch):
    temp_kanban_home(tmp_path, monkeypatch)
    kb.create_board("second")
    boards = [kb.kanban_db_path(board="default"), kb.kanban_db_path(board="second")]
    kb.init_db(board="second")
    assert not any(has_live_connection(db) for db in boards)
    held = []

    async def at_boot():
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not all(has_live_connection(db) for db in boards):
            await asyncio.sleep(0.02)
        held.extend(has_live_connection(db) for db in boards)

    one_dispatcher_tick(monkeypatch, at_boot=at_boot)

    assert held == [True, True], "the dispatcher leader left a live board unanchored"
