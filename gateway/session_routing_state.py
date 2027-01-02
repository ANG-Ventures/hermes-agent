"""The routing index's typed state, and ``SessionStoreHost``: the base every ``Session*Mixin`` shares."""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from dataclasses import dataclass, field, fields, replace
from datetime import datetime
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, Any, Callable, Generic, Optional, Protocol, TypeVar, overload

from approval.gate import disable_session_yolo
from gateway.yolo_grants import YoloGrants
from persistence.core.errors import StoredRouteChanged
from persistence.core.io_guard import MemoryLock
from utils import atomic_write_bytes

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable

    from gateway.config import GatewayConfig
    from gateway.session import SessionEntry, SessionSource
    from gateway.session_db_recovery import RecoverableHandleCache
    from gateway.session_persistence import RoutingFile

_T = TypeVar("_T")

logger = logging.getLogger("gateway.session")

# Spacing between retries of a whole-index save that reached sessions.json but not state.db.
ROUTING_DB_RETRY_INTERVAL_S = 5.0
ROUTING_UNREAD_SAY_S = 300.0
README = "_README"  # the one key of sessions.json that is no route: other programs refuse a file with a second one

# What a route's resume mark is made of, unset.
RESUME_RESET: dict[str, Any] = dict(
    resume_pending=False, resume_reason=None, last_resume_marked_at=None, resume_turn_started_at=None,
    resume_kind=None, resume_handoff=None, resume_request_id=None)


def file_version(raw: bytes) -> str:
    """The version of a sessions.json with the bytes *raw*."""
    return hashlib.sha256(raw).hexdigest()


def read_routing_file(path: Path) -> tuple[Optional[str], Optional[dict[str, Any]]]:
    """The version of the sessions.json *path* and its content, None for what could not be read."""
    try:
        raw = path.read_bytes()
    except OSError:
        return None, None
    try:
        return file_version(raw), _json_object(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, RecursionError):
        return file_version(raw), None


def write_routing_file(path: Path, data: dict[str, Any]) -> str:
    """Replace the sessions.json *path* atomically. Returns the version written, from the bytes themselves:
    another process may have replaced the file by the time it could be read back."""
    try:
        raw = json.dumps(data, indent=2, ensure_ascii=False).encode()
    except UnicodeEncodeError:  # a lone surrogate (``os.fsdecode`` of a non-UTF-8 name) only survives escaped
        raw = json.dumps(data, indent=2).encode()
    atomic_write_bytes(path, raw, mode=0o600, preserve_owner=True)
    return file_version(raw)


def moved_route(entry: SessionEntry, key: str, origin: Optional[SessionSource]) -> SessionEntry:
    """*entry* under another *key*, with what an outage noted of it, which ``replace`` drops."""
    moved = replace(entry, session_key=key, origin=origin)
    if entry.touched is not None:
        moved.track_changes(*entry.touched)
    return moved


def reconciled_route(live: SessionEntry, durable: SessionEntry, loaded: dict[str, Any]) -> SessionEntry:
    """*live*, its key's route, after an outage start, now that state.db answers with *durable*. *loaded*: the row
    that start took from sessions.json (empty: it had none)."""
    if live.touched is None:
        if live.yolo_unconfirmed:
            live.yolo, live.yolo_grant = durable.yolo, durable.yolo_grant  # in this order: an ON without its record is off
        return live  # a /new, /resume or the like made here: the user's newest word on this chat
    same_start = durable.session_id == loaded.get("session_id")
    touched = frozenset(live.touched)  # as it is now: what is set below is not the user's
    moved_on = "session_id" in touched and same_start  # compressed here: still that conversation
    if live.session_id != durable.session_id and not moved_on:
        if same_start:
            return live  # the session both name had ended, and routing replaced it here
        # The start knew no route, or an older one, only because it could not read state.db.
        if "updated_at" in touched:
            durable.updated_at = live.updated_at
        if "yolo" in touched and (live.yolo is False or (live.yolo is None and durable.yolo)):
            durable.yolo = live.yolo  # an OFF holds for the chat, a /new's clear against an ON; an ON was the other session's
        if "user_stopped_at" in touched and live.user_stopped_at is not None:
            for name in ("user_stopped_at", "user_stopped_boot_id", "user_stopped_message_id", *RESUME_RESET):
                setattr(durable, name, getattr(live, name))
        return durable
    known = loaded.get("metadata") or {}
    mine = {name: value for name, value in live.metadata.items() if name not in known or known[name] != value}
    for item in fields(live):
        if item.name not in touched:
            setattr(live, item.name, getattr(durable, item.name))  # in place: a running turn holds this entry
    live.metadata = {**durable.metadata, **mine}  # written key by key, so *touched* does not name them
    return live


def _json_object(raw: str) -> Optional[dict[str, Any]]:
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _updated_at(row: dict[str, Any]) -> float:
    """When routing *row* was updated, as an instant: rows may have different UTC offsets, or none (local time)."""
    try:
        return datetime.fromisoformat(str(row.get("updated_at"))).timestamp()
    except (ValueError, OverflowError):
        return float("-inf")


def _yolo_choice(row: dict[str, Any]) -> Optional[bool]:
    """The /yolo choice in routing *row*, as ``SessionEntry.from_dict`` reads it."""
    return row["yolo_toggle"] if "yolo_toggle" in row else (row.get("yolo") or None)


def _switched_off(row: dict[str, Any]) -> dict[str, Any]:
    return {name: value for name, value in row.items() if name != "yolo_grant"} | {"yolo": False, "yolo_toggle": False}


def _says_off(raw: Optional[str], row: dict[str, Any], said_at: Optional[float], moved: bool) -> bool:
    """Whether state.db's row *raw* switches off the ON of *row*, about to be saved over it. *said_at*: when that ON was
    said here, if state.db never had it: only a newer row does then. *moved*: *raw* is under an old key of that route,
    which another Slack workspace's route may have too."""
    if raw is None:
        return False
    stored = _json_object(raw) or {}
    if _yolo_choice(stored) or (said_at is not None and _updated_at(stored) <= said_at):
        return False
    return not moved or _scope(stored) in (None, _scope(row))


def _agreed(found: dict[str, dict[str, Any]], newest: str) -> dict[str, Any]:
    """The *newest* of one chat's rows (*found*), with /yolo off unless all of them have the same choice."""
    return _switched_off(found[newest]) if len({_yolo_choice(row) for row in found.values()}) > 1 else found[newest]


def _scope(row: dict[str, Any]) -> Optional[str]:
    """The workspace that routing *row*'s origin names, if any."""
    origin = row.get("origin")
    return (origin.get("scope_id") or origin.get("guild_id")) if isinstance(origin, dict) else None


def _respelled(old: str, key: str) -> bool:
    """Whether *old* -> *key* only respells one chat (an alias fold, where the newest row wins). A profile rename and
    a Slack workspace's claim are the other moves: neither is made onto a key that is taken."""
    lane = key.split(":")[:3]
    return old.split(":")[:3] == lane and lane[-1] != "slack"


class RoutingLock(Protocol):
    def acquire(self, blocking: bool = ..., timeout: float = ...) -> bool: ...
    def release(self) -> None: ...
    def __enter__(self) -> object: ...
    def __exit__(self, t: type[BaseException] | None, e: BaseException | None, tb: TracebackType | None, /) -> object: ...


@dataclass(eq=False)
class RoutingIndexState:
    """``lock`` guards every field but the save bookkeeping (``save_lock``, never held with ``lock``).
    ``load_lock`` is taken before ``lock``, never inside it."""

    lock: RoutingLock = field(default_factory=lambda: MemoryLock("session_store", threading.Lock()))
    load_lock: threading.Lock = field(default_factory=threading.Lock)
    save_lock: threading.Lock = field(default_factory=threading.Lock)
    # Held around each sessions.json index write, inline or by the writer thread, and taken before that thread pops
    # its queued snapshot: an inline write finds an older one on disk or still queued, never in between.
    mirror_write_lock: threading.Lock = field(default_factory=threading.Lock)
    mirror_retirements: set[str] = field(default_factory=set)  # alias keys no landed mirror write dropped yet; same lock
    entry_write_stripes: tuple[threading.Lock, ...] = field(
        default_factory=lambda: tuple(threading.Lock() for _ in range(32)))
    entries: dict[str, SessionEntry] = field(default_factory=dict)
    unparsed_routes: dict[str, dict[str, Any]] = field(default_factory=dict)  # platform not registered yet
    loaded: bool = False
    routing_db_loaded: bool = False
    routing_fallback_baseline: Optional[dict[str, Any]] = None  # a fallback-only load, until reconciled
    # key -> the keys its route's row may be under, first the one the surviving route was loaded under
    outage_moves: dict[str, list[str]] = field(default_factory=dict)
    outage_moved_keys: set[str] = field(default_factory=set)  # every key in those lists: each row has one owner
    # A key state.db's row is still under -> its route's key now, and the generation when it moved; until a save lands
    unsaved_moves: dict[str, tuple[str, int]] = field(default_factory=dict)
    file_moves: dict[str, str] = field(default_factory=dict)  # those of the loaded sessions.json, by its ``readme``
    # Of ``unsaved_moves``, those a sessions.json brought -> the first version of it that had the move: state.db may have
    # finished that one, which a start that cannot read state.db does not know when it writes the next version
    file_move_versions: dict[str, str] = field(default_factory=dict)
    disputed_file_routes: dict[str, SessionEntry] = field(default_factory=dict)  # the session's row names another workspace
    file_yolo_offs: dict[str, dict[str, Any]] = field(default_factory=dict)  # the loaded sessions.json's rows with a /yolo off
    # Of those, the rows without a word on /yolo in a file without a note, and when each was updated: a clear if newer
    file_yolo_unsaid: dict[str, str] = field(default_factory=dict)
    file_unread: bool = False  # sessions.json could not be read: an off may be lost with it, until a save replaces both
    # The routed Slack sessions' latest compression continuations, as of the last read of state.db's routes.
    slack_tips: dict[str, str] = field(default_factory=dict)
    # Sessions given back whose rows still name the claimer, each with its owner's route once that is known.
    undone_claims: dict[str, Optional[SessionEntry]] = field(default_factory=dict)
    reconcile_in_progress: bool = False
    retired_during_load: set[str] = field(default_factory=set)
    rows_pending: set[str] = field(default_factory=set)  # routed ids whose state.db row is not live yet
    session_owner_hints: dict[str, str] = field(default_factory=dict)  # proven ids not yet in ``entries``
    staged_routes: set[str] = field(default_factory=set)  # local sessions this process created, until reconciled
    receipt_entries: list[SessionEntry] = field(default_factory=list)  # ``assume_yolo_off_locked``'s, until reconciled
    broken_rows: set[str] = field(default_factory=set)  # keys whose row was there and could not be parsed
    grants: Optional[YoloGrants] = None  # the store's ``_yolo_grants``
    said_off: dict[str, bool] = field(default_factory=dict)  # chat -> whether its last /yolo off or /new was stored
    lost_routes_unread: bool = False  # the record of the lost routes (``_note_file_only_routes``) could not be read
    routing_generation: int = 0  # one counter for fast AND full saves: they are totally ordered
    last_full_snapshot_generation: int = 0
    db_replace_floor: int = 0
    key_revisions: dict[str, int] = field(default_factory=dict)
    key_persistence_fences: dict[str, tuple[int, str]] = field(default_factory=dict)
    persisted_routing_generation: int = 0  # ``save_lock`` from here down
    fast_persisted_entries: dict[str, tuple[int, str]] = field(default_factory=dict)
    db_retirements: set[str] = field(default_factory=set)  # keys left in an outage, until a save drops their rows
    routing_db_sync_pending: bool = False
    routing_db_retry_at: float = 0.0
    unread_said_until: float = float("-inf")  # ``load_lock``

    @property
    def awaits_db_reconcile(self) -> bool:
        return not self.routing_db_loaded and self.routing_fallback_baseline is not None

    def staged_here(self, route: str) -> None:
        """This process is about to create the local session of *route*: state.db had no such session. ``set.add`` is
        atomic, so the event loop does not wait for ``lock``."""
        if not self.routing_db_loaded or self.lost_routes_unread:
            self.staged_routes.add(route)

    def assume_yolo_off_locked(self, entry: SessionEntry, *, in_file: bool) -> None:
        """*entry* comes from a creation receipt alone, which never has a later ``/yolo``. It reads as off if its route
        is lost (only *in_file*, sessions.json, or in a row that cannot be parsed), and while state.db's index is unread
        or its record of the lost routes could not be, unless this process created it: it may have been switched off.
        The value of state.db's index, once read, replaces that."""
        key, waits = entry.session_key, self.awaits_db_reconcile
        lost = in_file or key in self.broken_rows or (self.grants is not None and self.grants.revoked_launch(key))
        if lost or ((waits or self.lost_routes_unread) and key not in self.staged_routes):
            entry.yolo = False
            entry.yolo_unconfirmed = waits
            if waits and not lost:
                self.receipt_entries.append(entry)

    def route_keys_for_sessions_locked(self, session_ids: Collection[str]) -> list[str]:
        live = [key for key, entry in self.entries.items() if entry.session_id in session_ids]
        held = [key for key, data in self.unparsed_routes.items() if data["session_id"] in session_ids]
        return list(dict.fromkeys(live + held))

    def drop_routes_locked(self, keys: Iterable[str]) -> None:
        """Held rows too: a held copy left behind would be written back by the next full save."""
        for key in keys:
            for index in (self.entries, self.unparsed_routes, self.key_revisions, self.key_persistence_fences):
                index.pop(key, None)

    def drop_file_routes_locked(
        self, durable: set[str], current: dict[str, Any], lost: frozenset[str], *, finished_file: bool) -> None:
        """Drop the routes of the fallback baseline that state.db (the keys *durable*) does not have and that only an old
        file vouches for: a *finished_file*'s if unchanged here, and one whose session is another workspace's. An off
        that was only assumed ends here, but not for a route state.db *lost*: a ``/yolo`` off may have gone with it."""
        baseline = self.routing_fallback_baseline or {}
        only_file = [key for key in baseline.keys() - durable if key in current]
        # The route itself, not its session id: a compression moves that, a /new or /resume makes another route.
        disputed = [key for key in only_file if key in self.disputed_file_routes
                    and self.entries.get(key) is self.disputed_file_routes[key]]
        unchanged = [key for key in only_file if finished_file and current[key] == baseline[key]
                     and not getattr(self.entries.get(key), "touched", None)]
        self.drop_routes_locked(disputed + unchanged)
        self.disputed_file_routes.clear()
        for key in {entry.session_key for entry in self.receipt_entries} - durable - lost:
            if (entry := self.entries.get(key)) is not None and entry.yolo_unconfirmed and not self.lost_routes_unread \
                    and not (self.grants is not None and self.grants.revoked_launch(key)):
                entry.yolo = None  # no row either: nobody's choice is recorded, so the launch decides
        self.receipt_entries.clear()
        self.staged_routes.clear()

    def route_moved_locked(self, key: str, old_keys: Iterable[str]) -> None:
        """The route of *old_keys* (the surviving one's first) is now *key*'s. Noted while state.db's index is unread:
        its row for that route is still under an old key. A key one route has left is not the row of the next route to
        use that name. Noted for the next start too, until state.db has taken a save with it."""
        old_keys = list(old_keys)
        if self.grants is not None:
            self.grants.moved(old_keys, key)
            if (entry := self.entries.get(key)) is not None and entry.yolo and not self._allowed(key, entry.yolo_grant):
                entry.yolo = False  # an OFF was said under the new key, before this route was known to be its chat's
            elif (row := self.unparsed_routes.get(key)) and _yolo_choice(row) and not self._allowed(key, row.get("yolo_grant")):
                self.unparsed_routes[key] = _switched_off(row)
        for old, (now, _) in list(self.unsaved_moves.items()):
            if now in old_keys:
                self.unsaved_moves[old] = (key, self.routing_generation)
        for old in old_keys:
            if old not in self.unsaved_moves:
                self.file_move_versions.pop(old, None)
                self.unsaved_moves[old] = (key, self.routing_generation)
        if self.unsaved_moves.get(key, ("",))[0] == key:
            del self.unsaved_moves[key]
        if not self.routing_db_loaded:
            keys: list[str] = []
            for old in dict.fromkeys((*old_keys, key)):
                keys += self.outage_moves.pop(old, [] if old in self.outage_moved_keys else [old])
            if set(keys) - {key}:
                self.outage_moves[key] = keys
                self.outage_moved_keys.update(keys)

    def _allowed(self, key: str, name: Optional[str]) -> bool:
        try:
            return self.grants is None or self.grants.allows(key, name)
        except OSError:
            return False

    def _off_in_file(self, key: str, row: dict[str, Any]) -> bool:
        """Whether sessions.json has a /yolo off for the route of state.db's *row*, which lacks it, or may
        have had one: it could not be read. An old release's ``yolo: false`` also meant no choice, so it is an off
        against an on only. One old Slack key may be another workspace's in the file; a key that names one of the two
        is that workspace's in both."""
        if self.file_unread and _yolo_choice(row):
            return True
        if (off := self.file_yolo_offs.get(key)) is None or row.get("yolo_toggle") is False:
            return False
        if key in self.file_yolo_unsaid and _updated_at({"updated_at": self.file_yolo_unsaid[key]}) <= _updated_at(row):
            return False
        scopes, parts = {_scope(off), _scope(row)} - {None}, key.split(":")
        if parts[2:3] == ["slack"] and len(scopes) == 2 and scopes.isdisjoint(parts):
            return False
        return "yolo_toggle" in off or bool(_yolo_choice(row))

    def file_offs_over_rows(self, parsed: list[tuple[str, Any, str]]) -> list[tuple[str, Any, str]]:
        """state.db's rows (*parsed*) with each /yolo off of an unfinished sessions.json: that file may be the newer one,
        so where the two differ the off wins."""
        result = []
        for key, entry, raw in parsed:
            if (row := _json_object(raw)) is not None and self._off_in_file(key, row):
                raw = json.dumps(_switched_off(row))
                if entry is not None:
                    entry.yolo = False
            result.append((key, entry, raw))
        return result

    def file_offs_over_loaded(self, entries: dict[str, SessionEntry], held: dict[str, dict[str, Any]]) -> None:
        """``file_offs_over_rows`` for a start that could read state.db: its rows as loaded. A full save is owed then,
        which also finishes the file, so that a later /yolo on is not taken back by the next start."""
        for key in [*entries, *held] if self.file_unread else self.file_yolo_offs:
            if (entry := entries.get(key)) is not None and self._off_in_file(key, entry.to_dict()):
                entry.yolo = False
            elif key in held and self._off_in_file(key, held[key]):
                held[key] = _switched_off(held[key])
            else:
                continue
            self.mark_db_sync(failed=True)
        if self.file_unread:
            self.routing_db_sync_pending, self.routing_db_retry_at = True, 0.0  # due at once: that save replaces the file

    def doubt_loaded(self, entries: dict[str, SessionEntry], held: dict[str, dict[str, Any]]) -> int:
        """sessions.json could not be read at the load of *entries* and *held* (state.db's rows, none if unread).
        Returns how many of its routes were retired: none."""
        logger.warning("gateway.session: sessions.json cannot be read: every stored /yolo reads as off")
        self.file_unread = True
        self.file_offs_over_loaded(entries, held)
        return 0

    def readme(self, text: str) -> dict[str, Any]:
        """The ``README`` of a sessions.json that state.db did not take: *text*, and behind it what the file says of
        itself (``_file_note`` reads it): whose /yolo nobody chose since the start, which is no choice after a restart
        either (a route without one that is not named here was cleared, by a /new), whose is an old release's
        ``yolo: false`` or says nothing of it (``_off_in_file``), and when, so that it is no version state.db ever
        finished, also where its routes are the same. A route that moved has its off under its old key. Then, whether
        an earlier file was lost unread, and which key state.db's row of a moved route is still under, with the version
        of the file that said so first."""
        assumed, legacy, unsaid = [], [], {}
        for key, entry in list(self.entries.items()):
            if not entry.yolo and entry.yolo_unconfirmed:
                in_file = self.outage_moves.get(key, [key])[0]
                off = self.file_yolo_offs.get(in_file)
                if off is None:
                    assumed.append(key)
                elif in_file in self.file_yolo_unsaid:
                    unsaid[key] = self.file_yolo_unsaid[in_file]
                elif "yolo_toggle" not in off:
                    legacy.append(key)
        moved = {old: key for old, (key, _) in list(self.unsaved_moves.items())}
        moved_in = {old: version for old, version in list(self.file_move_versions.items()) if old in moved}
        note = {"saved_at": datetime.now().isoformat(), "yolo_assumed": assumed, "yolo_legacy": legacy,
                "yolo_unsaid": unsaid, "unread": self.file_unread, "moved": moved, "moved_in": moved_in}
        return {README: [text, note]}

    @staticmethod
    def _file_note(in_file: dict[str, Any]) -> Optional[dict[str, Any]]:
        """What sessions.json says of itself (``readme``); None for one that state.db took, or an older release's."""
        readme = in_file.get(README)
        note = readme[-1] if isinstance(readme, list) and readme else None
        return note if isinstance(note, dict) else None

    def note_file_offs(self, in_file: dict[str, Any]) -> None:
        """Keep the rows of sessions.json that have a /yolo off, by what its ``readme`` says of them. In a file with that
        note a route with no choice is a clear state.db did not take: like an old release's, an off against an on only. In
        one without it (an older release's) it is that only if the route is newer there than in state.db: the file is
        not written with every row. A row that is no object may have had an off."""
        note = self._file_note(in_file)
        self.file_unread = bool((note or {}).get("unread"))
        unsaid = (note or {}).get("yolo_unsaid") or {}
        assumed, legacy = ((note or {}).get(name) or () for name in ("yolo_assumed", "yolo_legacy"))
        self.file_yolo_offs, self.file_yolo_unsaid = {}, {}
        for key, row in in_file.items():
            if key in assumed or key.startswith("_"):
                continue
            if not isinstance(row, dict):
                self.file_yolo_offs[key] = {}
                continue
            choice = row.get("yolo_toggle", row.get("yolo"))
            if key in legacy or key in unsaid or choice is None:
                if key in unsaid or (note is None and choice is None):
                    self.file_yolo_unsaid[key] = str(unsaid.get(key) or row.get("updated_at"))
                self.file_yolo_offs[key] = {name: value for name, value in row.items() if name != "yolo_toggle"}
            elif choice is False:
                self.file_yolo_offs[key] = row

    def note_file_moves(self, in_file: dict[str, Any], version: Optional[str], finished: Optional[str]) -> None:
        """Keep the moves that the ``readme`` of sessions.json (its *version*) names, which state.db never took.
        *finished*: ``forget_finished_moves``."""
        note = self._file_note(in_file) or {}
        moved, moved_in = note.get("moved"), note.get("moved_in")
        self.file_moves = {old: key for old, key in moved.items() if isinstance(key, str)} if isinstance(moved, dict) else {}
        self.unsaved_moves.update((old, (key, 0)) for old, key in self.file_moves.items())
        first = moved_in if isinstance(moved_in, dict) else {}
        self.file_move_versions = {old: str(first.get(old) or version) for old in self.file_moves}
        self.forget_finished_moves(finished)

    def forget_finished_moves(self, finished: Optional[str]) -> None:
        """Drop each move that a sessions.json brought whose first version is the one state.db *finished*: it has that
        move, and may have given the old key to another route since."""
        for old in [old for old, version in self.file_move_versions.items() if version == finished]:
            del self.file_move_versions[old]
            self.file_moves.pop(old, None)
            self.unsaved_moves.pop(old, None)

    def moves_saved(self, generation: int) -> None:
        """state.db took the whole index as of *generation*."""
        for old, (_, moved_at) in list(self.unsaved_moves.items()):
            if moved_at < generation:
                self.unsaved_moves.pop(old, None)

    def follow_file_moves(
        self, parsed: list[tuple[str, Any, str]], in_file: dict[str, Any], parse: Callable[[str, str], Any],
    ) -> list[tuple[str, Any, str]]:
        """state.db's rows (*parsed*) with each route that had moved before sessions.json (*in_file*) was saved under the
        key it has there: that start is over, so only the file's note says so. As in ``follow_moves_locked``, the newest
        of two spellings wins, and a row that is another chat's stays where it is."""
        rows = {row[0]: row for row in parsed}
        sources: dict[str, list[str]] = {}
        for old, key in self.file_moves.items():
            live = in_file.get(key)
            if old in rows and isinstance(live, dict) and {"session_key", "platform", "chat_type"} <= live.keys():
                sources.setdefault(key, []).append(old)
        gone: set[str] = set()
        followed: dict[str, tuple[str, Any, str]] = {}
        for key, olds in sources.items():
            keys = [*olds, *([key] if key in rows and key not in self.file_moves else [])]
            found = {old: data for old in keys if (data := _json_object(rows[old][2])) is not None}
            gone |= found.keys()
            gone -= self._take_rows_left_behind(key, in_file[key], found)
            if found:
                newest = max(found, key=lambda old: (_updated_at(found[old]), old == key))
                # The file's route against itself: what the row lacks is only the address of the new key.
                followed[key] = self._agreed_row(key, found, rows, parse) if newest == key else self._row_under_new_key(
                    key, _agreed(found, newest), in_file[key], in_file[key], parse)
        self.db_retirements |= gone - followed.keys() - in_file.keys()
        return list({**{key: row for key, row in rows.items() if key not in gone}, **followed}.values())

    def forget_moves_locked(self) -> None:
        self.outage_moves.clear()
        self.outage_moved_keys.clear()

    def follow_moves_locked(
        self, parsed: list[tuple[str, Any, str]], current: dict[str, Any], parse: Callable[[str, str], Any],
        *, finished_file: bool = False,
    ) -> list[tuple[str, Any, str]]:
        """state.db's rows (*parsed*: key, entry, JSON) with each route that moved since the outage start under the
        key it has in the *current* index, so that it is reconciled with its own row; its loaded row moves too. A row
        that is another chat's, or whose new key state.db had given away, stays where it is. A Slack route whose session
        any row gives to another workspace has no claim to it, also where that row was never under an old key of it.
        The moves and the /yolo offs of a sessions.json that is not a *finished_file* go over the rows first."""
        assert self.routing_fallback_baseline is not None
        if finished_file:  # state.db has those moves, and may have given the old names to other routes since
            for old in self.file_moves:
                self.unsaved_moves.pop(old, None)
        else:
            parsed = self.file_offs_over_rows(self.follow_file_moves(parsed, self.routing_fallback_baseline, parse))
        rows = {row[0]: row for row in parsed}
        loaded = dict(self.routing_fallback_baseline)  # read here, written there: one route's new key can be another's old
        followed = {key: row for key, row in rows.items() if key not in self.outage_moved_keys}
        stay: dict[str, tuple[str, Any, str]] = {}
        for key, keys in self.outage_moves.items():
            if (live := current.get(key)) is None:
                continue  # dropped here since
            found = {old: data for old in keys if old in rows and (data := _json_object(rows[old][2])) is not None}
            left = self._take_rows_left_behind(key, live, found)
            stay.update((old, rows[old]) for old in left)
            self.db_retirements |= set(keys) - current.keys() - left
            if left:  # sessions.json has the move that is undone here: the next save rewrites it
                self.db_retirements.add(key)
            if (owner := self._other_workspaces_route(key, live, parsed)) is not None:
                self.owe_to_owner(live["session_id"], owner)
                if not found:
                    self.db_retirements.add(key)
                    self.drop_routes_locked([key])
                    continue
            newest = max(found, key=lambda old: (_updated_at(found[old]), old == key), default=None)
            row = _agreed(found, newest) if newest is not None else live
            was = loaded.get(keys[0], {})
            if newest is not None and newest != key:
                followed[key] = self._row_under_new_key(key, row, live, was, parse)
            elif newest is not None:
                followed[key] = self._agreed_row(key, found, rows, parse)
            if key in self.unparsed_routes:  # a held row is compared whole, and its new key is no change
                was = {**was, "session_key": key, "origin": live["origin"]}
            elif newest is None and (touched := self.entries[key].touched) is not None and not touched:
                was = live  # nothing but its key changed: a finished file's route still goes
            self.routing_fallback_baseline[key] = was
        for old in stay.keys() - self.outage_moves.keys():
            followed[old] = stay[old]
            self.routing_fallback_baseline.pop(old, None)  # the route loaded under that name is the one that moved
        self._follow_to_workspace_keys(followed, current, parse)
        self._undo_loaded_claims(current, parsed, followed)
        return list(followed.values())

    def _follow_to_workspace_keys(
        self, followed: dict[str, tuple[str, Any, str]], current: dict[str, Any], parse: Callable[[str, str], Any],
    ) -> None:
        """Give each Slack row still under its chat's old key to the live route under the key with the row's workspace,
        where no move says so: another workspace's route had left the old key first, or the move was before a restart in
        the outage. Only a route on the row's session, or one the user made here (a /new) in its place. state.db has no
        row under the new key, so the file's is from this outage: a /yolo off in it is newer than the old key's row."""
        for old in [key for key in followed if key.split(":")[2:3] == ["slack"]]:
            row, parts = _json_object(followed[old][2]) or {}, old.split(":")
            key = ":".join((*parts[:4], _scope(row) or "", *parts[4:]))
            if key in followed or key not in self.entries or key not in current:
                continue
            touched = self.entries[key].touched
            if current[key]["session_id"] == row.get("session_id") or touched is None:
                if self._off_in_file(key, row) and touched is not None and "yolo" not in touched:
                    self.entries[key].yolo = False  # now it counts as set here, and the row does not replace it
                del followed[old]
                followed[key] = self._row_under_new_key(key, row, current[key], {}, parse)
                self.db_retirements |= {old} - current.keys()

    def _undo_loaded_claims(
        self, current: dict[str, Any], parsed: list[tuple[str, Any, str]], followed: dict[str, tuple[str, Any, str]],
    ) -> None:
        """Undo the Slack claims made blind before a restart in the outage: no move is noted of them here, only
        sessions.json has the route. Where a row of state.db (*followed*) puts the key back on another session, the
        claimed one is still owed to its owner. One the user chose here (a /resume, which is not tracked) stays."""
        for key in current.keys() - self.outage_moves.keys():
            if key in self.entries and self.entries[key].touched is None:
                continue
            live, row = current[key], followed.get(key)
            if row is not None and (row[1] is None or self._tip(row[1].session_id) == self._tip(live["session_id"])):
                continue
            owner = self._other_workspaces_route(key, live, parsed) if _scope(live) is not None else None
            if owner is not None:
                self.owe_to_owner(live["session_id"], owner)
                if row is None:
                    self.db_retirements.add(key)
                    self.drop_routes_locked([key])

    def _tip(self, session_id: str) -> str:
        return self.slack_tips.get(session_id, session_id)

    def owe_to_owner(self, session_id: str, owner: SessionEntry) -> None:
        """Note that the rows of *session_id*, and of a compression child not adopted yet, are to name *owner* again."""
        for owed in {session_id, self._tip(session_id)}:
            self.undone_claims.setdefault(owed, owner)

    def _other_workspaces_route(
        self, key: str, live: dict[str, Any], parsed: list[tuple[str, Any, str]],
    ) -> Optional[SessionEntry]:
        """The route by which state.db's rows (*parsed*) give the conversation of the *live* Slack route *key* to another
        workspace, if any. By its latest continuation: one of the two may be a compression behind."""
        return next((entry for _, entry, raw in parsed if key.split(":")[2:3] == ["slack"]
                     and entry is not None and self._tip(entry.session_id) == self._tip(live["session_id"])
                     and _scope(_json_object(raw) or {}) not in (None, _scope(live))), None)

    @staticmethod
    def _take_rows_left_behind(key: str, live: dict[str, Any], found: dict[str, dict[str, Any]]) -> set[str]:
        """Take from *found* (state.db's rows by key) what does not follow the *live* route to *key*. Returns the keys
        whose rows stay as they are."""
        scope = _scope(live) if key.split(":")[2] == "slack" else None
        left = {old for old, row in found.items()
                if old != key and scope in key.split(":") and _scope(row) not in (None, scope)}
        for old in left:
            del found[old]
        moved = [old for old in found if key in found and not _respelled(old, key) and old != key]
        newest = max(moved, key=lambda old: _updated_at(found[old]), default=key)
        if newest != key and found[newest].get("session_id") != found[key].get("session_id"):
            left.add(newest)
            for old in moved:
                del found[old]
        return left

    @staticmethod
    def _agreed_row(
        key: str, found: dict[str, dict[str, Any]], rows: dict[str, tuple[str, Any, str]], parse: Callable[[str, str], Any],
    ) -> tuple[str, Any, str]:
        if (row := _agreed(found, key)) is found[key]:
            return rows[key]
        raw = json.dumps(row)
        return key, parse(key, raw), raw

    @staticmethod
    def owners_row(raw: str, grants: YoloGrants) -> str:
        """state.db's row *raw* as read: its /yolo ON is off if the owner took it back since (``yolo_grants``). One that
        names no record is judged once the routes are complete (``YoloGrants.settle``)."""
        row = _json_object(raw)
        if row is None or not _yolo_choice(row):
            return raw
        grants.notes_needed = True
        if "yolo_grant" not in row or grants.holds(row["yolo_grant"]):
            return raw
        return json.dumps(_switched_off(row))

    @staticmethod
    def _row_under_new_key(
        key: str, row: dict[str, Any], live: dict[str, Any], was: dict[str, Any], parse: Callable[[str, str], Any],
    ) -> tuple[str, Any, str]:
        """state.db's *row* with the address the move gave the *live* route. *was*: that route as loaded."""
        origin, old = live.get("origin") or {}, was.get("origin") or {}
        kept = {name: value for name, value in (row.get("origin") or origin).items() if name in origin or name not in old}
        kept.update((name, value) for name, value in origin.items() if name not in old or old[name] != value)
        # The address is the live route's also where the old file already had it: the row may still have the old one.
        # A row that names another workspace keeps it: a rename moves the old key of every workspace.
        names = ("scope_id", "guild_id", "profile") if _scope(row) in (None, _scope(live)) else ("profile",)
        kept.update((name, origin[name]) for name in names if origin.get(name))
        if origin and (row.get("origin") or origin).get("chat_type") != origin.get("chat_type"):
            kept.update((name, origin.get(name)) for name in ("chat_type", "thread_id", "prospective_thread_id"))
        raw = json.dumps({**row, **{name: live[name] for name in ("session_key", "platform", "chat_type")}, "origin": kept})
        return key, parse(key, raw), raw

    def next_generation_locked(self) -> int:
        self.routing_generation += 1
        return self.routing_generation

    def next_full_snapshot_generation_locked(self) -> int:
        """Recorded so a candidate write numbered below it retries (the snapshot may lack it)."""
        self.last_full_snapshot_generation = self.next_generation_locked()
        return self.last_full_snapshot_generation

    def bump_key_revision_locked(self, session_key: str) -> int:
        self.key_revisions[session_key] = revision = self.next_generation_locked()
        return revision

    def fence_route_locked(self, session_key: str, entry_json: str) -> int:
        """Fence *session_key* at a new revision, dropping fences a full save has covered."""
        revision = self.bump_key_revision_locked(session_key)
        fences = self.key_persistence_fences
        for stale in [k for k, (rev, _) in fences.items() if rev <= self.persisted_routing_generation]:
            del fences[stale]
        fences[session_key] = (revision, entry_json)
        return revision

    def key_write_lock(self, session_key: str) -> threading.Lock:
        return self.entry_write_stripes[hash(session_key) % len(self.entry_write_stripes)]

    def mark_db_sync(self, *, failed: bool, retired_keys: Collection[str] = ()) -> None:
        """*retired_keys*: those of a failed save. Its retry is refused for two spellings of one chat unless it retires
        the old one too."""
        self.routing_db_sync_pending = failed
        if failed:
            self.db_retirements.update(retired_keys)
            self.routing_db_retry_at = time.monotonic() + ROUTING_DB_RETRY_INTERVAL_S

    def replaces_file(self, retired_keys: Collection[str], path: Path) -> bool:
        """Whether a save that state.db took rewrites an existing sessions.json also with mirroring off: once when
        aliases retire, or the next start imports them again, and one that could not be read."""
        return self.file_unread or (bool(retired_keys) and path.exists())

    def say_unread(self, exc: Exception) -> None:
        """The index could not be read again. Every look-up tries, so this is said once, then every 5 minutes. The
        traceback is with the first load's line."""
        now = time.monotonic()
        if now >= self.unread_said_until:
            self.unread_said_until = now + ROUTING_UNREAD_SAY_S
            logger.warning("gateway.session: recovered state.db routing load failed: %s", exc)

    def db_retry_due(self) -> bool:
        return bool(self.routing_db_sync_pending or self.undone_claims) and time.monotonic() >= self.routing_db_retry_at

    def in_memory(self) -> bool:
        """Whether ``_ensure_loaded`` has nothing to read or write, so the event loop may call it."""
        return self.loaded and not self.awaits_db_reconcile and not self.db_retry_due()

    def db_index_replace_allowed(self, generation: int) -> bool:
        """A snapshot holding only the fallback map would delete every DB-only route."""
        if self.routing_db_loaded:
            return generation > self.db_replace_floor
        return self.routing_fallback_baseline is None


_STATE_FIELDS = frozenset(f.name for f in fields(RoutingIndexState))


class _StateField(Generic[_T]):
    """``host._<name>`` reads and writes ``host._state.<name>``."""

    __slots__ = ("name",)

    def __set_name__(self, owner: type, attr: str) -> None:
        self.name = attr.removeprefix("_")
        if self.name not in _STATE_FIELDS:
            raise TypeError(f"{owner.__name__}.{attr} names no RoutingIndexState field")

    @overload
    def __get__(self, obj: None, owner: type) -> _StateField[_T]: ...
    @overload
    def __get__(self, obj: SessionStoreHost, owner: type) -> _T: ...
    def __get__(self, obj: SessionStoreHost | None, owner: type) -> _StateField[_T] | _T:
        return self if obj is None else getattr(obj._state, self.name)

    def __set__(self, obj: SessionStoreHost, value: _T) -> None:
        setattr(obj._state, self.name, value)


class SessionStoreHost:
    sessions_dir: Path
    config: GatewayConfig
    route_named: Optional[Callable[..., Any]]
    _has_active_processes_fn: Optional[Callable[[str], Any]]
    _write_sessions_json: bool
    _db_pinned: object
    _db_handle_cache: RecoverableHandleCache
    _profile_home_cache: dict[str, Optional[Path]]
    _routing_home: Optional[Path]
    _transcript_retry_lock: threading.Lock
    _dirty_transcripts: dict[str, list[dict[str, Any]]]
    _transcript_append_failures: dict[str, int]
    _transcript_reroutes: dict[str, str]
    _fts_rebuild_last_attempt_at: Optional[float]

    _lock = _StateField[RoutingLock]()
    _entries = _StateField[dict[str, "SessionEntry"]]()
    _unparsed_routes = _StateField[dict[str, dict[str, Any]]]()
    _loaded = _StateField[bool]()
    _routing_db_loaded = _StateField[bool]()
    _rows_pending = _StateField[set[str]]()
    _session_owner_hints = _StateField[dict[str, str]]()

    @property
    def _state(self) -> RoutingIndexState:
        """Created on first use, so a bare ``object.__new__`` store works too."""
        state = self.__dict__.get("_routing_state")
        return state if state is not None else self.__dict__.setdefault("_routing_state", RoutingIndexState())

    def _note_file_only_routes(self, in_file: Iterable[str], in_db: Collection[str], *, db_read: bool = True) -> None:
        """Note the local routes that sessions.json (*in_file*) has and state.db (*in_db*) lacks: a ``/yolo`` OFF was
        lost with such a route. They are kept in state.db (once its index was read, *db_read*) for every later start,
        because the next write of the file may leave them out; so call this before anything prunes or saves the
        index. Only the key is kept: no route becomes routable again."""
        if self._routing_file_is_only_copy:
            return
        if isinstance(in_file, dict):  # the file's own words: the import reads an on, or no choice, as off too
            self._state.note_file_offs(in_file)
        found = self._routing_file.only_here.union(key for key in in_file if key.split(":")[2:3] == ["local"])
        if db_read and (store := self._routing_persistence) is not None:
            meta_key = f"gateway.sessions_json_only_routes.v1.{Path(self.sessions_dir).resolve()}"
            self._state.lost_routes_unread = True
            try:
                noted = frozenset(json.loads(store.state_meta.get(meta_key) or "[]"))
                self._state.lost_routes_unread = False
                found |= noted
                if (kept := found.difference(in_db)) != noted:
                    store.state_meta.set(meta_key, json.dumps(sorted(kept)))
            except Exception as exc:
                logger.warning("gateway.session: could not record the routes only sessions.json has: %s", exc, exc_info=True)
        self._routing_file.only_here |= found.difference(in_db)

    @property
    def _yolo_grants(self) -> YoloGrants:
        state = self._state
        if state.grants is None:
            state.grants = YoloGrants(self.sessions_dir)
        return state.grants

    def _doubts_yolo_locked(self, session_key: str) -> bool:
        """Whether state.db may have an ON of this chat that the index does not show: it is unread, or lacks a save, or the
        chat has no route yet while some route is ON (a rename or a workspace's claim may make that one its own), or the route's
        own ON has no record, or some record could not be looked up. An OFF is noted then. Lock held."""
        state = self._state
        if (state.awaits_db_reconcile and not self._routing_file_is_only_copy) or self._yolo_grants.doubted():
            return True
        if (entry := state.entries.get(session_key)) is not None:
            return state.routing_db_sync_pending or bool(entry.yolo and not entry.yolo_grant)
        return any(entry.yolo for entry in state.entries.values()) or any(map(_yolo_choice, state.unparsed_routes.values()))

    def _take_yolo_back(self, session_key: str, entry: SessionEntry) -> None:
        """A reset of the chat's route *entry* takes its /yolo back, before the save, which can fail."""
        with self._lock:
            note = self._doubts_yolo_locked(session_key)
        revoked = self._yolo_grants.revoke(session_key, entry.yolo_grant, note=note)
        self._state.said_off[session_key] = revoked or not (note or entry.yolo)

    def _yield_to_stored_offs(self, store: Any, data: dict[str, dict[str, Any]]) -> dict[str, Optional[str]]:
        """Switch off in *data*, routes about to be saved, each /yolo ON whose record is gone or that state.db has as off
        or cleared by now: another gateway on this store was told so, and an OFF wins whoever writes last. Returns the
        rows read, which the write compares (``expected``). Called under ``save_lock``, so never waits for ``_lock``,
        whose holder may wait for that."""
        scope, state, grants = self._routing_scope(), self._state, self._yolo_grants
        read: dict[str, Optional[str]] = {}
        for key, row in data.items():
            if not _yolo_choice(row):
                continue
            name = row.get("yolo_grant")
            # A route that moved is still under its old key there.
            keys = [key, *(old for old, (now, _) in list(state.unsaved_moves.items()) if now == key and old not in data)]
            read.update((old, store.routing.routes_of_key(old).get(scope)) for old in keys)
            if grants.holds(name) and not any(_says_off(read[old], row, grants.said_at(name), old != key) for old in keys):
                continue
            logger.warning("gateway.session: /yolo of %s is off: another gateway on this store was told so", key)
            data[key] = _switched_off(row)
            grants.drop(name)
            if (entry := state.entries.get(key)) is not None and entry.yolo and entry.yolo_grant == name:
                entry.yolo = False
                disable_session_yolo(key)
        return read

    def _write_routes(self, store: Any, data: dict[str, dict[str, Any]], write: Callable[..., _T]) -> _T:
        """``write(**kwargs)``, a write of the routes *data* to state.db, after ``_yield_to_stored_offs``; again when
        one of the rows that read changed in between."""
        attempts = 5
        while True:
            read = self._yield_to_stored_offs(store, data)
            try:
                result = write(**({"expected": read} if read else {}))
                break
            except StoredRouteChanged:
                attempts -= 1
                if not attempts:
                    raise
        for row in data.values():
            self._yolo_grants.taken(row.get("yolo_grant"))
        return result

    def _upsert_route(self, store: Any, session_key: str, entry_json: str, **kwargs: Any) -> str:
        """Save the one route *entry_json* to state.db. Returns what was written: its /yolo may be off by now."""
        upsert, scope = store.routing.upsert_routing_entry, self._routing_scope()
        if '"yolo": true' not in entry_json or (row := _json_object(entry_json)) is None:
            upsert(session_key, entry_json, routing_scope=scope, **kwargs)
            return entry_json
        data = {session_key: row}
        self._write_routes(store, data, lambda **more: upsert(
            session_key, json.dumps(data[session_key]), routing_scope=scope, **kwargs, **more))
        return json.dumps(data[session_key])

    def _lazy(self, name: str, factory: Callable[[], _T]) -> _T:
        """``self.<name>``, created via *factory* when missing or None (bare ``object.__new__`` stores)."""
        if (value := getattr(self, name, None)) is None:
            setattr(self, name, value := factory())
        return value

    if TYPE_CHECKING:  # defined by one mixin, called from another
        @property
        def _routing_file(self) -> RoutingFile: ...
        @property
        def _routing_file_is_only_copy(self) -> bool: ...
        @property
        def _routing_persistence(self) -> Any: ...
        def _ensure_loaded(self) -> None: ...
        def _scoped_persistence(self) -> Any: ...
        def _persistence_for_key(self, session_key: Optional[str]) -> Any: ...
        def _persistence_for_session_id(self, session_id: Optional[str]) -> Any: ...
        def _owner_key_for_session_id(self, session_id: Optional[str]) -> Optional[str]: ...
        def _named_profile_for_key(self, session_key: Optional[str]) -> Optional[str]: ...
        def _profile_home_for_key(self, session_key: Optional[str]) -> Optional[Path]: ...
        def _routing_scope(self) -> str: ...
        def _routing_data_locked(self) -> dict[str, Any]: ...
        def _routing_save_locked(self, *replaced: str) -> tuple[dict[str, Any], int]: ...
        def _persist_routing_data(self, data: dict[str, Any], generation: int) -> bool: ...
        @staticmethod
        def _loop_is_running() -> bool: ...
        def _save_entry(self, session_key: str, *, entry_data: Optional[dict[str, Any]] = None, lock_held: bool = False, revision: Optional[int] = None) -> bool: ...
        def _persist_entry_candidate(self, session_key: str, prepare_locked: Any, publish_locked: Any) -> bool: ...
        def _generate_session_key(self, source: SessionSource, key_source: Optional[SessionSource] = None) -> str: ...
        def _slack_source_of_key(self, source: SessionSource, key: str) -> Optional[SessionSource]: ...
        def _give_back_claimed_sessions(self) -> None: ...
        def _parsed_durable_routes(self, durable: dict[str, str]) -> list[tuple[str, Any, str]]: ...
        @staticmethod
        def _routing_entry_from_json(key: str, entry_json: str) -> Optional[SessionEntry]: ...
        def _stored_origin(self, entry: SessionEntry, *, slack_route: bool = False) -> Optional[SessionSource]: ...
        def _name_file_workspaces(self, in_file: dict[str, Any], *, db_read: bool) -> None: ...
        def _follow_file_moves(self, entries: dict[str, Any], held: dict[str, Any], in_file: dict[str, Any]) -> None: ...
        def _track_outage_load_locked(self, entries: dict[str, SessionEntry]) -> None: ...
        def _undo_file_claims(self, in_file: dict[str, Any], durable: dict[str, SessionEntry]) -> None: ...
        def _disputed_file_route(self, key: str, entry: SessionEntry) -> bool: ...
        def _poisoned_route_owner(self, session_key: str, session_id: str) -> Optional[str]: ...
        def _recover_session_from_db(self, *, session_key: str, source: SessionSource, now: datetime, raise_on_lookup_error: bool = False) -> Optional[SessionEntry]: ...
        @staticmethod
        def _owner_route_entry(entry: Any, owner: str) -> Any: ...
        @staticmethod
        def _profile_from_session_key(session_key: Optional[str]) -> Optional[str]: ...
        def _local_receipt_target(self, entry: Optional[SessionEntry]) -> Optional[str]: ...
        def _route_reset_reason(self, entry: SessionEntry) -> Optional[str]: ...
        def _compression_tip_for_session_id(self, session_id: Optional[str], *, session_key: Optional[str] = None) -> Optional[str]: ...
        def _has_active_processes_safe(self, session_key: str, *, context: str) -> bool: ...
        def peek_session_id(self, session_key: str) -> Optional[str]: ...
