"""Test seams for the SQLite backend: the fixture hooks the contract suites call on the in-memory reference, given their SQLite meaning.

``ContractSQLiteBackend`` serves any profile the suites name, each at its place under the suites' fake root mirrored under the test's HERMES_HOME, and attaches to every store handle it opens the seeding seams of the reference repositories: ``search.seed_session``, ``search.seed_message``, ``search.seed_deferred_rebuild``, ``usage.seed_session``, ``usage.set_session_archived``, ``sessions.seed_ledger_admission``, ``admissions.seed_stop_cause``, ``runtime.seed_local_receipt``, ``runtime.seed_retirement`` and ``runtime.seed_state_feature``. Each seeds the rows main stores (``seed_state_feature`` the marker a future feature writes), through the contract verbs where one exists and otherwise through direct SQL on the store's holder. Every handle also carries the reference handle's ``owner_profile``, the profile the backend stamps as the store's owner. The seams that need the conversation family's store modules import them on first use. ``session_db(scope)`` is one profile's store holder (the suites' SQL reads), ``scope_store(scope)["sessions"][id]`` writes raw cells of one stored session row, the reference's row-dict seam, ``begin_epoch(scope, instance_id)`` begins an authority epoch with main's runtime epoch write, ``replace_store(scope)`` puts a copy of the store file at its path, and ``close_store_under(scope)`` force-closes the store under its handles as a profile delete's sweep does. ``root`` is the folder every served profile sits under, so a child process re-assembles the same backend with ``ContractSQLiteBackend({}, root=root)``. These are test plumbing; nothing here is product code.
"""

from __future__ import annotations

import importlib
import json
import os
import shutil
from contextvars import ContextVar
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence, cast

from persistence import MessageId, ProfileScope, RowVisibility, SessionId
from persistence.core.canonical import canonical_json
from persistence.conversation.messages import NewMessage
from persistence.conversation.sessions import NewSession
from persistence.sqlite import SQLiteBackend
from persistence.sqlite._backend import SQLiteStore
from persistence.sqlite._holder import StoreHolder
from session_rules.state_compat import FEATURE_MARKER_PREFIX
from tests.contracts._scopes import CONTRACT_ROOT


def _store_module(name: str) -> Any:
    """One of the conversation family's store modules, imported on first use."""
    return importlib.import_module("persistence.sqlite.conversation._store." + name)


def _write(store: _ContractStore, sql: str, params: Sequence[Any]) -> int:
    """Run one statement in the holder's write transaction; returns the changed row count."""
    return store.cold()._execute_write(lambda conn: conn.execute(sql, tuple(params)).rowcount)


# ── search: sessions and rows the filters read ──────────────────────────────


def _search_seed_session(store: _ContractStore, session_id: str, *, source: Optional[str] = None, model: Optional[str] = None,
                         started_at: Optional[float] = None, delegate_child: bool = False) -> SessionId:
    """A stored session row with the start time and source the filters read; a delegate child carries ``main``'s ``_delegate_from`` creation marker."""
    store.sessions.create(NewSession(SessionId(session_id), source, model=model))
    if started_at is not None:
        _write(store, "UPDATE sessions SET started_at = ? WHERE id = ?", (started_at, session_id))
    if delegate_child:
        _write(store, "UPDATE sessions SET model_config = ? WHERE id = ?", (json.dumps({"_delegate_from": "seed-parent"}), session_id))
    return SessionId(session_id)


_VISIBILITY_FLAGS = {RowVisibility.REWOUND: (0, 0), RowVisibility.COMPACTION_ARCHIVED: (0, 1)}


def _search_seed_message(store: _ContractStore, session_id: str, role: str, content: Any, *, timestamp: float,
                         tool_name: Optional[str] = None, tool_calls: Sequence[Mapping[str, Any]] = (),
                         display_kind: Optional[str] = None, visibility: RowVisibility = RowVisibility.ACTIVE,
                         message_uid: Optional[str] = None) -> MessageId:
    """One transcript row appended through the messages verb, then given the stored ``active``/``compacted`` flags of ``visibility``."""
    message = NewMessage(role, content, float(timestamp), tool_name=tool_name, tool_calls=tuple(tool_calls), display_kind=display_kind,
                         message_uid=message_uid)
    row_id = store.messages.append(SessionId(session_id), message)
    if visibility is not RowVisibility.ACTIVE:
        _write(store, "UPDATE messages SET active = ?, compacted = ? WHERE id = ?", (*_VISIBILITY_FLAGS[visibility], row_id))
    return row_id


def _search_seed_deferred_rebuild(store: _ContractStore, total: int, indexed: int) -> None:
    """The deferred FTS rebuild markers ``main`` keeps in ``state_meta``: the high-water id (``total``) and the backfill progress (``indexed``)."""
    holder = store.cold()
    holder.set_meta("fts_rebuild_high_water", str(int(total)))
    holder.set_meta("fts_rebuild_progress", str(int(indexed)))


# ── usage: the session columns the totals filter reads ──────────────────────


def _usage_seed_session(store: _ContractStore, session_id: str, *, message_count: int = 0,
                        parent_session_id: Optional[str] = None, archived: bool = False) -> SessionId:
    """A ``cli`` session row with the stored message count, parent link and archived flag the totals filter reads."""
    parent = SessionId(parent_session_id) if parent_session_id else None
    store.sessions.create(NewSession(SessionId(session_id), "cli", parent_session_id=parent))
    _write(store, "UPDATE sessions SET message_count = ?, archived = ? WHERE id = ?", (message_count, int(archived), session_id))
    return SessionId(session_id)


def _usage_set_session_archived(store: _ContractStore, session_id: str, archived: bool) -> None:
    if not _write(store, "UPDATE sessions SET archived = ? WHERE id = ?", (int(archived), session_id)):
        raise KeyError(session_id)


# ── sessions: the admissions ledger the delete fence reads ──────────────────


def _seed_ledger_admission(store: _ContractStore, session_id: SessionId, *, status: str = "queued") -> None:
    """One ``session_admissions`` row targeting ``session_id`` in ``status``; a started row carries the owner epoch and generation the schema requires."""
    def write(conn: Any) -> None:
        (count,) = conn.execute("SELECT COUNT(*) FROM session_admissions").fetchone()
        admission_id = f"seed-adm-{count}"
        conn.execute(
            "INSERT INTO session_admissions(admission_id, request_id, principal_id, target_session_id, lineage_json,"
            " payload_json, payload_digest, intent, status, owner_epoch, generation) VALUES (?, ?, ?, ?, ?, ?, ?, 'queue', ?, ?, ?)",
            (admission_id, admission_id, "contract-seed", str(session_id), json.dumps([str(session_id)]), "{}", "", status,
             0, 0 if status == "started" else None))
    store.cold()._execute_write(write)


# ── admissions: the bytes stored as a claim's Stop cause ────────────────────


def _seed_stop_cause(store: _ContractStore, admission_id: str, stored: bytes) -> None:
    """``stored`` as the text of the cause ``record_stop_cause`` keeps for ``admission_id``, whatever it holds."""
    from persistence.sqlite.authority._runtime import STOP_CAUSE_PREFIX

    _write(store, "INSERT OR REPLACE INTO state_meta(key, value) VALUES (?, CAST(? AS TEXT))", (STOP_CAUSE_PREFIX + admission_id, stored))


# ── runtime: the local policy receipt and the retirement marker ────────────


def _seed_local_receipt(store: _ContractStore, session_id: str, receipt: Mapping[str, Any]) -> None:
    """``receipt`` stored as ``main`` keeps a local policy receipt: canonical JSON under ``POLICY_PREFIX + session_id``."""
    key = _store_module("local").POLICY_PREFIX + session_id
    _write(store, "INSERT OR REPLACE INTO state_meta(key, value) VALUES (?, ?)", (key, canonical_json(dict(receipt))))


def _seed_retirement(store: _ContractStore, session_id: str, *, expires: bool = False) -> None:
    """The retirement marker ``main``'s ``retire_routes`` writes for ``session_id``, alone; ``expires`` makes it a sweep's marker."""
    retirement = _store_module("retirement")
    store.cold()._execute_write(lambda conn: retirement._mark_retired(conn, retirement.RETIRED_PREFIX + session_id, expires=expires, own=True))


def _seed_state_feature(store: _ContractStore, name: str) -> None:
    """The saved-state marker a newer build declaring feature ``name`` leaves."""
    _write(store, "INSERT OR REPLACE INTO state_meta(key, value) VALUES (?, '{}')", (FEATURE_MARKER_PREFIX + name,))


# ── raw session cells (the reference's row-dict seam) ───────────────────────


def _cell(value: Any) -> Any:
    """A datetime is stored as ``main`` stores instants, epoch seconds; anything else lands as given."""
    return value.timestamp() if isinstance(value, datetime) else value


def _session_columns(store: _ContractStore) -> set[str]:
    with store.cold()._read_ctx() as conn:
        return {row[1] for row in conn.execute("PRAGMA table_info(sessions)")}


class _SessionCells:
    """One stored session row: assigning a cell writes that column as given, bypassing every typed write path."""

    def __init__(self, store: _ContractStore, session_id: str) -> None:
        self._store = store
        self._session_id = session_id

    def __setitem__(self, column: str, value: Any) -> None:
        self.update({column: value})

    def update(self, cells: Optional[Mapping[str, Any]] = None, **more: Any) -> None:
        cells = {**(cells or {}), **more}
        unknown = set(cells) - _session_columns(self._store)
        if unknown:
            raise KeyError(f"sessions has no column {sorted(unknown)}")
        assignments = ", ".join(f"{column} = ?" for column in cells)
        params = [_cell(value) for value in cells.values()]
        if not _write(self._store, f"UPDATE sessions SET {assignments} WHERE id = ?", (*params, self._session_id)):
            raise KeyError(self._session_id)


class _SessionRows:
    """The stored session rows of one profile, by id."""

    def __init__(self, store: _ContractStore) -> None:
        self._store = store

    def __getitem__(self, session_id: str) -> _SessionCells:
        if self._store.cold()._read_one("SELECT 1 FROM sessions WHERE id = ?", (session_id,)) is None:
            raise KeyError(session_id)
        return _SessionCells(self._store, session_id)


# ── the authority epoch ─────────────────────────────────────────────────────


def _begin_epoch(conn: Any, instance_id: str) -> int:
    """The epoch write ``main``'s ``begin_runtime_epoch`` makes, without the saved-state check and writer stamp it runs first: the singleton epoch row advanced and stamped with ``instance_id``."""
    conn.execute('''INSERT INTO runtime_epoch(singleton,epoch,instance_id) VALUES(1,1,?)
            ON CONFLICT(singleton) DO UPDATE SET epoch=runtime_epoch.epoch+1, instance_id=excluded.instance_id''', (instance_id,))
    return int(conn.execute("SELECT epoch FROM runtime_epoch WHERE singleton=1").fetchone()[0])


# ── the backend ─────────────────────────────────────────────────────────────


#: A heat or a fold of the two functions below is running: its own verbs move nothing.
_moving: ContextVar[bool] = ContextVar("_moving", default=False)


def _heat_all(holder: StoreHolder) -> None:
    from persistence.core.errors import PersistenceError
    from persistence.sqlite.admin import session_file, session_move
    from persistence.sqlite.admin._base import AdminFile

    if holder._lock.locked():  # a verb that asks for its holder again inside a write
        return
    token = _moving.set(True)
    try:
        admin = AdminFile(holder.db_path, read_only=False)
        cold = [row[0] for row in holder._read_all("SELECT id FROM sessions WHERE file_state IS NULL")]
        if cold and not (holder.db_path.parent / "sessions" / "00").is_dir():
            session_file.prepare_home(holder.db_path.parent)
        for session_id in cold:
            try:
                session_move.heat(admin, session_id)
            except PersistenceError as exc:  # an id that is no file name, or a race of a concurrency suite: it stays cold
                NOT_HEATED.append(f"{session_id!r}: {exc}")
    finally:
        _moving.reset(token)


NOT_HEATED: list[str] = []


class _ColdHolder:
    """The holder for a suite's own SQL: every session is in ``state.db`` when a method of it is called."""

    def __init__(self, holder: StoreHolder) -> None:
        self._holder = holder

    def __getattr__(self, name: str) -> Any:
        token = _moving.set(True)
        try:
            files = self._holder.session_files
            if files is not None and not self._holder._lock.locked():
                files.check_in(files.in_files())
        finally:
            _moving.reset(token)
        return getattr(self._holder, name)


class _ContractStore(SQLiteStore):
    """A store handle carrying the reference handle's ``owner_profile``.

    On a backend with ``every_session_hot`` each verb finds every session of the store in a file of its own, and the
    suites' direct SQL (``cold``) finds every one folded back."""

    def holder(self, *, reacquire: bool = True) -> StoreHolder:
        holder = super().holder(reacquire=reacquire)
        if cast(ContractSQLiteBackend, self._backend).every_session_hot and not _moving.get():
            _heat_all(holder)
        return holder

    def cold(self) -> StoreHolder:
        holder = super().holder()
        return cast(StoreHolder, _ColdHolder(holder)) if cast(ContractSQLiteBackend, self._backend).every_session_hot else holder

    @property
    def owner_profile(self) -> Optional[str]:
        """The profile this store's owner fence stamps, as ``main``'s ``SessionDB._own_profile_name`` gives it."""
        return _store_module("sessions")._own_profile_name(self.holder())


def _attach_seams(opened: SQLiteStore) -> _ContractStore:
    # SQLiteBackend.open builds the handle itself, so the owner property arrives by class.
    opened.__class__ = _ContractStore
    store = cast(_ContractStore, opened)
    for attribute, name, seam in (
        ("search", "seed_session", _search_seed_session),
        ("search", "seed_message", _search_seed_message),
        ("search", "seed_deferred_rebuild", _search_seed_deferred_rebuild),
        ("usage", "seed_session", _usage_seed_session),
        ("usage", "set_session_archived", _usage_set_session_archived),
        ("sessions", "seed_ledger_admission", _seed_ledger_admission),
        ("admissions", "seed_stop_cause", _seed_stop_cause),
        ("runtime", "seed_local_receipt", _seed_local_receipt),
        ("runtime", "seed_retirement", _seed_retirement),
        ("runtime", "seed_state_feature", _seed_state_feature),
    ):
        setattr(getattr(store, attribute), name, partial(seam, store))
    return store


def _contract_place(scope: ProfileScope) -> Path:
    """Where ``scope``'s home sits under the backend's root: its place under the suites' fake root, else ``profiles/<name>``."""
    try:
        return scope.profile_dir.relative_to(CONTRACT_ROOT)
    except ValueError:
        return Path("profiles") / scope.name


class ContractSQLiteBackend(SQLiteBackend):
    """The SQLite backend as the contract suites drive it: every profile they name is served, and every handle carries the seeding seams."""

    def __init__(self, stores: Mapping[str, Path], *, root: Path, session_files: bool = False,
                 every_session_hot: bool = False) -> None:
        super().__init__(stores, session_files=session_files)
        self.root, self.every_session_hot = root, every_session_hot

    def open(self, scope: ProfileScope) -> _ContractStore:
        # SQLiteBackend has no public hook to serve one more profile, so this fixture class, and nothing else in the suite, registers the store path in its private map.
        if scope.hermes_home_key not in self._stores:
            home = self.root / _contract_place(scope)
            home.mkdir(parents=True, exist_ok=True)
            with self._lock:
                self._stores.setdefault(scope.hermes_home_key, home / "state.db")
        return _attach_seams(super().open(scope))

    def session_db(self, scope: ProfileScope) -> StoreHolder:
        """The store holder of ``scope``, for the suites' SQL reads and legacy-function calls."""
        return self.open(scope).cold()

    def scope_store(self, scope: ProfileScope) -> dict[str, Any]:
        """The reference's namespace shape over ``scope``'s store: ``["sessions"][id]`` writes raw cells of one stored row."""
        return {"sessions": _SessionRows(self.open(scope))}

    def begin_epoch(self, scope: ProfileScope, instance_id: str) -> int:
        """Begin an authority epoch on ``scope``'s store through its holder's write, as the reference's authority state does on its own."""
        return int(self.open(scope).cold()._execute_write(partial(_begin_epoch, instance_id=instance_id)))

    def close_store_under(self, scope: ProfileScope) -> None:
        """Force-close ``scope``'s store under its open handles: ``persistence_assembly.close_stores_under`` on its home."""
        from persistence_assembly import close_stores_under

        close_stores_under(self._stores[scope.hermes_home_key].parent)

    def replace_store(self, scope: ProfileScope) -> None:
        """Put a copy of ``scope``'s store file at its path, so the path no longer names the file its open handles opened."""
        path = self._stores[scope.hermes_home_key]
        copy = path.with_name("replacement.db")
        shutil.copyfile(path, copy)
        os.replace(copy, path)
