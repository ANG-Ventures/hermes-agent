"""``StoreAdmin`` on one SQLite ``state.db``: doctor probes, journal mode, schema and FTS repair, VACUUM, backup and
restore, and the path-targeted verify, recovery and ledger probes."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from pathlib import Path

from persistence.core.admin import SessionCopyWhole, SessionFileFetch, SessionFileFolded, SessionFilesAside
from persistence.core.errors import SessionFileRefused

from .._backend import translated
from . import session_file, session_move, session_whole
from ._backup import BackupAdmin
from ._doctor import DoctorAdmin
from ._maintenance import MaintenanceAdmin

__all__ = ["SQLiteStoreAdmin"]


class SQLiteStoreAdmin(DoctorAdmin, MaintenanceAdmin, BackupAdmin):
    """Every ``StoreAdmin`` operation on the one file the handle was opened for."""

    def make_whole(self, fetch: SessionFileFetch | Path, *, since_ns: int | None = None) -> SessionCopyWhole:
        self._require_writable("make_whole")
        with translated():
            if isinstance(fetch, Path):
                fetch = (session_whole.fetch_from(fetch) if since_ns is None
                         else session_whole.fetch_moved(fetch, self.db_path, since_ns))
            return session_whole.make_whole_file(self.db_path, fetch)

    def session_files_set_aside(self, since_ns: int) -> list[tuple[Path, Path]]:
        return session_file.aside_since(self.db_path.parent, since_ns)

    def sessions_named_in_files(self, *, live: bool = False, strict: bool = False, alone: bool = False) -> list[str]:
        with translated():
            return session_whole.named_in(self.db_path, live=live, strict=strict, alone=alone)

    def set_session_files_aside(self, session_ids: Iterable[str]) -> SessionFilesAside:
        moved, left, home = [], [], self.db_path.parent
        for session_id in session_ids:
            try:
                place = session_file.path_for(home, session_id)
                if place.resolve() != home.resolve() / place.relative_to(home):
                    raise SessionFileRefused("unknown", f"{place} leads out of the home (a link)")
                kept = session_move.set_aside(home, session_id)
            except (SessionFileRefused, OSError, sqlite3.Error) as exc:  # the store is replaced by now: go on
                left.append((session_id, str(exc)))
            else:
                moved.extend(() if kept is None else (kept,))
        return SessionFilesAside(tuple(moved), tuple(left))

    def keep_aside(self, home: Path) -> Path:
        return session_move.keep_aside(self.db_path, home)

    def why_not_a_copy(self, home: Path) -> str:
        return session_move.why_not_a_copy(self.db_path, home)

    def session_file_held_in(self, folded: SessionFileFolded, *, live: bool = False) -> bool:
        return session_whole.held_in(self.db_path, folded, live=live)

    def is_session_file(self) -> bool:
        return session_move.record_of(self.db_path) is not None

    def is_other_programs_database(self) -> bool:
        return session_whole.other_programs(self.db_path)

    def session_place(self, session_id: str) -> Path:
        return session_file.path_for(self.db_path.parent, session_id)
