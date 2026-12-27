"""A kanban delegation unit's own session store (``delegation.unit_store: own``).

The unit's children write ``<home>/delegation-units/<attempt>/state.db`` instead of the profile's shared store, so a
unit starved of CPU holds only its own file's write lock. The file is opened by the code that opens any store: a write
is acknowledged after its commit. Nothing here deletes or imports it. Resume records and the delegation ledger stay in
the home store.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Optional

from hermes_constants import mkdir_under_hermes_home
from persistence import ProfileScope
from persistence.core.admin import AdminUnsupported
from persistence_assembly import Persistence, open_persistence, open_profile_repair, profile_scope


def unit_store_dir(home: Path, attempt_id: str) -> Path:
    """The directory of one attempt's store: ``state.db``, its sidecars and the backend's schema cache."""
    return Path(home) / "delegation-units" / re.sub(r"[^A-Za-z0-9_-]", "_", attempt_id)


def open_unit_store(attempt_id: str, parent_session_id: Optional[str]) -> Persistence:
    """The current profile's store for this attempt, holding the parent's row and its ancestors' (the children's
    foreign key and every lineage walk need them). They are rows only: their message counters describe transcripts that
    are in the home store."""
    home = profile_scope()
    directory = unit_store_dir(home.profile_dir, attempt_id)
    mkdir_under_hermes_home(directory)
    store = open_persistence(ProfileScope(profile_dir=home.profile_dir, name=home.name, store_dir=directory), eager=True)
    try:
        source, target = open_profile_repair(home, read_only=True), open_profile_repair(store.scope, read_only=False)
        if isinstance(source, AdminUnsupported) or isinstance(target, AdminUnsupported):
            raise RuntimeError("the configured storage backend cannot copy a session row")
        rows: dict[str, dict[str, Any]] = {}
        sid = parent_session_id
        while sid and sid not in rows and (row := source.export_session_row(sid)) is not None:
            rows[sid], sid = row, row["session"]["parent_session_id"]
        for row in reversed(rows.values()):  # a parent link survives only when the parent is already there
            target.import_moved_session(row, profile_name=row["session"]["profile_name"] or home.name)
    except BaseException:
        store.close()
        raise
    return store
