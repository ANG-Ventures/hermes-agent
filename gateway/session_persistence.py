"""SessionStore storage plumbing: per-profile storage interface handle resolution and the routing-index
load/save paths (state.db gateway_routing primary, sessions.json legacy mirror). Mixin split out of
``gateway/session.py``; bound onto ``SessionStore`` via the MRO."""

from __future__ import annotations

import contextlib
import functools
import logging
import json
import threading
import time
from collections import deque
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Callable, Iterable, Mapping, Optional
from utils import file_signature

from gateway.session_routing_state import README, RESUME_RESET, SessionStoreHost, file_version, read_routing_file, reconciled_route, write_routing_file
from hermes_cli import conversations, record_switch
from hermes_cli.conversations import Installed, Moved, Renamed, Route, Transition
from hermes_constants import profile_name_for_home

if TYPE_CHECKING:
    from gateway.session import SessionEntry, SessionSource

# Log-record parity with the origin module.
logger = logging.getLogger("gateway.session")

# "Nothing pinned" sentinel: lets the resolvers tell "resolve from the active scope" from a deliberate
# ``store._db = x`` (a store handle the readers use as is, or None for the JSONL fallback).
_DB_UNPINNED = object()

# Turn state a delegate route drops when it is handed back to its chat session (``_owner_route_entry``),
# and every field that hand-back rewrites.
OWNER_HAND_BACK_RESET: dict[str, Any] = dict(
    active_turn_token=None, active_turn_started_at=None, **RESUME_RESET, suspended=False)
_HAND_BACK_FIELDS = ("session_id", *OWNER_HAND_BACK_RESET)

# Self-documenting sentinel written first into sessions.json; "_" keys are skipped on load.
_SESSIONS_JSON_README = (
    "LEGACY COPY of the gateway routing index (the primary copy lives in the gateway_routing "
    "table in ~/.hermes/state.db). Maps messaging session keys (agent:main:<platform>:...) to "
    "active session IDs. This is NOT the session list. ALL sessions (CLI, TUI, and gateway) live "
    "in ~/.hermes/state.db and are shown by `hermes sessions list` and `/sessions`. Written only when "
    "state.db refused a save, unless `gateway.write_sessions_json: true` is set in config.yaml."
)

_PRIMARY_MIRROR_WAIT_S = 5.0  # a save without state.db, for the mirror write in progress


def routing_file_key(sessions_dir: Path) -> str:
    """The ``state_meta`` key of the sessions.json version that state.db has replaced."""
    return f"gateway.sessions_json_finished.v1.{Path(sessions_dir).resolve()}"


def routing_file_finished(store, path: Path) -> bool:
    """Whether *store* has replaced *path* (a sessions.json) as it is now, so its routes are no news."""
    return path.exists() and store.state_meta.get(routing_file_key(path.parent)) == file_version(path.read_bytes())


@dataclass(eq=False)
class RoutingFile:
    """What this process knows of sessions.json; a version of the file is the digest of its bytes."""

    # The newest ``(data, retired_keys)`` a save could not write where it ran. Queued under ``save_lock``,
    # taken under ``mirror_write_lock``.
    queued: deque[tuple[dict[str, Any], frozenset[str]]] = field(default_factory=lambda: deque(maxlen=1))
    loaded: Optional[str] = None  # the version the routing load read
    on_disk: Optional[str] = None  # the version last read or written here; None when not known
    finished: Optional[str] = None  # the version state.db is recorded to have replaced (``_finish_routing_file``)
    only_here: frozenset[str] = frozenset()  # local routes state.db lost (``_note_file_only_routes``)


def authority_persistence(authority):
    """*authority*'s storage interface handle, the one it was built with."""
    return authority.persistence


def owner_rule():
    """The host data the store's owner rule reads (``OwnerRule``): this machine's owner subject, the dashboard
    sign-in providers whose stamps name that owner (a plugin-registered provider counts too), and every shipped
    messaging platform's label."""
    from gateway.owner_identity import _BUNDLED_LOGINS, host_owner_subject
    from hermes_cli.dashboard_auth.registry import list_session_entries
    from persistence.authority.vocabulary import OwnerRule
    # Registry keys: a session's ``provider`` (and so its stamp) is the key it signed in under.
    return OwnerRule(host_subject=host_owner_subject(),
                     login_providers=_BUNDLED_LOGINS | {entry.name for entry in list_session_entries()},
                     messaging_labels=_messaging_labels())


@functools.lru_cache(maxsize=1)
def _messaging_labels():
    """Every platform Hermes ships: the enum and the bundled platform plugins. A runtime-registered catalog plugin
    (hermes-mobile's ``mobile``) is not in it: its rows are routed, which excludes them."""
    from gateway.config import Platform
    bundled, aliases = Platform._scan_bundled_plugin_platforms()
    return frozenset({platform.value for platform in Platform} | set(bundled) | set(aliases))


def _is_live_system_guard(exc: BaseException) -> bool:
    """Test-isolation guard: must stay a loud failure and is never cached."""
    return isinstance(exc, RuntimeError) and "live-system guard" in str(exc)


def _fails_only_on_platform(data: dict) -> bool:
    """*data* names a platform ``Platform()`` cannot resolve yet and parses once that name is a known one."""
    from gateway.config import Platform
    from gateway.session import SessionEntry
    origin = data.get("origin")
    name = origin.get("platform") if isinstance(origin, dict) else None
    try:
        Platform(name)
        return False  # resolvable (or missing): the row is broken some other way
    except (ValueError, TypeError):
        pass
    try:
        SessionEntry.from_dict(_with_platform(data, "local"))
    except (ValueError, KeyError, TypeError):
        return False
    return True


def _with_platform(data: dict, name: str) -> dict:
    """*data* (a routing row) with its platform fields set to *name*."""
    return {**data, "platform": name, "origin": {**data["origin"], "platform": name}}


def _held_row_entry(data: dict):
    """A held row as a ``SessionEntry`` under a stand-in platform, for platform-independent checks."""
    from gateway.session import SessionEntry
    return SessionEntry.from_dict(_with_platform(data, "local"))


def _apply_to_held_row(data: dict, mutate) -> Optional[dict]:
    """Run a platform-independent whole-index verdict (turn-marker recovery or discard) on a held row now,
    through a stand-in platform, so it reaches the row on disk even if the process exits before the
    plugin registers. The new row, or None when *mutate* left it unchanged."""
    entry = _held_row_entry(data)
    if not mutate(entry):
        return None
    return _with_platform({**data, **entry.to_dict()}, data["origin"]["platform"])


def _signature(path: Path) -> Optional[tuple]:
    try:
        return file_signature(path.stat())
    except FileNotFoundError:
        return None


# Transitions that wait for a store that cannot be written: about 2 MB. Past it the oldest session change goes, or the
# oldest key change when there is no other. The log says when that starts and how many were lost.
_MAX_WAITING = 10_000


class ConversationWriter:
    """Keeps ``conversations.db`` (``hermes_cli/conversations.py``) in step with one store's routing index.

    What a save took, and each change of a key, goes on one ordered list in the ``_lock`` section that made
    it (:meth:`took`, :meth:`moved`, :meth:`renamed`). A thread of its own writes the list in that order, and a
    transition leaves it once its row is written; one the store refuses for good is logged and leaves too.
    The thread then compares the live index with what it wrote last. That covers what is no transition: a
    new address or bot, a restored file, a row that was refused, a route that is gone.

    The callers hold ``_lock`` or run on the event loop. With the switch off a save costs one switch read,
    and no failure in here reaches a caller.
    """

    _IDLE_EXIT_S = 10.0

    def __init__(self, store: "SessionPersistenceMixin") -> None:
        self._store = store
        self._cv = threading.Condition()  # guards the five below; taken inside ``_lock``, never around it
        self._waiting: list[Transition] = []
        self._lost = 0  # dropped from a full list since the last pass that succeeded
        self._due = self._busy = False
        self._thread: Optional[threading.Thread] = None
        self._logged = ""  # the failure the log has already
        self._on = False  # the switch as the last change read it, so that a save reads it once
        self._sessions: Optional[dict[str, str]] = None  # by key, as the list was told; None: tell it every route
        self._first: dict[str, tuple[str, float]] = {}  # the first session it was told for each of those keys, and when
        # Below: the thread's own.
        self._written: dict[str, tuple] = {}
        self._found: set[str] = set()  # those of its keys whose row was there before this process wrote one
        self._recorded: list[conversations.Rename] = []
        self._asked: dict[tuple[str, str], bool] = {}
        self._file: Optional[tuple[int, int]] = None
        self._renames_read: Optional[tuple] = None
        self._preflight = conversations.BackfillPreflight()
        self._tell(lambda: None)  # the first switch read imports the board's config reader: here, not in a save

    def _tell(self, change: Callable[..., None], *args: Any) -> None:
        self._on = False
        try:
            self._on = record_switch.mode("conversations") != "off"
            if self._on:
                change(*args)
            else:
                self._sessions, self._first = None, {}
        except Exception as exc:  # health: allow BLE001 -- the route is saved: its caller's turn goes on
            self._failed(exc)

    def _failed(self, exc: Exception) -> None:
        """One warning for a failure that every save meets again, until a pass succeeds."""
        if str(exc) != self._logged:
            self._logged = str(exc)
            logger.warning("gateway.session: conversation rows not written, the next save retries: %s", exc,
                           exc_info=not isinstance(exc, conversations.ConversationStoreUnavailable))

    def saved(self) -> None:
        """What :meth:`took` listed is saved now, or needed no save."""
        if self._on:
            try:
                self.kick()
            except Exception as exc:  # health: allow BLE001 -- as in _tell: a thread that cannot start is no reason to fail
                self._failed(exc)

    def kick(self) -> None:
        with self._cv:
            if self._thread is None:
                # health: allow HX012 -- one thread for every profile: it must not run in the scope of its first caller
                thread = threading.Thread(target=self._run, name="conversation-writer", daemon=True)
                thread.start()  # may fail: then nothing is due, and the next save tries again
                self._thread = thread
            self._due = True
            self._cv.notify_all()

    def went(self) -> None:
        """Routes went without a save: the compare finds them. ``_lock`` held."""
        self._tell(self.kick)

    def drain(self, timeout: float = 10.0) -> bool:
        """Wait until everything kicked so far was attempted; False on timeout."""
        with self._cv:
            return self._cv.wait_for(lambda: not (self._due or self._busy), timeout)

    def took(self, generation: int, key: Optional[str] = None, entries: Optional[dict[str, Any]] = None) -> None:
        """The save numbered *generation* took the route *key*, or every route. ``_lock`` held.
        *entries* is an index that a load has read and not published yet."""
        self._tell(self._list_sessions, generation, key, self._store._entries if entries is None else entries)

    def _list_sessions(self, generation: int, key: Optional[str], entries: dict[str, Any]) -> None:
        if self._sessions is None or key is None:
            known = self._sessions or {}
            self._sessions = {key: entry.session_id for key, entry in entries.items() if entry.origin is not None}
            changed = [key for key, session in self._sessions.items() if known.get(key) != session]
        elif entries[key].origin is None or self._sessions.get(key) == entries[key].session_id:
            return
        else:
            self._sessions[key] = entries[key].session_id
            changed = [key]
        at = time.time()
        for key in changed:
            self._first.setdefault(key, (self._sessions[key], at))
        installed = [Installed(key, route, generation) for key in changed if (route := Route.of(entries[key]))]
        # The newest first: it gets the address when two routes name one.
        self._add(*sorted(installed, key=lambda item: item.route.used_at, reverse=True))

    def moved(self, new_key: str, routes: Iterable[tuple[str, SessionEntry]]) -> None:
        """*routes* (old key, entry) become the one route *new_key*, which keeps the newest one's session."""
        self._tell(self._list_move, new_key, routes)

    def _list_move(self, new_key: str, routes: Iterable[tuple[str, SessionEntry]]) -> None:
        newest_first = sorted(routes, key=lambda item: item[1].updated_at.timestamp(), reverse=True)
        if [key for key, _ in newest_first] != [new_key]:
            self._add(Moved(new_key, [(key, Route.of(entry)) for key, entry in newest_first]))
            if known := [self._first[key] for key, _ in newest_first if key in self._first]:
                self._first.setdefault(new_key, known[0])

    def rename_of(self, old: str, new: str) -> conversations.Rename:
        """The rename that the CLI recorded before it asked for this one; one of its own when it recorded none."""
        try:
            last = conversations.last_rename(old, new)
        except OSError as exc:
            self._failed(exc)
            last = None
        return last if last is not None and not last.moved else conversations.new_rename(old, new)

    def renamed(self, rename: conversations.Rename) -> None:
        """This store moves the profile's routes with *rename*. ``_lock`` held."""
        item = Renamed(rename)
        self._tell(self._list_rename, item)
        if not self._on and self._waiting:  # what waits still has the old name
            self._list_rename(item)

    def _list_rename(self, item: Renamed) -> None:
        """Before everything that waits, which is told under the new name: another gateway may follow the record at
        once, and a session written under the old name after that would found a second chat."""
        from gateway.session import named_profile_key_prefix
        old, new = named_profile_key_prefix(item.rename.old), named_profile_key_prefix(item.rename.new)
        with self._cv:  # reentrant
            self._add(item)
            waiting = [conversations.under_new_name(other, old, new) for other in self._waiting[:-1]]
            earlier = [other for other in waiting if isinstance(other, Renamed)]
            self._waiting = [*earlier, item, *(other for other in waiting if not isinstance(other, Renamed))]
        self._first = {key: told for key, told in self._first.items() if not key.startswith(old)}

    def record(self, rename: conversations.Rename) -> None:
        """The routes have moved: put that on disk, so that the rows follow even if this process ends before."""
        try:
            conversations.record_rename(replace(rename, moved=True))
        except Exception as exc:  # health: allow BLE001 -- the routes have moved: the rename goes on
            self._failed(exc)
        self.saved()

    def _add(self, *transitions: Transition) -> None:
        with self._cv:
            for transition in transitions:
                if len(self._waiting) >= _MAX_WAITING:
                    oldest = next((i for i, item in enumerate(self._waiting) if isinstance(item, Installed)), 0)
                    del self._waiting[oldest]
                    if not self._lost:
                        logger.warning("gateway.session: %d changes are waiting for the conversation store: the oldest "
                                       "are dropped from here on", _MAX_WAITING)
                    self._lost += 1
                self._waiting.append(transition)

    def _run(self) -> None:
        while True:
            with self._cv:
                self._busy = False
                self._cv.notify_all()
                if not self._cv.wait_for(lambda: self._due, self._IDLE_EXIT_S):
                    self._thread = None
                    return
                self._due, self._busy = False, True
            try:
                self._sync()
                self._logged = ""
            except Exception as exc:  # health: allow BLE001 -- the thread must live on; _failed logs it, once
                self._failed(exc)

    def _sync(self) -> None:
        store = self._store
        if record_switch.mode("conversations") == "off":  # since the kick
            return
        with store._lock:
            # A key no save has accepted yet may still be refused (SessionKeyConflict): its save kicks again.
            saved = store._lazy("_valid_routing_keys", set).union(store._state.key_persistence_fences)
            generation = store._state.persisted_routing_generation
            # A held route (its platform is not registered yet) is a route too, with nothing to write.
            routes = {**dict.fromkeys(store._state.unparsed_routes),
                      **{key: Route.of(entry) for key, entry in store._entries.items()}}
            with self._cv:
                waiting = [item for item in self._waiting if not isinstance(item, Installed)
                           or item.key in saved or item.generation <= generation]
                known = routes.keys() | {key for item in self._waiting for key in conversations.keys_of(item)}
            self._first = {key: told for key, told in self._first.items() if key in known}
            first = dict(self._first)  # a save adds to the other one
        path = conversations.conversations_db_path()
        found = conversations.same_file(path)
        if found is None and not waiting and not routes:
            return  # nothing to write: no file
        if fresh := found is None or found != self._file:
            self._written.clear()  # the first pass, or a restored file
            self._renames_read = None
            conversations.ensure()
        self._follow_recorded_renames(first)
        if fresh:
            self._find_rows()
        now = conversations.renamed_keys(self._recorded, first, routes, self._asked)
        # Another gateway renamed these: their rows are written, and released, as state.db has the chat (_record).
        was = {new: old for old, new in now.items() if old == new or new not in routes}
        self._found.update(now.values())
        if now:
            routes, self._written = conversations.rekeyed(routes, now), conversations.rekeyed(self._written, now)
            saved = {now.get(key, key) for key in saved}
        told = [(item, conversations.told_now(item, now)) for item in waiting]
        skip = self._backfill_skips(routes, [item for _, item in told], saved)
        self._write_list(told, routes, skip)
        due = [(key, route) for key, route in routes.items()
               if key in saved and key not in skip and route is not None and self._written.get(key) != route.row()]
        for key, route in sorted(due, key=lambda item: item[1].used_at, reverse=True):  # as in _list_sessions
            self._attempt(self._record, key, route, routes, was.get(key))
        self._file = conversations.same_file(path)
        gone = self._written.keys() - routes.keys()
        if found := gone & self._found:  # what another process, or a save still running, has in state.db is not gone
            in_db = self._saved_routes()
            gone -= {key for key in found if key in in_db or self._in_another_scope(key)}
        for key in gone:
            self._attempt(self._release, key)
            del self._written[key]
        with self._cv:
            lost, self._lost = self._lost, 0
        if lost:
            logger.warning("gateway.session: %d changes that were waiting for the conversation store were lost: their "
                           "sessions lead to no conversation, or a chat got a second id", lost)

    def _find_rows(self) -> None:
        """The rows that this store wrote before it was loaded, so that the compare releases one whose route went while
        nobody wrote it down. Every gateway has its rows in the one file: another profile's ``agent:main`` is not ours,
        and a named profile's key is only the root's, when it serves them all."""
        serves_all = getattr(self._store.config, "multiplex_profiles", False) and self._profile_of("") == "default"
        self._written = {
            key: (row.current_session_id,) for row in conversations.live()
            if (key := row.session_key) and row.current_session_id and self._profile_of(key) == row.profile
            and (serves_all or self._store._profile_from_session_key(key) in (None, "default"))}
        self._found = set(self._written)

    def _saved_routes(self) -> dict[str, str]:
        persistence = self._store._routing_persistence
        if persistence is None:
            return dict.fromkeys(self._found, "")  # not known
        return persistence.routing.load_routing_entries(routing_scope=self._store._routing_scope())

    def _in_another_scope(self, key: str) -> bool:
        """Whether a gateway with another sessions directory has this route in the same state.db."""
        persistence = self._store._routing_persistence
        return persistence is not None and conversations.has_route(persistence, key, self._written[key][0])

    def _backfill_skips(self, routes, waiting, saved) -> set[str]:
        home = getattr(self._store, "_routing_home", None)
        if not home or record_switch.mode("conversation_address") == "off":
            return set()
        candidates = [(k, r) for k, r in routes.items() if k in saved and r and self._written.get(k) != r.row()]
        for item in waiting:
            if isinstance(item, Installed):
                candidates.append((item.key, item.route))
            elif isinstance(item, Moved):
                candidates.extend((item.new_key, r) for _, r in item.old)
        return self._preflight.skips(home, ((self._profile_of(k), k, r) for k, r in candidates))

    def _write_list(self, waiting: list[tuple[Transition, Transition]], routes: dict[str, Optional[Route]],
                    skip: set[str]) -> None:
        """Each of *waiting* is the item on the list, and how it reads now."""
        for listed, item in waiting:
            with self._cv:
                if listed not in self._waiting:
                    continue  # dropped from a full list, or told anew under a new name: the next pass has that one
            stale = item is not listed
            if isinstance(item, Moved):
                if item.new_key in skip:
                    continue  # it waits: no later pass can tell from the routes which rows are one conversation
                self._attempt(self._fold, item, routes, listed.new_key if stale else None)
            elif isinstance(item, Renamed):
                self._attempt(self._rename, item.rename, True)
            elif isinstance(item, Installed) and item.key not in skip and self._written.get(item.key) != item.route.row():
                self._attempt(self._record, item.key, item.route, routes, listed.key if stale else None)
            with self._cv, contextlib.suppress(ValueError):  # gone meanwhile, as above
                self._waiting.remove(listed)

    @staticmethod
    def _attempt(write: Callable[..., None], *args: Any) -> None:
        """Run *write*. A store that is not available ends the pass, with everything unwritten still listed.
        Any other failure is this one change's, and would come back for ever: it is logged and passed over."""
        try:
            write(*args)
        except conversations.ConversationStoreUnavailable:
            raise
        except Exception:
            logger.warning("gateway.session: a conversation could not follow its route: %s", args[0], exc_info=True)

    def _profile_of(self, session_key: str) -> str:
        """The profile *session_key* names; ``agent:main`` is the profile this store was opened for."""
        profile = self._store._profile_from_session_key(session_key)
        if profile and profile != "default":
            return profile
        return profile_name_for_home(getattr(self._store, "_routing_home", None)) or "default"

    def _release(self, key: str) -> None:
        """No route has *key* now (a handoff took its session along, or it expired). After a move or a rename no
        conversation has it either."""
        conversations.release(key, profile=self._profile_of(key), session_id=self._written[key][0])

    def _fold(self, move: Moved, routes: dict[str, Optional[Route]], was: Optional[str]) -> None:
        new_key = move.new_key
        self._written.pop(new_key, None)
        profile = self._profile_of(new_key)
        # A row that already has the new key without a route there is left over from an earlier life of it.
        found = [cid for key in dict.fromkeys([*dict(move.old), new_key])
                 if (cid := conversations.of_key(key, profile=profile))]
        if found:
            survivor, *losers = found
            for loser in losers:
                conversations.merge(loser, survivor)
                logger.info("gateway.session: conversation %s merged into %s (route %s)", loser, survivor, new_key)
            conversations.rekey(survivor, new_key)
        for _, route in reversed(move.old):  # the newest last: that is the one the chat runs now
            if route is not None:
                self._record(new_key, route, routes, was)

    def _rename(self, rename: conversations.Rename, own: bool = False,
                first: Mapping[str, tuple[str, float]] = MappingProxyType({})) -> None:
        """A row that this store wrote under the old name meanwhile moves too: any one when the rename is its *own*,
        else that of a route it had before (*first*). A repair says itself which rows are its profile's."""
        from gateway.session import named_profile_key_prefix
        old, new = named_profile_key_prefix(rename.old), named_profile_key_prefix(rename.new)
        late = {key: row[0] for key, row in self._written.items()
                if key.startswith(old) and (own or rename.only is None and key in first and first[key][1] < rename.at)}
        for loser, survivor in conversations.rename_profile(rename, old, new, late):
            logger.info("gateway.session: conversation %s merged into %s (profile %s is now %s)",
                        loser, survivor, rename.old, rename.new)

    def _follow_recorded_renames(self, first: dict[str, tuple[str, float]]) -> None:
        """The renames made by another process, by one that ended before it wrote them, or with the switch off.
        One that is on the list has its turn there: this store knows what it wrote under the old name."""
        read = _signature(conversations.renames_path())
        if read is None or read == self._renames_read:
            return
        self._recorded, self._asked = conversations.recorded_renames(), {}
        with self._cv:  # after the read: this process lists a rename before it records it
            listed = {item.rename.rename_id for item in self._waiting if isinstance(item, Renamed)}
        for rename in self._recorded:
            if rename.rename_id not in listed:
                self._attempt(self._rename, rename, False, first)
        self._renames_read = read

    def _record(self, key: str, route: Route, routes: dict[str, Optional[Route]], was: Optional[str] = None) -> None:
        """*was* is the key this route has here, when another gateway has renamed it to *key* since: the chat has run
        its session, and what it runs now is what state.db says, whoever ended before it wrote that down."""
        profile, store = self._profile_of(key), self._store
        current = None if was is None else functools.partial(
            conversations.saved_session, store._routing_persistence, store._routing_scope(), key, was)
        if current is None or not conversations.also_ran(key, route.session_id, profile=profile, current=current):
            upsert = functools.partial(conversations.upsert, route.origin, profile=profile, session_key=key,
                                       session_id=route.session_id, transport_profile=route.transport_profile,
                                       current=current)
            try:
                upsert()
            except conversations.ConversationConflict as exc:
                self._settle_conflict(key, exc, upsert, routes)
            self._found.discard(key)
        if was is None or (live := routes.get(key)) and live.row() == route.row():
            self._written[key] = route.row()

    def _settle_conflict(self, key: str, exc: conversations.ConversationConflict, upsert: Callable[..., str],
                         routes: dict[str, Optional[Route]]) -> None:
        own, holder = exc.conversation_id, exc.holder_id
        # A route of this store holds it only in the same profile: every gateway calls its own profile ``agent:main``.
        if (row := conversations.get(holder)) and row.session_key in routes and self._profile_of(row.session_key) == row.profile:
            # Two live routes name one chat. The holder keeps the address; nothing is merged, they may split again.
            second = upsert(addressed=False)
            logger.warning("gateway.session: routes %s and %s name one chat: conversation %s has its address, %s "
                           "has none until the routes are folded", row.session_key, key, holder, second)
            return
        # No route has the holder's key. A key without a row is the same chat under a new key (the gateway ended before
        # it wrote the move). One with a row is another conversation: only a fold makes the two one.
        if own:
            conversations.give_up_address(holder)
        else:
            conversations.rekey(holder, key)
        upsert()


class SessionPersistenceMixin(SessionStoreHost):
    """SessionStore storage plumbing: storage interface handle resolution and routing-index load/save."""

    _conversations: Optional[ConversationWriter] = None  # a bare test instance has none
    if TYPE_CHECKING:  # the store's
        def _reject_session_key_conflict(self, conflict: Any) -> None: ...

    def _conversations_took(self, generation: int, key: Optional[str] = None,
                            entries: Optional[dict[str, Any]] = None) -> None:
        """A save numbered *generation* serialized the route *key*, or the whole index. Lock held."""
        if self._conversations is not None:
            self._conversations.took(generation, key, entries)

    def _conversations_repointed(self, loaded: dict[str, Any], entries: dict[str, Any]) -> None:
        """A load took some of *entries* off the session they had when *loaded*, which no save of this process
        lists: it is told first, and the save or backfill that follows tells the new one. Lock held."""
        self._conversations_took(0, entries={key: entry for key, entry in loaded.items() if key in entries})

    def _routes_saved(self) -> None:
        """That save has ended, or the route was published after its own commit: its conversation row is due."""
        if self._conversations is not None:
            self._conversations.saved()

    def _conversation_moved(self, new_key: str, routes: Iterable[tuple[str, SessionEntry]]) -> None:
        routes = sorted(routes, key=lambda item: item[1].updated_at.timestamp(), reverse=True)  # the newest survives
        self._state.route_moved_locked(new_key, [key for key, _ in routes])
        if self._conversations is not None:
            self._conversations.moved(new_key, routes)

    def _profile_rename(self, old: str, new: str) -> Optional[conversations.Rename]:
        return self._conversations.rename_of(old, new) if self._conversations is not None else None

    def _profile_renamed_locked(self, rename: Optional[conversations.Rename]) -> None:
        if self._conversations is not None and rename is not None:
            self._conversations.renamed(rename)

    def _record_profile_rename(self, rename: Optional[conversations.Rename]) -> None:
        if self._conversations is not None and rename is not None:
            self._conversations.record(rename)

    def retire_runtime_sessions(self, session_ids):
        """Publish committed retirement; durable fences reject delayed saves."""
        with self._lock:
            targets = set(session_ids)
            # Only a load or reconciliation pass reading rows off-lock can bring a retired route
            # back; a read that starts after this call sees the committed delete.
            state = self._state
            if not state.loaded or state.reconcile_in_progress:
                state.retired_during_load.update(targets)
            state.drop_routes_locked(state.route_keys_for_sessions_locked(targets))
            for sid in targets:
                state.session_owner_hints.pop(sid, None)
            if self._conversations is not None:
                self._conversations.went()

    def fence_retired_routes(self, session_ids, *, namespace, expiring=()) -> None:
        """Durably retire *session_ids* in the routing index's own database (fences + route
        drop in one transaction). A delete committed in another profile's store fences only that
        store; the shared index lives in the launch home, so its saves need the fence here too,
        keyed by the deleting profile's routing *namespace* (``retire_gateway_routes``).
        Raises when the routing store cannot take the fence: the delete must not report success."""
        store = self._routing_persistence
        if store is None:
            raise RuntimeError("routing store unavailable for deletion fence")
        store.routing.fence_retired_routes(session_ids, namespace=namespace, expiring=expiring)

    def strip_retired_mirror_routes(self, session_ids=None) -> None:
        """Drop from an existing sessions.json every route a routing save now skips as retired
        (``route_retired``, the check ``replace_gateway_routing_entries`` applies), only those naming
        *session_ids* when given. Runs whatever ``write_sessions_json`` says and never creates the
        file: the mirror is derived, and a retired route left in it would come back through the
        next start's legacy import once a prune's fence ages out."""
        store = self._routing_persistence
        sessions_file = self.sessions_dir / "sessions.json"
        if store is None or not sessions_file.exists():
            return
        targets = None if session_ids is None else set(session_ids)
        with self._state.save_lock:  # never interleaves with a full save's write
            # A snapshot queued before the fence still carries the route: land it first. Holding
            # ``save_lock`` keeps any new one from being queued meanwhile.
            self.drain_sessions_json_writes()
            raw = sessions_file.read_bytes()
            data = json.loads(raw.decode("utf-8-sig"))
            if not isinstance(data, dict):
                return
            kept = {}
            for key, entry in data.items():
                sid = entry.get("session_id") if isinstance(entry, dict) else None
                if (key.startswith("_") or not isinstance(sid, str) or (targets is not None and sid not in targets)
                        or not store.routing.route_retired(key, json.dumps({"session_id": sid}))):
                    kept[key] = entry
            if len(kept) < len(data):
                file = self._routing_file
                was_finished = file.finished == file_version(raw)
                file.on_disk = write_routing_file(sessions_file, kept)
                if was_finished:  # fewer routes, still none that state.db lacks
                    self._finish_routing_file()

    def _open_persistence_for_active_scope(self, home: Optional[Path] = None):
        """Storage interface handle for the active profile scope's store. ``home`` pins the profile;
        otherwise the scope follows the context-local HERMES_HOME (resolved per call so multiplexed
        profiles reach their own store). Handles are cached per profile folder; failed opens enter
        a bounded backoff during which callers get None and keep using the JSONL fallback (#88532).
        """
        from hermes_constants import get_hermes_home
        from persistence_assembly import open_persistence, profile_scope

        scope = profile_scope(home=Path(home) if home is not None else Path(get_hermes_home()))

        def _open():
            try:
                return open_persistence(scope, eager=True)
            except Exception as e:
                if not _is_live_system_guard(e):
                    print(f"[gateway] Warning: SQLite session store unavailable, falling back to JSONL: {e}")
                raise

        return self._db_handle_cache.get(scope.profile_dir, _open, non_cacheable=_is_live_system_guard)

    def _pinned_db(self):
        """Return the explicitly pinned DB (``store._db = x``), else ``_DB_UNPINNED``."""
        return getattr(self, "_db_pinned", _DB_UNPINNED)

    @property
    def _db(self):
        """The store pinned with ``store._db = x``, else None. A pin holds for every later read (tests install
        one, or disable storage with ``store._db = None``): the readers use a pinned store handle as is, and any
        other pin gives them no handle; unpinned it is None, and readers resolve the scope's handle per call so a
        multiplexed profile's writes reach its own store."""
        pinned = self._pinned_db()
        return None if pinned is _DB_UNPINNED else pinned

    @_db.setter
    def _db(self, value) -> None:
        self._db_pinned = value

    def _scoped_persistence(self):
        """The storage interface handle for the active scope: a pinned store's own, else the cached handle on
        the scope's ``state.db`` (None while its open fails)."""
        pinned = self._pinned_db()
        if pinned is not _DB_UNPINNED:
            return self._persistence_beside(pinned)
        return self._open_persistence_for_active_scope()

    @property
    def _routing_persistence(self):
        """The storage interface handle on the one store that owns the routing index, whatever scope is
        active. ``_entries`` is one flat dict holding every profile's keys, so it must persist to ONE file
        (``_routing_home``), not whichever profile is scoped — otherwise a mid-turn rewrite and the unscoped
        startup load see different copies and crash markers under a secondary profile go unrecovered. A
        pinned store still wins; bare test instances lacking the handle cache report none (#66887).
        """
        pinned = self._pinned_db()
        if pinned is not _DB_UNPINNED:
            return self._persistence_beside(pinned)
        home = getattr(self, "_routing_home", None)
        try:
            if home is None:
                return self._open_persistence_for_active_scope()
            return self._open_persistence_for_active_scope(home=home)
        except (AttributeError, RuntimeError):  # a bare instance without the cache, or the live-system guard
            return None

    def _named_profile_for_key(self, session_key: Optional[str]) -> Optional[str]:
        """The non-default profile that owns *session_key*, or None (ambient store is authoritative:
        multiplexing off, or legacy ``agent:main``). Deliberately does NOT cover "that profile has
        no directory" — ownership and resolvability are separate questions for ``_persistence_for_key``."""
        if not getattr(self.config, "multiplex_profiles", False):
            return None
        profile = self._profile_from_session_key(session_key)
        return None if not profile or profile == "default" else profile

    def _profile_home_for_key(self, session_key: Optional[str]) -> Optional[Path]:
        """HERMES_HOME of the profile owning *session_key*, or None (no named owner or
        unresolvable)."""
        profile = self._named_profile_for_key(session_key)
        if profile is None:
            return None
        cache = self._profile_home_cache
        if profile in cache:
            return cache[profile]
        home: Optional[Path] = None
        try:
            from hermes_cli.profiles import get_profile_dir, profile_exists
            if profile_exists(profile):
                home = Path(get_profile_dir(profile))
        except Exception as exc:
            logger.debug("Could not resolve profile home for %r: %s", session_key, exc)
            home = None
        # Only hits are memoized: a profile directory can be provisioned *after* startup (enrollment
        # bridge), and a cached miss would pin that profile's rows to the ambient store for life.
        if home is not None:
            cache[profile] = home
        return home

    def _persistence_for_key(self, session_key: Optional[str]):
        """The storage interface handle on the store holding *session_key*'s rows, whatever scope is
        active (the owning profile is encoded in the key). The active scope follows the ambient
        HERMES_HOME that only the inbound message path installs; unscoped background work (expiry
        watcher) would otherwise write profile rows into the ROOT store until the stale-route self-heal
        drops a live conversation (#54878, #66887).
        """
        pinned = self._pinned_db()
        if pinned is not _DB_UNPINNED:
            return self._persistence_beside(pinned)
        profile = self._named_profile_for_key(session_key)
        if profile is None:
            # Default-profile (``agent:main``) rows belong to the launch home, not to whichever
            # profile's scope happens to be active: a scoped drain tick or cron mirror touching a
            # default chat used to write its rows into the secondary's store (#102157's picture).
            routing_home = getattr(self, "_routing_home", None)
            if routing_home is None or not getattr(self.config, "multiplex_profiles", False):
                return self._open_persistence_for_active_scope()
            try:
                return self._open_persistence_for_active_scope(home=routing_home)
            except (AttributeError, RuntimeError):
                return None
        home = self._profile_home_for_key(session_key)
        if home is None:
            # Falling back to the ambient store would split ONE session identity across two
            # physical stores — fail closed; callers already handle a missing store.
            logger.warning(
                "gateway.session: profile %r has no resolvable home (key %r); refusing to fall "
                "back to the ambient store", profile, session_key)
            return None
        try:
            return self._open_persistence_for_active_scope(home=home)
        except (AttributeError, RuntimeError):
            return None  # degrades to the JSONL fallback, as a failed open does

    def _owner_key_for_session_id(self, session_id: Optional[str]) -> Optional[str]:
        """The routing key that owns *session_id*, or None. The published index is authoritative;
        ``_session_owner_hints`` covers the window where ownership is proven but routing not yet
        published. Deliberately lock-free: several callers already hold ``_lock``."""
        if not session_id:
            return None
        try:
            for entry in list(self._entries.values()):
                if entry.session_id == session_id:
                    return entry.session_key
        except Exception:
            pass  # bare stores / foreign entry objects in suites
        return self._state.session_owner_hints.get(session_id)

    def hint_session_owner(self, session_id: Optional[str], session_key: Optional[str]) -> None:
        """Keep *session_id* resolvable to *session_key*'s store after the route moves on (a /new
        rotates the entry while a write for the old session is still due). The published index
        still wins while it names an owner (``_owner_key_for_session_id`` reads it first)."""
        if session_id and session_key:
            self._state.session_owner_hints[session_id] = session_key

    def _persistence_for_session_id(self, session_id: Optional[str]):
        """The storage interface handle on the store holding *session_id*'s row (owner from the index or a
        pre-published hint; unknown ids fall back to the ambient store)."""
        if not session_id:
            return self._scoped_persistence()
        return self._persistence_for_key(self._owner_key_for_session_id(session_id))

    @property
    def persistence(self):
        """The storage interface handle for the active profile scope, one per profile, opened on first
        use and closed by ``close_all_db_handles``; None while ``_db`` is pinned or while the handle cannot open
        (the cache's backoff decides when the next read tries again)."""
        if self._pinned_db() is not _DB_UNPINNED:
            return None
        return self._open_persistence_for_active_scope()

    def _persistence_beside(self, db):
        """The storage interface handle of *db* (a pinned store): *db* itself when it is one, else None."""
        from persistence_assembly import Persistence
        return db if isinstance(db, Persistence) else None

    def close_all_db_handles(self) -> None:
        """Close every storage interface handle this store opened (one per profile). Closing only the active scope's
        would strand secondary profiles' stores with their WAL lock held ('database is locked' on restart). A pinned
        store is the pinner's."""

        def _close(handle) -> None:
            try:
                handle.close()
            except Exception as exc:
                logger.debug("Storage handle close error during handle sweep: %s", exc)

        if self._conversations is not None and not self._conversations.drain():
            logger.warning("gateway.session: conversation rows still being written at shutdown")
        # A sessions.json write still queued must land (or time out loudly) before the process goes.
        if not self.drain_sessions_json_writes(timeout=10.0):
            logger.warning("gateway.session: sessions.json write still running after 10s at shutdown")

        self._db_handle_cache.close_all(_close)

    def _ensure_loaded(self) -> None:
        """Load sessions index (and reconcile fallback loads) without holding ``_lock`` across I/O."""
        with self._lock:
            if self._loaded and not self._state.awaits_db_reconcile:
                self._promote_held_routes_locked()
                if not self._state.db_retry_due():
                    return
        with self._state.load_lock:
            with self._lock:
                loaded = self._loaded
                settled = loaded and not self._state.awaits_db_reconcile
                if settled:
                    self._promote_held_routes_locked()
                    if not self._state.db_retry_due():
                        return
            if not loaded:
                self._cold_load_unlocked()
            elif not settled:
                self._reconcile_recovered_routing_unlocked()
            else:
                self._retry_routing_db_sync_unlocked()

    def _retry_routing_db_sync_unlocked(self) -> None:
        """Write the index to state.db again after a save that reached only sessions.json (a failed
        replace or fence write-back, or a reconciled /stop). Caller holds ``_load_lock``."""
        if self._routing_persistence is None:
            return
        self._give_back_claimed_sessions()
        try:
            self._save_entries()
        except Exception as exc:
            logger.warning("gateway.session: routing retry to state.db failed: %s", exc, exc_info=True)

    def _cold_load_unlocked(self) -> None:
        """Perform initial routing load, legacy mirror import, origin healing, and stale pruning
        outside ``_lock``, then publish atomically under ``_lock``. Caller holds ``_load_lock``."""
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        loaded_entries: dict[str, Any] = {}
        loaded_held: dict[str, Any] = {}
        db_load_succeeded = self._load_routing_rows_into(loaded_entries, loaded_held)
        db_had_entries = db_load_succeeded and bool(loaded_entries)
        mirror_retired = self._import_legacy_sessions_json_into(
            loaded_entries, loaded_held, db_had_entries, db_loaded=db_load_succeeded)
        self._heal_missing_origins(loaded_entries.values())
        # Capture fallback baseline BEFORE stale pruning/recovery so pruned or repointed fallback
        # routes still read as local edits if state.db recovers later (#162131).
        pre_prune_baseline = (
            None
            if db_load_succeeded
            else {**loaded_held, **{key: entry.to_dict() for key, entry in loaded_entries.items()}}
        )
        with self._lock:
            if self._loaded:
                self._promote_held_routes_locked()
                return
        deferred_reopens: list[tuple[str, str]] = []
        # After the baseline: a folded alias reads as a local edit, so recovery cannot bring it back.
        retired_keys, conflicted = self._settle_loaded_routes(loaded_entries, loaded_held, db_load_succeeded)
        pre_prune_entries = dict(loaded_entries)
        stale_keys, recovered_keys = ([], 0) if conflicted else self._prune_stale_entries_dict(
            loaded_entries, loaded_held, defer_reopens=deferred_reopens)
        if recovered_keys:
            with self._lock:
                self._conversations_repointed(pre_prune_entries, loaded_entries)
        # The write guard refuses a full save of a conflicted index until its migration has run.
        needs_save = not conflicted and bool(
            retired_keys or (mirror_retired and db_load_succeeded) or stale_keys or recovered_keys)
        save = None
        reopens_to_run: list[tuple[str, str]] = []
        with self._lock:
            if self._loaded:
                self._promote_held_routes_locked()
                return
            retired_ids = self._state.retired_during_load
            held = self._unparsed_routes
            for key, entry in loaded_entries.items():
                if entry.session_id not in retired_ids:
                    self._entries.setdefault(key, entry)
            for key, data in loaded_held.items():
                if data.get("session_id") not in retired_ids and key not in self._entries:
                    held.setdefault(key, data)
            reopens_to_run = [
                (k, owner) for k, owner in deferred_reopens
                if owner not in retired_ids and self._entries.get(k) is loaded_entries.get(k)
            ]
            # The routes already name their owners; until each reopen lands, the owner's row still
            # reads as ended, so routing must not self-heal the route away from it.
            self._rows_pending.update(owner for _, owner in reopens_to_run)
            handed_back = {k: (loaded_entries[k], {f: getattr(loaded_entries[k], f) for f in _HAND_BACK_FIELDS})
                           for k, _ in reopens_to_run}
            retired_ids.clear()  # this pass has filtered its rows; later reads see the deletes
            self._loaded = True
            self._valid_routing_keys = set(self._entries)
            self._routing_db_loaded = db_load_succeeded
            self._state.routing_fallback_baseline = pre_prune_baseline
            self._track_outage_load_locked(loaded_entries)
            self._promote_held_routes_locked()
            if needs_save:
                save = self._routing_save_locked()
            else:
                self._conversations_took(0)  # the backfill: what state.db has
        if self._reopen_handed_back_owners_unlocked(reopens_to_run, handed_back, pre_prune_entries) and save is not None:
            with self._lock:
                save = self._routing_save_locked()
        if save is not None:
            self._persist_routing_data(*save, retired_keys=retired_keys)
        if mirror_retired and db_load_succeeded and (conflicted or not getattr(self, "_write_sessions_json", False)):
            self._strip_mirror_after_load()
        self._routes_saved()

    def _reopen_handed_back_owners_unlocked(self, reopens, handed_back, delegate_entries) -> bool:
        """Reopen each owner row a cold load handed a delegate route back to (*reopens*: key, owner),
        off ``_lock``. A failed reopen puts the route back on its delegate child, as state.db has it, so
        the next message retries the hand-back instead of forking a new chat. True when one failed."""
        failed = []
        for key, owner in reopens:
            store = self._persistence_for_key(key)
            try:
                if store is not None:
                    store.sessions.reopen(owner)
            except Exception as exc:
                logger.warning("gateway.session: could not reopen %s to hand route %r back; keeping its "
                               "delegate route for a retry: %s", owner, key, exc, exc_info=True)
                failed.append(key)
        if not reopens:
            return False
        with self._lock:
            for key in failed:
                published, handed = handed_back[key]
                if self._entries.get(key) is not published:
                    continue
                # Undo only the hand-back on the published entry: a setting changed on it while the
                # reopen ran (model, /yolo, a /stop) is newer than either copy and stays.
                for field, value in handed.items():
                    if getattr(published, field) == value:
                        setattr(published, field, getattr(delegate_entries[key], field))
            pending = self._rows_pending
            for _, owner in reopens:
                pending.discard(owner)
        return bool(failed)

    def _reconcile_recovered_routing_unlocked(self) -> None:
        """Reconcile a fallback-only startup load against a recovered state.db outside ``_lock``.
        Caller holds ``_load_lock``."""
        store = self._routing_persistence
        if store is None:
            return
        with self._lock:
            self._state.reconcile_in_progress = True
        try:
            self._reconcile_durable_rows_unlocked(store)
        finally:
            with self._lock:
                self._state.reconcile_in_progress = False
                self._state.retired_during_load.clear()

    def _reconcile_durable_rows_unlocked(self, store) -> None:
        """Read *store*'s routing rows and merge them over the fallback baseline. Caller holds
        ``_load_lock`` and has marked the reconciliation pass in progress."""
        try:
            durable = store.routing.load_routing_entries(routing_scope=self._routing_scope())
        except Exception as exc:  # health: allow BLE001 -- say_unread logs it; the cold load logged the traceback
            self._state.say_unread(exc)
            return
        self._note_file_only_routes((), durable)
        parsed = self._parsed_durable_routes(durable)
        self._heal_missing_origins([entry for _, entry, _ in parsed if entry is not None])
        durable_rows = self._parsed_routing_rows(durable)
        finished_file = self._loaded_a_finished_file()
        with self._lock:
            missing_entries = [(k, e.session_id, e) for k, e in self._entries.items() if e.origin is None]
        healed_fallback: dict[str, tuple[str, Any]] = {}
        for key, sid, entry in missing_entries:
            origin = self._stored_origin(entry)
            if origin is not None:
                healed_fallback[key] = (sid, origin)
        save = None
        with self._lock:
            merged = self._merge_recovered_routing_locked(parsed, finished_file=finished_file)
            if merged:
                for key, (sid, origin) in healed_fallback.items():
                    live = self._entries.get(key)
                    if live is not None and live.session_id == sid and live.origin is None:
                        live.origin = origin
            self._promote_held_routes_locked()
            if merged and self._owes_save_after_merge_locked(durable_rows):
                save = self._routing_save_locked()
        self._give_back_claimed_sessions()
        if save is not None:
            # Local changes kept over the recovered rows (a /stop during the outage) reached only the
            # mirror: write them to state.db, or the next start loads the older rows back. A failed
            # write leaves ``_routing_db_sync_pending`` set, so a later ``_ensure_loaded`` retries it.
            try:
                saved = self._persist_routing_data(*save)
            except Exception as exc:
                saved = False
                logger.warning("gateway.session: could not persist routing reconciled after state.db "
                               "recovery: %s", exc, exc_info=True)
            if not saved:
                with self._state.save_lock:
                    self._state.mark_db_sync(failed=True)

    @staticmethod
    def _parsed_routing_rows(rows: dict[str, str]) -> dict[str, Any]:
        """*rows* (gateway_routing JSON by key) decoded; an undecodable row maps to None."""
        parsed: dict[str, Any] = {}
        for key, entry_json in rows.items():
            try:
                parsed[key] = json.loads(entry_json)
            except ValueError:
                parsed[key] = None
        return parsed

    def _merge_recovered_routing_locked(
        self, parsed: list[tuple[str, Any, str]], *, finished_file: bool = False) -> bool:
        """Apply parsed durable rows over the fallback baseline; True when it ran. *finished_file*: the
        baseline came from a sessions.json older than those rows, so a route only it has was dropped
        since, and goes unless it changed here.

        The durable row wins; over it goes only what this process set, noted as it was set (``track_changes``).
        Comparing with the baseline cannot tell: the file may be older than those rows, and a value set back to
        the file's (a ``/yolo`` on and off) looks unchanged. Lock held."""
        state = self._state
        baseline = state.routing_fallback_baseline
        if state.routing_db_loaded or baseline is None:
            return False
        retired_ids = state.retired_during_load
        current = self._routing_data_locked()
        held = state.unparsed_routes
        state.forget_finished_moves(self._routing_file.finished)
        parsed = state.follow_moves_locked(parsed, current, self._routing_entry_from_json, finished_file=finished_file)
        for key, durable_entry, entry_json in parsed:
            if key in held and (changes := self._held_changes(held[key], baseline.get(key))):
                row = json.loads(entry_json)
                if isinstance(row, dict) and row.get("session_id") == held[key]["session_id"]:
                    entry_json = json.dumps({**row, **changes})
                    durable_entry = durable_entry and self._routing_entry_from_json(key, entry_json)
            if durable_entry is None:
                if retired_ids:
                    with contextlib.suppress(ValueError):
                        raw = json.loads(entry_json)
                        if isinstance(raw, dict) and raw.get("session_id") in retired_ids:
                            continue
                if key not in self._entries and (key not in baseline or key in held):
                    self._keep_unparsed_route(key, entry_json, held=held)
                continue
            if durable_entry.session_id in retired_ids:
                continue
            live = self._entries.get(key)
            if live is not None:
                self._entries[key] = kept = reconciled_route(live, durable_entry, baseline.get(key) or {})
                if kept is not live:  # a turn may still be writing to the session that gave way
                    self.hint_session_owner(live.session_id, key)
            elif key not in baseline or key in held:
                self._entries[key] = durable_entry
                held.pop(key, None)
        state.drop_file_routes_locked(
            {key for key, _, _ in parsed}, current, self._routing_file.only_here, finished_file=finished_file)
        for entry in self._entries.values():
            entry.stop_tracking()
        self._yolo_grants.settle(self._entries, held)
        retired_ids.clear()
        state.routing_db_loaded, state.routing_fallback_baseline = True, None
        state.forget_moves_locked()
        # Snapshots numbered up to here were taken before these rows were merged in.
        state.db_replace_floor = state.routing_generation
        return True

    @staticmethod
    def _held_changes(row: dict[str, Any], loaded: Optional[dict[str, Any]]) -> dict[str, Any]:
        """What a whole-index verdict set on the held *row* since it was *loaded* (``_apply_to_held_row``)."""
        return {name: value for name, value in row.items() if loaded is not None and loaded.get(name) != value}

    @property
    def _routing_file_is_only_copy(self) -> bool:
        """A store pinned to no state.db: sessions.json takes every save, so it is never older than anything."""
        return self._pinned_db() is not _DB_UNPINNED and self._routing_persistence is None

    def _routing_scope(self) -> str:
        """Namespace for this store's gateway_routing rows: the resolved sessions_dir, so stores
        with different dirs never share entries."""
        try:
            return str(Path(self.sessions_dir).resolve())
        except Exception:
            return str(self.sessions_dir)

    @staticmethod
    def _chat_labels_meta_key(platform, scope_id, chat_id) -> str:
        return f"gateway_chat_labels:{getattr(platform, 'value', platform)}:{scope_id or ''}:{chat_id}"

    def record_chat_labels(self, source: SessionSource) -> bool:
        """Persist *source*'s ``chat_name`` / ``chat_topic`` as the chat's current labels, at the
        moment they are observed; True once written. A session origin cannot answer "what is this
        chat called now": it is written when its session is created, which can be after a newer
        observation (a delayed first turn), and a reset inherits it under a fresh ``created_at``.

        False when there is no database handle right now (open failed, backoff, JSONL fallback):
        nothing was written, so the caller must not treat these labels as recorded."""
        store = self._routing_persistence
        if store is None:
            return False
        store.state_meta.set(self._chat_labels_meta_key(source.platform, source.scope_id, source.chat_id),
                             json.dumps([source.chat_name, source.chat_topic]))
        return True

    def chat_labels(self, platform, scope_id, chat_id) -> Optional[tuple]:
        """The ``(chat_name, chat_topic)`` last recorded for a chat, or None when none was. Raises
        when the store cannot be read, including when there is no database handle right now:
        "unreadable now" is not "never labelled"."""
        store = self._routing_persistence
        if store is None:
            raise LookupError("session database unavailable")
        raw = store.state_meta.get(self._chat_labels_meta_key(platform, scope_id, chat_id))
        if not raw:
            return None
        chat_name, chat_topic = json.loads(raw)
        return chat_name, chat_topic

    def _load_routing_rows_into(self, entries: dict[str, Any], held: dict[str, Any]) -> bool:
        """Load state.db routing entries into *entries*/*held*; False when unavailable or failed."""
        store, grants = self._routing_persistence, self._yolo_grants
        if store is None:
            return False
        taken_back = False
        try:
            for key, stored in store.routing.load_routing_entries(routing_scope=self._routing_scope()).items():
                entry_json = self._state.owners_row(stored, grants)
                taken_back = taken_back or entry_json is not stored
                entry = self._routing_entry_from_json(key, entry_json)
                if entry is not None:
                    entries[key] = entry
                else:
                    self._keep_unparsed_route(key, entry_json, held=held)
            self._owe_taken_back(taken_back)
            return True
        except Exception as e:
            logger.warning("gateway.session: state.db routing load failed: %s", e, exc_info=True)
            return False

    def _owe_taken_back(self, switched_off: bool) -> None:
        """state.db's rows were read, and a ``/yolo`` ON in them *switched_off* because its record is gone: save that, or
        the record put back later brings the ON back. Not where the records could not be looked up: that is not known."""
        if switched_off and not self._yolo_grants.doubted():
            self._state.routing_db_sync_pending = True  # due at once, as in ``_follow_file_moves``

    def _keep_unparsed_route(self, key: str, entry_json: str, *, held: Optional[dict[str, Any]] = None) -> None:
        """Hold a row that fails to parse ONLY because its platform's plugin is not registered (installed
        after boot, a secondary profile's, not installed yet), so the next full save writes it back instead
        of deleting it and a later start that has the plugin loads it. A row broken any other way is not
        held: it stays skipped and a valid sessions.json copy can still replace it, but it is noted: a ``/yolo``
        off may be in it (``assume_yolo_off_locked``)."""
        with contextlib.suppress(ValueError):
            data = json.loads(entry_json)
            if isinstance(data, dict) and data.get("session_id") and _fails_only_on_platform(data):
                target = held if held is not None else self._unparsed_routes
                target[key] = data
                return
        self._state.broken_rows.add(key)

    def _promote_held_routes_locked(self) -> None:
        """Move a held row into the live index once its platform resolves (a multiplexed profile's plugin
        registers after the index loaded), so its own state (/stop's ``suspended``, ``resume_pending``) applies
        on the next lookup instead of a recovered entry replacing it; drop a held copy whose key the live
        index already owns, so a later prune or delete of that entry cannot restore it. A promoted row already
        carries every whole-index verdict given while it was held (``_update_all_entries_locked``). Lock held."""
        from gateway.config import Platform
        held = self._unparsed_routes
        for key, data in list(held.items()):
            if key not in self._entries:
                if data["origin"].get("platform") not in Platform._value2member_map_:
                    continue  # still unregistered: no registry lookup per call
                entry = self._routing_entry_from_json(key, json.dumps(data))
                if entry is None:
                    continue
                if (baseline := self._state.routing_fallback_baseline) is not None:
                    entry.track_changes(*self._held_changes(data, baseline.get(key)))
                self._entries[key] = entry
            del held[key]

    @staticmethod
    def _routing_entry_from_json(key: str, entry_json: str) -> Optional[SessionEntry]:
        """Parse one gateway_routing row; None (with a warning) when invalid."""
        from gateway.session import SessionEntry
        try:
            entry_data = json.loads(entry_json)
            if isinstance(entry_data, dict):
                return SessionEntry.from_dict(entry_data)
        except (ValueError, KeyError, TypeError) as e:
            logger.warning("Skipping invalid routing entry %r: %s", key, e)
        return None

    def _ensure_loaded_locked(self) -> None:
        """Load the routing index (lock held). state.db ``gateway_routing`` is primary;
        sessions.json is the legacy import for keys the DB lacks (persisted on the next _save)."""
        if self._loaded:
            owes_save = self._reconcile_recovered_routing_locked()
            self._promote_held_routes_locked()
            # A failed write leaves ``_routing_db_sync_pending`` set for a later call to retry.
            if owes_save:
                self._save()
            elif self._state.db_retry_due() and self._routing_persistence is not None:
                self._give_back_claimed_sessions()
                try:
                    self._save()
                except Exception as exc:
                    logger.warning("gateway.session: routing retry to state.db failed: %s", exc, exc_info=True)
            return
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        db_load_succeeded = self._load_routing_rows_into(self._entries, self._unparsed_routes)
        db_had_entries = db_load_succeeded and bool(self._entries)
        mirror_retired = self._import_legacy_sessions_json_into(
            self._entries, self._unparsed_routes, db_had_entries, db_loaded=db_load_succeeded)
        self._loaded = True
        self._valid_routing_keys = set(self._entries)
        self._routing_db_loaded = db_load_succeeded
        # Heal before the fallback baseline: a heal after it reads as a caller edit, and recovery
        # would then keep the stale mirror entry over the newer DB row.
        self._heal_missing_origins(self._entries.values())
        self._state.routing_fallback_baseline = None if db_load_succeeded else self._routing_data_locked()
        retired_keys, conflicted = self._settle_loaded_routes(self._entries, self._unparsed_routes, db_load_succeeded)
        self._track_outage_load_locked(self._entries)
        if not conflicted and (retired_keys or (mirror_retired and db_load_succeeded)):
            # Rewrite the mirror while the fences that kept those routes out still hold: a prune's
            # ages out, and the import would then restore the retired route.
            self._persist_routing_data(*self._routing_save_locked(), retired_keys=retired_keys)
        if mirror_retired and db_load_succeeded and (conflicted or not getattr(self, "_write_sessions_json", False)):
            # No full save rewrites an existing mirror here: strip the routes from it directly,
            # or every later start imports them again.
            self._strip_mirror_after_load()
        # A hard crash skips graceful shutdown and leaves sessions.json pointing at ended sessions.
        if not conflicted:
            self._prune_stale_sessions_locked()
        self._conversations_took(0)
        self._routes_saved()

    def _settle_loaded_routes(self, entries: dict[str, Any], held: dict[str, Any], db_read: bool) -> tuple[set, bool]:
        """What every load does to the index it read, *entries* and *held*, before anyone can route by it: let each
        ``/yolo`` ON of state.db stand only with its record, seed the chat model pins, then fold the legacy spellings
        the resolver already retires (Discord ``channel`` -> ``group``) into their canonical keys. The adapter-driven
        migration runs only after every platform connects (76s live on 2026-09-09) while the startup-restore gate
        releases inbound replay at 30s, so an alias still loaded then made the write guard refuse the user's own chat.
        Returns the retired alias keys, and whether two spellings of one chat are still left."""
        if db_read:
            self._owe_taken_back(self._yolo_grants.settle(entries, held))
        self._seed_chat_model_pins(entries)
        retired_keys: set = set()
        try:
            _, retired_keys = self._redirect_legacy_alias_routes(entries)
        except Exception:
            logger.warning("Legacy session alias redirect failed", exc_info=True)
        if retired_keys and db_read:
            self._owe_taken_back(self._yolo_grants.settle(entries, held))  # an OFF may be noted under the key a route just got
        conflicted = self._find_session_key_conflict(entries=entries) is not None
        if conflicted:
            logger.warning("Legacy duplicate session routes await canonical migration")
        return retired_keys | self._state.db_retirements, conflicted  # and the old keys of ``_follow_file_moves``

    def _strip_mirror_after_load(self) -> None:  # noqa: atomic-write-on-loop loop-conditional guard: runs on a worker thread whenever a loop is running
        """Best-effort :meth:`strip_retired_mirror_routes`; file I/O, so never on an event loop (the first
        load can happen inside an adapter coroutine)."""
        if self._loop_is_running():
            threading.Thread(target=self._strip_mirror_after_load, name="sessions-json-strip", daemon=True).start()
            return
        try:
            self.strip_retired_mirror_routes()
        except Exception:
            logger.warning("gateway.session: could not strip retired routes from sessions.json", exc_info=True)

    def _heal_missing_origins(self, entries) -> None:
        for entry in entries:
            if entry.origin is None:
                entry.origin = self._stored_origin(entry)

    def _stored_origin(self, entry: SessionEntry, *, slack_route: bool = False) -> Optional[SessionSource]:
        """*entry*'s messaging source rebuilt from its conversation row, if it still routes to the
        entry's key. A routing entry persisted without an origin (#146696) otherwise leaves restart
        resume, route recovery and wakes nothing to route by until the chat speaks again. Local and
        API routes are left alone: their receipts, not the row, name their owner. *slack_route*: as ``_slack_source_of_key``."""
        import sqlite3

        from gateway.session_route_recovery import _messaging_platform, _row_source
        from persistence.core.errors import STORE_FAILURES
        store = self._persistence_for_key(entry.session_key)
        try:
            row = store.sessions.get(entry.session_id) if store is not None else None
            platform = row and _messaging_platform(entry.platform.value if entry.platform else row.source)
            source = _row_source(row, platform, self._named_profile_for_key(entry.session_key)) if platform else None
            if source is None or source.platform != platform:
                return None
            same = self._generate_session_key(source) == entry.session_key
            return source if same else self._slack_source_of_key(source, entry.session_key) if slack_route else None
        except (sqlite3.Error, conversations.ConversationStoreUnavailable, *STORE_FAILURES):
            return None

    def _import_legacy_sessions_json_into(
        self, entries: dict[str, Any], held: dict[str, Any], db_had_entries: bool, *, db_loaded: bool = True,
    ) -> int:
        """Legacy import: sessions.json fills only keys *entries*/*held* lack. Returns how many mirror entries it
        skipped as retired routes. A finished file (``_finish_routing_file``) is not imported again, unless state.db
        could not be read (*db_loaded* false). A ``/yolo`` ON in the file always reads as OFF, and so does no choice (a
        ``--yolo`` launch is ON then) unless the file is the only copy: it may be older than the OFF that revoked it, which
        a state.db that is unread, new, or without the route cannot tell (so too later: ``_note_file_only_routes``)."""
        from gateway.session import SessionEntry
        sessions_file = self.sessions_dir / "sessions.json"
        retired, imported, in_db = 0, 0, {*entries, *held}
        self._note_file_only_routes((), in_db, db_read=db_loaded)  # an earlier load's, also without a file now
        if not sessions_file.exists():
            return retired
        try:
            file = self._routing_file
            file.loaded, data = read_routing_file(sessions_file)
            file.on_disk = file.loaded
            if data is None:
                return self._state.doubt_loaded(entries, held)
            self._note_file_only_routes(data, in_db, db_read=db_loaded)
            finished = self._loaded_a_finished_file()
            if db_loaded and finished:
                return retired
            self._name_file_workspaces(data, db_read=db_loaded)
            if not finished:
                self._state.note_file_moves(data, file.loaded, file.finished)
            if db_loaded:
                self._follow_file_moves(entries, held, data)
            self._state.file_offs_over_loaded(entries, held)  # state.db's rows, none if it was not read
            self._undo_file_claims(data, entries)
            for key, entry_data in data.items():
                # "_"-prefixed keys are sentinels (e.g. "_README"). A held unparsed DB row is the newer copy too.
                if key.startswith("_") or key in entries or key in held:
                    continue
                if not isinstance(entry_data, dict):  # corrupt file must not abort the whole load
                    logger.warning("Skipping invalid session entry %r: expected dict, got %s", key, type(entry_data).__name__)
                    continue
                if not self._routing_file_is_only_copy or entry_data.get("yolo_toggle") or entry_data.get("yolo"):
                    entry_data = {**entry_data, "yolo": False, "yolo_toggle": False}
                try:
                    store = self._routing_persistence
                    if store is not None and store.routing.route_retired(key, json.dumps(
                            {'session_id': entry_data['session_id']})):
                        retired += 1
                        continue
                    entry = SessionEntry.from_dict(entry_data)
                    if self._disputed_file_route(key, entry) and db_loaded:
                        continue
                    entries[key] = entry
                    imported += 1
                except (ValueError, KeyError, TypeError) as e:
                    logger.warning("Skipping invalid session entry %r: %s", key, e)
                    self._keep_unparsed_route(key, json.dumps(entry_data), held=held)
            if imported and db_had_entries:
                logger.info(
                    "gateway.session: imported %d legacy sessions.json entr%s missing from "
                    "state.db routing table", imported, "y" if imported == 1 else "ies")
        except Exception as e:
            logger.warning("gateway.session: failed to load legacy sessions.json: %s", e, exc_info=True)
        return retired

    @property
    def _routing_file(self) -> RoutingFile:
        return self._lazy("_routing_file_state", RoutingFile)

    def _finish_routing_file(self, db_saved: bool = True) -> None:
        """After a full save state.db took (*db_saved*), record there that it holds every route of sessions.json
        as the file is now. Nothing rewrites it after that, so a route dropped later (an idle prune leaves no fence
        and ends no session) stays in it, and the next start would import it back. Each version is recorded once."""
        file = self._routing_file
        store = self._routing_persistence
        if db_saved and file.on_disk not in (None, file.loaded):
            self._state.file_unread = False  # the file that could not be read is replaced, and state.db has the routes
        if (not db_saved or store is None or getattr(self, "_write_sessions_json", False)
                or (version := file.on_disk) in (None, file.finished)):
            return
        try:
            store.state_meta.set(routing_file_key(self.sessions_dir), version)
            file.finished = version  # not ``on_disk`` again: a queued write may have moved it on
        except Exception as exc:
            logger.warning("gateway.session: could not record sessions.json as finished: %s", exc, exc_info=True)

    def _loaded_a_finished_file(self) -> bool:
        """Whether the routing load read a version of sessions.json that state.db had already replaced."""
        file = self._routing_file
        store = self._routing_persistence
        if store is None or file.loaded is None:
            return False
        try:
            file.finished = store.state_meta.get(routing_file_key(self.sessions_dir))
        except Exception as exc:
            logger.warning("gateway.session: could not read whether sessions.json is finished: %s", exc, exc_info=True)
            return False
        return file.finished == file.loaded

    def _prune_stale_entries_dict(
        self, entries: dict[str, Any], held: dict[str, Any],
        *, defer_reopens: Optional[list[tuple[str, str]]] = None,
    ) -> tuple[list[str], int]:
        """Evaluate stale routing entries in *entries* against state.db; returns ``(stale_keys, recovered_keys)``."""
        if not entries:
            return [], 0
        stale_keys: list[str] = []
        recovered_keys = 0
        try:
            for key, entry in list(entries.items()):
                # Ask the store that owns the key, not the ambient handle, or a live
                # secondary-profile session gets pruned on the root copy.
                store = self._persistence_for_key(key)
                if store is None:
                    continue
                row = store.sessions.get(entry.session_id)
                if row is None:
                    if self._is_never_persisted_stub(entry):
                        logger.warning(
                            "gateway.session: pruning old inert routing entry %r -> %s; session "
                            "row was never persisted", key, entry.session_id)
                        stale_keys.append(key)
                    continue
                if row.end_reason is None:
                    continue
                verdict = self._stale_entry_verdict(key, entry, row, defer_reopens=defer_reopens)
                if verdict == "prune":
                    stale_keys.append(key)
                elif verdict is not None:
                    entries[key] = verdict
                    recovered_keys += 1
        except Exception as exc:
            logger.warning("gateway.session: stale-entry pruning skipped due to DB error: %s", exc, exc_info=True)
            return [], 0
        for key in stale_keys:
            entries.pop(key, None)
            held.pop(key, None)
        return stale_keys, recovered_keys

    def _prune_stale_sessions_locked(self) -> None:
        """Remove routing entries whose session has ended in state.db (startup, lock held). Stale ==
        ``end_reason IS NOT NULL``; rows absent from the DB are kept; a ``None`` DB handle is a
        no-op; DB errors are non-fatal."""
        loaded = dict(self._entries)
        stale_keys, recovered_keys = self._prune_stale_entries_dict(
            self._entries, self._unparsed_routes)
        if recovered_keys:
            self._track_outage_load_locked(self._entries)
            self._conversations_repointed(loaded, self._entries)
        if stale_keys or recovered_keys:
            self._save()

    def _stale_entry_verdict(self, key: str, entry, row, *, defer_reopens: Optional[list[tuple[str, str]]] = None):
        """For a routing entry whose row has ended: ``"prune"``, a replacement entry (repoint), or
        None (keep as-is)."""
        from gateway.session_lifecycle import _now
        local_target = self._local_receipt_target(entry)
        if local_target is not None:
            # The authority's receipt names the route's target (a compression child after a
            # split); its first admitted turn reopens a stamped row. A peer-row recovery here
            # adopted an empty, never-admitted replacement instead (#140642).
            if local_target == entry.session_id:
                return None
            import copy
            repointed = copy.copy(entry)
            repointed.session_id = local_target
            logger.warning(
                "gateway.session: repointing stale sessions.json entry %r from ended %s "
                "(end_reason=%r) to its local receipt target %s", key, entry.session_id,
                row.end_reason, local_target)
            return repointed
        recovered_entry = None
        from gateway.session_lifecycle import is_delegate_child_row
        if (entry.origin is not None and is_delegate_child_row(row.as_session_row())
                and not self._route_reset_reason(entry)):
            # A route a finished delegate child took over goes back to the chat it was taken from, as
            # the same entry retargeted. A failed proof read or reopen raises into the caller, which
            # keeps every route this boot.
            owner = self._poisoned_route_owner(key, entry.session_id)
            if owner is not None:
                if defer_reopens is not None:
                    defer_reopens.append((key, owner))
                else:
                    self._persistence_for_key(key).sessions.reopen(owner)
                restored = self._owner_route_entry(entry, owner)
                logger.warning("gateway.session: route %r was taken over by delegate session %s; handed "
                               "back to its chat session %s", key, entry.session_id, owner)
                return restored
        if entry.origin is not None:
            try:
                recovered_entry = self._recover_session_from_db(
                    session_key=key, source=entry.origin, now=_now(), raise_on_lookup_error=True)
            except Exception as exc:
                # Indeterminate: keep the only routing handle.
                logger.debug(
                    "gateway.session: recovery lookup failed for stale sessions.json entry %r -> "
                    "%s: %s", key, entry.session_id, exc)
                return None
        # Compression-ended parent with a newer live child for the same peer: repoint instead of
        # dropping, or queued/resume-pending work vanishes until the next message.
        if recovered_entry is not None and recovered_entry.session_id != entry.session_id:
            logger.warning(
                "gateway.session: repointing stale sessions.json entry %r from ended %s "
                "(end_reason=%r) to recovered %s", key, entry.session_id, row.end_reason,
                recovered_entry.session_id)
            if entry.prompt_pin and (
                self._compression_tip_for_session_id(entry.session_id, session_key=key) == recovered_entry.session_id
            ):
                # The compression child continues this conversation: its internal turns keep the
                # pinned system bytes (the rebuilt entry is minimal and would drop them).
                recovered_entry.prompt_pin = entry.prompt_pin
            return recovered_entry
        # Same-id recovery == successful resume (#95957): keep the ORIGINAL entry object (the recovered
        # one is rebuilt minimal and would drop counters, model_override, resume markers, metadata).
        if recovered_entry is not None:
            logger.info(
                "gateway.session: reopened ended session %s for sessions.json entry %r "
                "(end_reason=%r); keeping route", entry.session_id, key, row.end_reason)
            return None
        logger.warning(
            "gateway.session: pruning stale sessions.json entry %r -> %s (end_reason=%r); left by "
            "a crashed gateway", key, entry.session_id, row.end_reason)
        return "prune"

    def _save(self) -> None:
        """Persist the routing index while the caller holds ``_lock``."""
        self._persist_routing_data(*self._snapshot_routing_locked())

    def _reconcile_recovered_routing_locked(self) -> bool:
        """Merge authoritative rows after a fallback-only startup load. True when a full save is owed
        (``_owes_save_after_merge_locked``)."""
        if not self._state.awaits_db_reconcile:
            return False
        store = self._routing_persistence
        if store is None:
            return False
        try:
            durable = store.routing.load_routing_entries(routing_scope=self._routing_scope())
        except Exception as exc:  # health: allow BLE001 -- say_unread logs it; the cold load logged the traceback
            self._state.say_unread(exc)
            return False
        self._note_file_only_routes((), durable)
        parsed = self._parsed_durable_routes(durable)
        if not self._merge_recovered_routing_locked(parsed, finished_file=self._loaded_a_finished_file()):
            return False
        self._give_back_claimed_sessions()
        self._heal_missing_origins(self._entries.values())
        return self._owes_save_after_merge_locked(self._parsed_routing_rows(durable))

    def _owes_save_after_merge_locked(self, durable_rows: dict[str, Any]) -> bool:
        """Whether a merge of *durable_rows* leaves state.db owing a full save: the index differs from them, or
        sessions.json was written since the load, and only a save records that version as finished. Lock held."""
        file = self._routing_file
        return self._state.file_unread or file.on_disk != file.loaded or self._routing_data_locked() != durable_rows

    def _snapshot_routing_locked(self) -> tuple[dict[str, Any], int]:
        """Capture immutable routing data and a monotonic generation."""
        self._reconcile_recovered_routing_locked()
        return self._routing_save_locked()

    def _routing_save_locked(self, *replaced: str) -> tuple[dict[str, Any], int]:
        """Snapshot for ``_persist_routing_data`` once ``_lock`` is released, numbered after every earlier
        write. Refuses (``SessionKeyConflict``) an index that spells one chat two ways. Each *replaced*
        key's revision moves on, superseding a ``_save_entry`` still running for its old route. Never reads state.db (``_snapshot_routing_locked`` may). Lock held."""
        self._assert_unique_session_routes()
        for key in replaced:
            self._state.bump_key_revision_locked(key)
        generation = self._state.next_full_snapshot_generation_locked()
        self._conversations_took(generation)
        return self._routing_data_locked(), generation

    def _retired_routes_save_locked(self, retired_keys: set) -> tuple[dict[str, Any], int]:
        """The save of a fold just applied to the live index: drops what is still kept under the retired
        keys (a held row, the fence of an earlier write), so no later write brings an alias back. Lock
        held; persist it, with ``retired_keys``, after releasing the lock."""
        self._state.drop_routes_locked([key for key in retired_keys if key not in self._entries])
        return self._routing_save_locked(*(key for key in retired_keys if key in self._entries))

    def _routing_data_locked(self) -> dict[str, Any]:
        """Every row a full write persists: held unparsed rows, then live entries (a live entry under the
        same key wins). Lock held."""
        return {**self._unparsed_routes, **{key: entry.to_dict() for key, entry in self._entries.items()}}

    def _persist_routing_data(
        self, data: dict[str, Any], generation: int, *, require_primary: bool = False, retired_keys=(),
    ) -> bool:
        """Serialize all whole-index writers through one durable write lock. False when state.db
        was due this snapshot (and every route fenced while it ran) and did not take all of it: the
        store then owes a retry (``_routing_db_sync_pending``), which ``_ensure_loaded`` runs.
        ``require_primary``: a caller that demands a durable state.db commit (clearing a /model
        override) sees the failure instead of a silent JSON-only fallback that reverses after a
        restart. ``retired_keys``: alias keys the routing-identity guard must accept as retired."""
        from agent.interrupt_compat import _accepts_keyword
        from gateway.routing_identity import SessionKeyConflict
        with self._state.save_lock:
            state = self._state
            if generation <= state.persisted_routing_generation:
                return True  # a newer save landed: its outcome owns the retry flag
            retired_keys = state.db_retirements.union(retired_keys)
            # Fold in fast upserts and externally committed routes numbered above this snapshot:
            # they were serialized after us and a delayed full rewrite must not regress them.
            fast_persisted = state.fast_persisted_entries
            newer: dict[str, tuple[int, str]] = {}
            for source in (fast_persisted, state.key_persistence_fences):
                for key, (revision, entry_json) in list(source.items()):
                    if revision > generation and revision > newer.get(key, (0, ""))[0]:
                        newer[key] = (revision, entry_json)
            for key, (_, entry_json) in newer.items():
                data[key] = json.loads(entry_json)
            applied = {key: revision for key, (revision, _) in newer.items()}
            db_saved = False
            db_due = state.db_index_replace_allowed(generation)
            store = self._routing_persistence if db_due else None
            if store is not None:
                try:
                    replacer = store.routing.replace_routing_entries
                    kwargs: dict[str, Any] = {"routing_scope": self._routing_scope()}
                    if retired_keys and _accepts_keyword(replacer, "retired_keys"):
                        kwargs["retired_keys"] = retired_keys
                    retired = self._write_routes(store, data, lambda **more: replacer(
                        {k: json.dumps(v) for k, v in data.items()}, **kwargs, **more))
                    db_saved = True
                    state.moves_saved(generation)
                    state.db_retirements.difference_update(retired_keys)
                    # A retired route the save skipped stays out of the mirror too: its fence may
                    # age out (a prune's), and the next start's legacy import would restore it.
                    if retired:
                        data = {k: v for k, v in data.items() if k not in retired}
                except SessionKeyConflict as exc:
                    self._reject_session_key_conflict(exc)
                except Exception as exc:
                    logger.warning("gateway.session: state.db routing save failed: %s", exc)
                    if require_primary:
                        raise
            db_failed = db_due and not db_saved
            mirrored: dict[str, int] = {}
            mirror_written = False
            replaces_mirror = state.replaces_file(retired_keys, self.sessions_dir / "sessions.json")
            while True:
                write_mirror = getattr(self, "_write_sessions_json", False) or not db_saved or replaces_mirror
                # A route published while the replace or the mirror write ran is newer than both:
                # write it back over them, as ``_save_entry`` does after its UPSERT.
                late = {key: fence for key, fence in list(state.key_persistence_fences.items())
                        if fence[0] > max(applied.get(key, generation), mirrored.get(key, generation))}
                if not late and (mirror_written or not write_mirror):
                    break
                for key, (revision, entry_json) in late.items():
                    if db_saved and store is not None:
                        try:
                            entry_json = self._upsert_route(store, key, entry_json)
                            fast_persisted[key] = (revision, entry_json)
                            applied[key] = revision
                        except Exception as exc:
                            # state.db lacks this route: its fence stays for the next save, the
                            # mirror carries it meanwhile, and the store owes state.db a retry.
                            logger.warning("gateway.session: routing write-back of %r failed: %s", key, exc, exc_info=True)
                            db_saved, db_failed, mirror_written = False, True, False
                    data[key] = json.loads(entry_json)
                    mirrored[key] = revision
                    mirror_written = False  # the mirror already written lacks this route: rewrite it
                if write_mirror and not mirror_written:
                    if db_failed:
                        state.mark_db_sync(failed=True, retired_keys=retired_keys - data.keys())  # before a mirror failure can raise
                    self._write_routing_mirror(data, db_saved, retired_keys=retired_keys)
                    mirror_written = True
            if db_due:
                state.mark_db_sync(failed=db_failed, retired_keys=retired_keys - data.keys())
            self._finish_routing_file(db_saved)
            state.persisted_routing_generation = generation
            self._valid_routing_keys = set(data)
            # This rewrite supersedes fast records at or below its generation; newer ones stay for
            # the next delayed full writer.
            for key in [k for k, (rev, _) in fast_persisted.items() if rev <= generation]:
                del fast_persisted[key]
            self._routes_saved()
            return not db_failed

    def _write_routing_mirror(
        self, data: dict[str, Any], db_saved: bool, *, retired_keys=(),
    ) -> None:
        """Write the sessions.json mirror of a full save (on a loop thread, off it once state.db
        has the save); a failure raises only when state.db was not written, and then the file says so (``readme``)."""
        from gateway.routing_identity import SessionKeyConflict
        if not db_saved:
            data = {**self._state.readme(_SESSIONS_JSON_README), **data}
        try:
            self._dispatch_sessions_json_save(
                dict(data), retired_keys=retired_keys, must_be_synchronous=not db_saved)
        except SessionKeyConflict as exc:
            self._reject_session_key_conflict(exc)
        except Exception as exc:
            if not db_saved:
                raise
            # state.db is authoritative: a failed legacy mirror must not report the
            # already-committed primary write as failed.
            logger.warning(
                "gateway.session: sessions.json mirror save failed after state.db commit: "
                "%s", exc)

    def _dispatch_sessions_json_save(  # noqa: atomic-write-on-loop loop-conditional guard: writes on its own thread whenever a loop is running
        self, data: dict[str, Any], *, retired_keys=(), must_be_synchronous: bool = False,
    ) -> None:
        """Write sessions.json, off the loop thread when there is one: on 2026-09-20 its rename held the
        gateway's loop for 30 s. The caller holds ``save_lock`` and not ``_lock``.

        ``must_be_synchronous``: state.db did not commit, so the file is the primary copy. It is written
        here even on a loop thread, and its failure reaches the caller.

        Every routing write of every chat needs ``save_lock``, so a save state.db has taken never waits for
        a file write in progress: it is queued behind it. Only a primary write waits, for
        ``_PRIMARY_MIRROR_WAIT_S`` at most, and then fails. Saves come here in order, so each one replaces
        a queued one and takes over its retired keys.
        """
        from agent.memory_provider import spawn_context_thread
        write_lock, queued = self._state.mirror_write_lock, self._routing_file.queued
        with contextlib.suppress(IndexError):
            retired_keys = queued[-1][1].union(retired_keys)
        if must_be_synchronous or not self._loop_is_running():
            if write_lock.acquire(timeout=_PRIMARY_MIRROR_WAIT_S if must_be_synchronous else 0):
                try:
                    self._write_routing_file(data, retired_keys)
                    queued.clear()
                finally:
                    write_lock.release()
                return
            if must_be_synchronous:
                raise OSError("sessions.json: an earlier write has not finished")
        queued.append((data, frozenset(retired_keys)))
        # One short-lived thread per queued save: the first to get the lock writes the newest, the rest find nothing.
        spawn_context_thread(self.drain_sessions_json_writes, name="sessions-json-writer",
                             kwargs={"timeout": -1}).start()

    def drain_sessions_json_writes(self, timeout: float = 10.0) -> bool:
        """Write the queued sessions.json save, if any, after the write in progress. False when that one
        did not finish within *timeout* seconds (-1: no limit)."""
        from gateway.routing_identity import SessionKeyConflict
        write_lock = self._state.mirror_write_lock
        if not write_lock.acquire(timeout=timeout):
            return False
        try:
            self._write_routing_file(*self._routing_file.queued.pop())
            self._finish_routing_file()
        except IndexError:
            pass  # nothing queued
        except SessionKeyConflict as exc:
            with contextlib.suppress(SessionKeyConflict):
                self._reject_session_key_conflict(exc)
        except Exception as exc:  # only a save state.db has taken is ever queued
            logger.warning("gateway.session: queued sessions.json save failed after state.db commit: %s",
                           exc, exc_info=True)
        finally:
            write_lock.release()
        return True

    def _write_routing_file(self, data: dict[str, Any], retired_keys) -> None:
        """``_save_sessions_json``, noting the version it leaves on disk. ``mirror_write_lock`` held."""
        self._routing_file.on_disk = None
        self._routing_file.on_disk = self._save_sessions_json(
            data, **({"retired_keys": tuple(retired_keys)} if retired_keys else {}))

    def _save_sessions_json(self, data: dict[str, Any], *, retired_keys=()) -> str:
        """Write the legacy sessions.json mirror of the routing index (atomic + fsync), guarded
        by a cross-process lock and the routing-identity uniqueness check before replace. *retired_keys*
        stay excused until a write lands: after a failed one the file still names them. Returns the version written."""
        from gateway.status import _try_acquire_file_lock, _release_file_lock
        from gateway.routing_identity import assert_unique_routing_entries

        owed = self._state.mirror_retirements
        owed.update(retired_keys)
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        with (self.sessions_dir / ".sessions.lock").open("a+b") as lock:
            if not _try_acquire_file_lock(lock):
                raise OSError("Session routing file is locked by another writer")
            try:
                path = self.sessions_dir / "sessions.json"
                existing = read_routing_file(path)[1] or {}  # one that cannot be read is replaced
                assert_unique_routing_entries(data, existing, retired_keys=owed)
                version = write_routing_file(path, {README: _SESSIONS_JSON_README, **data})
                owed.clear()
                return version
            finally:
                _release_file_lock(lock)

    def _save_index(self, *, retired_keys=()) -> None:
        """Full save by a caller that does NOT hold ``_lock``. A recovered state.db is reconciled first, off
        ``_lock``, so the full write keeps its DB-only routes."""
        self._ensure_loaded()
        with self._lock:
            save = self._routing_save_locked()
        self._persist_routing_data(*save, retired_keys=retired_keys)

    def _save_entries(self) -> None:
        """Snapshot latest state under ``_lock`` and persist after releasing it."""
        with self._lock:
            data, generation = self._snapshot_routing_locked()
        self._persist_routing_data(data, generation)

    def _save_entry(
        self, session_key: str, *, entry_data: Optional[dict[str, Any]] = None,
        lock_held: bool = False, revision: Optional[int] = None,
        timings: Optional[dict[str, float]] = None) -> bool:
        """Persist ONE routing entry via UPSERT, the per-turn fast path (structural transitions use the
        full rewrite). Skipped under ``_save_lock`` if a full snapshot or a newer fast save of this key
        already persisted; no DB or a failed upsert falls back to the full rewrite. ``entry_data``
        persists a candidate BEFORE it is published (failure-atomic transitions). ``timings`` receives
        ``save_lock_s`` / ``upsert_s`` / ``fallback_s`` (see ``mark_user_stopped``)."""
        from agent.interrupt_compat import _accepts_keyword
        from gateway.routing_identity import SessionKeyConflict
        guard = contextlib.nullcontext() if lock_held else self._lock
        if revision is not None and entry_data is not None:
            entry_json = json.dumps(dict(entry_data))
        else:
            with guard:
                entry = self._entries.get(session_key)
                if entry is None:
                    return False
                self._assert_unique_session_routes()
                serialized = dict(entry_data) if entry_data is not None else entry.to_dict()
                # The O(n) full snapshot is deferred to the fallback branch.
                entry_json, revision = json.dumps(serialized), self._state.bump_key_revision_locked(session_key)
                self._conversations_took(revision, session_key)
        state = self._state
        # While the index is unread this entry may be the old file's: written now, it would replace the row that
        # ``SessionEntry.reconciled`` is to start from. The full save below keeps it in sessions.json.
        store = None if state.awaits_db_reconcile else self._routing_persistence
        if store is not None:
            with guard:
                if state.key_revisions.get(session_key) != revision:
                    return False  # superseded (a newer write or published route) or dropped
            fences = state.key_persistence_fences
            try:
                asked = time.monotonic()
                with state.save_lock:
                    if timings is not None:
                        timings["save_lock_s"] = time.monotonic() - asked
                    if state.persisted_routing_generation >= revision:
                        return False
                    fast_persisted = state.fast_persisted_entries
                    persisted = fast_persisted.get(session_key)
                    if persisted is not None and persisted[0] >= revision:
                        return False
                    fence = fences.get(session_key)
                    if fence is not None and fence[0] > revision:
                        return False
                    kwargs: dict[str, Any] = {}
                    if timings is not None and _accepts_keyword(store.routing.upsert_routing_entry, "timings"):
                        kwargs["timings"] = timings
                    started = time.monotonic()
                    try:
                        entry_json = self._upsert_route(store, session_key, entry_json, **kwargs)
                    finally:
                        if timings is not None:
                            timings["upsert_s"] = time.monotonic() - started
                    self._lazy("_valid_routing_keys", set).add(session_key)
                    fast_persisted[session_key] = (revision, entry_json)
                    written_rev = revision
                    repaired = False
                    while True:
                        fence = fences.get(session_key)
                        if fence is None or fence[0] <= written_rev:
                            break
                        fast_persisted[session_key] = (fence[0], self._upsert_route(store, session_key, fence[1]))
                        written_rev = fence[0]
                        repaired = True
                    self._routes_saved()
                    if repaired:
                        return False
                return True
            except SessionKeyConflict as exc:
                self._reject_session_key_conflict(exc)
            except Exception as exc:
                logger.warning(
                    "gateway.session: single-entry routing save failed for %r (%s); falling back "
                    "to full index rewrite", session_key, exc)
        started = time.monotonic()
        try:
            if entry_data is not None:
                # Full-snapshot fallback carrying the candidate transition (fenced by per-key revision).
                with guard:
                    if state.key_revisions.get(session_key, revision) != revision:
                        return False
                    fallback_data = self._routing_data_locked()
                    state.last_full_snapshot_generation = max(state.last_full_snapshot_generation, revision)
                fallback_data[session_key] = dict(entry_data)
                self._persist_routing_data(fallback_data, revision)
            elif lock_held:  # ``_save_entries`` takes ``_lock`` again: a /stop would wait on itself
                self._persist_routing_data(*self._snapshot_routing_locked())
            else:
                self._save_entries()
        finally:
            if timings is not None:
                timings["fallback_s"] = time.monotonic() - started
        return True

    def _save_entry_durably(self, session_key: str, *, timings: Optional[dict[str, float]] = None) -> None:
        """``_save_entry`` that returns only once a row serialized at or after this call is on disk.
        ``_save_entry`` gives way to a newer write of the key that may still be in flight, which is not
        enough for a caller that acknowledges the change (``/stop``)."""
        while not self._save_entry(session_key, timings=timings):
            with self._lock:
                if session_key not in self._entries:
                    return

    def _publish_route_locked(self, entry: SessionEntry, entry_json: str) -> int:
        """Publish *entry* and fence its key at a new revision. Lock held; takes no other lock, so the owner
        event loop may call it. An older candidate skips its UPSERT (or writes this row back) and a delayed
        full save folds this row in."""
        self._entries[entry.session_key] = entry
        revision = self._state.fence_route_locked(entry.session_key, entry_json)
        self._conversations_took(revision, entry.session_key)
        self._routes_saved()
        return revision

    def publish_external_route(self, entry: SessionEntry) -> None:
        """Publish an independently committed route (reset/compress) into memory. Takes only ``_lock``,
        never a key write stripe or ``_save_lock``, so it does not wait on a worker's SQLite or file I/O.
        It does not write the row itself (its commit did): a candidate save still running for the old
        route restores the committed row from the fence on its worker thread (``_save_entry``)."""
        entry_json = json.dumps(entry.to_dict())
        with self._lock:
            self._publish_route_locked(entry, entry_json)

    def _persist_entry_candidate(self, session_key: str, prepare_locked, publish_locked) -> bool:
        """Shared durable-before-publish protocol for per-entry candidate writes (turn markers,
        prompt pins) without holding ``_lock`` across SQLite I/O.

        ``prepare_locked(entry)`` runs under ``_lock`` and returns:
        - ``("abort", None, None)`` -> return False without writing (if a prior iteration already
          committed an unpublished candidate before a retry, reconcile SQLite to the current live
          entry first so disk never retains an orphaned candidate)
        - ``("noop", None, None)`` -> already matches; return True without writing
        - ``("write", candidate_dict, token_state)`` -> persist candidate off-lock, then call
          ``publish_locked(current_entry, token_state)`` under ``_lock`` if the entry is unchanged.
        """
        with self._state.key_write_lock(session_key):
            self._ensure_loaded()
            wrote_candidate = False
            while True:
                with self._lock:
                    entry = self._entries.get(session_key)
                    if entry is None:
                        return False
                    action, candidate, state = prepare_locked(entry)
                    if action == "abort":
                        if not wrote_candidate:
                            return False
                        action, candidate, state = "reconcile", entry.to_dict(), None
                    elif action == "noop":
                        return True
                    observed = entry
                    self._assert_unique_session_routes()
                    revision = self._state.bump_key_revision_locked(session_key)
                saved = self._save_entry(session_key, entry_data=candidate, revision=revision)
                if saved:
                    wrote_candidate = action == "write"
                with self._lock:
                    current = self._entries.get(session_key)
                    if current is not observed:
                        return False
                    index = self._state
                    if (
                        saved is False
                        or index.key_revisions.get(session_key) != revision
                        or index.last_full_snapshot_generation > revision
                        or index.persisted_routing_generation > revision
                    ):
                        # A concurrent write on THIS key, or a whole-index snapshot taken since the
                        # revision (it may lack the candidate and land after it): retry above it.
                        continue
                    if action == "reconcile":
                        return False
                    if publish_locked(current, state):
                        return True
                    if not wrote_candidate:
                        return False
                    # publish_locked rejected a candidate already committed to SQLite (e.g.
                    # in-place session_id rotation before its own save): loop back to
                    # prepare_locked with wrote_candidate=True so partial CAS (e.g. clearing a
                    # still-owned token while keeping rotated resume_pending) re-evaluates, or
                    # an abort reconciles SQLite to the live entry before returning False.
                    continue
