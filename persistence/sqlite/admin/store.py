"""``StoreAdmin`` on one SQLite ``state.db``: doctor probes, journal mode, schema and FTS repair, VACUUM, backup and
restore, and the path-targeted verify, recovery and ledger probes."""

from __future__ import annotations

from pathlib import Path

from persistence.core.admin import SessionCopyWhole, SessionFileFetch

from .._backend import translated
from . import session_whole
from ._backup import BackupAdmin
from ._doctor import DoctorAdmin
from ._maintenance import MaintenanceAdmin

__all__ = ["SQLiteStoreAdmin"]


class SQLiteStoreAdmin(DoctorAdmin, MaintenanceAdmin, BackupAdmin):
    """Every ``StoreAdmin`` operation on the one file the handle was opened for."""

    def make_whole(self, fetch: SessionFileFetch | Path) -> SessionCopyWhole:
        self._require_writable("make_whole")
        with translated():
            return session_whole.make_whole_file(
                self.db_path, session_whole.fetch_from(fetch) if isinstance(fetch, Path) else fetch)
