"""A board and the ``kanban-archive.db`` beside it are one pair in every backup and restore (t_881a366b).

Text that was moved off a board is in its archive only. So the archive is copied after its board (what a copied board says
is archived is then in the copied archive), and a restore never leaves a board beside an archive without its text."""
from __future__ import annotations

import logging
import sqlite3
from pathlib import Path
from typing import Iterable

from hermes_cli.kanban_archive_read import ARCHIVE_NAME

logger = logging.getLogger(__name__)
BOARD_NAME = "kanban.db"


def archives_last(paths: Iterable) -> list:
    return sorted(paths, key=lambda p: Path(p).name == ARCHIVE_NAME)


def refuse_archive_alone(dst: Path, restored: set[Path]) -> None:
    """``OSError`` when the archive ``dst`` would be written over without its board: the board here stays, and what it says
    is archived is in the archive here."""
    board = dst.with_name(BOARD_NAME)
    if dst.name == ARCHIVE_NAME and board not in restored and board.exists():
        raise OSError("its board was not restored with it, and the board here needs the archive here")


def _refuse_half_pair(src: Path, dst: Path, restored: set[Path]) -> None:
    """The same for a file of a snapshot, and for a board whose text is not in the archive it would get: the snapshot's,
    else the one here."""
    refuse_archive_alone(dst, restored)
    if dst.name != BOARD_NAME or not dst.exists():
        return
    from hermes_cli.kanban_text_archive import unheld
    archive = next((p for p in (src.with_name(ARCHIVE_NAME), dst.with_name(ARCHIVE_NAME)) if p.is_file()), None)
    if missing := unheld(src, archive):
        raise OSError(f"{archive or ARCHIVE_NAME} does not hold the archived text of {missing} of its card(s)")


def half_pair(rel: str, src: Path, dst: Path, restored: set[Path]) -> bool:
    """Whether the snapshot file ``rel`` is left out, which is said: the file here stays as it is."""
    try:
        _refuse_half_pair(src, dst, restored)
    except (OSError, sqlite3.Error) as exc:
        print(f"  ⚠ Restore: {rel} was NOT restored: {exc}")
        logger.error("Snapshot %s was not restored: %s", rel, exc)
        return True
    return False
