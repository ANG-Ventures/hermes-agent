"""Deferred (never dropped) kanban wakes for human-owned cards (t_b7b31563).

Ace 2026-10-12 06:25, amending t_74bf5296: "a downgraded wake must be
DEFERRED, never dropped". Incident 05:38 PT the same day: the notifier logged
``wake for t_ac5f359a on discord/… sent as notify (host load 184)`` for a
``review_requested`` handoff to ``human:apollo``. The passive line posted, no
agent turn ran, and the chain sat 25 minutes until Ace spoke.

Mechanism: when the contention gate downgrades a wake, the notifier writes a
PENDING row here instead of forgetting it (:func:`park`; every kind and owner
since t_3df05052, before that only the :data:`DEFER_KINDS` of a card whose
reviewer/owner is a human session, ``human:<name>``). Every notifier poll :func:`tick`
re-evaluates the rows and fires the wake when the gate clears (the same
``WakeGate.downgrade_reason`` read as at the downgrade) OR when the row is
older than ``kanban.wake_defer_ceiling_s`` (default 1200 s), whichever comes
first. The fired wake carries the ORIGINAL synthetic handoff text (#70752
contract) plus one line ``(deferred Nm under <reason>)``.

Dedup: a row whose card is now done/archived, or whose owner acted on the card
after the deferred cursor, is dropped with a log line: the wake already happened
in effect. "Owner acted" needs an event written from a HUMAN session, proven by the
session's chat source in the owner profile's state.db (see
:func:`_human_session`): a worker running under the owner's profile (any
board), a delegate child, a cron, or a session-less script is not the owner
taking a turn (Prism 1a09cf36846b, 7d9c8fa1f2ee, cb8149c5fbc5). A
delivery failure keeps the row for the next poll.

With ``records.owed_wakes`` *on* the owner side may send the wake of a card no
human owns first (``owner_may_claim``): it takes the receipt, and the row here
ends. Each event gets a ``deferred`` row in the release log with the reason, and
one for its end.

State: ``<HERMES_HOME>/gateway/kanban_pending_wakes.json`` (the same durable
gateway state dir as the owner-wake ledger; fsync + rename), so a restart
between the downgrade and the fire still fires. :func:`record` raises when the
row cannot be made durable, so the notifier rewinds its claim instead of
advancing the cursor past a wake that lives only in memory (Prism ac41fdbadf47).

A row deferred under a ``HERMES_KANBAN_DB`` pin keeps that file as ``db_pin`` and is imported on no other file. When the
pin is not back after :data:`PIN_NOTICE_S`, its chat gets one plain line that says so (:func:`_tell_pin_left`).

Log lines (grep ``kanban wake deferred``):

* ``kanban wake deferred for <task> on <platform>/<chat>: <reason> (cursor N); fires when the gate clears or after <ceiling>s``
* ``kanban wake deferred-fire for <task> on <platform>/<chat> after <N>m: gate cleared (was: <reason>)``
* ``kanban wake deferred-fire for <task> on <platform>/<chat> after <N>m: ceiling <S>s reached (still: <reason>)``
* ``kanban wake deferred dropped for <task> on <platform>/<chat>: <why>``
* ``kanban wake deferred-fire failed for <task> …; kept for retry``
* ``kanban wake: <N> wake(s) held, the routing index in <state.db> cannot be read …`` (once, then every 5 min; the same
  for the conversation store)
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import sqlite3
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from gateway import kanban_notify_suppress as _ns
from gateway import kanban_wake_freshness as _fresh
from gateway.inbound_record import off_loop
from gateway.kanban_home_link import CHATS, ROUTES, held_unread, held_wakes, wake_mode
from gateway.wake import StoredRouteUnread
from hermes_cli.kanban_identity import actor_evaluation
from hermes_cli.kanban_db import HUMAN_REVIEWER_SENTINEL, SUBAGENT_AUTHOR_MARKER, KanbanPinDivergenceError, claim_pin
from hermes_cli.kanban_wakes import legacy_key

logger = logging.getLogger(__name__)

STATE_FILENAME = "kanban_pending_wakes.json"
DEFAULT_CEILING_S = 1200
PIN_NOTICE_S = 24 * 3600        # from first_seen
PIN_NOTICE_RETRY_S = 600        # after a notice that could not be sent
# ``triage`` = block_loop_detected (the notifier's "routed to TRIAGE" line);
# ``needs_input`` arrives as a ``blocked`` event with payload kind needs_input.
DEFER_KINDS = frozenset({"review_requested", "blocked", "block_loop_detected"})
_STATE_LOCK = threading.Lock()


def state_path() -> Path:
    from hermes_constants import get_hermes_home

    return get_hermes_home() / "gateway" / STATE_FILENAME


def ceiling_seconds() -> int:
    """``kanban.wake_defer_ceiling_s`` (default 1200); a bad value keeps the default."""
    try:
        from hermes_cli.config import load_config_readonly

        kcfg = (load_config_readonly() or {}).get("kanban") or {}
        raw = kcfg.get("wake_defer_ceiling_s", DEFAULT_CEILING_S) if isinstance(kcfg, dict) else DEFAULT_CEILING_S
        value = int(raw)
    except Exception:
        return DEFAULT_CEILING_S
    return value if value >= 1 else DEFAULT_CEILING_S


def _is_human(value: Any) -> bool:
    from hermes_cli.kanban_db import is_human_reviewer

    return is_human_reviewer(value)


def human_owner(task: Any, events: Iterable[Any]) -> Optional[str]:
    """The human owner label (``human:apollo``) when the card's assignee or any
    claimed event's reviewer is a human session, else None."""
    assignee = getattr(task, "assignee", None) if task is not None else None
    if _is_human(assignee):
        return str(assignee).strip()
    for ev in events:
        payload = getattr(ev, "payload", None) or {}
        reviewer = payload.get("reviewer") if isinstance(payload, dict) else None
        if _is_human(reviewer):
            return str(reviewer).strip()
    return None


def deferrable(kinds: Iterable[str]) -> bool:
    return any(k in DEFER_KINDS for k in kinds)


def row_key(board: Optional[str], sub: dict, db_pin: Optional[str] = None) -> str:
    """``db_pin``: the same board name under two pins is two files, so two wakes."""
    return "|".join((
        str(board or ""), str(sub.get("task_id") or ""), str(sub.get("platform") or ""),
        str(sub.get("chat_id") or ""), str(sub.get("thread_id") or ""), *([db_pin] if db_pin else ()),
    ))


def deferred_line(first_seen: float, reason: str, now: Optional[float] = None) -> str:
    now = time.time() if now is None else now
    minutes = max(0, int((now - float(first_seen)) // 60))
    return f"(deferred {minutes}m under {reason})"


def _has_own_route(row: dict) -> bool:
    """Part of the payload did not go by the stored chat: the subscription's address is a route for it."""
    return bool(row.get("has_legacy_wake")) or "legacy_session_key" in row


class PendingWakes:
    """Pending-wake rows persisted as JSON (fsync + rename), keyed by :func:`row_key`."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.rows: dict[str, dict] = {}
        # True while the in-memory rows differ from disk after a failed write;
        # :func:`tick` retries the write every poll until it lands.
        self.import_lock = threading.Lock()
        self.prepared = False
        # Rows without a receipt yet, because their board or the conversation store could not be read: they wait.
        self.unimported: set[str] = set()
        self.unlisted: set[str] = set()     # those of them that wait for the conversation store
        self.pin_notice_after: dict[str, float] = {}    # when a notice that could not be sent is tried again
        self.ended = 0      # wakes whose board was archived or deleted
        self.unsaved = False
        # gateway/kanban_wake_window.py: the wakes that wait there (in this file too), when each chat last got one,
        # the sends under way and the task that watches.
        self.window: list[dict] = []
        self.window_sent: dict[str, float] = {}
        self.window_sends: dict[str, Any] = {}
        self.window_watch: Any = None
        self.write_lock = threading.Lock()
        # Why the file could not be read, "" once it was. Until then its wakes are unknown: nothing is added and
        # nothing is written over them (Prism c0abbb1fb456). ``_state`` tries again each time it is asked.
        self.unread = "not read yet"
        self.load()

    def load(self) -> None:
        try:
            raw = self._read()
        except OSError as exc:
            if self.unread != str(exc):     # once, not at every try
                logger.warning("kanban wake deferred: cannot read state %s: %s; retrying", self.path, exc)
            self.unread = str(exc) or repr(exc)
            return
        rows, window = raw.get("pending"), raw.get("window")
        if isinstance(rows, dict):
            self.rows = {str(k): v for k, v in rows.items() if isinstance(v, dict)}
            for key, row in list(self.rows.items()):    # a file from before the pin was part of the key
                pinned = row_key(row.get("board"), row.get("sub") or {}, row.get("db_pin"))
                if row.get("db_pin") and pinned not in self.rows:
                    self.rows[pinned] = self.rows.pop(key)
        self.window = [r for r in window if isinstance(r, dict)] if isinstance(window, list) else []
        self.unread = ""

    def _read(self) -> dict:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict):
                return raw
        except FileNotFoundError:
            return {}
        except ValueError:
            pass
        # No later read can help a damaged file. It is kept beside the new one, and beside an earlier damaged one.
        aside = self.path.with_name(f"{self.path.name}.damaged-{time.time_ns()}")
        os.replace(self.path, aside)
        logger.error("kanban wake deferred: state %s is damaged; kept as %s", self.path, aside.name)
        return {}

    def ready(self, on: bool, known: bool) -> list[tuple[str, dict]]:
        """``known`` False: the board's home has not said its mode, and every wake waits. The mode says what may end a
        recorded wake, and whether another one is imported before it is sent."""
        return [(k, row) for k, row in self.rows.items() if known and not (on and k in self.unimported)]

    def write(self) -> None:
        """Blocking (fsync + rename): call via ``asyncio.to_thread`` from the loop.

        Raises ``OSError`` when the state is not durable: callers must not
        acknowledge (advance a cursor past) an event whose wake is only in memory.
        """
        with self.write_lock:   # the window's wakes come from other tasks: the last write holds the latest state
            self._write()

    def _write(self) -> None:
        if self.unread:
            raise OSError(f"{self.path} is not read yet: {self.unread}")
        data = json.dumps({"pending": self.rows, **({"window": self.window} if self.window else {})})
        tmp = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".pending-wakes-", dir=str(self.path.parent))
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
        except OSError as exc:
            self.unsaved = True
            if tmp is not None:
                with contextlib.suppress(OSError):
                    os.unlink(tmp)
            logger.warning("kanban wake deferred: cannot persist state %s: %s", self.path, exc)
            raise
        self.unsaved = False

    def add(self, *, board: Optional[str], sub: dict, sub_profile: Optional[str], cursor: int,
            kinds: Iterable[str], text: str, reason: str, owner: str, home_sid: Optional[str],
            session_key: str, event_ts: Any, now: Optional[float] = None, wake_refs=None, events: Iterable = (),
            owner_may_claim: bool = False, red_keys: Iterable[str] = ()) -> dict:
        from hermes_cli.kanban_coordinator import away

        now = time.time() if now is None else now
        # A board on another computer: this one's path means nothing to the home that reads the row.
        pin = claim_pin() if away() is None else ""
        key = row_key(board, sub, pin)
        existing = self.rows.get(key)
        row = {
            "board": board or "",
            "task_id": sub["task_id"],
            "platform": sub["platform"],
            "chat_id": sub["chat_id"],
            "thread_id": sub.get("thread_id") or "",
            "sub": {k: sub.get(k) for k in (
                "task_id", "platform", "chat_id", "thread_id", "chat_type", "user_id",
                "user_id_alt", "scope_id", "notifier_profile", "delivery_metadata", "delivery_mode",
            )},
            "sub_profile": sub_profile or "",
            # Owner events (comments included: each writes a ``commented``
            # event) after this id count as "acted".
            "cursor": int(cursor),
            "kinds": sorted(set(kinds)),
            "text": text,
            "reason": reason,
            "owner": owner,
            "home_sid": home_sid or "",
            "session_key": session_key or "",
            "event_ts": event_ts,
            # A re-downgrade of a later event on the same sub keeps the first
            # clock: the owner has been waiting since then.
            "first_seen": float(existing["first_seen"]) if existing else now,
        }
        row.update({k: v for k, v in (
            ("events", [list(e) for e in events]),      # [id, kind]: a release row each
            ("owner_may_claim", owner_may_claim),       # kanban_wakes._save_pending
            ("red_keys", list(red_keys))) if v})
        if pin:
            row["db_pin"] = pin
        if existing and existing.get("pin_told"):
            row["pin_told"] = True
        if existing and (existing.get("has_legacy_wake") or bool(existing.get("wake_refs")) != bool(wake_refs)):
            # A mixed batch owes a turn independently of the recorded generations.
            row["has_legacy_wake"] = True
        if existing and existing.get("wake_refs") and not wake_refs:
            # A switch rollback must not orphan the recorded part of this batch.
            row["wake_refs"] = existing["wake_refs"]
            row["sub"]["conversation_id"] = existing["sub"]["conversation_id"]
            if "_wake_key" in existing["sub"]:
                row["session_key"] = row["sub"]["_wake_key"] = existing["sub"]["_wake_key"]
        if wake_refs:
            row["sub"]["conversation_id"] = sub["conversation_id"]
            if "_wake_key" in sub:
                row["sub"]["_wake_key"] = session_key
            row["wake_refs"] = (existing or {}).get("wake_refs", []) + wake_refs
            if owner_may_claim:     # an older receipt would send this text again after the owner side sent it
                ids = {ref[0] for ref in wake_refs}     # one of the same event, added again after a restart, is no older
                row["replaced_refs"] = [ref for ref in (existing or {}).get("wake_refs", ()) if ref[0] not in ids]
                row["wake_refs"] = wake_refs
        if existing and "_wake_key" in row["sub"]:
            # The key of the part that did not go by the stored chat, for when that chat or its record is gone. A
            # receipt says nothing about it: *shadow* and an import give that part one too.
            if "_wake_key" not in sub:
                row["legacy_session_key"] = session_key or ""
            elif _has_own_route(existing) or "_wake_key" not in existing["sub"]:
                row["legacy_session_key"] = legacy_key(existing)
        self.rows[key] = row
        return row


# ``sessions.source`` values written by autonomous runs: a dispatched worker
# (``kanban``), a delegate child (``subagent``), cron, one-shot / agent runs and
# recovery replays. Anything else in the owner profile's state.db is a chat
# surface (cli, tui, discord, telegram, ...) a human drives.
_MACHINE_SOURCES = frozenset({
    "kanban", "subagent", "cron", "oneshot", "agent", "batch", "cache-probe",
    "gateway_recovery", "recovered", "api_server", "webhook", "msgraph_webhook",
    "unknown",
})


def _session_source(profile: Any, sid: str) -> Optional[str]:
    """``sessions.source`` of ``sid`` in ``profile``'s own state.db, else None.

    Read-only, one primary-key lookup. Unknown profile, missing DB or row ->
    None (callers treat that as "not provably human").
    """
    try:
        from hermes_cli.profiles import get_profile_dir

        path = get_profile_dir(_ns._operator_label(profile) or "default") / "state.db"  # noqa: SLF001
    except Exception:
        return None
    if not path.is_file():
        return None
    try:
        db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)
    except sqlite3.Error:
        return None
    try:
        row = db.execute("SELECT source FROM sessions WHERE id = ?", (sid,)).fetchone()
    except sqlite3.Error:
        return None
    finally:
        db.close()
    return str(row[0] or "") if row else None


def _human_session(conn: sqlite3.Connection, sid: Any, profile: Any) -> bool:
    """True only with POSITIVE evidence that ``sid`` is a human chat session.

    The session must be recorded in ``profile``'s own state.db with a chat
    source (not :data:`_MACHINE_SOURCES`). A board-local absence of worker
    signals is not evidence: a worker heartbeats its own board and can comment
    on another (Prism 7d9c8fa1f2ee), and a delegate child never heartbeats
    (Prism cb8149c5fbc5). A worker heartbeat on this board still disqualifies.
    """
    from hermes_cli.kanban_db import is_operator_home, is_unhomed

    sid = str(sid or "").strip()
    if not sid or sid.startswith("cron_") or is_unhomed(sid) or is_operator_home(sid):
        return False
    if conn.execute(
        "SELECT 1 FROM task_events WHERE actor_session_id = ? AND kind = 'heartbeat' LIMIT 1",
        (sid,),
    ).fetchone():
        return False
    source = _session_source(profile, sid)
    return bool(source) and source not in _MACHINE_SOURCES


def _owner_label(owner: Any) -> str:
    """The owner's operator label; ``""`` for the bare ``human`` sentinel.

    ``_operator_label("human")`` is the truthy string ``"human"``, which names
    no profile: treating it as a label made every ``same_operator`` test fail,
    so a bare-``human`` owner's own events never cancelled its wake and a
    STALE wake fired (Apollo review of #1934, cb8149c5fbc5 follow-up).
    """
    label = _ns._operator_label(owner)  # noqa: SLF001
    return "" if label == HUMAN_REVIEWER_SENTINEL else label


def _session_is_owner(conn: sqlite3.Connection, sid: Any, profile: Any, owner: str,
                      home_sid: Optional[str], cache: dict[tuple, bool]) -> bool:
    """A human session (:func:`_human_session`) that is the owner's: its profile
    is the owner's operator label, or, for a bare ``human`` owner with no label,
    it is the card's verified home session."""
    label = _owner_label(owner)
    if label:
        if not _ns.same_operator(profile, label):
            return False
    elif not (home_sid and str(sid or "") == home_sid):
        return False
    key = (str(sid or ""), _ns._operator_label(profile))  # noqa: SLF001
    if key not in cache:
        cache[key] = _human_session(conn, sid, profile)
    return cache[key]


@actor_evaluation()
def verified_home_sid(conn: sqlite3.Connection, owner: str, home_sid: Any) -> Optional[str]:
    """Sync: ``home_sid`` when it is verified to belong to ``owner``, else None.

    ``tasks.session_id`` is the card's CREATOR session, which is often the
    originating agent (a worker) rather than the human reviewer; recording it
    would let that agent's later events read as the owner acting (Prism
    dfc7f883625d). Verified = a human session whose own events carry the
    owner's operator label (any profile for a bare ``human`` owner), recorded
    as a chat session in that profile's state.db.
    """
    sid = str(home_sid or "").strip()
    if not sid:
        return None
    label = _owner_label(owner)
    for (profile,) in conn.execute(
        "SELECT DISTINCT actor_profile FROM task_events WHERE actor_session_id = ?", (sid,),
    ):
        if label and not _ns.same_operator(profile, label):
            continue
        if _human_session(conn, sid, profile):
            return sid
    return None


@actor_evaluation()
def owner_acted(conn: sqlite3.Connection, row: dict,
                skip: Optional[Callable[[sqlite3.Row], bool]] = None) -> Optional[str]:
    """Why the owner has already acted on the card since the deferred cursor, else None.

    ``skip``: a predicate over each event row (id, kind, payload, created_at, ...); a row it
    returns True for is never evidence (the review-deadman wake's trigger cursor, t_a6da8394).

    Evidence: a ``task_events`` row after the cursor written from the owner's
    own human session (:func:`_session_is_owner`), or a non-subagent ``commented`` event
    whose author is the explicit ``human:<name>`` label of the owner (a label
    a worker cannot write: ``--author`` needs the operator token). A worker,
    cron or session-less write under the owner's PROFILE label is not evidence
    (Prism 1a09cf36846b), nor is the card's home session unless it passes the
    same check (Prism dfc7f883625d).
    """
    owner = str(row.get("owner") or "")     # empty: the card names no person, only the chat's own session counts
    home_sid = str(row.get("home_sid") or "") or None
    task_id = row["task_id"]
    try:
        events = conn.execute(
            "SELECT id, kind, payload, actor_profile, actor_session_id, created_at FROM task_events "
            "WHERE task_id = ? AND id > ? AND kind != 'attachment_read' ORDER BY id",  # reading is not acting
            (task_id, int(row.get("cursor") or 0)),
        ).fetchall()
        human: dict[tuple, bool] = {}  # one provenance probe per (sid, profile)
        for r in events:
            if skip is not None and skip(r):
                continue
            sid = r["actor_session_id"]
            profiles = [r["actor_profile"]]
            if r["kind"] == "commented":
                try:
                    payload = json.loads(r["payload"] or "{}")
                except ValueError:
                    payload = {}
                author = payload.get("author") if isinstance(payload, dict) else None
                if str(author or "").rstrip().endswith(SUBAGENT_AUTHOR_MARKER.strip()):
                    continue  # a delegate child's comment is never the owner (cb8149c5fbc5)
                if owner and _is_human(author) and (
                    not _owner_label(owner) or _ns.same_operator(author, owner)
                ):
                    # A ``human:<name>`` author needs the operator token; for a
                    # bare ``human`` owner any such author is the human acting.
                    return f"owner {owner} commented (event {r['id']})"
                if author:
                    profiles.append(author)
            if any(_session_is_owner(conn, sid, p, owner, home_sid, human) for p in profiles):
                return f"owner {owner or 'session'} wrote {r['kind']} (event {r['id']})"
    except sqlite3.Error as exc:
        logger.debug("kanban wake deferred: event read for %s failed: %s", task_id, exc)
    return None


def evaluate(conn: sqlite3.Connection, row: dict) -> Optional[str]:
    """Sync (worker thread): the drop reason for ``row``, or None when it still waits."""
    now_status = _fresh.current_status(conn, row["task_id"])
    if all(_fresh.is_stale_notice(now_status, k) for k in row.get("kinds") or ()):
        return f"card is {now_status}"
    return owner_acted(conn, row)


def _read_drop_reason(kb: Any, row: dict) -> Optional[str]:
    from hermes_cli.kanban_coordinator import away
    if away() is not None:      # the copy here is old and lacks cards made since: the gate or the ceiling ends the wait
        return None
    conn = _fresh.on_board(row, kb.connect_readonly, board=row.get("board") or None)
    try:
        conn.row_factory = sqlite3.Row
        return evaluate(conn, row)
    finally:
        conn.close()


def home_drop_reason(board: str, row: dict) -> Optional[str]:
    """On the computer that has the board (``kanban_coordinator.READERS``): :func:`evaluate`."""
    from hermes_cli import kanban_db as kb

    return _read_drop_reason(kb, {**row, "board": board})


def _recorded_drop_reason(row: dict) -> Optional[str]:
    """:func:`evaluate` where the board is. Raises when its home does not answer: the row waits."""
    from hermes_cli import kanban_coordinator

    pointer = kanban_coordinator.away()
    if pointer is not None:
        sent = {k: v for k, v in row.items() if k != "db_pin"}     # deferred before the board moved: see ``add``
        return kanban_coordinator.at_home("notify-wake-drop-reason", pointer, board=row["board"], row=sent)
    return home_drop_reason(row["board"], row)


def _state(runner: Any) -> PendingWakes:
    with _STATE_LOCK:   # asked from the loop and from threads: two copies would each lose the other's wakes
        state = getattr(runner, "_kanban_pending_wakes", None)
        if state is None:
            state = PendingWakes(state_path())
            runner._kanban_pending_wakes = state
        elif state.unread:
            state.load()
        return state


def read_verified_home_sid(kb: Any, board: Optional[str], owner: str,
                           home_sid: Any) -> Optional[str]:
    """Sync: :func:`verified_home_sid` on the board (None when unreadable)."""
    if not home_sid:
        return None
    try:
        with kb.pin_first_board_resolution():
            conn = kb.connect_readonly(board=board or None)
    except Exception:
        return None
    try:
        return verified_home_sid(conn, owner, home_sid)
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def prepare(runner: Any) -> None:
    """Import this profile's legacy mirror before either watcher can claim its events. An import cannot be taken back:
    it waits until the board's home has said *on*."""
    from gateway.kanban_owner_wake import _active_profile

    mode, known = wake_mode(runner)
    if mode == "on" and not known:
        return
    if mode != "on":
        state = getattr(runner, "_kanban_pending_wakes", None)
        if state is not None:
            state.prepared, state.unlisted = False, set()
        return
    state = _state(runner)
    if state.unread:    # the next call tries again
        return
    with state.import_lock:
        if not state.prepared:
            _import(state, _active_profile(runner))


def _import(state, profile):
    """A row that cannot be imported costs itself only: it stays, and the next call tries it again."""
    from hermes_cli import conversations, kanban_wakes
    state.unimported, state.unlisted = set(), set()
    added = existing = 0
    for key, row in list(state.rows.items()):
        if row.get("wake_refs") and not row.get("has_legacy_wake"):
            existing += 1
            continue
        try:
            imported = kanban_wakes.import_pending(row, profile)
            if imported.pop("_import_added", False):
                added += 1
            elif imported.get("wake_refs"):
                existing += 1
            state.rows[key] = imported
        except conversations.ConversationStoreUnavailable:
            state.unimported.add(key)
            state.unlisted.add(key)
        except Exception as exc:  # health: allow BLE001 -- one bad row or board must not stop the others
            # Deferred on another file than the one open now: what the name says of the board is not about that file.
            if isinstance(exc, KanbanPinDivergenceError) or not _ended_with_board(state, key, row):
                state.unimported.add(key)
                logger.warning("kanban wake deferred: %s not imported (%s); retrying", key, exc, exc_info=True)
    try:
        stored = kanban_wakes.gateway_op("pending", profile=profile)
    except (OSError, ValueError, RuntimeError) as exc:   # no pointer, or the board's home is silent
        logger.warning("kanban wake deferred: the board was not asked for its deferred wakes (%s); retrying", exc)
        stored: dict[str, list[Any]] = {"rows": [], "unread": ["*"]}
    for row in stored["rows"]:
        key = row_key(row["board"], row["sub"], row.get("db_pin"))
        if kanban_wakes.other_file(row) is not None:    # the file open now is a copy of the one the wake waits for
            continue
        try:
            # The board tells gateways apart by profile only, and two computers can both serve one.
            if conversations.get(row["sub"].get("conversation_id")) is None:
                logger.info("kanban wake deferred: %s is for a chat this gateway does not have; left to its own", key)
                continue
        except conversations.ConversationStoreUnavailable:
            state.unimported.add(key)
            state.unlisted.add(key)
            continue
        held = state.rows.get(key)
        if held is None or row["cursor"] >= held["cursor"]:
            # The board's copy of the row was saved before the notice.
            state.rows[key] = {**row, "pin_told": True} if held and held.get("pin_told") else row
            state.unimported.discard(key)
            state.unlisted.discard(key)
    if state.rows or state.unsaved:
        try:
            state.write()
        except OSError:
            state.unsaved = True  # the board already owns the imported rows
    state.prepared = not state.unimported and not stored["unread"]
    logger.info("pending import: added=%d existing=%d retry=%d", added, existing, len(state.unimported))


def _ended_with_board(state, key, row) -> bool:
    """Blocking: end the wake when its board was archived or deleted. There is no card left to act on."""
    from hermes_cli import kanban_wakes

    try:
        if not kanban_wakes.gateway_op("gone", row.get("board") or None):
            return False
    except (OSError, ValueError, RuntimeError):   # not known: the wake stays
        return False
    state.rows.pop(key, None)
    state.unsaved = True
    state.ended += 1
    logger.warning("kanban wake deferred: %s ended, its board was removed (%d since the gateway started)",
                   key, state.ended)
    return True


async def record(runner: Any, **fields: Any) -> dict:
    """Add one pending row and make it durable before returning.

    Raises ``OSError`` when the write fails; the row is rolled back first so a
    retried claim does not leave a memory-only twin that fires later. So does a
    state file that cannot be read.
    """
    import asyncio

    state = await asyncio.to_thread(_state, runner)    # it may read the file, and move a damaged one
    if state.unread:
        raise OSError(f"{state.path} is not read yet: {state.unread}")
    before = dict(state.rows)
    refs = fields.get("wake_refs")
    if refs:
        fields["wake_refs"] = [[w, gen + 1, n] for w, gen, n in refs]
    row = state.add(**fields)
    key = row_key(row["board"], row["sub"], row.get("db_pin"))
    gone = [e for e in before.get(key, {}).get("events") or () if e not in row.get("events", ())]
    try:
        from hermes_cli import kanban_wakes
        from gateway.kanban_owner_wake import _active_profile

        if refs:
            await asyncio.to_thread(kanban_wakes.gateway_op, "defer", row["board"], row=row,
                                    profile=_active_profile(runner), refs=refs)
        try:
            await asyncio.to_thread(state.write)
        except OSError:
            if not refs or wake_mode(runner)[0] != "on":
                raise
            # Already durable on the board. Keep it in the tick and retry the mirror.
            state.unsaved = True
    except Exception:
        if key in before:
            state.rows[key] = before[key]
        else:
            state.rows.pop(key, None)
        raise
    if gone:    # one text per card: this later wake takes the earlier one's place
        await asyncio.to_thread(_fresh.log_deferred, row, "replaced", _fresh.REPLACED, reason="a later event of the card",
                                events=gone)
    logger.info(
        "kanban wake deferred for %s on %s/%s: %s (cursor %d); fires when the gate clears "
        "or after %ds",
        row["task_id"], row["platform"], row["chat_id"], row["reason"], row["cursor"],
        ceiling_seconds(),
    )
    return row


async def park(runner: Any, d: dict, kb: Any, *, task: Any, sub_profile: Optional[str], text: str, waking: dict,
               reason: str, owner: Optional[str], for_human: bool, session_key: str) -> None:
    """Defer the wake of the events *waking* (id -> kind) of the notifier's batch *d*, and write their release rows.

    ``for_human``: the handback of a human-owned card, which is this wake's alone. Any other may also go out from the
    owner side, which no host load holds back: the board's receipt says who came first, or with ``records.owed_wakes``
    not *on*, ``kanban_owner_wake.is_sent``. Raises as :func:`record`."""
    import asyncio

    board, sub, held = d.get("board"), d["sub"], d.get("held") or {}
    events = [[i, k] for i, k in waking.items() if i not in (d.get("suppressed") or ())]
    if not events:
        return
    if owner:   # only a session verified to be the human owner's; the creator may be the agent
        home_sid = await asyncio.to_thread(read_verified_home_sid, kb, board, owner,
                                           getattr(task, "session_id", None) if task else None)
    else:       # the session this wake goes to; owner_acted checks that a person drives it
        from gateway.kanban_owner_wake import subscription_entry

        home_sid = getattr(await off_loop(runner, subscription_entry, runner, sub), "session_id", None)
    await record(
        runner, board=board, sub=sub, sub_profile=sub_profile, cursor=int(d["cursor"]), text=text, reason=reason,
        kinds={k for _, k in events}, events=events, owner=str(owner or ""), owner_may_claim=not for_human,
        wake_refs=[held[i] for i, _ in events if i in held], home_sid=home_sid,
        red_keys=sorted({k for i, _ in events for k in (d.get("red_keys") or {}).get(i) or () if k}),
        session_key=session_key, event_ts=max((ev.created_at for ev in d["events"]), default=None))
    for i, _ in events:    # record committed the generations
        held.pop(i, None)
    await asyncio.to_thread(_fresh.log_deferred, {"board": board, "task_id": sub["task_id"], "events": events},
                            reason=reason)


async def retire(runner: Any, d: dict) -> None:
    """A later event of the card than the one that waits here has had its turn for the subscription of *d*, or a helper
    took it: the waiting one is older news and takes none, as when the later event is deferred too (:func:`record`).
    Never raises: that turn is out, and what cannot be ended now is sent once more at most."""
    import asyncio
    from gateway.kanban_watchers_notifier import finish_pending
    from hermes_cli import kanban_wakes

    try:
        state = await asyncio.to_thread(_state, runner)
        # After a restart it can wait for an event of *d* itself, whose receipt this delivery settles.
        now, mine = {ev.id for ev in d["events"]}, {ref[0] for ref in (d.get("held") or {}).values()}
        for key, row in list(state.rows.items()):
            if row_key(row.get("board"), row.get("sub") or {}) != row_key(d.get("board"), d["sub"]) or (
                    await asyncio.to_thread(kanban_wakes.other_file, row)):     # *d* is of the file open now
                continue
            row = {**row, "events": [e for e in row.get("events") or () if e[0] not in now],
                   "wake_refs": [ref for ref in row.get("wake_refs") or () if ref[0] not in mine]}
            await finish_pending(row, "dropped")
            state.rows.pop(key, None)
            state.unimported.discard(key)
            state.unlisted.discard(key)
            await asyncio.to_thread(_fresh.log_deferred, row, "replaced", _fresh.REPLACED,
                                    reason="a later event of the card")
            await asyncio.to_thread(state.write)    # a failed write is tried again by the tick
    except Exception as exc:  # health: allow BLE001 -- see above
        logger.warning("kanban wake deferred: the earlier wake of %s is not ended: %s", d["sub"]["task_id"], exc)


async def settle_filtered(d, events, kinds):
    from gateway.kanban_watchers_notifier import finish_wakes

    if d.get("held"):
        handled = {i for i, why in d["suppressed"].items() if why == "boomerang-claimed"}
        await finish_wakes(d, "handled", handled)
        await finish_wakes(d, "dropped", d["held"].keys() - {i for i, kind in events.items() if kind in kinds})


async def _still_held(row) -> dict:
    """``row`` with only the references this payload still holds: another holder may have claimed the rest, and the
    end of this payload is not the end of theirs."""
    from gateway.kanban_watchers_notifier import finish_pending

    held = await finish_pending(row, "reconcile")
    # True: a board home on older code, which does not say which.
    return row if held is True else {**row, "wake_refs": held or []}


async def _evaluate_row(state, key, row, on):
    """``(recorded, drop, row)``: whether the wake must be taken on the board before it is sent, why it is dropped
    instead (or None), and the row with the references that end with it."""
    import asyncio
    from hermes_cli import kanban_db as kb

    recorded = bool(row.get("wake_refs"))
    if recorded and not on:
        held = await _still_held(row)
        # A crash during deferred fire leaves the mirror *behind* the claim.
        # Take only an expired claim for this exact payload, after the gate in ``tick``.
        recorded = not held["wake_refs"] and not row.get("has_legacy_wake")
        row = row if recorded else held
    if recorded:
        try:
            drop = await asyncio.to_thread(_recorded_drop_reason, row)
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
            # As in ``_import``: a wake held for its pin does not end with the name.
            if not on or isinstance(exc, KanbanPinDivergenceError) or (
                    not await asyncio.to_thread(_ended_with_board, state, key, row)):
                raise
            drop = "its board was removed"
    else:
        drop = await asyncio.to_thread(_read_drop_reason, kb, row)
    return recorded, drop, row


def _at_address(row, sub):
    """``(sub, session key)`` of a wake without a record: the subscription's own address, no stored chat."""
    return {k: v for k, v in sub.items() if k != "_wake_key"}, legacy_key(row)


async def _wake_route(runner, plat, adapter, row, sub, profile, on):
    """``(sub, session key, source)`` a push wake goes out as. A stored key that names no chat any more gives way to
    the key its conversation has now, then to the subscription's address. In *on* a wake that never had that route
    raises, and so does one whose chat could not be looked up: a store that cannot be read says nothing about it."""
    import asyncio
    from gateway.routing_identity import StoredRouteGone
    from hermes_cli import conversations

    async def build(sub, key):
        source, _identity = await off_loop(runner, runner._build_wake_source, plat, adapter, sub, profile=profile,
                                           creator_session_key=key or None)
        return sub, key, source

    try:
        return await build(sub, row.get("session_key") or "")
    except StoredRouteGone:
        pass
    except StoredRouteUnread:
        if on:
            raise
    try:
        chat = await asyncio.to_thread(conversations.get, sub["conversation_id"])
        if not chat or chat.state != "live" or not chat.session_key:
            raise StoredRouteGone("stored wake route unavailable")
        return await build({**sub, "_wake_key": chat.session_key}, chat.session_key)
    except (StoredRouteGone, StoredRouteUnread, conversations.ConversationStoreUnavailable) as exc:
        if on and not (isinstance(exc, StoredRouteGone) and _has_own_route(row)):
            raise
        logger.warning("kanban wake deferred: %s for %s; sent to the subscription's address", exc, row["task_id"])
        return await build(*_at_address(row, sub))


async def _send_wake(runner, adapter, plat, row, sub, profile, text, on):
    from gateway.wake import adapter_supports_push, deliver_wake
    from gateway.wake_kind import KANBAN, kanban_wake_sub, wake_meta

    if _has_own_route(row) and not row.get("wake_refs"):   # no recorded wake is left to give the row its chat
        sub, key = _at_address(row, sub)
        row = {**row, "session_key": key}
    if not adapter_supports_push(adapter):
        await deliver_wake(adapter, text=text, session_id=row.get("session_key") or row["chat_id"], profile=profile,
                           wake_kind=KANBAN)
        return
    sub, key, source = await _wake_route(runner, plat, adapter, row, sub, profile, on)
    card = _fresh.card_entry(row.get("board") or None, row["task_id"], row.get("kinds") or (), row.get("event_ts"), text,
                             events=[i for i, _ in row.get("events") or ()], db_pin=row.get("db_pin"))
    await deliver_wake(
        adapter, text=text, session_id=key, source=source, wake_kind=KANBAN,
        metadata={**wake_meta(sub=kanban_wake_sub(row.get("kinds") or ()), card_id=row["task_id"]),
                  **({"gateway_session_key": sub["_wake_key"]} if "_wake_key" in sub else {}),
                  _fresh.META_KEY: [card]},
    )


async def _send_failed(runner, state, key, row, exc) -> bool:
    """Defer a taken wake again. False: its chat is gone and it had as many tries as the notifier gives a wake, so it
    ended as ``dead``; nothing else would end it."""
    import asyncio
    from gateway.kanban_owner_wake import _active_profile
    from gateway.kanban_watchers_notifier import MAX_SEND_FAILURES, finish_pending
    from gateway.routing_identity import StoredRouteGone
    from hermes_cli import kanban_wakes

    refs = row["wake_refs"]
    if isinstance(exc, StoredRouteGone) and min(n for _, _, n in refs) >= MAX_SEND_FAILURES:
        await finish_pending(row, "dead")
        await asyncio.to_thread(_fresh.log_deferred, row, "dropped", _fresh.UNDELIVERABLE, reason=str(exc))
        state.rows.pop(key, None)
        logger.error("kanban wake deferred: %s given up after %d tries: %s", key, MAX_SEND_FAILURES, exc)
        return False
    retry = dict(row, wake_refs=[[wid, gen + 1, n] for wid, gen, n in refs])
    await asyncio.to_thread(kanban_wakes.gateway_op, "defer", row["board"], row=retry,
                            profile=_active_profile(runner), refs=refs)
    state.rows[key] = retry
    return True


def _report_kept(runner, row, exc) -> None:
    if held_unread(runner, exc):
        return
    logger.warning("kanban wake deferred-fire failed for %s on %s/%s: %s; kept for retry",
                   row["task_id"], row["platform"], row["chat_id"], exc, exc_info=exc)


def _mark_delivered(runner, row, on, profile) -> None:
    """The chat had its turn for these events, and for the PR they said cannot land: the owner side does not say them
    again. In *on* the board's receipt says so for the events."""
    from gateway import kanban_owner_wake as owner

    if row.get("events") and not on:
        sub = row.get("sub") or {}
        owner.mark_carried(runner, row.get("board") or "default", row["task_id"], [i for i, _ in row["events"]],
                           row["platform"], row["chat_id"], row["thread_id"],
                           who=(sub.get("user_id"), sub.get("user_id_alt")), profile=profile)
    if row.get("red_keys"):
        _ns.note_red_seen(owner.runner_state(runner).red_seen, row["red_keys"], time.time())


def _ended_in_rows(state, key, row, on) -> bool:
    """None of the payload's rows could be taken. True: in *on* that ends the wake."""
    if row.get("has_legacy_wake") or not on:
        return False
    logger.info("kanban wake deferred dropped for %s on %s/%s: its rows have ended or belong to another delivery",
                row["task_id"], row["platform"], row["chat_id"])
    state.rows.pop(key, None)
    return True


def _report_lost(key, on, filed, held) -> None:
    """Off and shadow go by the file: name the references of its row *filed* that *held*, what the board's rows still
    have of it, lacks. The wake is still sent. A claim moves a reference's generation, not its id."""
    ids = {wid for wid, _, _ in held.get("wake_refs") or ()}
    lost = [ref for ref in filed.get("wake_refs") or () if ref[0] not in ids]
    if lost and not on:
        logger.warning("record_mismatch name=owed_wakes key=%s refs=%s deferred wake is not in the rows; sent from "
                       "the file", key, lost)


def _chats_unread() -> tuple[Path, bool]:
    from hermes_cli import conversations

    try:
        conversations.get("")
    except conversations.ConversationStoreUnavailable:
        return conversations.conversations_db_path(), True
    return conversations.conversations_db_path(), False


def _pin_receipt(row, age, opened) -> str:
    """The notice in the one line a local chat shows, with both files. Two paths too long for it lose the folders they
    share, so what tells them apart stays."""
    from gateway.wake import _RECEIPT_CHARS

    line = (f"⏳ Kanban {row['task_id']}: wake not sent for {int(age // 3600)} h. It waits for the board file {{}}, "
            "open now is {}").format
    files = [str(row["db_pin"]), str(opened)]
    room = (_RECEIPT_CHARS - len(line("", ""))) // 2
    if sum(map(len, files)) > 2 * room:
        shared = os.path.commonprefix(files)
        cut = max(shared.rfind("/"), shared.rfind("\\"), 0)
        files = ["…" + name[cut:] for name in files]
        files = [name if len(name) <= room else name[:room - 1] + "…" for name in files]
    return line(*files)


async def _tell_pin_left(runner, state, now, on) -> None:
    """One plain line to the chat of each wake that has waited :data:`PIN_NOTICE_S` for the file it was deferred on. The
    wake stays, with a receipt on that file or without one. ``pin_told`` is written at once after the send, so a restart
    does not repeat the line. Only in *on*: off and shadow import nothing."""
    import asyncio
    from gateway.config import Platform
    from gateway.kanban_wake_queue import bounded
    from gateway.kanban_watchers_notifier import _adapter_for_subscription, _served_profile_scope
    from gateway.wake import adapter_supports_push, deliver_wake
    from gateway.wake_kind import KANBAN
    from hermes_cli import kanban_wakes

    for key, row in list(state.rows.items()) if on else ():
        age = now - float(row.get("first_seen") or now)
        if not row.get("db_pin") or row.get("pin_told") or age < PIN_NOTICE_S or now < state.pin_notice_after.get(key, 0):
            continue
        try:
            opened = await asyncio.to_thread(kanban_wakes.other_file, row)
            if opened is None:      # it waits for something else
                continue
            sub, profile = row["sub"], row.get("sub_profile") or None
            plat = Platform(row["platform"])
            adapter = _adapter_for_subscription(runner, plat, sub, profile)
            if adapter is None:
                continue
            text = (f"⏳ Kanban {row['task_id']}: a wake for this chat has waited {int(age // 3600)} h and was not sent. "
                    f"It was deferred on the board file `{row['db_pin']}`, and this gateway now opens `{opened}`. "
                    "The wake is kept, and it is sent when HERMES_KANBAN_DB names the first file again.")
            if not adapter_supports_push(adapter):  # it has no lines: a turn is the only way to its chat
                async with _served_profile_scope(runner, plat, sub, profile) as served:     # its session is in there
                    await deliver_wake(adapter, text=text, session_id=row.get("session_key") or row["chat_id"],
                                       profile=served, wake_kind=KANBAN)
            elif not getattr(adapter, "send_shows_text", True):     # its send answers success and shows nobody the text
                sub, session_key, source = await _wake_route(runner, plat, adapter, row, sub, profile, on)
                await deliver_wake(adapter, text=text, session_id=session_key, source=source, wake_kind=KANBAN,
                                   display_text=_pin_receipt(row, age, opened))
            else:
                meta = {**(sub.get("delivery_metadata") or {}), "_interim_send": True}     # ends no live stream
                if sub.get("thread_id"):
                    meta.setdefault("thread_id", sub["thread_id"])
                if getattr(adapter, "platform", None) is Platform.RELAY:     # it forgets the chat's at a restart
                    meta["_relay_logical_platform"] = plat.value
                res = await bounded(adapter.send(row["chat_id"], text, metadata=meta))
                if getattr(res, "success", True) is False:
                    raise RuntimeError(getattr(res, "error", None) or "send refused")
        except Exception as exc:  # health: allow BLE001 -- one chat's notice must not cost the others theirs
            state.pin_notice_after[key] = now + PIN_NOTICE_RETRY_S
            logger.warning("kanban wake deferred: notice for %s not sent (%s); retrying in %ds", key, exc,
                           PIN_NOTICE_RETRY_S)
            continue
        row["pin_told"] = True
        logger.warning("kanban wake deferred: %s waits for %s, its chat was told", key, row["db_pin"])
        with contextlib.suppress(OSError):      # ``write`` logs it, and the next tick writes again
            await asyncio.to_thread(state.write)


async def tick(runner: Any, *, now: Optional[float] = None,
               downgrade: Optional[Callable[[dict], Optional[str]]] = None) -> int:
    """:func:`_fire_due`. It is the last step of a notifier tick, so it also reports the wakes this tick held because
    the routing index or the conversation store cannot be read, the notifier's own included."""
    import asyncio

    try:
        return await _fire_due(runner, now, downgrade)
    finally:
        held = held_wakes(runner, ROUTES)
        if held.silence is not None:
            store = runner.session_store
            held.ticked(store.routing_index_path(), await off_loop(runner, store.routes_unread))
        held = held_wakes(runner, CHATS)
        for _ in (await asyncio.to_thread(_state, runner)).unlisted:
            held.hold()
        if held.silence is not None:
            path, unread = await asyncio.to_thread(_chats_unread)
            held.ticked(path, unread or bool(held.held))    # damage can cost one chat's row and not the probe


async def _fire_due(runner: Any, now: Optional[float], downgrade: Optional[Callable[[dict], Optional[str]]]) -> int:
    """Re-evaluate every pending row. Returns the number of wakes fired.

    ``downgrade(row)`` answers the gate for the row's profile (``None`` = clear);
    the default is the notifier's ``_wake_downgrade_reason`` with ``human_owner=True``.
    """
    import asyncio

    from gateway.config import Platform as _Platform
    from gateway.kanban_watchers_common import _to_thread_process_service, _wake_downgrade_reason
    from gateway.kanban_watchers_notifier import _adapter_for_subscription, finish_pending
    from hermes_cli import kanban_wakes
    from gateway.kanban_watchers_notifier import claimant_id

    try:
        mode, known = await asyncio.to_thread(wake_mode, runner)
        await asyncio.to_thread(prepare, runner)
    except Exception as exc:
        logger.exception("kanban deferred import unavailable (%s); retrying", exc)
        return 0
    state = await asyncio.to_thread(_state, runner)
    if not state.rows and not state.unsaved:
        return 0
    on = mode == "on"
    now = time.time() if now is None else now
    ceiling = ceiling_seconds()
    fired = 0
    dirty = False
    for key, row in state.ready(on, known):
        task_id, platform_str, chat_id = row["task_id"], row["platform"], row["chat_id"]
        sub = dict(row.get("sub") or {})
        sub.setdefault("task_id", task_id)
        sub.setdefault("platform", platform_str)
        sub.setdefault("chat_id", chat_id)
        sub_profile = row.get("sub_profile") or None
        age, ran_as = now - float(row.get("first_seen") or now), ""
        try:
            recorded, drop, row = await _evaluate_row(state, key, row, on)
            try:
                plat = _Platform(platform_str)
            except ValueError:
                drop = "unknown platform"
            if not drop:
                ran_as = runner._wake_gate_profile(plat, sub, sub_profile)
                if downgrade is not None:
                    reason = downgrade(row)
                else:
                    reason = await _to_thread_process_service(
                        _wake_downgrade_reason, runner,
                        ran_as, bool(row.get("owner")),
                    )
                if reason and age < ceiling:
                    continue
                adapter = _adapter_for_subscription(runner, plat, sub, sub_profile)
                if adapter is None:
                    logger.info("kanban wake deferred-fire for %s on %s/%s waits: no adapter",
                                task_id, platform_str, chat_id)
                    continue
            if recorded:
                held = await asyncio.to_thread(kanban_wakes.gateway_op, "take", row["board"], task_id=task_id,
                                               refs=row["wake_refs"], boot_id=claimant_id())
                if held is None:
                    continue
                if not held and _ended_in_rows(state, key, row, on):
                    dirty = True
                    continue
                # Keep the durable deferral receipt intact until admission succeeds.
                row = row.copy()
                row["wake_refs"] = list(held.values())
                if held and row.get("owner_may_claim"):    # the owner side may have sent some of them
                    row["events"] = [e for e in row.get("events") or () if str(e[0]) in held]
        except Exception as exc:
            logger.exception("kanban wake deferred: cannot re-read %s (%s); retrying", key, exc)
            continue
        if not drop and not on and row.get("owner_may_claim"):
            from gateway.kanban_owner_wake import is_sent

            row = {**row, "events": [e for e in row["events"] if not is_sent(runner, row, e[0], ran_as)]}
            if not row["events"]:       # that turn has their release rows
                await finish_pending(row, "handled")
                state.rows.pop(key, None)
                dirty = True
                continue
        if drop:
            logger.info("kanban wake deferred dropped for %s on %s/%s: %s", task_id, platform_str, chat_id, drop)
            await finish_pending(row, "dropped")
            await asyncio.to_thread(_fresh.log_deferred, row, "dropped", _fresh.STALE_SUPERSEDED, reason=drop)
            state.rows.pop(key, None)
            dirty = True
            continue
        _report_lost(key, on, state.rows[key], row)
        why = (f"gate cleared (was: {row.get('reason')})" if not reason
               else f"ceiling {ceiling}s reached (still: {reason})")
        text = f"{row.get('text') or ''}\n{deferred_line(row.get('first_seen') or now, str(row.get('reason') or '?'), now)}"
        try:
            await _send_wake(runner, adapter, plat, row, sub, sub_profile, text, on)
        except Exception as exc:  # health: allow BLE001 -- _report_kept logs it; the wake is kept
            if recorded and held:
                dirty = True
                if not await _send_failed(runner, state, key, row, exc):
                    continue
            _report_kept(runner, row, exc)
            continue
        await finish_pending(row, "delivered")
        _mark_delivered(runner, row, on, ran_as)
        fired += 1
        logger.info("kanban wake deferred-fire for %s on %s/%s after %dm: %s",
                    task_id, platform_str, chat_id, int(age // 60), why)
        state.rows.pop(key, None)
        dirty = True
    await _tell_pin_left(runner, state, now, on)
    if dirty or state.unsaved:
        try:
            await asyncio.to_thread(state.write)
        except OSError:
            if not on:
                raise
            state.unsaved = True
    return fired