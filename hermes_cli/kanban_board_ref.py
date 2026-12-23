"""A board by id, not by slug (ontology D3; ``records.board_refs``).

``board_identity`` is written once, when a board is initialised by code that knows it. Read only; no caller yet
(slice D3-23).
"""
from __future__ import annotations

import contextlib
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from hermes_cli.kanban_board_select import BoardNotFound
from hermes_cli.kanban_records_schema import RecordsAbsent, RecordsUnreadable, query

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class BoardRef:
    board_id: str
    slug: str
    db_path: Path
    state_dir: Path


def _ref(slug: str, path: Path) -> BoardRef:
    from hermes_cli import kanban_db as kb

    try:
        conn = kb.connect_readonly(path)
    except Exception as exc:
        raise RecordsUnreadable(f"kanban: board {slug}: {type(exc).__name__}: {exc}") from exc
    with contextlib.closing(conn):
        rows = query(conn, "SELECT board_id FROM board_identity")
    if not rows:
        raise RecordsAbsent(f"kanban: board {slug} has no id yet; open it once with current code")
    return BoardRef(rows[0][0], slug, path, kb.board_state_dir(slug))


def resolve(slug: str) -> BoardRef:
    """Raises ``BoardNotFound``, or ``RecordsUnreadable`` when the board exists and its id cannot be read."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_board_registry import board_db_layout

    want = kb._normalize_board_slug(slug)
    want = kb.resolve_board_alias(want) or want
    for name, path in board_db_layout():
        if name == want and path.exists():
            return _ref(name, path)
    raise BoardNotFound(f"kanban: board {slug!r} does not exist")


def each() -> Iterator[BoardRef]:
    """Every readable board; one that is not is skipped and logged."""
    from hermes_cli.kanban_db_board_registry import board_db_layout

    for slug, path in board_db_layout():
        if not path.exists():
            continue
        try:
            yield _ref(slug, path)
        except RecordsUnreadable as exc:
            _log.warning("kanban: board sweep skips %s: %s", slug, exc)
