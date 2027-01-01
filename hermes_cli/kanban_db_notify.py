"""Notification subscriptions consumed by the gateway kanban-notifier: per-(task, platform, chat, thread) rows with delivery metadata, unseen-event cursors and purge of stale done-task subs.
Also the typed home of a card and the conversation of each subscription (switch ``records.card_homes``; the section at the end).

Split out of ``hermes_cli.kanban_db``; origin-resident helpers are reached
late-bound via ``_kb`` (import-cycle breaking) so monkeypatching
``kanban_db.<name>`` keeps working.
"""
from __future__ import annotations
import argparse
import hmac
import json
import sqlite3
import sys
import threading
import time
from contextlib import closing, nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from typing import Callable
from typing import Iterable
from typing import Iterator
from typing import Mapping
from typing import Optional
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from hermes_cli.conversations import Conversation
    from hermes_cli.kanban_db import Comment, Event, Run, Task
    from hermes_cli.record_switch import Mode

# The three plain modes are the only STORED modes.
from hermes_cli.kanban_constants import BOOMERANG_REQUEST_MODES, NOTIFY_DELIVERY_MODES as _NOTIFY_DELIVERY_MODES
from hermes_cli.kanban_records_schema import _CLOSED
# Modes that start an agent turn in the subscriber's session.
NOTIFY_WAKE_MODES = ("notify+wake", "wake")


def card_level(boomerang_wake: Any, subs: list) -> str:
    """The level a person sees on a card: ``boomerang wake`` | ``wake`` | ``notify`` |
    ``none`` (no subscription)."""
    if boomerang_wake:
        return "boomerang wake"
    if any((s.get("delivery_mode") or "notify") in NOTIFY_WAKE_MODES for s in subs):
        return "wake"
    return "notify" if subs else "none"
# One waker per card (Ace 2026-10-03 13:28, t_74bf5296): a partial UNIQUE
# index over the wake rows, so a second wake row on a card cannot be written
# by ANY writer, not only by add_notify_sub's own bookkeeping. api_server is
# exempt: it has no push channel, its wake self-post IS the delivery (one per
# origin), so demoting it would deliver nothing.
ONE_WAKER_INDEX = "idx_notify_one_waker"
_WAKER_PREDICATE = "delivery_mode IN ('notify+wake', 'wake') AND platform != 'api_server'"
_SCALAR_TYPES = (str, int, float, bool)

# Subscription primary key predicate; every per-row statement below binds
# ``(task_id, platform, chat_id, thread_id or "")`` against it.
_SUB_KEY_WHERE = "WHERE task_id = ? AND platform = ? AND chat_id = ? AND thread_id = ?"


def _sub_key(task_id: str, platform: str, chat_id: str, thread_id: Optional[str]) -> tuple:
    return (task_id, platform, chat_id, thread_id or "")


def _encode_notify_delivery_metadata(metadata: Optional[Mapping[str, Any]]) -> Optional[str]:
    """Serialize platform send metadata stored on notification subscriptions."""
    if not isinstance(metadata, Mapping):
        return None
    clean = {
        str(key): value
        for key, value in metadata.items()
        if value is not None and isinstance(value, _SCALAR_TYPES)
    }
    if not clean:
        return None
    return json.dumps(clean, sort_keys=True, separators=(",", ":"))


def _decode_notify_delivery_metadata(raw: Any) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        return dict(raw)
    if not raw:
        return {}
    try:
        data = json.loads(str(raw))
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(key): value for key, value in data.items() if isinstance(value, _SCALAR_TYPES)}


# ---------------------------------------------------------------------------
# One subscriber chat per card (Ace ruling 2026-10-02, t_484a3c72)
# ---------------------------------------------------------------------------
# A card has at most ONE notify subscription per platform. Linking, mentioning
# or inheriting a card from another session used to add that session's chat as
# a second subscriber, so the same lifecycle line posted in two channels
# (t_311b6b1f held #cc-native, #dpx-ish and #prism). ``add_notify_sub`` and
# ``_inherit_notify_subs`` (the only two writers) route through
# :func:`_notify_sub_admission`; ``notify-subscribe --also`` is the explicit
# escape hatch.

# A subscriber chat with no gateway session activity for this long is dead:
# a new subscriber replaces it instead of being refused.
NOTIFY_SUB_OWNER_LIVE_SECONDS = 24 * 3600
_CHAT_LIVENESS_TTL_S = 60.0
_CHAT_LIVENESS_CACHE: dict = {}
_CHAT_LIVENESS_LOCK = threading.Lock()


def _state_db_paths(profile: Optional[str]) -> list[Path]:
    """state.db candidates for a notifier profile: its own, then the root's."""
    root = _kb.kanban_home()
    out: list[Path] = []
    prof = (profile or "").strip()
    if prof and prof != "default":
        out.append(root / "profiles" / prof / "state.db")
    out.append(root / "state.db")
    return out


def _chat_last_active(
    platform: str, chat_id: str, profile: Optional[str] = None,
) -> Optional[float]:
    """Newest gateway-session activity (epoch s) recorded for a chat.

    ``0.0`` = a readable state.db holds no session for the chat; ``None`` = no
    state.db could be read (callers treat unknown as live: refusing a second
    subscriber is the safe side of the ruling). Read-only, cached 60 s.
    """
    platform = (platform or "").strip().lower()
    chat_id = str(chat_id or "").strip()
    if not platform or not chat_id:
        return 0.0
    paths = _state_db_paths(profile)
    key = (platform, chat_id, tuple(str(p) for p in paths))
    now = time.monotonic()
    with _CHAT_LIVENESS_LOCK:
        hit = _CHAT_LIVENESS_CACHE.get(key)
        if hit is not None and now - hit[0] < _CHAT_LIVENESS_TTL_S:
            return hit[1]
    best: Optional[float] = None
    for path in paths:
        if not path.is_file():
            continue
        try:
            sconn = sqlite3.connect(
                f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=2.0,
            )
            try:
                # TUI subscriptions store the session KEY as chat_id.
                row = sconn.execute(
                    "SELECT MAX(MAX(COALESCE(last_activity_at, 0),"
                    " COALESCE(effective_last_active, 0), started_at))"
                    " FROM sessions WHERE (source = ? AND chat_id = ?)"
                    " OR session_key = ?",
                    (platform, chat_id, chat_id),
                ).fetchone()
            finally:
                sconn.close()
        except sqlite3.Error:
            continue
        value = float(row[0]) if row and row[0] is not None else 0.0
        best = value if best is None else max(best, value)
    with _CHAT_LIVENESS_LOCK:
        _CHAT_LIVENESS_CACHE[key] = (now, best)
        if len(_CHAT_LIVENESS_CACHE) > 512:
            _CHAT_LIVENESS_CACHE.pop(next(iter(_CHAT_LIVENESS_CACHE)))
    return best


def notify_chat_is_live(
    platform: str, chat_id: str, profile: Optional[str] = None,
    *, now: Optional[float] = None,
) -> bool:
    """True when the chat's gateway session was active in the last 24 h, or
    when liveness cannot be read (fail toward keeping the current owner)."""
    last = _chat_last_active(platform, chat_id, profile)
    if last is None:
        return True
    current = time.time() if now is None else float(now)
    return current - last < NOTIFY_SUB_OWNER_LIVE_SECONDS


def card_home_chat(
    conn: sqlite3.Connection, task_id: str, profile: Optional[str] = None,
) -> Optional[tuple[str, str]]:
    """``(platform, chat_id)`` of the card's home session, or None if unknown.

    ``tasks.session_id`` is a gateway session KEY for gateway-created cards
    and a raw session id otherwise; both resolve through state.db ``sessions``.
    """
    row = conn.execute(
        "SELECT session_id FROM tasks WHERE id = ?", (task_id,)
    ).fetchone()
    sid = ((row["session_id"] if row else None) or "").strip()
    if not sid:
        return None
    for path in _state_db_paths(profile):
        if not path.is_file():
            continue
        try:
            sconn = sqlite3.connect(
                f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=2.0,
            )
            try:
                hit = sconn.execute(
                    "SELECT source, chat_id, thread_id FROM sessions"
                    " WHERE id = ? OR session_key = ?"
                    " ORDER BY started_at DESC LIMIT 1",
                    (sid, sid),
                ).fetchone()
            finally:
                sconn.close()
        except sqlite3.Error:
            continue
        if hit and hit[0] and (hit[2] or hit[1]):
            # A thread session records the thread as its chat.
            return str(hit[0]).lower(), str(hit[2] or hit[1])
    return None


def _sub_matches_chat(sub: Mapping[str, Any], chat: Optional[tuple[str, str]]) -> bool:
    """A topic's row is the topic, not its parent chat, as in :func:`card_home_chat`."""
    if not chat:
        return False
    platform, chat_id = chat
    return (str(sub.get("platform") or "").lower() == platform
            and chat_id == str(sub.get("thread_id") or sub.get("chat_id") or ""))


def _notify_sub_admission(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    platform: str,
    chat_id: str,
    thread_id: str,
    notifier_profile: Optional[str],
    preserve_live_owner: bool = False,
) -> tuple[str, list[dict]]:
    """Decide whether a new subscriber chat may join ``task_id``.

    Returns ``(decision, others)`` where ``others`` are the card's existing
    subscriptions on the same platform for a DIFFERENT chat/thread:

    * ``"add"``     - no other subscriber on the platform (or same row again).
    * ``"replace"`` - the new chat is the card's home chat, or every other
      subscriber is dead (no session activity in 24 h): drop ``others``.
    * ``"keep"``    - a live subscriber owns the card; do not add.
    """
    others = [
        dict(r) for r in conn.execute(
            "SELECT * FROM kanban_notify_subs WHERE task_id = ?"
            " AND LOWER(platform) = LOWER(?)"
            " AND NOT (chat_id = ? AND thread_id = ?)",
            (task_id, platform, chat_id, thread_id or ""),
        )
    ]
    if not others:
        return "add", []
    home = card_home_chat(conn, task_id, notifier_profile)
    new_sub = {"platform": platform, "chat_id": chat_id, "thread_id": thread_id}
    if home is not None:
        if any(_sub_matches_chat(o, home) for o in others):
            return "keep", others
        # A redirected auto-subscribe should not use home priority to evict a live owner.
        if not preserve_live_owner and _sub_matches_chat(new_sub, home):
            return "replace", others
    if any(
        notify_chat_is_live(o["platform"], o["chat_id"], o.get("notifier_profile"))
        for o in others
    ):
        return "keep", others
    return "replace", others


def _card_boomerang_wake(conn: sqlite3.Connection, task_id: str) -> bool:
    row = conn.execute("SELECT boomerang_wake FROM tasks WHERE id = ?", (task_id,)).fetchone()
    return bool(row is not None and row[0])


def _set_card_boomerang_wake(conn: sqlite3.Connection, task_id: str, value: bool) -> bool:
    """Write ``tasks.boomerang_wake`` (caller holds the write txn); True when it changed.
    Records ``boomerang_wake_set``."""
    stored = 1 if value else 0
    row = conn.execute("SELECT boomerang_wake FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if row is None:
        return False
    _kbc.write_card_boomerang_wake(conn, task_id, stored)   # also re-syncs a stale legacy mirror
    if row[0] == stored:
        return False
    _kb._append_event(conn, task_id, "boomerang_wake_set", {"boomerang_wake": bool(value)})
    return True


def card_waker(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    exclude: Optional[tuple[str, str, str]] = None,
) -> Optional[dict]:
    """The card's single wake subscription (``notify+wake``/``wake``), or None.

    ``exclude`` = ``(platform, chat_id, thread_id)`` of a row to ignore (the
    row being written). The ``idx_notify_one_waker`` index guarantees at most
    one such row; ``ORDER BY`` only makes a pre-index legacy DB deterministic.
    """
    sql = f"SELECT * FROM kanban_notify_subs WHERE task_id = ? AND {_WAKER_PREDICATE}"
    params: list[Any] = [task_id]
    if exclude is not None:
        sql += " AND NOT (platform = ? AND chat_id = ? AND thread_id = ?)"
        params.extend([exclude[0], exclude[1], exclude[2] or ""])
    row = conn.execute(sql + " ORDER BY created_at, rowid LIMIT 1", params).fetchone()
    return dict(row) if row is not None else None


def woken_block_at(conn: sqlite3.Connection, task_id: str) -> Optional[int]:
    """When the card's latest block was written, if that block wakes a session (:func:`card_waker`); else None."""
    if card_waker(conn, task_id) is None:
        return None
    row = conn.execute(
        "SELECT created_at FROM task_events WHERE task_id = ? AND kind IN (?, ?) ORDER BY id DESC LIMIT 1",
        (task_id, *_kb._BLOCK_REASON_EVENTS),
    ).fetchone()
    return row[0] if row is not None else None


def _claim_wake(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    platform: str,
    chat_id: str,
    thread_id: str,
    notifier_profile: Optional[str],
    mode: str,
    takeover: bool,
) -> str:
    """Resolve the mode a NEW wake request may hold on ``task_id``.

    One waker per card. With no other waker the request keeps ``mode``. When
    another chat holds the wake, the wake MOVES to the requester (the holder
    drops to ``notify``) only on a takeover: explicit ``takeover=True``, the
    requester is the card's home chat (a ``--takeover`` re-home subscribes the
    new home through here), or the holder's session has been idle 24 h
    (:func:`notify_chat_is_live`). Otherwise the requester gets ``notify``.
    """
    if platform == "api_server":
        return mode  # exempt: see ONE_WAKER_INDEX
    holder = card_waker(conn, task_id, exclude=(platform, chat_id, thread_id))
    if holder is None:
        return mode
    new_sub = {"platform": platform, "chat_id": chat_id, "thread_id": thread_id}
    home = card_home_chat(conn, task_id, notifier_profile)
    moves = (
        takeover
        or _sub_matches_chat(new_sub, home)
        or not notify_chat_is_live(
            holder["platform"], holder["chat_id"], holder.get("notifier_profile"),
        )
    )
    if moves:
        conn.execute(
            "UPDATE kanban_notify_subs SET delivery_mode = 'notify'"
            " WHERE task_id = ? AND platform = ? AND chat_id = ? AND thread_id = ?",
            (task_id, holder["platform"], holder["chat_id"], holder.get("thread_id") or ""),
        )
        _kb._log.info(
            "wake moved: %s %s:%s -> %s:%s (old waker now notify)",
            task_id, holder["platform"], holder["chat_id"], platform, chat_id,
        )
        return mode
    _kb._log.info(
        "wake held: %s:%s holds the wake on %s; %s:%s subscribed notify "
        "(pass --takeover to move it)",
        holder["platform"], holder["chat_id"], task_id, platform, chat_id,
    )
    return "notify"


def _ensure_single_waker_index(conn: sqlite3.Connection) -> None:
    """Collapse legacy duplicate wakers, then create ``idx_notify_one_waker``.

    Runs once per DB (skipped when the index exists). Per card with more than
    one wake row it keeps the home chat's row, else the oldest; the rest drop
    to ``notify``. Their subscription (the human's line) is kept.
    """
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = ?",
        (ONE_WAKER_INDEX,),
    ).fetchone():
        return
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'kanban_notify_subs'"
    ).fetchone():
        return
    dupes = [
        r[0] for r in conn.execute(
            f"SELECT task_id FROM kanban_notify_subs WHERE {_WAKER_PREDICATE}"
            " GROUP BY task_id HAVING COUNT(*) > 1"
        )
    ]
    for task_id in dupes:
        rows = [
            dict(r) for r in conn.execute(
                f"SELECT * FROM kanban_notify_subs WHERE task_id = ? AND {_WAKER_PREDICATE}"
                " ORDER BY created_at, rowid",
                (task_id,),
            )
        ]
        try:
            home = card_home_chat(conn, task_id, rows[0].get("notifier_profile"))
        except Exception:
            home = None
        keep = next((x for x in rows if _sub_matches_chat(x, home)), rows[0])
        for x in rows:
            if x is keep:
                continue
            conn.execute(
                "UPDATE kanban_notify_subs SET delivery_mode = 'notify'"
                " WHERE task_id = ? AND platform = ? AND chat_id = ? AND thread_id = ?",
                (task_id, x["platform"], x["chat_id"], x.get("thread_id") or ""),
            )
        _kb._log.info("single waker: %s kept %s:%s, %d demoted to notify",
                  task_id, keep["platform"], keep["chat_id"], len(rows) - 1)
    conn.execute(
        f"CREATE UNIQUE INDEX IF NOT EXISTS {ONE_WAKER_INDEX}"
        f" ON kanban_notify_subs(task_id) WHERE {_WAKER_PREDICATE}"
    )


def _log_sub_kept(task_id: str, others: list[dict], chat_id: str) -> None:
    owner = others[0]
    _kb._log.info(
        "subscription kept: %s:%s owns %s (refused %s; pass notify-subscribe --also to add a second chat)",
        owner.get("platform"), owner.get("chat_id"), task_id, chat_id,
    )


def _drop_notify_subs(conn: sqlite3.Connection, rows: Iterable[Mapping[str, Any]]) -> None:
    for o in rows:
        conn.execute(
            "DELETE FROM kanban_notify_subs WHERE task_id = ? AND platform = ?"
            " AND chat_id = ? AND thread_id = ?",
            (o["task_id"], o["platform"], o["chat_id"], o.get("thread_id") or ""),
        )


def add_notify_sub(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    platform: str,
    chat_id: str,
    thread_id: Optional[str] = None,
    user_id: Optional[str] = None,
    user_id_alt: Optional[str] = None,
    chat_type: Optional[str] = None,
    scope_id: Optional[str] = None,
    notifier_profile: Optional[str] = None,
    delivery_mode: Optional[str] = None,
    delivery_metadata: Optional[Mapping[str, Any]] = None,
    also: bool = False,
    takeover: bool = False,
    preserve_live_owner: bool = False,
) -> str:
    """Subscribe a chat to a card's terminal-state notifications. Idempotent on (task, platform, chat, thread).

    One WAKER per card (t_74bf5296): a wake mode is granted only when no other
    row on the card holds one, or on a takeover (``takeover=True``, the
    caller is the card's home chat, or the holder is 24 h idle), which MOVES
    the wake and drops the old waker to ``notify``. Any other wake request is
    stored as ``notify`` (see :func:`_claim_wake`, :func:`card_waker`).

    One subscriber chat per card and platform (t_484a3c72): when another chat
    already subscribes and its session is live, nothing is written and
    ``"kept"`` is returned (logged as ``subscription kept: <chat> owns
    <card>``). A dead owner (24 h idle), or a new chat that is the card's home
    chat, is REPLACED (``"rehomed"``). ``preserve_live_owner=True`` lets a
    redirected auto-subscribe claim home priority only if no live owner would
    be replaced. ``also=True`` adds a second chat on purpose (``"added"``).
    Otherwise returns ``"added"``.

    ``user_id_alt`` records the originating source's platform-specific stable
    alt ID (Signal UUID, Feishu union_id, ...) alongside ``user_id``. Active-wake
    replay must reproduce it so the woken turn's ``build_session_key`` matches
    the original event's — ``build_session_key`` prefers ``user_id_alt`` over
    ``user_id`` (gateway/session.py), so replaying only ``user_id`` would key a
    wake into a different session whenever the two diverge for this source.

    ``chat_type`` records the originating source's chat type; the active-wake
    delivery modes replay it so the woken turn resolves the operator's real
    channel. ``None`` keeps an existing row's value.

    ``delivery_mode`` (see ``_NOTIFY_DELIVERY_MODES``) selects how the
    kanban-notifier reacts to a terminal event for this subscription. ``None``
    leaves an existing row's mode untouched (and inserts the ``"notify"``
    default for a fresh row); an explicit value is last-write-wins, so an
    operator can intentionally re-subscribe to change the mode (e.g.
    ``notify`` -> ``wake``). An unknown value falls back to ``"notify"``.
    New subscriptions start "caught up": ``last_event_id`` snaps to the
    task's current ``MAX(task_events.id)`` at creation instead of the
    schema default 0. A cursor of 0 on an already-active task made the
    gateway notifier replay every historical terminal event on its next
    tick — and with many stale subs, a single boot-time burst of 100+
    messages (issue #29905). Subscribers only want events that occur
    AFTER they subscribe; the gateway/tool auto-subscribe paths run at
    task creation, where the snapshot is 0 anyway.

    ``delivery_metadata`` merges supplied routing anchors into an existing
    row so re-subscribing never discards them.

    ``user_id_alt`` and ``scope_id`` carry the two remaining session-key
    inputs that ``user_id`` alone cannot express (see the wake site in
    ``gateway/kanban_watchers.py``). Both are pure routing DATA copied off
    the creating turn's own ``SessionSource`` — never inferred, never
    defaulted — so a row written without them behaves exactly as before.
    """
    insert_mode = delivery_mode if delivery_mode in _NOTIFY_DELIVERY_MODES else (
        # api_server is stateless: the adapter has no send() — the wake
        # self-post IS the delivery on that path (see gateway/wake.py and
        # test_kanban_notifier_apiserver_wake). A plain-'notify' default
        # would leave those subscriptions with no delivery mechanism at
        # all, regressing the pre-delivery_mode behavior where a task
        # carrying a session_id always woke. Explicit modes still win.
        "notify+wake" if platform == "api_server" else "notify"
    )
    # 🔴 CHOKE POINT: canonicalize here, not at each caller.
    #
    # A Discord guild chat is keyed 'group' by build_session_key. A row stored
    # as chat_type='channel' cannot match its own chat's routing entry, so the
    # wake finds no identity, keys a bare group:<chat> session, and mints a
    # phantom that replies into the user's channel at the config default
    # (2026-09-12 incident; readers fixed in #682, two writers in #684).
    #
    # #684 put the guard at two of the FOUR callers — the classic per-caller
    # placement bug, blind to every call site added later. Measured after that
    # deploy: subscribe_calling_session() correctly stored 'group' while a
    # direct add_notify_sub(chat_type='channel') still persisted 'channel'.
    # This function is the single layer every writer shares (the CLI's
    # --chat-type, the dashboard plugin, the gateway tools), so the invariant
    # belongs here and cannot be bypassed by a future caller.
    #
    # Non-Discord platforms are untouched: canonical_chat_type is a no-op for
    # them, and Teams/Telegram/HomeAssistant own 'channel' as a real type.
    # Fails open — a canonicalizer import error must never block a
    # subscription (losing the sub is worse than storing a legacy spelling,
    # which the fleet data-lint still repairs).
    if chat_type:
        try:
            from gateway.routing_identity import canonical_chat_type
            chat_type = canonical_chat_type(platform, chat_type)
        except Exception:  # pragma: no cover - never block a subscription
            pass
    insert_chat_type = chat_type or "dm"
    now = int(time.time())
    outcome = "added"
    with _kbc.write_txn(conn, allow_nested=True):
        if not also:
            decision, others = _notify_sub_admission(
                conn, task_id=task_id, platform=platform, chat_id=chat_id,
                thread_id=thread_id or "", notifier_profile=notifier_profile,
                preserve_live_owner=preserve_live_owner,
            )
            if decision == "keep":
                _log_sub_kept(task_id, others, chat_id)
                return "kept"
            if decision == "replace":
                _drop_notify_subs(conn, others)
                _kb._log.info(
                    "subscription re-homed: %s %s -> %s:%s",
                    task_id, ",".join(f"{o['platform']}:{o['chat_id']}" for o in others),
                    platform, chat_id,
                )
                outcome = "rehomed"
        wants_boomerang = delivery_mode in BOOMERANG_REQUEST_MODES
        delivery_mode = BOOMERANG_REQUEST_MODES.get(delivery_mode, delivery_mode)
        requested_mode = (
            delivery_mode if delivery_mode in _NOTIFY_DELIVERY_MODES else None
        )
        existing_mode_row = conn.execute(
            "SELECT delivery_mode FROM kanban_notify_subs WHERE task_id = ?"
            " AND platform = ? AND chat_id = ? AND thread_id = ?",
            (task_id, platform, chat_id, thread_id or ""),
        ).fetchone()
        target_mode = requested_mode or (
            existing_mode_row["delivery_mode"] if existing_mode_row is not None else insert_mode
        )
        if takeover and requested_mode is None and target_mode not in NOTIFY_WAKE_MODES:
            # ``--takeover`` alone means "move the wake here" (its help and the
            # ``wake held`` hint both say so); an explicit mode still wins.
            # Prism #1679 P1 6d9abd90336a.
            target_mode = "notify+wake"
        if target_mode in NOTIFY_WAKE_MODES:
            target_mode = _claim_wake(
                conn, task_id=task_id, platform=platform, chat_id=chat_id,
                thread_id=thread_id or "", notifier_profile=notifier_profile,
                mode=target_mode, takeover=takeover,
            )
        # Boomerang wake level: the card column is the one setting. A boomerang request
        # sets it only once this chat actually holds the wake (Prism 9fe9442a9d4c): a
        # request downgraded to notify must not change how another chat's wakes run.
        if wants_boomerang and target_mode in NOTIFY_WAKE_MODES:
            _set_card_boomerang_wake(conn, task_id, True)
        insert_mode = target_mode
        if requested_mode is not None or (
            existing_mode_row is not None and existing_mode_row["delivery_mode"] != target_mode
        ):
            requested_mode = target_mode
        # ``delivery_metadata`` merges supplied routing anchors into an existing
        # row so re-subscribing never discards them (upstream semantics).
        existing = conn.execute(
            "SELECT delivery_metadata FROM kanban_notify_subs "
            "WHERE task_id = ? AND platform = ? AND chat_id = ? AND thread_id = ?",
            (task_id, platform, chat_id, thread_id or ""),
        ).fetchone()
        existing_metadata = (
            _decode_notify_delivery_metadata(existing["delivery_metadata"]) if existing else {}
        )
        merged_metadata = dict(existing_metadata or {})
        if delivery_metadata:
            merged_metadata.update(delivery_metadata)
        if chat_type:
            # The column defaults to 'dm' when no type is given; the metadata copy records that a
            # caller really supplied one, which the notifier's route gate takes as evidence.
            merged_metadata["chat_type"] = chat_type
        metadata_json = _encode_notify_delivery_metadata(merged_metadata) if merged_metadata else None
        conn.execute(
            """
            INSERT OR IGNORE INTO kanban_notify_subs
                (task_id, platform, chat_id, thread_id, user_id, user_id_alt,
                 chat_type, scope_id, notifier_profile, delivery_mode,
                 delivery_metadata, created_at, last_event_id, made)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    COALESCE((SELECT MAX(id) FROM task_events WHERE task_id = ?), 0), lower(hex(randomblob(8))))
            """,
            (
                task_id,
                platform,
                chat_id,
                thread_id or "",
                user_id,
                user_id_alt,
                insert_chat_type,
                scope_id,
                notifier_profile,
                insert_mode,
                metadata_json,
                now,
                task_id,
            ),
        )
        if chat_type:
            # Explicit chat_type is last-write-wins on re-subscribe.
            conn.execute(
                """
                UPDATE kanban_notify_subs
                   SET chat_type = ?
                 WHERE task_id = ? AND platform = ? AND chat_id = ? AND thread_id = ?
                """,
                (chat_type, task_id, platform, chat_id, thread_id or ""),
            )
        if notifier_profile:
            # Self-heal legacy rows that predate notifier ownership.
            conn.execute(
                """
                UPDATE kanban_notify_subs
                   SET notifier_profile = ?, conversation_id = NULL
                 WHERE task_id = ? AND platform = ? AND chat_id = ? AND thread_id = ?
                   AND (notifier_profile IS NULL OR notifier_profile = '')
                """,
                (notifier_profile, task_id, platform, chat_id, thread_id or ""),
            )
        if user_id:
            # Self-heal the participant identity, same fill-a-hole rule as
            # chat_type / notifier_profile above. Load-bearing beyond tidiness:
            # the wake injector rebuilds the creator's scope from this column
            # (gateway/kanban_watchers.py), and build_session_key() omits the
            # participant segment when it is absent. An identity-less row
            # therefore wakes a SECOND session key for the same chat — one no
            # human can send to, so /reasoning and /model overrides set by the
            # user never reach it. Because this INSERT is OR IGNORE, a later
            # subscribe from a turn that DOES carry an identity is the only
            # chance to repair a row written before the identity was plumbed.
            #
            # Fill-a-hole ONLY: never repoint a sub that already names a
            # participant, or a second user subscribing in the same chat would
            # hijack the first user's notification lane.
            conn.execute(
                """
                UPDATE kanban_notify_subs
                   SET user_id = ?, conversation_id = NULL
                 WHERE task_id = ? AND platform = ? AND chat_id = ? AND thread_id = ?
                   AND (user_id IS NULL OR user_id = '')
                """,
                (user_id, task_id, platform, chat_id, thread_id or ""),
            )
        if user_id_alt:
            # Same fill-a-hole rule, one level deeper. ``build_session_key``
            # keys the participant on ``user_id_alt or user_id``, so on an
            # alt-keyed platform this column — not ``user_id`` — is what the
            # wake must reproduce.
            #
            # Gated on the row being identity-less in BOTH columns rather than
            # just this one. Backfilling the alt id onto a row that already
            # names a DIFFERENT ``user_id`` would repoint that row's lane to
            # another participant, which is precisely the hijack the ``user_id``
            # guard above exists to prevent: the pair is one identity and must
            # be healed as a unit, never interleaved.
            conn.execute(
                """
                UPDATE kanban_notify_subs
                   SET user_id_alt = ?, conversation_id = NULL
                 WHERE task_id = ? AND platform = ? AND chat_id = ? AND thread_id = ?
                   AND (user_id_alt IS NULL OR user_id_alt = '')
                   AND (user_id IS NULL OR user_id = '' OR user_id = ?)
                """,
                (user_id_alt, task_id, platform, chat_id, thread_id or "",
                 user_id or ""),
            )
        if scope_id:
            # Workspace scope is a property of the CHAT, not of a participant,
            # so healing it can never repoint someone's lane — but keep it
            # fill-a-hole anyway: a row that already names a scope came from a
            # real turn in that workspace, and a differing value means the
            # chat_id is ambiguous across workspaces, which is a condition to
            # preserve for diagnosis rather than silently overwrite.
            conn.execute(
                """
                UPDATE kanban_notify_subs
                   SET scope_id = ?, conversation_id = NULL
                 WHERE task_id = ? AND platform = ? AND chat_id = ? AND thread_id = ?
                   AND (scope_id IS NULL OR scope_id = '')
                """,
                (scope_id, task_id, platform, chat_id, thread_id or ""),
            )
        if requested_mode is not None:
            # Explicit delivery_mode is last-write-wins on re-subscribe, after
            # the single-waker resolution above.
            conn.execute(
                """
                UPDATE kanban_notify_subs
                   SET delivery_mode = ?
                 WHERE task_id = ? AND platform = ? AND chat_id = ? AND thread_id = ?
                """,
                (requested_mode, task_id, platform, chat_id, thread_id or ""),
            )
        if metadata_json:
            # Refresh the routing anchor for duplicate subscriptions.
            conn.execute(
                """
                UPDATE kanban_notify_subs
                   SET delivery_metadata = ?
                 WHERE task_id = ? AND platform = ? AND chat_id = ? AND thread_id = ?
                """,
                (metadata_json, task_id, platform, chat_id, thread_id or ""),
            )
    record_home(conn, task_id)
    return outcome


def resubscribe_home(conn: sqlite3.Connection, task_id: str, *, seen: Optional[int] = None) -> None:
    """In the transaction that takes a card out of ``done``/``archived``: subscribe its home chat again, as a create
    from that chat does. The gateway removed the row after it delivered the close (``NOTIFY_SUB_FINAL_STATUSES``).
    Resolved from the card's home and not from a copy of the old row, so a card closed under any version gets it.
    ``seen``: the newest event the chat is not owed; None: the card's newest. A home that is no chat gets no row, and
    a failure costs the reopen nothing but the row."""
    try:
        # A row still here may be one the gateway is about to remove: it names the row by the ``made`` it read.
        if conn.execute("UPDATE kanban_notify_subs SET made = lower(hex(randomblob(8))) WHERE task_id = ?",
                        (task_id,)).rowcount:
            return
        from agent.runtime_scope import bind_profile_scope
        from tools.kanban_tools import _redirect_excluded_chat, routable_home_target
        from hermes_cli.profiles import get_profile_dir, profile_matches_home

        session_id, boomerang = conn.execute("SELECT session_id, boomerang_wake FROM tasks WHERE id = ?",
                                             (task_id,)).fetchone()
        target = routable_home_target(session_id, wake=True if boomerang else None)
        if target is None:
            return
        # The excluded chats are those of the home's profile, whichever profile reopens the card. Bound only for another
        # profile: the first bind of a process takes 0.5 s, and the board is locked here.
        owner = target["notifier_profile"]
        with (nullcontext() if profile_matches_home(owner)
              else bind_profile_scope(get_profile_dir(owner), hydrate_secrets=False)):
            target = _redirect_excluded_chat(task_id, target)
        if target is None:
            return
        add_notify_sub(conn, task_id=task_id, **target)
        if seen is not None:
            conn.execute("UPDATE kanban_notify_subs SET last_event_id = ? WHERE task_id = ?", (seen, task_id))
    except Exception as exc:  # health: allow BLE001 -- a subscription never fails the reopen; logged
        _kb._log.warning("kanban: %s reopened, its home chat not subscribed (%s: %s)", task_id, type(exc).__name__, exc)


def subscribe_chat(task_id: str, board: Optional[str], fields: Mapping[str, Any]) -> bool:
    """Subscribe the chat named by ``fields`` (``add_notify_sub`` keywords) to a card just created from that chat.
    Asked of the board's home when the board is away (``kanban_coordinator.READERS``)."""
    from hermes_cli import kanban_coordinator as kco
    if kco.away() is not None:
        return bool(kco.at_home("subscribe", task_id=task_id, board=board, fields=dict(fields)))
    if board:
        conn = _kbc.connect(board=board)
    else:
        # The CLI may have derived the board (--parent/--continues/--workspace-of, or a
        # --board after the verb); the card itself says where it landed (Prism 35e770f2b096).
        from hermes_cli import kanban_db_board_registry as _kbr
        # locate() returns a pin raw; expand ~ as kanban_db_path() does (Prism ab54f29e6449).
        conn = _kbc.connect(db_path=Path(_kbr.locate(task_id)[1]).expanduser())
    try:
        mine = (fields["platform"], fields["chat_id"], fields.get("thread_id") or "")
        if any((sub["platform"], sub["chat_id"], sub["thread_id"] or "") == mine for sub in list_notify_subs(conn, task_id)):
            # An idempotent create can run this path again. Keep the existing row's explicit
            # delivery policy instead of overwriting it with the automatic notify+wake default.
            return True
        add_notify_sub(conn, task_id=task_id, **fields)
        return True
    finally:
        conn.close()


def dedupe_notify_subs(conn: sqlite3.Connection, *, apply: bool = False) -> list[dict]:
    """Cards holding more than one notify subscription per platform.

    Keeps the card's home-session chat when one of the rows is it, else the
    oldest row; the rest are dropped when ``apply`` is True. One dict per
    (card, platform): ``task_id``, ``platform``, ``kept``, ``dropped``,
    ``reason`` (``home`` | ``oldest``).
    """
    groups = conn.execute(
        "SELECT task_id, LOWER(platform) AS plat FROM kanban_notify_subs"
        " GROUP BY task_id, LOWER(platform) HAVING COUNT(*) > 1"
        " ORDER BY task_id"
    ).fetchall()
    out: list[dict] = []
    for g in groups:
        subs = [
            dict(r) for r in conn.execute(
                "SELECT * FROM kanban_notify_subs WHERE task_id = ?"
                " AND LOWER(platform) = ? ORDER BY created_at, rowid",
                (g["task_id"], g["plat"]),
            )
        ]
        home = card_home_chat(conn, g["task_id"], subs[0].get("notifier_profile"))
        keep = next((x for x in subs if _sub_matches_chat(x, home)), None)
        reason = "home" if keep is not None else "oldest"
        keep = keep or subs[0]
        drop = [x for x in subs if x is not keep]
        if apply:
            with _kbc.write_txn(conn):
                _drop_notify_subs(conn, drop)
        brief = lambda x: {"platform": x["platform"], "chat_id": x["chat_id"],
                           "thread_id": x.get("thread_id") or ""}
        out.append({
            "task_id": g["task_id"], "platform": g["plat"], "reason": reason,
            "kept": brief(keep), "dropped": [brief(x) for x in drop],
        })
    return out


def _notify_profile_filter(
    notifier_profiles: Optional[Iterable[str]],
    *,
    include_unowned: bool,
) -> tuple[str, list[str]]:
    """Build an optional SQL predicate for notification profile ownership."""
    if notifier_profiles is None:
        return "", []

    profiles = sorted({str(p).strip() for p in notifier_profiles if str(p).strip()})
    clauses: list[str] = []
    params: list[str] = []
    if profiles:
        clauses.append("notifier_profile IN (" + ",".join("?" for _ in profiles) + ")")
        params.extend(profiles)
    if include_unowned:
        clauses.append("notifier_profile IS NULL OR notifier_profile = ''")
    if not clauses:
        return "0", []
    return "(" + ") OR (".join(clauses) + ")", params


def list_notify_subs(
    conn: sqlite3.Connection,
    task_id: Optional[str] = None,
    *,
    notifier_profiles: Optional[Iterable[str]] = None,
    include_unowned: bool = False,
) -> list[dict]:
    """List subscriptions, optionally restricted to notifier profile owners.

    No ``notifier_profiles`` -> all subscriptions. Gateway notifiers pass the
    profiles they own so they cannot claim another gateway's events;
    ``include_unowned`` (dispatch owner) covers legacy rows without a stamp.
    """
    owner_where, owner_params = _notify_profile_filter(
        notifier_profiles, include_unowned=include_unowned,
    )
    where: list[str] = []
    params: list[Any] = []
    if task_id is not None:
        where.append("task_id = ?")
        params.append(task_id)
    if owner_where:
        where.append(owner_where)
        params.extend(owner_params)
    sql = "SELECT * FROM kanban_notify_subs"
    if where:
        sql += " WHERE " + " AND ".join(f"({clause})" for clause in where)
    out: list[dict] = []
    for row in conn.execute(sql, params).fetchall():
        item = dict(row)
        if "delivery_metadata" in item:
            item["delivery_metadata"] = _decode_notify_delivery_metadata(item.get("delivery_metadata"))
        out.append(item)
    return out


def count_notify_subs(
    db_path: Optional[Path] = None,
    *,
    board: Optional[str] = None,
    notifier_profiles: Optional[Iterable[str]] = None,
    include_unowned: bool = False,
    platform: Optional[str] = None,
    chat_id: Optional[str] = None,
    thread_id: Optional[str] = None,
) -> int:
    """Count ``kanban_notify_subs`` rows via a read-only connection — the
    notifier's cheap zero-subscription early exit. Unlike :func:`connect` it
    never creates the file, runs init/migration or opens writable; WAL rows are
    still visible so a fresh sub is never missed. Missing DB / missing table
    counts as zero; platform matches case-insensitively (as notifier routing),
    chat/thread exactly. Raises :class:`sqlite3.Error` if the DB exists but is
    unreadable — callers pick their own fallback.
    """
    path = db_path if db_path is not None else _kb.kanban_db_path(board=board)
    if not path.exists():
        return 0
    owner_where, owner_params = _notify_profile_filter(
        notifier_profiles, include_unowned=include_unowned,
    )
    clauses: list[str] = []
    params: list[Any] = []
    if owner_where:
        clauses.append(f"({owner_where})")
        params.extend(owner_params)
    for clause, value in (
        ("LOWER(platform) = LOWER(?)", platform),
        ("chat_id = ?", chat_id),
        ("thread_id = ?", thread_id),
    ):
        if value is not None:
            clauses.append(clause)
            params.append(value)
    query = "SELECT COUNT(*) FROM kanban_notify_subs"
    if clauses:
        query += " WHERE " + " AND ".join(clauses)
    resolved = path.resolve()

    def _count() -> int:
        conn = sqlite3.connect(resolved.as_uri() + "?mode=ro", uri=True)
        try:
            try:
                row = conn.execute(query, params).fetchone()
            except sqlite3.OperationalError as exc:
                if "no such table" in str(exc).lower():
                    return 0
                raise
            return int(row[0]) if row else 0
        finally:
            conn.close()

    # Every gateway calls this for every board every notifier tick; reopening an idle board
    # rewrites its -shm on disk each time (t_2cfa2782). Unchanged board -> remembered count.
    from hermes_cli import sqlite_quiet_memo
    return sqlite_quiet_memo.read(resolved, ("count_notify_subs", query, tuple(params)), _count)


def remove_notify_sub(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    platform: str,
    chat_id: str,
    thread_id: Optional[str] = None,
    made: Optional[str] = None,
) -> bool:
    """``made``: only the row inserted with that ``made`` is removed (``""``: a row older than the column). A caller
    that decided on a row it read earlier (the notifier, at the end of a batch) names it so: by the time the delete
    runs, the chat may have left and subscribed again, and that row is another subscription."""
    with _kb.write_txn(conn):
        cur = conn.execute(
            "DELETE FROM kanban_notify_subs " + _SUB_KEY_WHERE + " AND (? IS NULL OR COALESCE(made, '') = ?)",
            (*_sub_key(task_id, platform, chat_id, thread_id), made, made),
        )
    return cur.rowcount > 0


def retarget_notify_subs(
    conn: sqlite3.Connection, *, platform: str, from_chat_ids: Iterable[str], to_chat_id: str,
) -> int:
    """Re-key subscriptions bound to any of ``from_chat_ids`` onto ``to_chat_id`` (cursor and open claim kept: a batch
    nobody delivered goes to the new chat), returning how many moved. A row whose new key already exists is dropped:
    the owner's own subscription wins."""
    ids = sorted({c for c in from_chat_ids if c and c != to_chat_id})
    if not ids:
        return 0
    moved = 0
    with _kb.write_txn(conn):
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            where = f"LOWER(platform) = LOWER(?) AND chat_id IN ({','.join('?' * len(chunk))})"
            cards = [r[0] for r in conn.execute(
                f"SELECT DISTINCT task_id FROM kanban_notify_subs WHERE {where}", (platform, *chunk))]
            moved += conn.execute(
                f"UPDATE OR IGNORE kanban_notify_subs SET chat_id = ?, conversation_id = NULL WHERE {where}",
                (to_chat_id, platform, *chunk),
            ).rowcount
            record_home(conn, *cards)
            conn.execute(f"DELETE FROM kanban_notify_subs WHERE {where}", (platform, *chunk))
    return moved


def purge_stale_done_notify_subs(conn: sqlite3.Connection, *, max_age_days: int = 30) -> int:
    """Delete notify subs whose task sat in ``done``/``blocked`` untouched for
    longer than ``max_age_days`` (``<= 0`` disables); returns rows deleted.

    Subs survive ``done`` because a reopened task must still notify its origin,
    which accumulates forever on never-archiving boards. ``blocked`` is
    abandoned (unlike ``backlog``/``ready``) so it reaps on the same clock. Age
    = latest event, else ``completed_at``, else ``created_at`` — any activity,
    including a reopen, exempts the sub.

    The notifier keeps subscriptions alive through ``done`` because a completed task can be reopened (review
    corrections, continuation) and the reopened cycle must still notify its origin session. On boards that
    never archive, that retention would otherwise accumulate subscription rows forever — each one scanned
    every notifier tick. This GC bounds that: a task that has been ``done`` with no new events for the
    retention window is treated as settled and its subscriptions are purged. ``blocked`` tasks
    (circuit-breaker trips, dead workers) are reaped on the same clock — they are abandoned, not idle,
    unlike a ``backlog``/``ready`` card that is merely waiting for pickup (#100955).
    """
    try:
        days = int(max_age_days)
    except (TypeError, ValueError):
        days = 30
    if days <= 0:
        return 0
    cutoff = int(time.time()) - days * 86400
    with _kb.write_txn(conn):
        cur = conn.execute(
            "DELETE FROM kanban_notify_subs WHERE task_id IN ("
            " SELECT t.id FROM tasks t"
            " WHERE t.status IN ('done', 'blocked')"
            " AND COALESCE("
            "  (SELECT MAX(e.created_at) FROM task_events e"
            "   WHERE e.task_id = t.id),"
            "  t.completed_at, t.created_at, 0"
            " ) < ?)",
            (cutoff,),
        )
    return int(cur.rowcount or 0)


def _notify_cursor(
    conn: sqlite3.Connection, task_id: str, platform: str, chat_id: str, thread_id: Optional[str],
) -> Optional[int]:
    """``last_event_id`` of one subscription row, or ``None`` when unsubscribed."""
    row = conn.execute(
        "SELECT last_event_id FROM kanban_notify_subs " + _SUB_KEY_WHERE,
        _sub_key(task_id, platform, chat_id, thread_id),
    ).fetchone()
    return None if row is None else int(row["last_event_id"])


def unseen_events_for_sub(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    platform: str,
    chat_id: str,
    thread_id: Optional[str] = None,
    kinds: Optional[Iterable[str]] = None,
) -> tuple[int, list[Event]]:
    """Return ``(new_cursor, events)`` with ``id > last_event_id``. The cursor
    is NOT advanced here; call :func:`advance_notify_cursor` after delivery.
    """
    cursor = _notify_cursor(conn, task_id, platform, chat_id, thread_id)
    if cursor is None:
        return 0, []
    out = _events_between(conn, task_id, cursor, None, kinds)
    return max([cursor, *(ev.id for ev in out)]), out


def rows_one_by_one(conn: sqlite3.Connection, row_sql: str, *, ids: Iterable[int] = (), ids_sql: str = "",
                    params: Iterable[Any] = ()) -> Iterator[tuple[int, Any]]:
    """Rows read one at a time, so that a row that cannot be read (a value that does not decode) costs that row and
    not the query: ``(id, row)``, ``(id, None)`` for a row that is gone, ``(id, exception)`` for one that cannot be
    read. The rows are ``ids``, then the ids ``ids_sql`` selects with ``params``; ``row_sql`` reads one by its id."""
    queried = [int(row[0]) for row in conn.execute(ids_sql, tuple(params)).fetchall()] if ids_sql else []
    for row_id in [*ids, *queried]:
        try:
            yield row_id, conn.execute(row_sql, (row_id,)).fetchone()
        except sqlite3.Error as exc:
            yield row_id, exc


def _events_between(conn: sqlite3.Connection, task_id: str, after: int, upto: Optional[int],
                    kinds: Optional[Iterable[str]]) -> list[Event]:
    """The card's events with ``after < id <= upto`` (``upto`` None: to the end) of ``kinds`` (None: all)."""
    kind_list = list(kinds) if kinds else []
    q = "SELECT * FROM task_events WHERE task_id = ? AND id > ? "
    params: list[Any] = [task_id, after]
    if upto is not None:
        q += "AND id <= ? "
        params.append(upto)
    if kind_list:
        q += "AND kind IN (" + ",".join("?" * len(kind_list)) + ") "
    return [_kb.Event.from_row(r) for r in conn.execute(q + "ORDER BY id ASC", (*params, *kind_list)).fetchall()]


@dataclass(frozen=True)
class WakeCard:
    """What decides a wake that waited, as the board has it now (:func:`read_wake_card`)."""

    task: Optional[Task]      # None: the card was deleted
    events: list[Event]
    run: Optional[Run]        # the run the wake's own event names
    subs: list[dict]
    waker: Optional[dict]
    comments: list[Comment]
    hold_open: bool           # its operator merge-hold row (``card_held``)


def read_wake_card(task_id: str, event_id: int, *, board: Optional[str] = None) -> WakeCard:
    """The card of the wake on ``event_id``, on a read-only open of ``board``. Raises when it cannot be read."""
    from hermes_cli.kanban_records_pr_state import card_held

    with closing(_kb.connect_readonly(board=board)) as conn:
        conn.row_factory = sqlite3.Row
        # Events first: whatever changes after this read has a newer event than all of these.
        events = _kb.list_events(conn, task_id)
        run_id = next((e.run_id for e in events if e.id == event_id), None)
        return WakeCard(task=_kb.get_task(conn, task_id), events=events,
                        run=_kb.get_run(conn, run_id) if run_id is not None else None,
                        subs=list_notify_subs(conn, task_id), waker=card_waker(conn, task_id),
                        comments=_kb.list_comments(conn, task_id), hold_open=card_held(conn, task_id))


@dataclass(frozen=True)
class Sendback:
    """A send-back event, its card, and the newest run a worker started on the card since (:func:`read_sendback`)."""

    kind: str
    payload: dict
    status: Optional[str]           # None: the card is gone
    run_id: Optional[int] = None    # None: no worker run since
    run_open: bool = False
    run_outcome: Optional[str] = None


def read_sendback(task_id: str, event_id: int, *, board: Optional[str] = None) -> Sendback:
    """The send-back ``event_id`` as the board has it now, on a read-only open. Raises when it cannot be read.

    "Since" is the order of the board's events, not a clock: the run's ``claimed`` event comes after the event that
    returned the card, which for a reviewer's notice is the ``sendback`` event right before it. A claim out of
    ``review`` is a reviewer's run."""
    with closing(_kb.connect_readonly(board=board)) as conn:
        event = conn.execute("SELECT kind, payload FROM task_events WHERE id = ? AND task_id = ?",
                             (event_id, task_id)).fetchone()
        if event is None:
            raise LookupError(f"{task_id} has no event {event_id}")
        card = conn.execute("SELECT status, current_run_id FROM tasks WHERE id = ?", (task_id,)).fetchone()
        returned = conn.execute("SELECT MAX(id) FROM task_events WHERE task_id = ? AND id <= ? "
                                "AND kind IN ('changes_requested', 'sendback')", (task_id, event_id)).fetchone()[0]
        runs = conn.execute("SELECT r.id, r.ended_at, r.outcome, e.payload FROM task_events e "
                            "JOIN task_runs r ON r.id = e.run_id WHERE e.task_id = ? AND e.kind = 'claimed' AND e.id > ? "
                            "ORDER BY e.id DESC", (task_id, returned or event_id)).fetchall()
    found = Sendback(event[0], json.loads(event[1] or "{}"), card[0] if card else None)
    for run_id, ended_at, outcome, claim in runs:
        if json.loads(claim or "{}").get("source_status") != "review":
            is_open = ended_at is None and card is not None and tuple(card) == ("running", run_id)
            return replace(found, run_id=run_id, run_open=is_open, run_outcome=outcome)
    return found


def _grant_refusal(conn: sqlite3.Connection, task_id: str, event_id: int, grant_kind: str, kind: str,
                   digest: str) -> Optional[str]:
    """Why ``digest`` opens nothing for the wake on ``event_id`` now, or None. Only the newest grant of an event counts."""
    newest: dict[str, dict] = {}
    for row in conn.execute("SELECT kind, payload FROM task_events WHERE task_id = ? AND kind IN (?, ?) ORDER BY id",
                            (task_id, grant_kind, kind)):
        payload = json.loads(row["payload"] or "{}")
        if payload.get("claim_event_id") == event_id:
            newest[row["kind"]] = payload
    grant = newest.get(grant_kind)
    if grant is None or not hmac.compare_digest(str(grant["sha256"]), digest):
        return "no grant for this card and event"
    if kind in newest:
        return "its grant is spent: the event has its one answer"
    return "its grant's time is over" if time.time() > grant["expires_at"] else None


def mint_helper_grant(task_id: str, event_id: int, grant_kind: str, kind: str, digest: str, seconds: float, *,
                      board: Optional[str] = None) -> None:
    """Record the grant of the helper for the wake on ``event_id``. An event the card does not have, or one that has
    its answer (``kind``), gets none."""
    with _kbc.connect_closing(board=board) as conn, _kb.write_txn(conn):
        if conn.execute("SELECT 1 FROM task_events WHERE id = ? AND task_id = ?", (event_id, task_id)).fetchone() is None:
            raise ValueError(f"event {event_id} is not one of {task_id}")
        for row in conn.execute("SELECT payload FROM task_events WHERE task_id = ? AND kind = ?", (task_id, kind)):
            if json.loads(row["payload"] or "{}").get("claim_event_id") == event_id:
                raise ValueError(f"event {event_id} has its helper's answer already")
        _kb._append_event(conn, task_id, grant_kind, {"claim_event_id": event_id, "sha256": digest,
                                                      "expires_at": time.time() + seconds})


def helper_grant_refusal(task_id: str, event_id: int, grant_kind: str, kind: str, digest: str, *,
                         board: Optional[str] = None) -> Optional[str]:
    """:func:`_grant_refusal` on a read of its own."""
    with _kbc.connect_closing(board=board, readonly=True) as conn:
        return _grant_refusal(conn, task_id, event_id, grant_kind, kind, digest)


def write_helper_answer(task_id: str, event_id: int, grant_kind: str, kind: str, digest: str, record: dict, *,
                        board: Optional[str] = None) -> bool:
    """Append the one ``kind`` event that answers the wake on ``event_id``, which spends the grant ``digest`` names.
    False, and nothing written, when that grant opens nothing: the event has its answer, or it is another's."""
    with _kbc.connect_closing(board=board) as conn, _kb.write_txn(conn):
        if _grant_refusal(conn, task_id, event_id, grant_kind, kind, digest):
            return False
        _kb._append_event(conn, task_id, kind, record)
    return True


def record_attachment_read(conn: sqlite3.Connection, task_id: str, attachment_id: int, *, by: str,
                           user: str = "") -> None:
    """One ``attachment_read`` event: who was handed the bytes, never what they are or where they lie (t_4948f32a).
    ``user``: who is signed in to ``by``, if known. A delegate child may read, so it may also leave this row:
    fixed payload, no card state."""
    _, session_id = _kb._task_actors.event_writer("attachment_read")
    lift = _kb.delegated_child_write(conn) if _kb._is_delegated_child() else nullcontext()
    with lift, _kb.write_txn(conn, journals=True):
        _kb._append_event(conn, task_id, "attachment_read",
                          {"attachment_id": attachment_id, "by": by, "session": session_id, **({"user": user} if user else {})})


def board_events_after(cursor: Optional[int], *, board: Optional[str] = None,
                       conn: Optional[sqlite3.Connection] = None) -> list:
    """``[new cursor, events]`` of a board's ``task_events`` with ``id > cursor``, at most 200, payloads decoded
    (``cursor`` None: the current tail and no events). Read on ``conn``, else on a read-only open of ``board``."""
    if conn is None:
        with _kbc.connect_closing(board=board, readonly=True) as opened:
            return board_events_after(cursor, board=board, conn=opened)
    if cursor is None:
        tail = conn.execute("SELECT COALESCE(MAX(id), 0) AS m FROM task_events", ()).fetchall()
        return [int(tail[0]["m"]) if tail else 0, []]
    rows = conn.execute("SELECT id, task_id, run_id, kind, payload, created_at FROM task_events WHERE id > ? "
                        "ORDER BY id ASC LIMIT 200", (cursor,)).fetchall()
    events = []
    for r in rows:
        try:
            payload = json.loads(r["payload"]) if r["payload"] else None
        except ValueError:
            payload = None
        events.append({**dict(r), "payload": payload})
    return [rows[-1]["id"] if rows else cursor, events]


@dataclass(frozen=True)
class OpenClaim:
    """``kanban_notify_subs.open_claim``: the batch a claimant took and has not settled. It is written with the cursor
    move, and gone with the advance or the rewind that ends the batch, so a claimant killed in between leaves it.
    Its text is unique (``no`` counts the claimant's claims): whoever holds it can tell its own claim from any other."""

    old_cursor: int
    new_cursor: int
    at: int
    no: int
    tries: int      # how many gateways have claimed this batch, this one included
    claimant: str

    def __str__(self) -> str:
        return f"{self.old_cursor}:{self.new_cursor}:{self.at}:{self.no}:{self.tries}:{self.claimant}"

    @classmethod
    def parse(cls, raw: Optional[str]) -> Optional[OpenClaim]:
        try:
            old, new, at, no, tries, claimant = str(raw or "").split(":", 5)
            return cls(int(old), int(new), int(at), int(no), int(tries), claimant)
        except ValueError:
            return None


def _swap_claim(conn: sqlite3.Connection, key: tuple, *, held: Optional[str], claim: Optional[str], cursor: int,
                at: Optional[int] = None) -> bool:
    """The one writer of ``open_claim``, always with the cursor: ``held``, the exact claim the caller read or made
    (None: the row had none), becomes ``claim``. False, one log line and nothing written when the row has another claim
    by now, is gone, or (``at``) its cursor is somewhere else."""
    done = conn.execute(
        "UPDATE kanban_notify_subs SET last_event_id = ?, open_claim = ? " + _SUB_KEY_WHERE
        + " AND open_claim IS ? AND last_event_id = COALESCE(?, last_event_id)",
        (int(cursor), claim, *key, held, at)).rowcount > 0
    if not done:
        _claim_lost(key, held)
    return done


def _claim_lost(key: tuple, held: Optional[str]) -> None:
    _kb._log.info("kanban notify: claim %s of %s on %s is not the stored one any more; nothing changed",
                  held, key[0], key[1])


def claim_unseen_events_for_sub(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    platform: str,
    chat_id: str,
    thread_id: Optional[str] = None,
    kinds: Optional[Iterable[str]] = None,
    stamp: Optional[str] = None,
    take_over: Optional[str] = None,
    wake: Optional[dict] = None,
    inside: Optional[Callable[[sqlite3.Connection, list[Event]], None]] = None,
) -> tuple[int, int, list[Event]]:
    """Atomically claim unseen events for one subscription.

    Returns ``(old_cursor, new_cursor, events)``; when events are returned the
    row's ``last_event_id`` has already been advanced inside ``BEGIN IMMEDIATE``,
    so concurrent gateway watchers on the same board DB serialize on SQLite's
    writer lock and only the first claims a given event range. Callers send the
    events, then leave the cursor or call :func:`rewind_notify_cursor` on
    delivery failure.

    ``stamp`` (an :class:`OpenClaim`'s text after its two cursors): the claim :func:`claim_text` is recorded with the
    cursor move, until the caller advances or rewinds with it. While a row has a claim nothing of it is claimed: a
    second claim would erase the only record of the first batch. ``take_over`` is the ``open_claim`` the caller read
    and may take. Its batch is claimed again as it was, without anything newer: ``stamp`` counts the tries of these
    events. A claim the cursor has left (older code went past it) is cleared, and what is new is claimed.

    ``inside`` is called with the events about to be claimed, in the claim's transaction: what it reads of the board
    is the board as the claim found it (no writer is between the two), and when it raises nothing is claimed.

    With nothing new the write lock is not taken: the notifier asks this for every subscription every few seconds.
    ``take_over`` and ``wake`` can have something to write without a new event, so they always take it.
    """
    key = _sub_key(task_id, platform, chat_id, thread_id)
    kinds = list(kinds) if kinds else None
    if take_over is None and not wake:
        cursor, news = unseen_events_for_sub(conn, task_id=task_id, platform=platform, chat_id=chat_id,
                                             thread_id=thread_id, kinds=kinds)
        if not news:
            return cursor, cursor, []
    with _kb.write_txn(conn):
        row = conn.execute("SELECT last_event_id, open_claim FROM kanban_notify_subs " + _SUB_KEY_WHERE, key).fetchone()
        if row is None:
            return 0, 0, []
        cursor = int(row["last_event_id"])
        if row["open_claim"] != take_over:
            _claim_lost(key, take_over)
            return cursor, cursor, []
        left = OpenClaim.parse(take_over)
        if left is not None and left.new_cursor == cursor:
            old_cursor, new_cursor = left.old_cursor, cursor
            events = _events_between(conn, task_id, old_cursor, new_cursor, kinds)
        else:
            old_cursor, events = cursor, _events_between(conn, task_id, cursor, None, kinds)
            new_cursor = events[-1].id if events else cursor
        if wake:
            from hermes_cli import kanban_wakes as wakes

            # Resolution ran outside the board lock. Never charge a replacement subscription.
            current = conn.execute("SELECT conversation_id, delivery_mode FROM kanban_notify_subs "
                                   + _SUB_KEY_WHERE, key).fetchone()
            if tuple(current) != (wake["original"], wake["delivery_mode"]):
                return cursor, cursor, []
            recipient = wake.get("recipient")
            if recipient:
                for alias in wake.get("aliases", ()):
                    # Keep the original receipt and attempt count unless the
                    # survivor already has this cause. Preserve the id, generation
                    # and lease so an in-flight holder can still settle its claim.
                    for old in wakes.open_for(conn, recipient=alias, task_id=task_id):
                        if old.state == "deferred":
                            continue
                        moved = conn.execute("UPDATE OR IGNORE owed_wakes SET recipient=? WHERE id=?",
                                             (recipient, old.id))
                        if not moved.rowcount and not (old.state == "claimed" and old.claim_expires > time.time()):
                            wakes.settle(conn, old.id, expected_gen=old.gen, state="dropped", outcome="merged duplicate")
                for ev in events:
                    if ev.kind in wake["kinds"]:
                        wakes.owe(conn, task_id=task_id, cause_event_id=ev.id, recipient=recipient, trigger=ev.kind)
                # The cursor may already be past a crashed batch. Replay just its wakes,
                # never its passive lines, and leave the old cursor unchanged on put-back.
                if wake["mode"] == "on":
                    pending = wakes.open_for(conn, task_id=task_id, recipient=recipient)
                    now = int(time.time())
                    wake["waiting"] = any(r.state == "claimed" and r.claim_expires > now for r in pending)
                    due = {r.cause_event_id for r in pending if r.cause_event_id <= old_cursor
                           and (r.state == "owed" or (r.state == "claimed" and r.claim_expires <= now))}
                    if due:
                        recovered = [e for e in _events_between(conn, task_id, min(due) - 1, max(due), wake["kinds"])
                                     if e.id in due]
                        wake["replay"] = [e.id for e in recovered]
                        events = recovered + events
        claim = claim_text(old_cursor, new_cursor, stamp) if events else None
        if events and inside is not None:
            inside(conn, events)
        if events or take_over is not None:
            _swap_claim(conn, key, held=take_over, claim=claim, cursor=new_cursor)
        return (old_cursor, new_cursor, events) if events else (cursor, cursor, [])


def notifier_wakes(conn, *, task_id, platform, chat_id, thread_id, action, refs=None,
                   recipient=None, event_ids=(), boot_id=None, reason=None):
    """Board-home operation. A reference is the id and generation this delivery owns."""
    from hermes_cli import kanban_wakes as wakes

    with _kb.write_txn(conn):
        if action == "claim":
            held = {}
            waiting = False
            wakes.reopen_unstarted(conn, task_id=task_id, recipient=recipient, event_ids=event_ids)
            for row in wakes.open_for(conn, recipient=recipient, task_id=task_id):
                if row.cause_event_id not in event_ids or row.state == "deferred":
                    continue
                if wakes.claim(conn, row.id, holder="notifier", boot_id=boot_id,
                               expected_gen=row.gen, lease_s=300):
                    held[str(row.cause_event_id)] = [row.id, row.gen + 1, row.attempts + 1]
                else:
                    waiting = True
            return held, waiting
        if action == "reconcile":
            # JSON was fsynced before the defer CAS. Complete that exact transition
            # after a crash; a newer generation belongs to a different delivery.
            # The answer is the references this payload still holds: only those may be settled with it.
            owned = []
            for ref in refs:
                wid, gen, _ = ref
                row = conn.execute("SELECT state, gen FROM owed_wakes WHERE task_id=? AND id=?",
                                   (task_id, wid)).fetchone()
                if row and (tuple(row) == ("deferred", gen) or tuple(row) == ("claimed", gen - 1) and wakes.defer(
                        conn, wid, expected_gen=gen - 1, not_before=0, reason="pending")):
                    owned.append(ref)
            return owned
        for wid, gen, _ in refs:
            if action == "deferred":
                wakes.defer(conn, wid, expected_gen=gen, not_before=0, reason=reason)
            elif action == "retry":
                conn.execute("UPDATE owed_wakes SET state='owed', gen=gen+1, holder=NULL, holder_boot_id=NULL, "
                             "claim_expires=NULL, updated_at=? WHERE id=? AND gen=? AND state='claimed'",
                             (int(time.time()), wid, gen))
            else:
                wakes.settle(conn, wid, expected_gen=gen, state=action, outcome=reason or action)


def claim_text(old_cursor: int, new_cursor: int, stamp: Optional[str]) -> Optional[str]:
    """The ``open_claim`` that ``claim_unseen_events_for_sub`` recorded for ``stamp`` with these cursors."""
    return f"{old_cursor}:{new_cursor}:{stamp}" if stamp else None


def _result_names_files(conn: sqlite3.Connection, task_id: str) -> bool:
    """False when the card's current ``result`` was written by a chat member who may not name files of this machine
    (``kanban_slash_surface.handoff_payload``): the notifier reads the result when it sends, whoever wrote it last."""
    for row in conn.execute("SELECT kind, payload FROM task_events WHERE task_id = ? AND kind IN ('completed', 'edited') "
                            "ORDER BY id DESC", (task_id,)):
        payload = _kb._json_dict(row["payload"])
        if row["kind"] == "completed" or "result_len" in payload:   # a title edit leaves the result alone
            return payload.get("deliver_files") is not False
    return True


def task_and_result_files(conn: sqlite3.Connection, task_id: str) -> tuple[Any, bool]:
    """The card, and whether files its result names may be sent, from one snapshot: a result written in between would
    vouch for the text read before it."""
    own = not conn.in_transaction
    if own:
        conn.execute("BEGIN")
    try:
        task = _kb.get_task(conn, task_id)
        return task, not (task and task.result) or _result_names_files(conn, task_id)
    finally:
        if own and conn.in_transaction:
            conn.execute("ROLLBACK")


def give_up_claim(
    conn: sqlite3.Connection, *, task_id: str, platform: str, chat_id: str, thread_id: Optional[str] = None,
    claim: str, kinds: Iterable[str],
) -> None:
    """End the batch of ``claim`` as failed: the cursor stays behind it and a comment on the card names its events, in
    one write. Nothing when the row has another claim by now."""
    left = OpenClaim.parse(claim)
    if left is None:
        return
    with _kb.write_txn(conn):
        if not _swap_claim(conn, _sub_key(task_id, platform, chat_id, thread_id), held=claim, claim=None,
                           cursor=left.new_cursor, at=left.new_cursor):
            return
        named = ", ".join(f"{ev.id} ({ev.kind})" for ev in
                          _events_between(conn, task_id, left.old_cursor, left.new_cursor, kinds))
        _kb.add_comment(
            conn, task_id, "kanban-notifier",
            f"Notification given up: {left.tries} gateway processes ended while they delivered this card's events "
            f"{named} to {platform}:{chat_id}. "
            "The line may have posted up to that many times; no wake is owed from here for these events. "
            "Later events are delivered as usual.")


def advance_notify_cursor(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    platform: str,
    chat_id: str,
    thread_id: Optional[str] = None,
    new_cursor: int,
    claim: Optional[str] = None,
) -> bool:
    """End a delivered batch: its ``claim`` goes, the cursor is behind it and never moves back. False when ``claim``
    (None: no claim) is not what the row has: another gateway took the batch over, or the row moved to another chat."""
    with _kb.write_txn(conn):
        cursor = _notify_cursor(conn, task_id, platform, chat_id, thread_id)
        return _swap_claim(conn, _sub_key(task_id, platform, chat_id, thread_id), held=claim, claim=None,
                           cursor=max(int(new_cursor), cursor or 0))


def record_notify_ping(
    conn: sqlite3.Connection, *, task_id: str, platform: str, chat_id: str,
    thread_id: Optional[str] = None, event_id: int,
) -> None:
    """Checkpoint a sent ping independently of the retryable wake cursor."""
    with _kb.write_txn(conn):
        conn.execute(
            "UPDATE kanban_notify_subs SET last_ping_event_id = MAX(last_ping_event_id, ?) "
            + _SUB_KEY_WHERE,
            (int(event_id), *_sub_key(task_id, platform, chat_id, thread_id)),
        )


def rewind_notify_cursor(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    platform: str,
    chat_id: str,
    thread_id: Optional[str] = None,
    claimed_cursor: int,
    old_cursor: int,
    claim: Optional[str] = None,
) -> bool:
    """Undo a claim when delivery fails. The CAS guard only rewinds if no later
    notifier advanced the row or took over ``claim``, so retries never clobber newer progress.
    """
    with _kb.write_txn(conn):
        return _swap_claim(conn, _sub_key(task_id, platform, chat_id, thread_id), held=claim, claim=None,
                           cursor=old_cursor, at=claimed_cursor)


def rewind_notify_cursors(conn: sqlite3.Connection, claims: Iterable[Mapping[str, Any]]) -> None:
    """:func:`rewind_notify_cursor` for each of ``claims`` (its keyword arguments) in one transaction."""
    with _kb.write_txn(conn):
        for c in claims:
            _swap_claim(conn, _sub_key(c["task_id"], c["platform"], c["chat_id"], c["thread_id"]), held=c["claim"],
                        claim=None, cursor=c["old_cursor"], at=c["claimed_cursor"])


def rehome_card(
    conn: sqlite3.Connection, task_id: str, sid: str, row: Optional[Mapping[str, Any]],
    target: Any, *, notifier_profile: Callable[[], str], send: Any = None,
) -> bool:
    """Stamp ``sid`` as the card's home and MOVE its subscription to the home's
    chat (``target``, a ``HomeTarget``; ``row`` its state.db session row): every
    chat the card leaves is dropped and gets one pointer line (t_5b6e3fc2).
    ``notifier_profile()`` is called only when the session row names no profile:
    the CLI's resolver can scan every board (Prism 8ae275941655).
    False = unknown id. The CLI entry point is ``kanban.rehome_apply``."""
    from hermes_cli import kanban_home_move as khm

    before = list_notify_subs(conn, task_id)
    prev = conn.execute("SELECT session_id FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if prev is None:
        return False
    try:
        origin = json.loads((row or {}).get("origin_json") or "{}")
    except (TypeError, ValueError):
        origin = {}
    origin = origin if isinstance(origin, dict) else {}
    # Resolve the profile BEFORE the home write: a resolver that raises must
    # leave session_id, subs and events untouched (Prism 511ff17f6669).
    profile = origin.get("profile") or notifier_profile()
    if not _kb.set_task_session(conn, task_id, sid):
        return False
    # Carry the wake across the move (t_0060c051), ONLY into a fresh row: the
    # rows this subscribe replaces (same platform, another chat) are dropped,
    # so a card whose waker is among them would otherwise come back
    # notify-only. When the card already has a row in the destination chat,
    # pass None (main's behaviour): promoting that row in place would keep its
    # own participant and wake the wrong session. Platforms compare
    # case-insensitively, as admission does.
    dest = (target.platform.lower(), target.chat_id, target.thread_id or "")
    fresh = not any(
        (str(s["platform"]).lower(), s["chat_id"], s["thread_id"] or "") == dest
        for s in list_notify_subs(conn, task_id))
    waker = card_waker(conn, task_id) if fresh else None
    carried = (waker["delivery_mode"] if waker is not None
               and str(waker["platform"]).lower() == dest[0] else None)
    add_notify_sub(
        conn, task_id=task_id,
        platform=target.platform, chat_id=target.chat_id,
        thread_id=target.thread_id or None,
        chat_type=origin.get("chat_type") or None,
        user_id=origin.get("user_id") or None,
        user_id_alt=origin.get("user_id_alt") or None,
        scope_id=origin.get("scope_id") or None,
        notifier_profile=profile,
        delivery_mode=carried,
    )
    khm.finish_move(conn, task_id, prev_session=prev[0] if prev else None, sid=sid,
                    target=target, row=row, before=before, send=send)
    return True


# --- the home of a card (ontology D3, slice D3-09; switch ``records.card_homes``) -----------------------------------
# ``tasks.session_id`` names the session that owned the card last, and a session ends at the next ``/new``. The home
# columns name the chat. A write of ``session_id`` empties them in its own transaction, whatever the switch says, and
# the conversations of the card's subscriptions with them (:func:`home_changed`), so none describes an earlier home. A
# write that fills in who a subscription names empties its conversation too, for the same reason.
# :func:`record_home` fills them after the commit: no other writer waits for the conversation store, and a store that
# cannot be read costs the card nothing but the columns. A home that is recorded stays: a session that another chat
# resumes later does not take its cards along, and a child that inherits the session inherits the recorded chat.
#
# ``home_kind`` NULL: not recorded (the switch was off, or a store could not be read). ``conversation`` with no id:
# the stores were read, and the session belongs to no conversation they know. ``backfill-homes`` fills in both.

HOMES = "card_homes"
HOME_NOT_RECORDED = "home_kind = NULL, home_conversation_id = NULL, home_actor_id = NULL"
_NEW_CONVERSATION = "(a new one)"   # in a dry run only


@dataclass(frozen=True)
class CardHome:
    kind: str    # conversation | operator | none; "" = not recorded
    conversation_id: Optional[str] = None
    actor_id: Optional[str] = None


def homes_mode() -> Mode:
    from hermes_cli import record_switch

    return record_switch.mode(HOMES)


def creator_columns() -> dict[str, Optional[str]]:
    """Who is creating a card: the session its ``created`` event names, and ``minted_by.class``. Never changed later."""
    if homes_mode() == "off":
        return {}
    return {"creator_session_id": _kb._event_actor()[1], "creator_class": _kb.classify_create_origin()}


def inherited_home(conn: sqlite3.Connection, card_id: Optional[str]) -> dict[str, Optional[str]]:
    """The home columns of a new card that takes its session from *card_id*: the chat recorded there. Its session may
    run in another chat by now. Empty when no chat is recorded there: then the session decides."""
    if not card_id or homes_mode() == "off":
        return {}
    row = conn.execute("SELECT home_conversation_id FROM tasks WHERE id = ? AND home_kind = 'conversation'",
                       (card_id,)).fetchone()
    return {"home_kind": "conversation", "home_conversation_id": row[0]} if row and row[0] else {}


# session -> the ids of its chat, as the computer that asks knows them (``kanban_coordinator._as_caller``). Its gateway
# writes the conversation store; the board's home may have none, or an old copy.
forwarded_chats: dict[str, tuple[str, ...]] = {}


def caller_chat(session_id: str) -> tuple[str, ...]:
    """The ids of the chat that calls from *session_id*, the live one first; empty when none is known. Raises
    ``ConversationConflict`` and ``ConversationStoreUnavailable``."""
    # One transcript can be current in two chats. Only the bound route can
    # distinguish them; never borrow another gateway turn's environment.
    from gateway.session_context import bound_session_key
    from hermes_cli import conversations

    if session_id in forwarded_chats:
        return forwarded_chats[session_id]
    key = bound_session_key()
    if not key and not _kb._process_is_gateway() and _kb._ambient_session_env("HERMES_SESSION_ID") == session_id:
        key = _kb._ambient_session_env("HERMES_SESSION_KEY")
    cid = conversations.of_session(session_id, session_key=key or None)
    return (cid, *sorted(conversations.ids_for(cid) - {cid})) if cid else ()


def conversation_ids(session_ids: Iterable[str]) -> Optional[frozenset[str]]:
    """None means legacy comparison. An ambiguous or unknown caller owns no typed chat."""
    from hermes_cli import conversations

    if homes_mode() != "on":
        return None
    ids: set[str] = set()
    try:
        for sid in session_ids:
            try:
                ids.update(caller_chat(sid))
            except conversations.ConversationConflict:
                continue
    except conversations.ConversationStoreUnavailable:
        return None
    return frozenset(ids)


class SessionsUnreadable(RuntimeError):
    """A profile's sessions could not be read. Never evidence that a session does not exist."""


def _session_row(session_id: str) -> tuple[str, Optional[dict]]:
    """``(profile, its source and session_key)`` of a session, from the first profile that has it. Raises
    ``SessionsUnreadable`` when none has it and one could not be asked."""
    from hermes_cli.profiles import get_profile_dir, list_profile_names

    broken: list[str] = []
    for name in list_profile_names():
        path = Path(get_profile_dir(name)) / "state.db"
        if not path.is_file():
            continue
        try:
            row = _kb.peek_session(path, session_id, "source, session_key")
        except (sqlite3.Error, OSError) as exc:   # one profile's broken store must not hide the others
            _kb._log.warning("kanban records: %s: the sessions of profile %s are unreadable (%s)", HOMES, name, exc)
            broken.append(name)
            continue
        if row is not None:
            return name, {"source": row[0], "session_key": row[1]}
    if broken:
        raise SessionsUnreadable(f"session {session_id} may be in a profile that cannot be read: {', '.join(broken)}")
    return "", None


def _conversation_of(session_id: str, *, create: bool, calling: bool) -> Optional[str]:
    """The conversation of a session. One that the gateway has not listed (it ended before the store existed, or its
    ``/new`` was a moment ago) is found by its chat's key. A CLI or TUI session has no chat: it gets a conversation
    here (``create``), unless ``records.conversations`` is off. *calling*: the session is the caller's own, so when two
    chats run it, it is the one that calls, not the one that resumed it last. Raises ``ConversationStoreUnavailable`` and
    ``SessionsUnreadable``."""
    from gateway.session_policy import SURFACES
    from session_keys import profile_from_session_key
    from hermes_cli import conversations, record_switch

    lost: Optional[Exception] = None
    try:
        if calling and (chat := caller_chat(session_id)):
            return chat[0]
        if found := conversations.of_session(session_id):
            return found
    except conversations.ConversationConflict as exc:   # two chats have run it: its row names the one that has it now
        _kb._log.info("kanban records: %s: %s", HOMES, exc)
    except conversations.ConversationStoreUnavailable as exc:
        if conversations.conversations_db_path().exists():
            raise
        lost = exc   # no store yet: only a CLI or TUI session may start one
    profile, row = _session_row(session_id)
    key = (row or {}).get("session_key")
    if key and lost is None:
        # A profile with a gateway of its own writes ``agent:main:`` keys too: only another name says whose key it is.
        named = profile_from_session_key(key)
        if found := conversations.of_key(key, profile=named if named and named != "default" else profile):
            return found
    if row and row["source"] in {*SURFACES, "local", "desktop"} and record_switch.mode("conversations") != "off":
        if not create:
            return _NEW_CONVERSATION
        from gateway.config import Platform   # here: gateway.session loads the agent, 0.4 s of a `kanban create`
        from gateway.session import SessionSource

        return conversations.upsert(SessionSource(platform=Platform.LOCAL, chat_id="cli", chat_type="dm"),
                                    profile=profile, session_key=None, session_id=session_id)
    if lost is not None:
        raise lost
    return None


def home_of(session_id: Optional[str], *, create: bool = True, calling: bool = False) -> CardHome:
    """The home that a ``tasks.session_id`` stands for. Raises as :func:`_conversation_of` does."""
    sid = str(session_id or "").strip()
    if not sid or _kb.is_unhomed(sid):
        return CardHome("none")
    if _kb.is_operator_home(sid):
        return CardHome("operator", actor_id=sid.removeprefix(_kb.OPERATOR_HOME_PREFIX))
    return CardHome("conversation", _conversation_of(sid, create=create, calling=calling))


def _sub_conversation(sub: Mapping[str, Any], chats: Iterable[Conversation], home_id: Optional[str]) -> Optional[str]:
    """The one conversation at a subscription's address, else None: #logs is a chat that nobody talks in. Where each
    member of a chat has a conversation of their own, the card's home decides, else the row's user: a wake goes to that
    member's own conversation, not to one that the chat shares."""
    platform = str(sub["platform"]).lower()
    chat, thread = str(sub["chat_id"]), str(sub["thread_id"] or "")
    if platform == "discord" or thread == chat:   # a Discord thread is a chat, as in conversations._describe
        chat, thread = thread or chat, ""
    users = {str(u) for u in (sub["user_id"], sub["user_id_alt"]) if u}
    profile, scope = sub["notifier_profile"], sub["scope_id"]
    found = [c for c in chats
             if (c.platform, c.chat_id, c.thread_id) == (platform, chat, thread)
             and (not profile or c.profile == profile)
             and (not scope or not c.scope_id or c.scope_id == scope)
             and (not users or not c.participant_id or users & {c.participant_id, c.participant_alt_id})]
    if any(c.conversation_id == home_id for c in found):
        return home_id
    found = [c for c in found if users & {c.participant_id, c.participant_alt_id}] or found
    return found[0].conversation_id if len(found) == 1 else None


def home_changed(conn: sqlite3.Connection, task_id: str) -> None:
    """In the transaction that wrote ``session_id`` and emptied the home. The home decides which conversation of a chat
    a subscription means (:func:`_sub_conversation`), so those are told again as well."""
    conn.execute("UPDATE kanban_notify_subs SET conversation_id = NULL WHERE task_id = ? AND conversation_id IS NOT NULL",
                 (task_id,))
    record_home(conn, task_id)


def record_home(conn: sqlite3.Connection, *task_ids: str) -> None:
    """Once the caller's transaction commits (now, when none is open), record the home of these cards and the
    conversations of their subscriptions. Never fails the caller."""
    if not task_ids or homes_mode() == "off":
        return

    def fill() -> None:
        try:
            from hermes_cli.kanban import _caller_session_id

            homes = HomeFiller(conn, caller=_caller_session_id())
            for task_id in task_ids:
                homes.fill(task_id)
        except Exception as exc:  # health: allow BLE001 -- the card is committed: too late to fail it; logged
            _kb._log.warning("kanban records: %s of %s not recorded (%s: %s)", HOMES, ", ".join(task_ids[:5]),
                             type(exc).__name__, exc)
    _kbc.on_commit(conn, fill)


class HomeFiller:
    """Fills the empty home columns of cards, and the conversations of their subscriptions."""

    def __init__(self, conn: sqlite3.Connection, *, apply: bool = True, caller: Optional[str] = None) -> None:
        self._conn, self._apply, self._caller = conn, apply, caller
        self._homes: dict[Optional[str], CardHome] = {}
        self._chats: Optional[list[Conversation]] = None

    def _home(self, session_id: Optional[str]) -> CardHome:
        if session_id not in self._homes:
            self._homes[session_id] = home_of(session_id, create=self._apply,
                                              calling=bool(session_id) and session_id == self._caller)
        return self._homes[session_id]

    def fill(self, task_id: str) -> tuple[CardHome, CardHome, list[tuple[dict, Optional[str]]]]:
        """``(the home that was recorded, the home now, [(subscription, its new conversation)])``: the subscriptions
        whose conversation changes, and with None those that have none. Raises when a store cannot be read."""
        from hermes_cli.conversations import ConversationStoreUnavailable

        row = self._conn.execute("SELECT session_id, home_kind, home_conversation_id, home_actor_id FROM tasks "
                                 "WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            return CardHome(""), CardHome(""), []
        have = home = CardHome(row[1] or "", row[2], row[3])
        if have in (CardHome(""), CardHome("conversation")):
            home = self._home(row[0])
        found: list[tuple[dict, Optional[str]]] = []
        lost: Optional[Exception] = None
        try:
            for sub in list_notify_subs(self._conn, task_id):
                known = sub["conversation_id"]
                cid = self._chat_of(sub, home) or known   # what was known once is worth more than nothing
                if not cid or cid != known:
                    found.append((sub, cid))
        except (ConversationStoreUnavailable, SessionsUnreadable) as exc:   # an operator's card has a home all the same
            lost = exc
        if self._apply and (home != have or any(cid for _, cid in found)):
            self._write(task_id, row[0], home if home != have else None, found)
        if lost is not None:
            raise lost
        return have, home, found

    def _write(self, task_id: str, session_id: Optional[str], home: Optional[CardHome],
               found: list[tuple[dict, Optional[str]]]) -> None:
        with _kbc.write_txn(self._conn):
            if self._conn.execute("SELECT 1 FROM tasks WHERE id = ? AND session_id IS ?",
                                  (task_id, session_id)).fetchone() is None:
                return   # another process re-homed the card meanwhile: it records its own
            if home is not None:
                self._conn.execute("UPDATE tasks SET home_kind = ?, home_conversation_id = ?, home_actor_id = ? "
                                   "WHERE id = ?", (home.kind, home.conversation_id, home.actor_id, task_id))
            self._conn.executemany(
                "UPDATE kanban_notify_subs SET conversation_id = ? " + _SUB_KEY_WHERE,
                [(cid, *_sub_key(task_id, sub["platform"], sub["chat_id"], sub["thread_id"]))
                 for sub, cid in found if cid])

    def _chat_of(self, sub: dict, home: CardHome) -> Optional[str]:
        from hermes_cli import conversations

        if str(sub["platform"]).lower() == "tui":   # its chat_id is the session itself
            return sub["conversation_id"] or self._home(sub["chat_id"]).conversation_id
        if self._chats is None:
            self._chats = conversations.live()
        return _sub_conversation(sub, self._chats, home.conversation_id)


def owner_profile(session_id: str) -> str:
    """The profile that owns a session, "" when none does: from its conversation in ``on``, else (and for a session in
    no conversation) by a look into every profile's store. ``shadow`` compares the two."""
    from hermes_cli import conversations

    mode, known = homes_mode(), ""
    if mode != "off":
        try:
            found = conversations.of_session(session_id)
            chat = conversations.get(found) if found else None
            known = chat.profile if chat else ""
        except (conversations.ConversationStoreUnavailable, conversations.ConversationConflict) as exc:
            _kb._log.info("kanban records: %s: no owner of session %s from its conversation (%s)", HOMES, session_id, exc)
    if mode == "on" and known:
        return known
    old = _kb.session_owner_profile(session_id) or ""
    if known and known != old:
        _kb._log.warning("record_mismatch name=%s key=%s field=notifier_profile old=%r new=%r", HOMES, session_id,
                         old, known)
    return old


def _fill_creator(conn: sqlite3.Connection, task_id: str, *, apply: bool) -> bool:
    """Take the creator of a card from before the switch from its ``created`` event. True: there was one to write."""
    row = conn.execute(
        "SELECT e.actor_session_id, e.payload FROM tasks t JOIN task_events e ON e.task_id = t.id AND e.kind = 'created' "
        "WHERE t.id = ? AND t.creator_session_id IS NULL AND t.creator_class IS NULL ORDER BY e.id LIMIT 1",
        (task_id,)).fetchone()
    try:
        minted = (json.loads(row[1] or "{}").get("minted_by") or {}).get("class") if row else None
    except (ValueError, AttributeError):
        minted = None
    if row is None or not (row[0] or minted):
        return False
    if apply:
        with _kbc.write_txn(conn):
            conn.execute("UPDATE tasks SET creator_session_id = ?, creator_class = ? WHERE id = ?",
                         (row[0], minted, task_id))
    return True


def backfill_homes(conn: sqlite3.Connection, *, apply: bool) -> tuple[dict[str, int], list[str]]:
    """Home, creator and conversations of the open cards: counts, and a line for each one that could not be resolved.
    Safe to repeat. Raises ``ConversationStoreUnavailable``."""
    homes = HomeFiller(conn, apply=apply)
    counts = dict.fromkeys(("cards", "homes", "conversation", "operator", "none", "no_conversation", "unreadable",
                            "creators", "subs", "subs_without", "wakes_without"), 0)
    lines: list[str] = []
    for task_id, session_id in conn.execute(
            f"SELECT id, session_id FROM tasks WHERE status NOT IN {_CLOSED} ORDER BY id").fetchall():
        counts["cards"] += 1
        counts["creators"] += _fill_creator(conn, task_id, apply=apply)
        try:
            had, home, subs = homes.fill(task_id)
        except SessionsUnreadable as exc:
            counts["unreadable"] += 1
            lines.append(f"not recorded: {task_id} {exc}")
            continue
        if home != had:
            counts["homes"] += 1
            counts[home.kind] += 1
        if home == CardHome("conversation"):
            counts["no_conversation"] += 1
            lines.append(f"no conversation: {task_id} session={session_id}")
        for sub, found in subs:
            wakes = (sub["delivery_mode"] or "notify") in NOTIFY_WAKE_MODES
            counts["subs" if found else "subs_without"] += 1
            if wakes and not found:
                counts["wakes_without"] += 1
                lines.append(f"wakes without a conversation: {task_id} {sub['platform']}:{sub['chat_id']}")
    return counts, lines


def main(argv: Optional[list[str]] = None) -> int:
    from hermes_cli import record_switch
    from hermes_cli.conversations import ConversationStoreUnavailable

    p = argparse.ArgumentParser(prog="python -m hermes_cli.kanban_db_notify")
    p.add_argument("verb", choices=("backfill-homes",))
    p.add_argument("--board", default=None)
    p.add_argument("--apply", action="store_true", help="write the columns (without it: count and list)")
    args = p.parse_args(argv)
    if args.apply and homes_mode() == "off":
        print(f"records.{HOMES} is off: set it to 'shadow' first, or what happens after the backfill is not recorded",
              file=sys.stderr)
        return 2
    if args.apply and record_switch.mode("conversations") == "off":
        print("records.conversations is off: set it to 'shadow' first, or cards whose chat it does not hold are recorded "
              "without one", file=sys.stderr)
        return 2
    try:
        with closing(_kbc.connect(board=args.board, readonly=not args.apply)) as conn:
            counts, lines = backfill_homes(conn, apply=args.apply)
    except ConversationStoreUnavailable as exc:
        print(f"the conversation store cannot be read, so no home can be told: {exc}\n"
              "set records.conversations to 'shadow' and let the gateway write it first", file=sys.stderr)
        return 1
    print(*lines, ("" if args.apply else "dry run: ") + " ".join(f"{k}={v}" for k, v in counts.items()), sep="\n")
    return 1 if counts["unreadable"] else 0


# Late-bound origin namespace (see module docstring); imported LAST so this
# module is fully populated before ``kanban_db`` imports from it.
from hermes_cli import kanban_db as _kb
from hermes_cli import kanban_db_connect as _kbc

if __name__ == "__main__":
    from hermes_cli import kanban_db_notify   # the copy that kanban_db imported

    sys.exit(kanban_db_notify.main())
