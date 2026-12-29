"""Resolved board handles and the identity carried across a worker launch."""
from __future__ import annotations

import logging
import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from hermes_cli import record_switch
from hermes_cli.kanban_board_select import BoardNotFound
from hermes_cli.kanban_records import RecordsAbsent, RecordsUnreadable

_log = logging.getLogger(__name__)
BOARD_ID_ENV = 'HERMES_KANBAN_BOARD_ID'


@dataclass(frozen=True)
class BoardRef:
    board_id: str
    slug: str
    db_path: Path
    state_dir: Path


def identity(conn: sqlite3.Connection) -> str | None:
    """Legacy snapshots and arbitrary path pins may not have an identity."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='board_identity'").fetchone():
        return None
    row = conn.execute('SELECT board_id FROM board_identity WHERE singleton=1').fetchone()
    return row[0] if row else None


def _ref(slug: str, path: Path) -> BoardRef:
    from hermes_cli import kanban_db as kb

    from hermes_cli.kanban_db_connect import board_id_at

    try:
        board_id = board_id_at(path)
    except (OSError, sqlite3.Error, kb.KanbanDbNotABoardError) as exc:
        raise RecordsUnreadable(f'kanban: board {slug}: {exc}') from exc
    if not board_id:
        raise RecordsAbsent(f'kanban: board {slug} has no id yet; open it once with current code')
    return BoardRef(board_id, slug, path, kb.board_state_dir(slug))


def resolve(slug: str) -> BoardRef:
    """Resolve a registry name, independently of a worker's ambient pin. Never create a file."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_board_registry import board_db_layout

    want = kb._normalize_board_slug(slug)
    want = kb.resolve_board_alias(want) or want
    for name, path in board_db_layout():
        if name == want and path.exists():
            return _ref(name, path)
    raise BoardNotFound(f'kanban: board {slug!r} does not exist')


def each() -> Iterator[BoardRef]:
    """Registry order, including archived boards with files. A failed listing propagates."""
    from hermes_cli.kanban_db_board_registry import board_db_layout

    for slug, path in board_db_layout():
        if not path.exists():
            continue
        try:
            yield _ref(slug, path)
        except RecordsUnreadable as exc:
            _log.warning('kanban: board sweep skips %s: %s', slug, exc)


def for_launch(conn: sqlite3.Connection, board: str | None) -> BoardRef | str | None:
    """Keep the claim's identity even if the file changes before the worker opens it."""
    from hermes_cli import kanban_db as kb

    board_id = identity(conn)
    if not board_id:
        return board
    slug = kb._normalize_board_slug(board) or kb.get_current_board()
    return BoardRef(board_id, slug, kb.kanban_db_path(board=board), kb.board_state_dir(slug))


def pin_worker(env: dict[str, str], path: Path, claimed_id: str | None) -> None:
    from hermes_cli.kanban_db_connect import board_id_at
    from hermes_cli.kanban_db import kanban_home

    # Only the identity switch follows the dispatcher. Never redirect board resolution.
    env['HERMES_KANBAN_BOARD_SWITCH_HOME'] = str(kanban_home())
    env['HERMES_KANBAN_DB'] = str(path)
    env.pop(BOARD_ID_ENV, None)
    # Direct launches without a claim connection (including older callers).
    if claimed_id is None and path.is_file():
        claimed_id = board_id_at(path)
    if claimed_id:
        env[BOARD_ID_ENV] = claimed_id


def check_pin(conn: sqlite3.Connection, path: Path) -> None:
    """Check the opened file before migrations, never another board visited by a sweep."""
    expected = os.environ.get(BOARD_ID_ENV, '').strip()
    if not expected:
        return
    from hermes_cli import kanban_db as kb

    # Compared, never opened: raw_db_pin() would refuse a drill its own file because the inherited pin is live.
    pin = '' if kb.kanban_sandbox_enabled() else os.environ.get('HERMES_KANBAN_DB', '').strip()
    if not pin or Path(pin).expanduser().resolve() != path.resolve():
        return
    owner = os.environ.get('HERMES_KANBAN_BOARD_SWITCH_HOME')
    mode = record_switch.mode('board_refs', home=Path(owner) if owner else None)
    if mode == 'off':
        return
    actual = identity(conn)
    if actual and actual != expected:
        message = f'kanban: worker expected board {expected}, pinned file {path} holds {actual}'
        if mode == 'on':
            raise ValueError(message)
        _log.warning('%s (shadow)', message)
