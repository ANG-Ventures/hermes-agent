"""Kanban notifier: claim terminal task events per subscription and deliver them.

``GatewayKanbanWatchersMixin._kanban_notifier_watcher`` owns the loop, the GC
cadence and the delivery; the per-tick claim it calls (``_notifier_collect``)
lives here, with the board on this computer or on its home. ``_KanbanNotification``
is the per-subscription delivery the loop does not use.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import re
import socket
import sqlite3
import time
from functools import lru_cache, partial
from pathlib import Path
import weakref
from typing import Any, Callable, Optional

from agent.i18n import t

from gateway import kanban_operator_home as _oph, kanban_wake_freshness
from gateway.inbound_record import off_loop, share_as_stored
from gateway.kanban_home_link import held_unread, unit_key
from gateway.kanban_notify_failures import format_timed_out_notice, is_capped_error
from gateway.kanban_watchers_common import _to_thread_process_service, logger
from gateway.wake import session_owned_by_profile
from hermes_cli.conversations import ConversationStoreUnavailable
from hermes_cli.kanban_board_ref import BoardRef, swept
from hermes_cli.kanban_db_busy_cap import busy_wait_capped


def _kbc():
    from hermes_cli import kanban_db_connect
    return kanban_db_connect


def _kbn():
    from hermes_cli import kanban_db_notify
    return kanban_db_notify


def _pin_first():
    """Machine-flow board resolution: env pins outrank the enumerated slug.

    The slug here came from ``list_boards()``, not from a user — on a box whose
    env pins ``HERMES_KANBAN_DB`` every board must resolve to the pinned file
    or the notifier reads per-slug DBs nobody writes (see
    ``kanban_db.pin_first_board_resolution``)."""
    from hermes_cli import kanban_db
    return kanban_db.pin_first_board_resolution()

# "status" covers dashboard drag-drop and `_set_status_direct()`.
# ``review_requested`` wakes the origin like a block but is not one;
# the task is not archived so later review cycles keep notifying.
TERMINAL_KINDS = ("completed", "blocked", "gave_up", "crashed", "timed_out", "stalled", "status", "archived", "unblocked", "block_loop_detected", "review_requested", "changes_requested")
# Kinds that hand a decision back to the origin, which must take a turn.
# status/archived/unblocked are bookkeeping.
_WAKE_KINDS = ("completed", "gave_up", "crashed", "timed_out", "blocked", "review_requested", "changes_requested", "block_loop_detected")


def diagnostic_event(ev) -> bool:
    """Infrastructure attention is distinct from an explicit owner decision."""
    if ev.kind in {"crashed", "timed_out", "gave_up"}:
        return True
    if ev.kind in {"blocked", "block_loop_detected"}:
        return (ev.payload or {}).get("kind") != "needs_input"
    return ev.kind == "status" and (ev.payload or {}).get("status") in {"blocked", "triage"}
# Consecutive send failures (adapter raised OR reported SendResult(success=False))
# before a sub is dropped as a dead chat. 12 ≈ 60s at the 5s cadence: a transient
# API outage must not permanently unsubscribe a live review-gate channel.
# Subscriptions are removed only when the task reaches the irreversible archived status. ``done`` is
# reversible in review/controller flows, so removing its subscription would silence a later reopen. We used
# to also unsub on any terminal event kind (gave_up / crashed / timed_out / blocked), but that silently
# dropped the user out of the loop whenever the dispatcher respawned the task: a worker that crashes, gets
# reclaimed, runs again, and crashes a second time would only notify on the first crash because the
# subscription was deleted after the first event. Same shape as the reblock-after-unblock cycle that PR
# #22941 fixed for `blocked`. Keeping the subscription alive until the task is archived lets the cursor
# (advanced atomically by claim_unseen_events_for_sub) handle dedup, and any retry-loop event reaches the
# user. Per-subscription send-failure counter. Adapter.send raising means the chat is dead (deleted, bot
# kicked, etc.) — after N consecutive send failures the sub is dropped so we don't spin against a dead chat
# every 5 seconds forever. A genuinely dead chat still drops, just ~60s later — a fine trade for an
# unattended gate where a false drop means silent work pileup.
MAX_SEND_FAILURES = 12

_LOCAL_PATH_RE = re.compile(r"(?<![\w:/])(?:/(?:Users|home|private|tmp|var|etc|workspace)/[^\s,;]+|" r"[A-Za-z]:\\[^\s,;]+)")


def _safe_review_reason(value: Any, limit: int = 160) -> str:
    """Return a mobile-friendly review reason safe for external delivery."""
    from agent.redact import redact_sensitive_text

    reason = redact_sensitive_text("" if value is None else str(value), force=True, redact_url_credentials=True)
    reason = " ".join(_LOCAL_PATH_RE.sub("[local path]", reason).split())
    if len(reason) > limit:
        reason = reason[: limit - 1].rstrip() + "…"
    return reason


def _wake_scope_id(adapter: Any, sub: dict) -> Optional[str]:
    """Return the tenant scope (Slack workspace) a subscription's wake keys to.

    ``build_session_key()`` includes ``scope_id`` on multi-tenant platforms,
    so the wake must carry the same scope as inbound messages. Persisted
    ``delivery_metadata`` wins (it records the creating scope); the adapter's
    live chat → scope map only covers rows without metadata. ``None`` means
    unscoped, matching an unscoped platform's key.
    """
    delivery_meta = sub.get("delivery_metadata")
    if isinstance(delivery_meta, dict):
        for key in ("scope_id", "guild_id", "slack_team_id", "team_id"):
            value = delivery_meta.get(key)
            if value:
                return str(value)
    resolver = getattr(adapter, "scope_id_for_chat", None)
    if not callable(resolver):
        return None
    try:
        resolved = resolver(str(sub.get("chat_id") or ""))
    except Exception as exc:
        # An adapter-side lookup failure yields no scope, never an error.
        logger.debug("kanban notifier: scope lookup failed for chat %s: %s", sub.get("chat_id"), exc, exc_info=True)
        return None
    return str(resolved) if resolved else None


_ANCHORLESS_WARNED: set[tuple] = set()

# Chat types whose ``chat_id`` is the thread's own id, not the conversation it lives in: only those
# rows need a recorded ``parent_chat_id`` to be placed under a channel-level route.
_THREAD_CHAT_TYPES = frozenset({"thread", "forum", "forum_post", "forum-post", "topic"})


def _chat_type_of(sub: dict, metadata: dict) -> str:
    """The subscription's chat type, normalized; ``""`` when the row records none."""
    return str(sub.get("chat_type") or metadata.get("chat_type") or "").strip().lower()


def _warn_anchorless_thread_sub_once(sub: dict, platform: str) -> None:
    """A thread-shaped subscription without ``parent_chat_id`` cannot match a channel-level
    ``profile_routes`` entry, so the fail-closed route gate skips it on every tick. Say so ONCE per
    row at WARNING — a subscription that can never deliver was invisible below DEBUG (#110919)."""
    metadata = sub.get("delivery_metadata") or {}
    thread_like = bool(sub.get("thread_id")) or _chat_type_of(sub, metadata) in _THREAD_CHAT_TYPES
    if not thread_like or metadata.get("parent_chat_id"):
        return
    key = (sub.get("task_id"), platform, sub.get("chat_id"), sub.get("thread_id") or "")
    if key in _ANCHORLESS_WARNED:
        return
    _ANCHORLESS_WARNED.add(key)
    logger.warning(
        "kanban notifier: subscription for %s on %s thread %s has no parent_chat_id anchor and matched no "
        "profile route; it will not be delivered. Re-subscribe with `hermes kanban notify-subscribe ... "
        "--parent-chat-id <channel id> [--guild-id <guild id>]`.",
        sub.get("task_id"), platform, sub.get("chat_id"),
    )


_UNROUTABLE_WARNED: set[tuple] = set()


def _warn_unroutable_sub_once(sub: dict, platform: Any, message: str, *extra_args: Any) -> None:
    """A routed subscription the credential gate fail-closes is a permanent dead-end: delivery
    rewinds every tick with only a DEBUG line. Say so ONCE per row at WARNING, mirroring
    ``_warn_anchorless_thread_sub_once`` (#115460)."""
    key = (sub.get("task_id"), platform, sub.get("chat_id"), sub.get("thread_id") or "")
    if key in _UNROUTABLE_WARNED:
        return
    _UNROUTABLE_WARNED.add(key)
    logger.warning(message, sub.get("task_id"), getattr(platform, "value", platform),
                   sub.get("chat_id"), *extra_args)


def _platform_names(mapping: Any) -> set[str]:
    """Lower-cased platform names of an adapters mapping (Platform enums or strings)."""
    return {getattr(platform, "value", str(platform)).lower() for platform in mapping}


def live_platform_names(runner: Any) -> set[str]:
    """The platforms *runner* can post to with the primary's adapters, one behind its relay included."""
    from gateway.config import Platform
    from gateway.relay.obligation_replay import relay_fronted_platforms, relay_platform_ready
    relay = runner.adapters.get(Platform.RELAY)
    return _platform_names(runner.adapters) | _platform_names(
        platform for platform in relay_fronted_platforms(relay) if relay_platform_ready(relay, platform))


def ready_relay(runner: Any, platform: Any, profile: Optional[str]) -> Any:
    """The relay that fronts *platform* for *profile*, while its link is up. During an outage there is no adapter, so
    an event stays unclaimed: a failed send counts towards dropping its subscription."""
    from gateway.relay.obligation_replay import relay_platform_ready
    relay = runner._fronting_relay(platform, profile)
    return relay if relay is not None and relay_platform_ready(relay, platform) else None


def _default_is_elsewhere(runner: Any, owner_profile: Optional[str]) -> bool:
    """Whether ``owner_profile`` is the default profile and this gateway runs another one. ``_adapters_for_profile``
    reads the name ``default`` as "the primary bot", which on a ``hermes -p <name>`` gateway is <name>'s: it would
    answer for a subscription the default profile's own gateway delivers (t_1ca9d727)."""
    if owner_profile != "default" or "default" in (getattr(runner, "_profile_adapters", None) or {}):
        return False
    return (getattr(runner, "_primary_profile_name", None) or runner._active_profile_name() or "default") != "default"


def _adapter_for_subscription(runner: Any, platform: Any, sub: dict, owner_profile: Optional[str]) -> Any:
    """Resolve a durable route without turning a missing secondary bot into primary authority."""
    adapter = runner._authorization_adapter(platform, owner_profile) or ready_relay(runner, platform, owner_profile)
    config = getattr(runner, "config", None)
    if not getattr(config, "multiplex_profiles", False):
        return None if _default_is_elsewhere(runner, owner_profile) else adapter
    # The primary's relay is the primary bot too: what it borrows it to passes the route gate below.
    primary = runner.adapters.get(platform) or ready_relay(runner, platform, None)
    if adapter is not None and adapter is not primary:
        return adapter
    profile = owner_profile or getattr(runner, "_kanban_notifier_profile", None)
    primary_profile = getattr(runner, "_primary_profile_name", None) or runner._active_profile_name()
    profile = profile or primary_profile
    # A profile holding its OWN adapter for this platform is an independent credential boundary —
    # ``_authorization_adapter`` already answered for it, so the primary never stands in. Adapters
    # on OTHER platforms do not gate this one: the primary bot is the only credential serving the
    # pinned chat, for inbound turns and for these notifications alike (#115460).
    own_adapters = (getattr(runner, "_profile_adapters", {}) or {}).get(profile) or {}
    if getattr(platform, "value", str(platform)).lower() in _platform_names(own_adapters):
        return None
    metadata = sub.get("delivery_metadata") or {}
    guild = metadata.get("scope_id") or metadata.get("guild_id")
    parent = metadata.get("parent_chat_id")
    chat, thread = sub.get("chat_id"), sub.get("thread_id") or None
    user_id = sub.get("user_id") or None
    chat_type = _chat_type_of(sub, metadata)
    thread_like = bool(thread) or chat_type in _THREAD_CHAT_TYPES
    # The anchor a channel route may stand in for. Only a KNOWN non-thread ``chat_type`` proves
    # ``chat`` is the conversation a thread lives in: a DM or a channel carries its own parent, so
    # only a route that really names that chat may claim it — standing the ROUTE's chat in instead
    # let any channel route on the platform match itself and refuse a DM thread the default profile
    # owns (#151520). Known means supplied by the subscriber (``add_notify_sub`` copies it into the
    # metadata): the row column defaults to 'dm' when none was given, so a CLI Discord thread row
    # storing the thread's own id in ``chat_id`` would read as hosted. Such a row, and an untyped
    # legacy one, has no knowable parent and the ordered gate keeps its historical assumption: an
    # earlier channel route is never skipped (#110919).
    stated_type = str(metadata.get("chat_type") or "").strip().lower()
    hosted_parent = chat if thread_like and stated_type and stated_type not in _THREAD_CHAT_TYPES else None
    # Preserve canonical route order, including equal-specificity ties. An older
    # row missing an anchor must not skip a potentially winning route. Reuse the
    # route's matcher (including platform-specific identity aliases), not a second
    # hand-maintained equality implementation.
    for route in getattr(config, "profile_routes", None) or []:
        if route.matches(platform.value, guild_id=guild, chat_id=chat,
                         thread_id=thread, parent_chat_id=parent, user_id=user_id):
            if route.profile != profile:
                _warn_unroutable_sub_once(
                    sub, platform,
                    "kanban notifier: subscription for %s on %s chat %s is stamped with profile %s but a "
                    "profile_routes entry pins that chat to profile %s; it will not be delivered. "
                    "Re-subscribe with `hermes kanban notify-subscribe ... --notifier-profile %s`.",
                    profile, route.profile, route.profile)
                return None
            from gateway.run import _multiplex_profile_homes
            served = {name for name, _home in _multiplex_profile_homes(config)}
            return primary if profile in served else None
        if route.matches(platform.value, guild_id=guild or route.guild_id, chat_id=chat,
                         thread_id=thread,
                         parent_chat_id=parent or hosted_parent or (route.chat_id if thread_like else None),
                         user_id=user_id or route.user_id):
            return None
    # A stateless (api_server) subscription carries a RAW session id, not a routable chat, so no
    # profile_routes entry can anchor it — and a platform-wide api_server route would deny the
    # default profile's own api_server destinations. The shared listener mirrors /p/<profile>/ for
    # every served profile, so the owner's own session store is the proof: authorize exactly the
    # session that lives in the served profile's state.db, never the platform. The default profile
    # keeps the historical fallthrough below (no store read).
    if profile != primary_profile and getattr(platform, "value", platform) == "api_server" \
            and session_owned_by_profile(config, profile, chat):
        return primary
    return primary if profile == primary_profile else None


def _served_wake_profile_for(runner: Any, sub_profile: Optional[str]) -> Optional[str]:
    """The subscription's profile when *runner* is a multiplexer serving it, else ``None``.

    ``None`` keeps the historical path: a standalone ``hermes -p <name>`` gateway owns its own
    listener and key, so its api_server wakes keep using the HTTP self-post.
    """
    if not sub_profile:
        return None
    if not getattr(getattr(runner, "config", None), "multiplex_profiles", False):
        return None
    return sub_profile


def _served_profile_scope(runner: Any, platform: Any, sub: dict, sub_profile: Optional[str]):
    """Enter the subscription owner's runtime scope under multiplex (yields the served profile
    name), else a no-op (yields ``None``). Shared by ``_KanbanNotification`` and the fork's
    ``_kanban_notifier_watcher`` loop body so pings, artifact uploads, the wake text and the
    in-process api_server wake all read the SUBSCRIBER profile's config.

    The profile is resolved by this call, not on entry: ``ProfileRouteRejected`` for a profile the
    multiplexer no longer serves reaches the caller before any ping or wake (#154610)."""
    served_profile = _served_wake_profile_for(runner, sub_profile)
    if not served_profile:
        return contextlib.nullcontext()
    from gateway.run import _async_profile_runtime_scope
    from gateway.session import SessionSource
    source = SessionSource(platform=platform, chat_id=sub["chat_id"], profile=served_profile)
    return _entered_as(served_profile, _async_profile_runtime_scope(runner._resolve_profile_home_for_source(source)))


def _refused_subscriber(runner: Any, platform: Any, sub: dict, sub_profile: Optional[str]) -> Optional[str]:
    """``"parked"`` / ``"deleted"`` when the multiplexer does not serve the subscription's profile, else
    ``None``. A parked profile may be served again, so the caller rewinds without spending the failure
    budget; a deleted one counts (#154610)."""
    from gateway.profile_routing import ProfileRouteRejected
    try:
        _served_profile_scope(runner, platform, sub, sub_profile)
    except ProfileRouteRejected:
        from hermes_cli.profiles import profile_exists
        return "parked" if profile_exists(sub_profile) else "deleted"
    return None


@contextlib.asynccontextmanager
async def _entered_as(served_profile: str, scope: Any):
    async with scope:
        yield served_profile


# --- The board on another computer (hermes_cli.kanban_coordinator READERS) ---
# A gateway whose board is away keeps routing and delivering; what reads or writes the board runs on its home.

SUB_OPS = frozenset({"advance_notify_cursor", "rewind_notify_cursor", "remove_notify_sub", "record_notify_ping",
                     "give_up_claim", "notifier_wakes"})


def _sub_key(sub: dict) -> dict:
    return {"task_id": sub["task_id"], "platform": sub["platform"], "chat_id": sub["chat_id"],
            "thread_id": sub.get("thread_id") or ""}


#: A claimant on another computer cannot be asked whether it lives: its claim counts as left after this long.
# limit-reason: longer than any tick measured (minutes); a card's home moves between hosts rarely
FOREIGN_CLAIM_S = 3600

#: A batch whose delivery ends the process would be claimed again at every restart, with all others behind it.
# limit-reason: operator ruling 2026-12-27: the third gateway that dies with a batch is the last that gets it
MAX_CLAIMS = 3


@lru_cache(maxsize=1)
def _claim_host() -> str:
    """This computer in a claim: its id in the fleet host list, whatever its hostname reads (the list has the aliases);
    the short hostname when there is no list or it does not know the name. Read once: a process keeps its name."""
    from gateway.slash_host import this_host
    return this_host()


def claimant_id() -> str:
    """This gateway process, in a subscription's ``open_claim``."""
    from gateway.status import get_current_boot_id
    return f"{_claim_host()}|{get_current_boot_id()}"


_CLAIM_NO = itertools.count(1)


def _stamp(tries: int = 1) -> str:
    """What a claim of this process made now says after its cursors (``kanban_db_notify.OpenClaim``)."""
    return f"{int(time.time())}:{next(_CLAIM_NO)}:{tries}:{claimant_id()}"


def _claimant_lives(claim: Any) -> bool:
    """Whether the gateway process of ``claim`` still runs: on this computer the process table says so."""
    from gateway.status import _pid_exists, is_boot_id_alive
    host, _, boot_id = claim.claimant.partition("|")
    if host != _claim_host():
        return time.time() - claim.at <= FOREIGN_CLAIM_S
    pid, _, started = boot_id.partition(":")
    # No start time: psutil could not read it when the claim was made. The pid alone decides then.
    return is_boot_id_alive(boot_id) if started else pid.isdigit() and _pid_exists(int(pid))


def unwritten_settles(runner: Any) -> set:
    """The claims (``open_claim``) of the batches this process delivered and could not settle on the board. A claim is
    found under any key: the subscription may have moved to another chat during the delivery."""
    if not hasattr(runner, "_kanban_unwritten_settles"):
        runner._kanban_unwritten_settles = set()
    return runner._kanban_unwritten_settles


def slow_settles(runner: Any) -> set:
    """Those of :func:`unwritten_settles` whose retry let the home run into its time limit. The next ticks retry them
    after the others, which then do not wait behind them."""
    if not hasattr(runner, "_kanban_slow_settles"):
        runner._kanban_slow_settles = set()
    return runner._kanban_slow_settles


def _board_slugs_once(kb: Any):
    """Each live board's slug, once per database file: several slugs map to one DB when HERMES_KANBAN_DB pins the
    board path. Call under ``_pin_first()``: on a dispatcher-pinned box each enumerated slug must map to the pinned
    DB, never to that slug's own (empty) physical file."""
    seen_db_paths: set[str] = set()
    for board_meta in kb.sweep_boards():
        slug = board_meta.get("slug") or kb.DEFAULT_BOARD
        db_path = board_meta.get("db_path")
        try:
            resolved_db_path = str(Path(db_path).expanduser().resolve()) if db_path else str(kb.kanban_db_path(slug).resolve())
        except (OSError, RuntimeError, ValueError):
            resolved_db_path = f"slug:{slug}"
        if resolved_db_path in seen_db_paths:
            logger.debug("kanban notifier: skipping duplicate board slug %s for DB %s", slug, resolved_db_path)
            continue
        seen_db_paths.add(resolved_db_path)
        yield slug


class _HomeQuiet:
    """Per board: since when the board's home has let a subscription write to it run into its time limit in this
    tick. The writes to that board after it (one cursor write per delivery) and the owner-wake scan would each wait
    that limit in turn, minutes in which the loop delivers nothing; they fail at once instead, as they would after
    the wait, and are made up like any call that failed. A write to another board is still sent: one board's
    timeout stops no other board's write. The next tick asks again, and so does any call after one time limit has
    passed. Only a write trips it: the facts before them read GitHub on the home and may be slow on a home that
    takes writes."""
    since: dict = {}


def _ask_home(reader: str, pointer: Any, **kwargs: Any) -> Any:
    """``kanban_coordinator.at_home`` for a subscription write (``board`` in ``kwargs``) or the owner-wake scan, which
    reads every board (see :class:`_HomeQuiet`)."""
    from hermes_cli import kanban_coordinator as kco
    since = max((at for board, at in _HomeQuiet.since.items() if "board" not in kwargs or board == kwargs["board"]),
                default=None)
    if since is not None and time.monotonic() - since < kco.NOTIFY_S:
        raise kco.HomeUnanswered(f"{pointer.line()}; it did not answer {time.monotonic() - since:.0f} s "
                                 f"ago in this tick, so {reader} was not sent")
    try:
        return kco.at_home(reader, pointer, **kwargs)
    except kco.HomeUnanswered:
        if "board" in kwargs:
            _HomeQuiet.since[kwargs["board"]] = time.monotonic()
        raise


def sub_op(board: Optional[str], op: str, sub: dict, **extra: Any) -> Any:
    """``kanban_db_notify.<op>`` for one subscription on its board, on the computer that has the board. A cursor write
    ends the claim ``sub`` was claimed with (its ``open_claim``) and no other."""
    from hermes_cli import kanban_coordinator as kco
    from hermes_cli.kanban_db_ioerr import note_board_ioerr
    if op not in SUB_OPS:
        raise ValueError(f"{op} is not a subscription operation")
    if op in ("advance_notify_cursor", "rewind_notify_cursor") and sub.get("open_claim"):
        extra.setdefault("claim", sub["open_claim"])
    if op == "remove_notify_sub" and "made" in sub:
        extra.setdefault("made", sub["made"] or "")       # the row the caller read, not one made since under its key
        kanban_wake_freshness.note_unsubscribed(board, sub["task_id"])
    pointer = kco.away()
    if pointer is not None:
        return _ask_home("notify-sub-op", pointer, board=board, op=op, sub=_sub_key(sub), **extra)
    # Cursor writes are machine flow: the sub's board slug must resolve through the env pin on a
    # dispatcher-pinned box (same as the notifier tick), or advance/rewind land on a per-slug DB the
    # notifier never reads and cursors silently reset.
    # Asked by a gateway elsewhere (this process answers a forwarded call): the wait for the board's lock ends
    # before the asker's does, so a held board is an answer ("locked"), not a silence.
    lock_wait = busy_wait_capped(_HOME_LOCK_WAIT_MS) if kco._served else contextlib.nullcontext()
    with _pin_first(), lock_wait:
        conn = None
        try:
            conn = _kbc().connect(board=board)
            return getattr(_kbn(), op)(conn, **_sub_key(sub), **extra)
        except Exception as exc:
            note_board_ioerr(exc, where=f"notifier:{op}", board=board, conn=conn)
            raise
        finally:
            if conn is not None:
                conn.close()


def rewind_together(board: Optional[str], rows: list[tuple[dict, int, int]]) -> bool:
    """Undo the claims ``(sub, claimed cursor, old cursor)`` of one board in one transaction: all of them or, when it
    raises, none. False: the board is on another computer, whose code may know only the call for one claim."""
    from hermes_cli import kanban_coordinator as kco
    if kco.away() is not None:
        return False
    with _pin_first(), contextlib.closing(_kbc().connect(board=board)) as conn:
        _kbn().rewind_notify_cursors(conn, [
            {**_sub_key(sub), "claimed_cursor": cursor, "old_cursor": old, "claim": sub.get("open_claim") or None}
            for sub, cursor, old in rows])
    return True


def _wake_mode(sub):
    from hermes_cli import record_switch

    if sub.get("conversation_id") and sub.get("delivery_mode") in _kbn().NOTIFY_WAKE_MODES:
        return record_switch.mode("owed_wakes")
    return "off"


def _wake_candidates(conn, sub, mode):
    from hermes_cli import kanban_wakes

    if mode != "on":
        return []
    return sorted({r.recipient for r in kanban_wakes.open_for(conn, task_id=sub["task_id"])
                   if r.state != "deferred"})


def _wake_plan(sub, mode, candidates, chat_of=None):
    # Only the gateway owns conversations. Resolve both the subscription and
    # outstanding recipients before the board takes its writer lock.
    from hermes_cli import conversations

    chat_of = chat_of or conversations.get
    if mode == "off":
        return {}
    cid = sub["conversation_id"]
    chat = chat_of(cid)
    plan = dict(mode=mode, original=cid, delivery_mode=sub["delivery_mode"], kinds=_WAKE_KINDS)
    if chat and chat.state == "live":
        plan.update(recipient=chat.conversation_id, key=chat.session_key, sid=chat.current_session_id)
        plan["aliases"] = [c for c in candidates if c != chat.conversation_id and
                           (target := chat_of(c)) and target.conversation_id == chat.conversation_id]
    return plan


def _claim_batch(conn, sub, how, wake, inside=None):
    """``inside``: ``claim_unseen_events_for_sub``'s check in the claim's transaction (``home_claim``)."""
    result = _kbn().claim_unseen_events_for_sub(
        conn, **_sub_key(sub), kinds=TERMINAL_KINDS, **how, **({"wake": wake} if wake else {}), inside=inside)
    return (*result, wake)


async def take_wakes(d, *, giving_up=False):
    """Claim only at delivery, never while a batch waits behind other sends. ``giving_up``: to end the wakes with the
    batch. One whose helper never started is left alone then: the owner's scan still delivers it."""
    plan = d.get("wake")
    if not plan:
        return
    sub = d["sub"]
    ids = [ev.id for ev in d["events"] if ev.kind in _WAKE_KINDS]
    if not ids:
        return
    held, waiting = {}, False
    if plan.get("recipient"):
        keep = {"reopen": False} if giving_up else {}
        held, waiting = await asyncio.to_thread(sub_op, d["board"], "notifier_wakes", sub, action="claim", **keep,
                                                recipient=plan["recipient"], event_ids=ids, boot_id=claimant_id())
    d["held"] = {int(i): ref for i, ref in held.items()}
    if plan["mode"] == "shadow":
        if set(ids) != set(d["held"]):
            logger.warning("record_mismatch name=owed_wakes key=%s events=%s claimed=%s", sub["task_id"], ids, list(held))
        return
    d["waiting"] = waiting or plan.get("waiting")
    if not plan.get("recipient"):
        logger.warning("kanban notifier: missing conversation %s for %s; passive only", plan["original"], sub["task_id"])
        sub["delivery_mode"] = "notify"
    else:
        sub["_wake_key"] = plan.get("key")
        d["skip_wakes"] = set(ids) - d["held"].keys()


async def finish_wakes(d, action, ids=None, reason=None):
    held = d.get("held") or {}
    selected = [i for i in held if ids is None or i in ids]
    if selected:
        await asyncio.to_thread(sub_op, d["board"], "notifier_wakes", d["sub"], action=action,
                                refs=[held[i] for i in selected], reason=reason)
        for i in selected:
            del held[i]


async def finish_pending(row, action):
    if row.get("wake_refs"):
        return await asyncio.to_thread(sub_op, row["board"], "notifier_wakes", row["sub"], action=action,
                                       refs=row["wake_refs"])


def _has_news(conn: Any, sub: dict) -> bool:
    return bool(_kbn().unseen_events_for_sub(conn, **_sub_key(sub), kinds=TERMINAL_KINDS)[1])


# What a notifier call on the board's home waits for one board's write lock, per try; ``write_txn`` tries six times.
# The asker stops waiting at ``kanban_coordinator.NOTIFY_S``, and an answer that comes later is lost with every board's
# part in it. The board's own limit is 120 s, and writes on the live board have waited 94 s.
_HOME_LOCK_WAIT_MS = 5_000
# What one notifier call on the board's home may wait for locks over all its boards. Half of what the asker waits:
# the rest is for ssh, the start of the process that answers, and the reads.
_HOME_CALL_S = 60.0
_HOME_MIN_WAIT_MS = 50


class BoardsLeftOut:
    """The one place a failure stops in an answer the board's home builds for a gateway elsewhere (the notifier's,
    the owner-wake scan's): the smallest unit that failed costs only itself, and the answer names it in ``left_out``
    so the asking gateway can say so. Inside :meth:`only` with a ``unit`` (one card's subscription, one event row)
    a value that does not decode, cannot be sent or cannot be read costs that unit: the rest of its board is still
    answered. Without one, or when the failure is the board's own (it will not open, it is corrupt, another writer
    holds it past the lock wait), it costs that board's part; the other boards' part is still sent. Not
    ``KanbanBoardAway``: a home that gave the board on answers nothing, and the asker counts that as silence."""

    def __init__(self) -> None:
        self.left_out: dict = {}

    def note(self, slug: str, exc: Exception, unit: str = "") -> str:
        """Record what ``exc`` costs; returns its key in ``left_out``: the board, or one unit of it."""
        whole = not unit or (isinstance(exc, sqlite3.Error) and "decode" not in str(exc).lower())
        key = slug if whole else unit_key(slug, unit)
        self.left_out.setdefault(key, f"{type(exc).__name__}: {exc}"[:300])
        logger.warning("kanban notifier: %s left out of this answer, the next tick asks again: %s",
                       f"board {slug}" if whole else f"{unit} on board {slug}", exc)
        return key

    @contextlib.contextmanager
    def only(self, slug: str, unit: str = ""):
        from hermes_cli.kanban_coordinator import KanbanBoardAway
        try:
            yield
        except KanbanBoardAway:
            raise
        except Exception as exc:  # health: allow BLE001 -- any failure costs the unit it is in, and no other
            self.note(slug, exc, unit)


class _HomeBoards(BoardsLeftOut):
    """The boards one notifier call opens on the board's home. The call has one time budget for locks
    (``_HOME_CALL_S``), split over the boards not opened yet: each board's wait is set before it is opened, so its
    open and first-open checks keep to it too."""

    def __init__(self, stack: contextlib.ExitStack, slugs: list) -> None:
        super().__init__()
        self._stack, self._conns = stack, {}
        self._unopened = set(slugs)
        self._deadline = time.monotonic() + _HOME_CALL_S

    def open(self, slug: str) -> Any:
        if slug not in self._conns:
            share_ms = (self._deadline - time.monotonic()) * 1000 / max(1, len(self._unopened))
            self._unopened.discard(slug)
            kbc = _kbc()
            # Never under _HOME_MIN_WAIT_MS: with the time used up a board nobody holds is still answered.
            wait_ms = max(_HOME_MIN_WAIT_MS, share_ms / (kbc._BUSY_MAX_RETRIES + 1))
            with busy_wait_capped(min(_HOME_LOCK_WAIT_MS, wait_ms)):
                self._conns[slug] = self._stack.enter_context(contextlib.closing(kbc.connect(board=slug)))
        return self._conns[slug]


def home_pending(profiles: list, include_unowned: bool, gc_days: int = 0) -> dict:
    """On the board's home: ``items``, the subscriptions of ``profiles`` that have unseen events (``news``) or a claim
    nobody settled, as ``{board, sub, news}``, and ``left_out``, ``{board: why}`` for each board that could not be
    listed. Nothing is claimed: the asking gateway first drops those it has no adapter for. ``gc_days`` runs the
    stale-sub sweep. ``owed_wakes``: this home's switch, for the wakes the asking gateway has deferred."""
    from hermes_cli import kanban_db as kb, record_switch
    out: list[dict] = []
    with _pin_first(), contextlib.ExitStack() as stack:
        slugs = list(_board_slugs_once(kb))
        boards = _HomeBoards(stack, slugs)
        for slug in slugs:
            with boards.only(slug):
                conn = boards.open(slug)
                if gc_days:
                    _kbn().purge_stale_done_notify_subs(conn, max_age_days=gc_days)
                for sub in _kbn().list_notify_subs(conn, notifier_profiles=set(profiles), include_unowned=include_unowned):
                    with boards.only(slug, f"card {sub['task_id']}"):
                        news = _has_news(conn, sub)
                        mode = _wake_mode(sub)
                        candidates = _wake_candidates(conn, sub, mode)
                        if news or sub.get("open_claim") or candidates:
                            item = {"board": slug, "sub": sub, "news": news, "wake_mode": mode, "candidates": candidates}
                            json.dumps(item)    # a value that cannot be sent is this subscription's fault, found here
                            out.append(item)
    return {"items": out, "left_out": boards.left_out, "owed_wakes": record_switch.mode("owed_wakes")}


def _note_old_caller(profile: str) -> None:
    """Log once per gateway that it runs code from before the wake plan. A file keeps the "once": each question of a
    gateway elsewhere is answered by a process of its own."""
    from urllib.parse import quote
    from hermes_cli import kanban_db as kb

    # A subscription's profile is free text: one file name, never a path.
    seen = kb.kanban_home() / "kanban" / "notify-callers-without-wake-plan" / f"{quote(profile, safe='')}.seen"
    try:
        seen.parent.mkdir(parents=True, exist_ok=True)
        seen.open("x").close()
    except FileExistsError:
        return
    except OSError as exc:
        logger.debug("kanban notifier: %s not written: %s", seen, exc)
    logger.warning("kanban notifier: the gateway of profile %s runs code that sends no wake plan; it is served on the "
                   "old path, without rows of owed_wakes, until it is updated (logged once: %s)", profile, seen)


def home_claim(items: list) -> dict:
    """On the board's home: claim each ``{board, task_id, platform, chat_id, thread_id, how}``'s unseen events, ``how``
    from ``_Collector._claim_how``. ``rows``: one per item that had any, with ``i`` its place in ``items``;
    ``left_out`` as in :func:`home_pending`. The card is read, and it and the events are encoded, in the claim's own
    transaction: a batch that cannot be sent takes no claim, so no gateway counts a try against one it never got,
    and the card is the card as the claim found it. A writer that reopens a finished card before the claim, or ends
    it after, is not between the two: the gateway never takes a card that is live again for a finished one and
    removes its subscription."""
    from dataclasses import asdict
    from hermes_cli import kanban_db as kb
    out: list[dict] = []
    with _pin_first(), contextlib.ExitStack() as stack:
        boards = _HomeBoards(stack, [item["board"] for item in items])
        for i, item in enumerate(items):
            board = item["board"]
            if board in boards.left_out:
                continue
            key = _sub_key(item)
            how = item.get("how", {})
            with boards.only(board):
                conn = boards.open(board)
            if board in boards.left_out:
                continue
            row: dict = {"i": i}

            def read(conn: Any, events: list, row: dict = row, task_id: str = item["task_id"]) -> None:
                task, result_files = _kbn().task_and_result_files(conn, task_id)
                row.update(events=[asdict(ev) for ev in events], task=asdict(task) if task else None,
                           result_files=result_files)
                json.dumps(row)

            with boards.only(board, f"card {item['task_id']}"):
                sub = next((s for s in _kbn().list_notify_subs(conn, item["task_id"]) if _sub_key(s) == key), None)
                if not sub:
                    continue
                mode, wake = _wake_mode(sub), item.get("wake") or {}
                # Code from before the wake plan sends no such field: it sends its lines and wakes without rows.
                old_caller = "wake" not in item and mode != "off"
                if not old_caller and wake.get("mode", "off") != mode:
                    continue  # the switch changed since the list
                old_cursor, cursor, events, wake = _claim_batch(conn, sub, how, wake, read)
                if events:
                    if old_caller:
                        _note_old_caller(sub.get("notifier_profile") or "default")
                    out.append({**row, "old_cursor": old_cursor, "cursor": cursor, **({"wake": wake} if wake else {}),
                                "claim": _kbn().claim_text(old_cursor, cursor, how.get("stamp"))})
    return {"rows": out, "left_out": boards.left_out}


# --- Collection (runs in a worker thread) ---
# One collector: the gateway's notifier loop calls it every tick. Per claimed subscription it returns the events and
# what the delivery loop decides with. That is in two parts. ``_local_inputs`` reads this gateway's own state (the
# card's home chat from state.db, who made each event, the owning profile's kanban.notify_suppress, the red PRs it
# already woke for). ``board_facts`` reads the board. With the board here both run in this thread on one connection;
# with the board away the same ``board_facts`` runs on its home (``home_facts``), given the local inputs.

_EVENT_KEYED_FACTS = ("suppressed", "close_gates", "wake_noise", "red_state", "red_keys", "ready_state")


def _suppress_cfg_wire(cfg: Any) -> dict:
    return {"enabled": cfg.enabled, "kinds": sorted(cfg.kinds), "self_window_s": cfg.self_window_s,
            "closers": list(cfg.closers), "actionable_only": cfg.actionable_only}


def _suppress_cfg_from_wire(wire: dict) -> Any:
    from gateway import kanban_notify_suppress as _ns
    return _ns.SuppressConfig(enabled=bool(wire["enabled"]), kinds=frozenset(wire["kinds"]),
                              self_window_s=int(wire["self_window_s"]), closers=tuple(wire["closers"]),
                              actionable_only=bool(wire["actionable_only"]))


def _actionable_only(sub: dict, platform: str, cfg: Any) -> bool:
    """S5 (t_4f6afb67) applies: notify+wake only (the line still posts, so the owner is told; a wake-only sub's wake
    IS the delivery, d9c37a52d911), never api_server."""
    return ((sub.get("delivery_mode") or "notify") == "notify+wake" and platform != "api_server"
            and cfg.enabled and cfg.actionable_only)


def _line_and_wake(sub: dict, platform: str) -> bool:
    """The sub has a chat line beside its wake: not wake-only, not api_server (whose self-post is the delivery)."""
    return (sub.get("delivery_mode") or "notify") != "wake" and platform != "api_server"


class _TickFacts:
    """What one tick shares between subscriptions: one memoised GitHub read per PR."""

    def __init__(self, close_gate_query: Any = None) -> None:
        from gateway import kanban_owner_wake as _ow
        from hermes_cli import kanban_open_pr as _open_pr
        # t_dcc4ed08: one memoised REST oracle per tick for the landed-close-gate check on changes_requested events.
        self.close_gate_query = close_gate_query or _open_pr.memo_query()
        self.red_health = _ow.default_pr_health()
        self.red_memo: dict = {}


def _suppressed_lines(conn: Any, sub: dict, events: list, ask: dict, cfg: Any, platform: str) -> dict:
    """t_4c7da648: the redundant-notification filter, ``{event id: why}``. It reads task_comments. Never on a sub
    whose ONLY delivery is the wake: there is no chat echo to cut, and a delegated child's completion must still
    reach its parent (FleetReview d9c37a52d911)."""
    from gateway import kanban_notify_suppress as _ns
    suppressed: dict[int, str] = {}
    if not (cfg.enabled and _line_and_wake(sub, platform) and any(ev.kind in cfg.kinds for ev in events)):
        return suppressed
    # Home-side evidence (home session, its operator, its APPROVE) applies only when THIS subscription is the
    # home chat (Prism P1 03f8b8156055).
    ctx = _ns.card_context(conn, sub["task_id"], ask["home_sid"], ask["home_profile"])
    for ev in events:
        red, why = _ns.is_redundant(
            ev, ctx, {"self_event_ids": ask["self_ids"], "is_home": ask["sub_is_home"]}, cfg)
        if red:
            suppressed[ev.id] = why
    return suppressed


def _home_echo_ids(conn: Any, sub: dict, events: list, ask: dict, cfg: Any, platform: str) -> set:
    """t_68aa9e4a: events the card's own home session made (who acted, as recorded). No wake, no lifecycle-inbox
    item. Decision kinds only, and never a run the dispatcher wrote. Kill switch: kanban.notify_suppress.enabled."""
    from gateway import kanban_notify_suppress as _ns
    home_sid = ask["home_sid"]
    if not (bool(home_sid) and cfg.enabled and _line_and_wake(sub, platform)):
        return set()
    cand = [ev for ev in events if _ns.is_home_actor(ev, home_sid)]
    disp_runs = _ns.dispatcher_run_ids(conn, cand) if cand else ()
    return {ev.id for ev in cand if _ns.is_home_actor(ev, home_sid, disp_runs)}


def _close_gates(kb: Any, conn: Any, sub: dict, events: list, tick: _TickFacts) -> dict:
    from gateway import kanban_close_gate as _cg
    close_gates: dict = {}
    for ev in events:
        if ev.kind != "changes_requested":
            continue
        try:
            gate = _cg.classify(kb, conn, sub["task_id"], ev, tick.close_gate_query)
        except Exception as exc:  # health: allow BLE001 -- an unread close gate leaves the send-back an ordinary one
            logger.debug("kanban notifier: close-gate read failed for %s: %s", sub["task_id"], exc)
            gate = None
        if gate:
            close_gates[ev.id] = gate
    return close_gates


class _WakeNoise:
    """Events whose WAKE carries no decision for the owner (S5, t_4f6afb67): ``noise`` is ev.id -> reason. The line
    still posts; the wake is withheld and a notify_suppressed receipt lands on the card. A red or dirty PR on a
    review_requested rides this wake (``red_state`` / ``red_keys``, t_b1d26df7), so the owner-wake sends no second
    turn for the same event."""

    def __init__(self, kb: Any, conn: Any, sub: dict, task: Any, ask: dict, cfg: Any, platform: str,
                 tick: _TickFacts, suppressed: dict, home_echo: set) -> None:
        self.kb, self.conn, self.sub, self.task, self.ask, self.cfg, self.tick = kb, conn, sub, task, ask, cfg, tick
        self.suppressed, self.home_echo = suppressed, home_echo
        self.s5 = _actionable_only(sub, platform, cfg)
        self.s5_home = self.s5 and ask["sub_is_home"]
        # t_f4e8ecde: a card homed to the operator has no session the hold's later hand-off wakes; none is withheld.
        self.operator_home = _oph.routes(ask["home_sid"])
        self.noise: dict = {}
        self.home_noise: set = set()      # noise ids set by the home-echo rule
        self.red_state: dict = {}
        self.red_keys: dict = {}

    def _echo_or_route(self, ev: Any) -> Optional[str]:
        """Why this event is an echo or an automatic route, else None."""
        from gateway import kanban_notify_suppress as _ns
        home_sid = self.ask["home_sid"]
        # t_54f4fde6: a handback parked on the review-hold lane is no decision yet; the hand-off to the operator
        # wakes it later.
        if ev.kind == "review_requested" and not self.operator_home and self.kb.review_on_hold(
                self.conn, ev.task_id, (ev.payload or {}).get("reviewer")):
            return "review-hold"
        # t_fa08b93d: an operator-homed card has no home chat; the operator's own transition is still an echo.
        if (self.s5_home and _ns.is_own_echo(ev, home_sid, True)) or (
                self.s5 and _ns.is_operator_own_echo(ev, home_sid, self.ask["receiver"])):
            return _ns.REASON_OWN_ECHO
        # t_68aa9e4a: the card's home session made it, and the sub sits in another chat: no wake. A line-suppressed
        # event has its receipt already and never wakes.
        if ev.id in self.home_echo and ev.id not in self.suppressed:
            self.home_noise.add(ev.id)
            return _ns.REASON_OWN_ECHO
        if self.s5 and _ns.is_auto_route(ev, self.cfg):
            return _ns.REASON_AUTO_ROUTE
        return None

    def _red_handback(self, ev: Any) -> None:
        from gateway import kanban_notify_suppress as _ns
        from gateway import kanban_owner_wake as _ow
        task_id = self.sub["task_id"]
        try:
            verdict = _ow.handback_pr_verdict(
                self.kb, self.conn, {"id": task_id, "result": getattr(self.task, "result", None)},
                ev.payload, ev.run_id, self.tick.red_health, self.tick.red_memo)
        except Exception as exc:  # health: allow BLE001 -- PrHealthUnknown or any failed read: the wake goes out
            # Unknown health: leave it to the owner-wake, which retries until GitHub answers.
            logger.debug("kanban notifier: PR state for %s unread: %s", task_id, exc)
            return
        if not verdict["state"]:
            return
        self.red_state[ev.id] = verdict["state"]
        self.red_keys[ev.id] = verdict["keys"]
        why_red = _ns.red_handback_noise(verdict["keys"], self.ask["red_seen"]) if self.s5 and not self.operator_home else None
        if why_red:
            self.noise[ev.id] = why_red

    def judge(self, ev: Any) -> None:
        from gateway import kanban_owner_wake as _ow
        why = self._echo_or_route(ev)
        if why:
            self.noise[ev.id] = why
            return
        # t_26ebe71a: a gave_up / stuck run on a card approved at its head with a land in flight is the lander's,
        # not news.
        if self.s5 and ev.kind in _ow.STUCK_KINDS and getattr(self.task, "status", None) in ("review", "running"):
            from hermes_cli import kanban_terminal_pending as _tp
            if _tp.terminal_pending(self.conn, self.sub["task_id"]) is not None:
                self.noise[ev.id] = _tp.REASON
            return
        if ev.kind == "review_requested":
            self._red_handback(ev)


def _ready_children(kb: Any, conn: Any, sub: dict, events: list, wake: _WakeNoise) -> dict:
    """t_f3323c8a W8c: the children a completed close unblocked ride THIS wake too (owner-wake's
    last_blocker_done), one turn not two."""
    from gateway import kanban_owner_wake as _ow
    ready_state: dict = {}
    for ev in events:
        if ev.kind != "completed":
            continue
        try:
            kids = _ow.gated_ready_children(kb, conn, sub["task_id"])
        except Exception as exc:  # health: allow BLE001 -- unread children: the wake goes out without them
            logger.debug("kanban notifier: ready children of %s unread: %s", sub["task_id"], exc)
            kids = []
        if kids:
            ready_state[ev.id] = kids
            # t_68aa9e4a (Prism 2b14404c2794): the home's own close that made children ready still wakes, for the
            # children ("arm or dispatch"); its inbox item stays out.
            if ev.id in wake.home_noise:
                wake.noise.pop(ev.id, None)
    return ready_state


def _boomerang_candidates(kb: Any, conn: Any, slug: str, sub: dict, events: list, task: Any, skip: set,
                          tick: _TickFacts) -> dict:
    """Boomerang v2 P3b (spec §5.5): events whose wake a boomerang-wake child takes instead. AFTER the suppressor."""
    from gateway import kanban_boomerang_wake as _ah
    try:
        return _ah.collect_candidates(kb, conn, slug, task, events, skip=skip,
                                      pr_health=tick.red_health, memo=tick.red_memo)
    except Exception as exc:  # health: allow BLE001 -- a failed gate hands nothing to a child: every wake surfaces
        logger.warning("kanban notifier: boomerang-wake gate for %s failed (%s); surfacing", sub["task_id"], exc)
        return {}


def board_facts(kb: Any, conn: Any, slug: str, sub: dict, events: list, task: Any, ask: dict,
                tick: _TickFacts) -> dict:
    """What the board says about one claimed batch. ``ask`` is the asking gateway's ``_local_inputs``; everything
    else is read through ``conn``, so this runs wherever the board is."""
    cfg = _suppress_cfg_from_wire(ask["cfg"])
    platform = (sub.get("platform") or "").lower()
    wake_mode = (sub.get("delivery_mode") or "notify") in ("notify+wake", "wake")
    suppressed = _suppressed_lines(conn, sub, events, ask, cfg, platform)
    home_echo = _home_echo_ids(conn, sub, events, ask, cfg, platform)
    close_gates = _close_gates(kb, conn, sub, events, tick)
    wake = _WakeNoise(kb, conn, sub, task, ask, cfg, platform, tick, suppressed, home_echo)
    ready_state: dict = {}
    if wake_mode:
        for ev in events:
            wake.judge(ev)
        ready_state = _ready_children(kb, conn, sub, events, wake)
    auto = (_boomerang_candidates(kb, conn, slug, sub, events, task, set(suppressed) | set(wake.noise), tick)
            if ask["auto"] and wake_mode else {})
    return {"suppressed": suppressed, "home_echo_ids": home_echo, "close_gates": close_gates,
            "wake_noise": wake.noise, "red_state": wake.red_state, "red_keys": wake.red_keys,
            "ready_state": ready_state, "auto": auto}


def _readable_payloads(events: list) -> list:
    """The events, a payload that is JSON but no object dropped: everything after the claim reads payloads by key.
    The event still posts, without its details."""
    for ev in events:
        if ev.payload is not None and not isinstance(ev.payload, dict):
            logger.warning("kanban notifier: event %s (%s) of %s has a payload that is no object (%s); it is "
                           "delivered without it", ev.id, ev.kind, ev.task_id, type(ev.payload).__name__)
            ev.payload = None
    return events


def _no_facts() -> dict:
    return {**{key: {} for key in _EVENT_KEYED_FACTS}, "home_echo_ids": set(), "auto": {}}


def home_facts(items: list) -> list:
    """On the board's home: ``board_facts`` for each ``{board, sub, events, ask}`` a gateway claimed, in order. One
    answer per item, with ``auto`` when a helper of the asking gateway may take an event; an item that cannot be read
    answers ``{"error": ...}`` and the others still answer."""
    from hermes_cli import kanban_db as kb, kanban_board_home
    helpers = kanban_board_home.rows_on()       # their claims are rows here, or they are nowhere both sides can read
    out: list = []
    tick = _TickFacts()
    with _pin_first(), contextlib.ExitStack() as stack:
        conns: dict = {}
        for item in items:
            try:
                board, sub = item["board"], item["sub"]
                if board not in conns:
                    conns[board] = stack.enter_context(contextlib.closing(_kbc().connect(board=board)))
                conn = conns[board]
                ask: Any = {**item["ask"], "auto": helpers and item["ask"].get("auto") is True}
                with kanban_board_home.asked_by(ask.get("switches")):
                    facts = board_facts(kb, conn, board, sub, [kb.Event(**ev) for ev in item["events"]],
                                        kb.get_task(conn, sub["task_id"]), ask, tick)
                auto = facts.pop("auto")
                out.append({**facts, "home_echo_ids": sorted(facts["home_echo_ids"]), **({"auto": auto} if auto else {})})
            except Exception as exc:  # health: allow BLE001 -- one unreadable item must not cost the others their answer
                logger.warning("kanban notifier: board facts for %s unread: %s", item.get("sub"), exc, exc_info=True)
                out.append({"error": f"{type(exc).__name__}: {exc}"})
    return out


def _home_answer(got: Any, key: str, left_out: dict) -> list:
    """The rows of ``home_pending`` / ``home_claim``; the boards the home left out are added to ``left_out``."""
    left_out.update(got.get("left_out") or {})
    return got[key]


def _facts_from_wire(got: dict) -> dict:
    """``home_facts``' answer as ``board_facts`` returns it: JSON made the event ids strings and the set a list."""
    from gateway.kanban_wake_disposition import Disposition
    facts = {key: {int(ev_id): value for ev_id, value in (got.get(key) or {}).items()} for key in _EVENT_KEYED_FACTS}
    return {**facts, "home_echo_ids": {int(ev_id) for ev_id in got.get("home_echo_ids") or ()},
            "auto": {int(ev_id): Disposition(*value) for ev_id, value in (got.get("auto") or {}).items()}}


class _Collector:
    """One tick's claim: the profiles and platforms this gateway serves, the GC gate, and the tick's shared reads."""

    def __init__(self, runner: Any, kb: Any, *, notifier_profile: Optional[str], gc_due: bool, gc_retention_days: int,
                 home_cache: Any = None) -> None:
        from gateway import kanban_boomerang_wake as _ah
        from gateway import kanban_home_route as _hr
        self.runner = runner
        self.kb = kb
        self.notifier_profile = notifier_profile
        self.gc_due = gc_due
        self.gc_retention_days = gc_retention_days
        self.home_cache = home_cache if home_cache is not None else _hr.HomeCache()
        self.deliveries: list[dict] = []
        # This tick claims one batch only: one that already ended all but the last gateway it may have (_claim_how).
        self.alone, self.alone_taken = getattr(runner, "_kanban_last_claim_due", False), False
        runner._kanban_last_claim_due = False
        # The batches that had such a tick since the last tick for all: one still here (its card cannot be read)
        # asks for no further tick of its own before the others had theirs and the new batches their tick.
        self.alone_had = getattr(runner, "_kanban_last_claims_had", None) or set()
        if not self.alone:
            self.alone_had.clear()
        runner._kanban_last_claims_had = self.alone_had
        # kanban.notify_suppress (t_4c7da648), re-read per tick, per OWNING profile: a multiplexing gateway serves
        # several profiles from this one loop and each subscription's owner sets its own policy (Prism P1
        # dc5a880e1f16).
        self._suppress_cfgs: dict[str, Any] = {}
        self._chats: dict[str, Any] = {}
        self.tick = _TickFacts(getattr(runner, "_kanban_close_gate_query", None))
        self.auto_on = _ah.enabled()
        self.include_unowned = runner._owns_kanban_dispatcher_lock()
        self.profile_adapters = getattr(runner, "_profile_adapters", {})
        self.notifier_profiles = {notifier_profile}
        self.notifier_profiles.update(str(p).strip() for p in self.profile_adapters if str(p).strip())
        # A served profile with a route and no adapter of its own delivers through the primary bot; `_routable`
        # decides per subscription.
        config = getattr(runner, "config", None)
        if getattr(config, "multiplex_profiles", False):
            self.notifier_profiles.update(
                route.profile for route in config.profile_routes
                if route.enabled and route.platform in _platform_names(runner.adapters)
            )
        # Widen to every platform any secondary profile has live, not just the default profile's. This is only a
        # coarse pre-filter to skip claiming events for subs nobody can possibly deliver: the precise per-profile
        # check (gateway/authz_mixin.py::_authorization_adapter, which forbids default-profile fallback) still runs
        # at delivery time, rewinding the claim if it resolves to None. Without this, a subscription owned by a
        # secondary profile on a platform the DEFAULT profile never connected was dropped before ever being claimed,
        # and no rewind applies to an unclaimed event.
        self.active_platforms = live_platform_names(runner).union(
            *(_platform_names(m) for m in self.profile_adapters.values()))

    def _chat_of(self, cid: str) -> Any:
        """``conversations.get``, once per chat in a tick: 882 subscriptions named 72 chats, and each asked anew."""
        from hermes_cli import conversations
        if cid not in self._chats:
            chat = conversations.get(cid)
            if chat is None:
                return None
            self._chats[cid] = chat
        return self._chats[cid]

    def collect(self) -> list[dict]:
        if not self.active_platforms:
            logger.debug("kanban notifier: no connected adapters; skipping tick")
            return self.deliveries
        from hermes_cli.kanban_coordinator import away
        pointer = away()
        if pointer is not None:
            return self._collect_at_home(pointer)
        # Enumerate every board on disk, but poll each resolved DB path once. Multiple slugs can point at the same
        # DB when HERMES_KANBAN_DB pins the board path; without this guard one gateway could collect the same
        # subscription/event more than once before advancing the cursor. Each board is opened through its handle;
        # `_pin_first` is for what the body still resolves by name.
        kb = self.kb
        seen_db_paths: set[str] = set()
        for ref in swept(kb.sweep_boards()):
            slug = ref.slug
            try:
                resolved_db_path = str(ref.db_path.resolve())
            except Exception:  # health: allow BLE001 -- a board whose path will not resolve is still polled, keyed by its slug
                resolved_db_path = f"slug:{slug}"
            if resolved_db_path in seen_db_paths:
                logger.debug("kanban notifier: skipping duplicate board slug %s for DB %s", slug, resolved_db_path)
                continue
            seen_db_paths.add(resolved_db_path)
            try:
                with _pin_first():
                    self.collect_board(ref)
            except Exception as exc:  # health: allow BLE001 -- the claims of the boards before it are still delivered
                logger.warning("kanban notifier: board %s skipped this tick: %s", slug, exc)
        return self.deliveries

    # -- the board on another computer --

    def _wanted(self, pending: list) -> list:
        """The listed subscriptions this tick claims, each with its ``how``. One that cannot be judged (its claim
        does not parse, its batch cannot be given up) is passed over; the others are still claimed."""
        wanted = []
        slow = slow_settles(self.runner)
        for item in sorted(pending, key=lambda item: item["sub"].get("open_claim") in slow):
            try:
                how = self._claim_how(item["board"], item["sub"], lambda item=item: item["news"]) if self._routable(
                    item["sub"]) else None
            except Exception as exc:  # health: allow BLE001 -- as collect_board: one subscription costs no other
                logger.warning("kanban notifier: subscription for %s on board %s failed: %s",
                               item["sub"].get("task_id"), item["board"], exc)
                continue
            if how is not None:
                wanted.append({**item, "how": how})
        return wanted

    def _claimed_rows(self, claimed: list, wanted: list, left_out: dict) -> tuple[list, list]:
        """The home's claimed rows as this computer's objects, beside the wire rows they came from. A row this
        commit cannot read (the home runs another one) leaves its board out: the claim stays open on the home."""
        from dataclasses import fields
        kept, rows = [], []
        for got in claimed:
            item = wanted[got["i"]]
            try:
                event_fields, task_fields = ({f.name for f in fields(cls)} for cls in (self.kb.Event, self.kb.Task))
                events = [self.kb.Event(**{k: v for k, v in ev.items() if k in event_fields}) for ev in got["events"]]
                task = self.kb.Task(**{k: v for k, v in got["task"].items() if k in task_fields}) if got["task"] else None
            except Exception as exc:  # health: allow BLE001 -- one row that cannot be read costs its board only
                left_out.setdefault(item["board"], f"its answer cannot be read here ({type(exc).__name__}: {exc}); "
                                                   "the two computers may run different commits")
                continue
            kept.append(got)
            rows.append({"wake": got.get("wake"), "sub": {**item["sub"], "open_claim": got.get("claim")},
                         "old_cursor": got["old_cursor"],
                         "cursor": got["cursor"], "board": item["board"], "events": _readable_payloads(events),
                         "task": task, "result_files": got.get("result_files", True)})
        return kept, rows

    def _collect_at_home(self, pointer: Any) -> list[dict]:
        """The board is on another computer: its home lists and claims, this gateway routes and delivers."""
        from gateway import kanban_wake_defer
        from gateway.kanban_home_link import home_link
        from hermes_cli import kanban_board_home, record_switch
        from hermes_cli.kanban_coordinator import MOVING, KanbanBoardAway, at_home
        link = home_link(self.runner)
        _HomeQuiet.since.clear()
        if pointer.state == MOVING:
            link.moving(pointer)
            return self.deliveries
        left_out: dict = {}
        try:
            listed = at_home("notify-pending", pointer, profiles=list(self.notifier_profiles),
                             include_unowned=self.include_unowned, gc_days=self.gc_retention_days if self.gc_due else 0)
            pending = _home_answer(listed, "items", left_out)
            # A home on older code does not say: this gateway's own config is what is left.
            link.said_mode(pointer, listed.get("owed_wakes") or record_switch.mode("owed_wakes"))
            kanban_wake_defer.prepare(self.runner)      # the first answer is the first time it may import
            requests, wanted = [], []
            for item in self._wanted(pending):
                try:
                    wake = _wake_plan(item["sub"], item.get("wake_mode", "off"), item.get("candidates", ()), self._chat_of)
                except ConversationStoreUnavailable as exc:
                    held_unread(self.runner, exc)
                    continue
                requests.append({"board": item["board"], **_sub_key(item["sub"]), "how": item["how"], "wake": wake})
                wanted.append(item)
            claimed = _home_answer(at_home("notify-claim", pointer, items=requests), "rows", left_out) if requests else []
        except KanbanBoardAway as exc:
            link.missed(pointer, exc)
            return self.deliveries
        _HomeQuiet.since.clear()    # the home answers: a give-up that ran into the limit was one board's wait
        claimed, rows = self._claimed_rows(claimed, wanted, left_out)
        link.answered(pointer, left_out)
        if not claimed:
            return self.deliveries
        # A helper's claim is a row on the home, which both sides read; without those none starts and every wake surfaces.
        self.auto_on = self.auto_on and kanban_board_home.rows_on() and link.mode_at(pointer) == "on"
        ready = [(got, row, inputs) for got, row in zip(claimed, rows) if (inputs := self._inputs_or_put_back(row))]
        claimed, rows, local = [r[0] for r in ready], [r[1] for r in ready], [r[2] for r in ready]
        try:
            answers = at_home("notify-facts", pointer, items=[
                {"board": row["board"], "sub": row["sub"], "events": got["events"],
                 "ask": {**ask, "self_ids": sorted(ask["self_ids"]), "switches": kanban_board_home.switches()}}
                for row, got, (_extra, ask) in zip(rows, claimed, local)])
        except Exception as exc:  # health: allow BLE001 -- the cursors have moved: a call that times out, too, costs only the facts
            answers = [{"error": str(exc)}] * len(rows)
        for row, (extra, _ask), answer in zip(rows, local, answers):
            if "error" in answer:
                # The claim already moved the cursor on the home, so these events are delivered. Without the
                # board's facts nothing is withheld: the chat gets a line or a wake too many, never one too few.
                logger.warning("kanban notifier: no board facts for %s from the board's home (%s); delivering "
                               "without the redundant-notification filters", row["sub"]["task_id"], answer["error"])
                extra["self_event_ids"] = set()     # which closes made children ready is unknown: none is an own echo
            facts = _no_facts() if "error" in answer else _facts_from_wire(answer)
            # The owner-wake scan, which at home gives a chat its turn for the children its own close made ready,
            # reads the copy here and never sees this close: that turn rides this wake, with the line.
            for ev_id in facts["ready_state"]:
                extra["self_event_ids"] = set(extra["self_event_ids"]) - {ev_id}
                facts["suppressed"].pop(ev_id, None)
                facts["wake_noise"].pop(ev_id, None)
            # A path in a handoff names a file of the board's home; a file at that path here is another file.
            self.deliveries.append({**self._delivery(row, extra, facts), "files_elsewhere": True,
                                    "facts_unread": "error" in answer})
        return self.deliveries

    # -- the board on this computer --

    def _board_has_subs(self, ref: BoardRef) -> bool:
        """Zero-subscription early exit: a cheap read-only probe BEFORE the writable `connect()`. A board with no
        subscriptions has nothing to notify, and the writable open (schema init/migration on first open, WAL/-shm
        sidecars, checkpoint traffic) is the per-tick cost this skip avoids. A probe failure falls back to the
        writable open."""
        try:
            count = _kbn().count_notify_subs(
                ref.db_path, notifier_profiles=self.notifier_profiles, include_unowned=self.include_unowned)
        except Exception as exc:
            logger.debug("kanban notifier: read-only subscription probe failed "
                         "for board %s (%s); falling back to writable open", ref.slug, exc)
            return True
        if count == 0:
            logger.debug("kanban notifier: board %s has no subscriptions owned by %s; skipping open",
                         ref.slug, sorted(self.notifier_profiles))
        return count != 0

    def _gc_stale_subs(self, conn: Any, slug: str) -> None:
        """Hourly (plus once at startup) stale-sub GC: drop subscriptions for tasks that have been ``done``
        untouched past the retention window. Best-effort: a failed sweep never blocks delivery; the next hourly
        gate retries it."""
        try:
            _purged = _kbn().purge_stale_done_notify_subs(conn, max_age_days=self.gc_retention_days)
            if _purged:
                logger.info("kanban notifier: purged %d stale done-task subscription(s) on board %s (retention %dd)",
                            _purged, slug, self.gc_retention_days)
        except Exception as _gc_exc:
            logger.debug("kanban notifier: stale-sub GC failed for board %s: %s", slug, _gc_exc)

    def _routable(self, sub: dict) -> bool:
        """Whether this gateway may claim for the subscription's destination right now. Durable route check BEFORE
        claiming (upstream bdd7192bcf/5579fd5cdf): a served profile with no adapter of its own may still deliver
        through the primary bot (profile_routes-pinned chat, or an api_server session its own store owns); one that
        resolves to nothing is skipped unclaimed. A platform string no adapter class knows is claimed: delivery
        advances the cursor past it."""
        owner_profile = sub.get("notifier_profile") or None
        platform = (sub.get("platform") or "").lower()
        if platform not in self.active_platforms:
            logger.debug("kanban notifier: subscription for %s on %s skipped; adapter not connected",
                         sub.get("task_id"), platform or "<missing>")
            return False
        from gateway.config import Platform
        try:
            route_plat = Platform(platform)
        except ValueError:
            return True
        if _adapter_for_subscription(self.runner, route_plat, sub, owner_profile or self.notifier_profile) is None:
            logger.debug("kanban notifier: subscription for %s owned by profile %s has no deliverable adapter on %s; "
                         "skipping", sub.get("task_id"), owner_profile or self.notifier_profile, platform)
            # With the platform's transport down (a reconnect pops the adapter after this tick listed the live
            # platforms) every subscription resolves to nothing: that says nothing about its route.
            if self.runner.adapters.get(route_plat) or ready_relay(self.runner, route_plat, None):
                _warn_anchorless_thread_sub_once(sub, platform)
            return False
        return True

    def _suppress_cfg_for(self, profile: Optional[str]) -> Any:
        from gateway import kanban_notify_suppress as _ns
        name = (profile or self.notifier_profile or "default").strip() or "default"
        if name not in self._suppress_cfgs:
            home = None
            if getattr(getattr(self.runner, "config", None), "multiplex_profiles", False):
                try:
                    from hermes_cli.profiles import get_profile_dir
                    home = get_profile_dir(name)
                except Exception:  # health: allow BLE001 -- a profile that will not resolve gets the launch profile's policy
                    home = None
            self._suppress_cfgs[name] = _ns.resolve_config(home)
        return self._suppress_cfgs[name]

    def _local_inputs(self, slug: str, sub: dict, events: list, task: Any, *, auto: bool) -> tuple[dict, dict]:
        """What only this gateway knows about one claimed batch: ``(extra, ask)``. ``extra`` goes into the delivery
        as it is; ``ask`` is what ``board_facts`` needs from here, and JSON can carry it."""
        from gateway import kanban_home_route as _hr
        from gateway import kanban_owner_wake as _ow
        from gateway import kanban_watchers as _kw
        owner_profile = sub.get("notifier_profile") or None
        platform = (sub.get("platform") or "").lower()
        # The ping carries the card's home so a session receiving a forwarded ping can tell whether the card is its
        # own. Resolved here (worker thread), never on the event loop. t_808bc8e6: the same read also resolves the
        # card's home CHAT, cached per card.
        home_sid = getattr(task, "session_id", None) if task else None
        home_row, home_res = self.home_cache.get(slug, sub["task_id"], home_sid)
        self_ids = _kw.self_caused_event_ids(sub, events)
        cfg = self._suppress_cfg_for(owner_profile)
        ask = {
            "cfg": _suppress_cfg_wire(cfg),
            "home_sid": home_sid,
            "home_profile": (home_row or {}).get("profile_name") or (sub.get("notifier_profile") or self.notifier_profile),
            "sub_is_home": _hr.same_chat(getattr(home_res, "target", None), platform,
                                         sub.get("chat_id"), sub.get("thread_id")),
            "self_ids": self_ids,
            "receiver": sub.get("notifier_profile") or self.notifier_profile,
            "red_seen": _ow.runner_state(self.runner).red_seen if _actionable_only(sub, platform, cfg) else {},
            "auto": auto,
        }
        extra = {"home": _kw.format_home_line(home_sid, home_row), "home_res": home_res, "self_event_ids": self_ids}
        return extra, ask

    def _claim_how(self, slug: str, sub: dict, news: Callable[[], bool]) -> Optional[dict]:
        """How this tick claims the subscription: ``stamp`` and ``take_over`` of ``claim_unseen_events_for_sub``. None:
        not in this tick. ``news``: whether the card has events behind the cursor.

        An ``open_claim`` is a batch nobody settled: its gateway was killed, or this one could not put it back. A tick
        collects only after it has ended every batch of the tick before, so a claim of this process is never one still
        in delivery. The batch is claimed again by itself, and what is new after it: only its own events count its
        tries. The last gateway that gets a batch (``MAX_CLAIMS``) delivers it in a tick of its own, whatever led to
        the claim: when that one dies as well, it was this batch and none that was claimed beside it."""
        raw = sub.get("open_claim")
        if raw is None:
            return None if self.alone else {"stamp": _stamp()}
        claim = _kbn().OpenClaim.parse(raw)
        if claim is None or claim.new_cursor != sub["last_event_id"]:
            if self.alone:
                return None
            logger.info("kanban notifier: open claim %s of %s is not at its cursor (%s) any more; cleared",
                        raw, sub["task_id"], sub["last_event_id"])
            return {"stamp": _stamp(), "take_over": raw}
        if raw in unwritten_settles(self.runner):
            quiet = len(_HomeQuiet.since)
            try:   # delivered, only the board did not take it
                sub_op(slug, "advance_notify_cursor", sub, new_cursor=claim.new_cursor)
            except Exception as exc:  # health: allow BLE001 -- the next tick tries again
                logger.debug("kanban notifier: settled claim of %s still open: %s", sub["task_id"], exc)
                if len(_HomeQuiet.since) > quiet:   # this write ran into the limit
                    slow_settles(self.runner).add(raw)
                return None
            unwritten_settles(self.runner).discard(raw)
            slow_settles(self.runner).discard(raw)
            return None if self.alone else {"stamp": _stamp()}
        tries = min(claim.tries + 1, MAX_CLAIMS)
        if claim.claimant == claimant_id():   # not put back: no gateway died of it
            tries = claim.tries
        elif _claimant_lives(claim):
            # On another computer it may be dead all the same, and here it may hang: news on the card do not wait for it.
            # On the batch's last try they do: the count stays at the cap, so a takeover would be one more last try. That
            # is until FOREIGN_CLAIM_S (an hour) after the claim when the claimant is on another computer, and until its
            # process ends when it is here; then the batch is given up with a page and a comment, and the news go out.
            elsewhere = not claim.claimant.startswith(f"{_claim_host()}|") or time.time() - claim.at > FOREIGN_CLAIM_S
            if claim.tries >= MAX_CLAIMS or not elsewhere or not news():
                return None
        elif claim.tries >= MAX_CLAIMS:
            try:
                self._give_up(slug, sub, claim)
            except Exception as exc:  # health: allow BLE001 -- a batch the board will not end costs no other batch or board
                logger.warning("kanban notifier: the batch of %s on board %s that was given up is not ended on its "
                               "board, the next tick tries again: %s", sub["task_id"], slug, exc)
            return None
        if tries >= MAX_CLAIMS:
            if raw in self.alone_had:
                return None
            if not self.alone or self.deliveries or self.alone_taken:
                self.runner._kanban_last_claim_due = True   # the next tick is for one of these
                return None
            self.alone_taken = True
            self.alone_had.add(raw)
        elif self.alone:
            return None
        logger.info("kanban notifier: events %d-%d of %s were claimed by %s and not settled; delivering them again "
                    "(claim %d of %d)", claim.old_cursor + 1, claim.new_cursor, sub["task_id"], claim.claimant,
                    tries, MAX_CLAIMS)
        return {"stamp": _stamp(tries), "take_over": raw}

    @staticmethod
    def _give_up(slug: str, sub: dict, claim: Any) -> None:
        """The batch every gateway died with: paged (once per batch), ended, and named in a comment on its card."""
        from gateway.shutdown_forensics import start_page
        fault = (f"kanban notifier: events {claim.old_cursor + 1}-{claim.new_cursor} of {sub['task_id']} (board {slug}) given "
                f"up: {claim.tries} gateways ended while they delivered them to {sub['platform']}:{sub['chat_id']}")
        logger.error("%s", fault)
        key = f"{slug}:{':'.join(_sub_key(sub).values())}:{claim.old_cursor}-{claim.new_cursor}"
        if not start_page("kanban-notifier-batch", key, f"⚠️ {fault}. The card has a comment that names them."):
            logger.error("kanban notifier: the batch of %s that was given up was not paged", sub["task_id"])
        sub_op(slug, "give_up_claim", sub, claim=str(claim), kinds=list(TERMINAL_KINDS))

    def _put_back(self, slug: str, sub: dict, cursor: int, old_cursor: int, events: list) -> None:
        """Rewind a claim nothing was delivered of."""
        try:
            sub_op(slug, "rewind_notify_cursor", sub, claimed_cursor=cursor, old_cursor=old_cursor)
        except Exception as exc:  # health: allow BLE001 -- the caller reports the error that led here
            logger.error("kanban notifier: claim for %s on board %s not put back, events %s may be lost: %s",
                         sub["task_id"], slug, [ev.id for ev in events], exc)

    def _inputs_or_put_back(self, row: dict) -> Optional[tuple[dict, dict]]:
        """``_local_inputs`` of a claimed row; None when they cannot be read, its claim put back."""
        try:
            return self._local_inputs(row["board"], row["sub"], row["events"], row["task"], auto=self.auto_on)
        except Exception as exc:  # health: allow BLE001 -- the other claims of the tick are still delivered
            logger.warning("kanban notifier: subscription for %s on board %s failed: %s",
                           row["sub"]["task_id"], row["board"], exc)
            self._put_back(row["board"], row["sub"], row["cursor"], row["old_cursor"], row["events"])
            return None

    @staticmethod
    def _delivery(row: dict, extra: dict, facts: dict) -> dict:
        auto = facts["auto"]
        return {**row, **extra, **{key: facts[key] for key in (*_EVENT_KEYED_FACTS, "home_echo_ids")},
                **({"auto": auto} if auto else {})}

    def _claim_for_sub(self, conn: Any, slug: str, sub: dict) -> Optional[dict]:
        """Claim one subscription's unseen events and read what the delivery decides with; None when skipped or
        nothing new."""
        from hermes_cli.kanban_db_ioerr import note_board_ioerr
        how = self._claim_how(slug, sub, lambda: _has_news(conn, sub)) if self._routable(sub) else None
        if how is None:
            return None
        mode = _wake_mode(sub)
        candidates = _wake_candidates(conn, sub, mode)
        try:
            plan = _wake_plan(sub, mode, candidates, self._chat_of)
        except ConversationStoreUnavailable as exc:
            if candidates or sub.get("open_claim") or _has_news(conn, sub):
                held_unread(self.runner, exc)
            return None
        old_cursor, cursor, events, wake = _claim_batch(conn, sub, how, plan)
        if not events:
            return None
        # The cursor has moved: from here a failure puts it back or delivers with less.
        sub = {**sub, "open_claim": _kbn().claim_text(old_cursor, cursor, how["stamp"])}
        events = _readable_payloads(events)
        try:
            task, result_files = _kbn().task_and_result_files(conn, sub["task_id"])
            extra, ask = self._local_inputs(slug, sub, events, task, auto=self.auto_on)
        except Exception:
            self._put_back(slug, sub, cursor, old_cursor, events)
            raise
        try:
            facts = board_facts(self.kb, conn, slug, sub, events, task, ask, self.tick)
        except Exception as exc:  # health: allow BLE001 -- a line or a wake too many, never one too few
            logger.warning("kanban notifier: no board facts for %s on board %s (%s); delivering without the "
                           "redundant-notification filters", sub["task_id"], slug, exc)
            note_board_ioerr(exc, where="notifier:facts", board=slug, conn=conn)
            facts = _no_facts()
        logger.debug("kanban notifier: claimed %d event(s) for %s on board %s cursor %s→%s",
                     len(events), sub["task_id"], slug, old_cursor, cursor)
        return self._delivery({"wake": wake, "sub": sub, "old_cursor": old_cursor, "cursor": cursor, "events": events,
                               "task": task, "result_files": result_files, "board": slug}, extra, facts)

    def collect_board(self, ref: BoardRef) -> None:
        """Claim events on one board, appending delivery dicts to ``deliveries``."""
        from hermes_cli.kanban_db_ioerr import note_board_ioerr
        slug = ref.slug
        if not self._board_has_subs(ref):
            return
        try:
            conn = self.kb.connect(board=ref)
        except Exception as exc:
            logger.debug("kanban notifier: cannot open board %s: %s", slug, exc)
            note_board_ioerr(exc, where="notifier:connect", board=slug)
            return
        try:
            if self.gc_due:
                self._gc_stale_subs(conn, slug)
            # No explicit init_db(): `connect()` runs the schema + idempotent migration on first open per process,
            # and `init_db()` busts the per-process cache and re-runs the migration on a *second* connection, which
            # races the first (a noisy `duplicate column name` traceback and intermittent "database is locked",
            # issue #21378, on every gateway start against a legacy DB).
            subs = _kbn().list_notify_subs(conn, notifier_profiles=self.notifier_profiles, include_unowned=self.include_unowned)
            if not subs:
                logger.debug("kanban notifier: board %s has no subscriptions", slug)
            for sub in subs:
                try:
                    claimed = self._claim_for_sub(conn, slug, sub)
                    if claimed is not None:
                        self.deliveries.append(claimed)
                except Exception as sub_exc:
                    # Isolate per-subscription failures so one bad subscription cannot block delivery for all
                    # other subscriptions in this tick.
                    logger.warning("kanban notifier: subscription for %s on board %s failed: %s",
                                   sub.get("task_id"), slug, sub_exc)
                    note_board_ioerr(sub_exc, where="notifier:collect", board=slug, conn=conn)
        except Exception as exc:
            note_board_ioerr(exc, where="notifier:collect", board=slug, conn=conn)
            raise
        finally:
            conn.close()


def _notifier_collect(runner: Any, kb: Any, *, notifier_profile: Optional[str], gc_due: bool, gc_retention_days: int,
                      home_cache: Any = None) -> list[dict]:
    """Claim unseen terminal events for every owned subscription on every board.

    Each gateway polls only subscriptions owned by profiles whose adapters it
    hosts; legacy rows without a profile stamp are visible only to the process
    holding the singleton dispatcher lock.
    """
    return _Collector(
        runner, kb, notifier_profile=notifier_profile, gc_due=gc_due, gc_retention_days=gc_retention_days,
        home_cache=home_cache,
    ).collect()


# --- Per-event message formatting: kind -> (msg, wake_handoff, wake_review_detail) ---
# ``None`` for handoff / review_detail leaves the accumulated wake value untouched.


def _payload(ev: Any, key: str) -> Any:
    """Shared "payload present and truthy" read."""
    return ev.payload.get(key) if ev.payload and ev.payload.get(key) else None


def _clip(ev: Any, key: str, msg_key: str, limit: int) -> str:
    """Catalog message ``msg_key`` (``{value}`` placeholder) rendered with the truncated payload
    value, or ``""`` when absent."""
    value = _payload(ev, key)
    return t(msg_key, value=str(value)[:limit]) if value else ""


_NL = "\n{}"


def _first_line(text: str, limit: int) -> str:
    lines = text.strip().splitlines()
    return lines[0][:limit] if lines else text[:limit]


def _fmt_completed(ev, n) -> tuple:
    # Prefer the run summary from the event payload; fall back to task.result for legacy rows.
    wake_handoff = None
    payload_summary = _payload(ev, "summary")
    if payload_summary:
        wake_handoff = _first_line(str(payload_summary), 200)
    elif n.task and n.task.result:
        wake_handoff = _first_line(n.task.result, 160)
    handoff = f"\n{wake_handoff}" if wake_handoff is not None else ""
    return t("gateway.kanban.ping.completed", head=n.head, title=n.title, handoff=handoff), wake_handoff, None


def _fmt_review_requested(ev, n) -> tuple:
    # Implementation done; task moved to the review lane. Carry the handoff
    # into the wake turn like ``completed`` so the reviewer needn't re-read the board.
    handoff = ""
    wake_handoff = None
    summary = _payload(ev, "summary")
    if summary:
        summary = str(summary)
        handoff = f"\n{summary[:200]}"
        wake_handoff = _first_line(summary, 200)
    cmds = _payload(ev, "draft_cmds")   # t_5c6c67c5: negative-result PR left as-is; flip commands on accept
    if isinstance(cmds, list) and cmds:
        from hermes_cli.kanban_negative_result import draft_note_line
        # Whole commands or a count, never a slice (Prism 11a86869f533).
        handoff += f"\n{draft_note_line([str(c) for c in cmds])}"
    return t("gateway.kanban.ping.review_requested", head=n.head, title=n.title, handoff=handoff), wake_handoff, None


def _fmt_changes_requested(ev, n) -> tuple:
    payload = ev.payload or {}
    reason = _safe_review_reason(payload.get("reason"))
    reviewer = _safe_review_reason(payload.get("reviewer"), 48)
    implementer = _safe_review_reason(payload.get("implementer"), 48)
    reason_text = reason or t("gateway.kanban.ping.changes_default_reason")
    provenance = t("gateway.kanban.ping.reviewer_suffix", reviewer=reviewer) if reviewer else ""
    if implementer:
        provenance += t("gateway.kanban.ping.implementer_suffix", implementer=implementer)
    msg = t("gateway.kanban.ping.changes_requested",
            board_tag=n.board_tag, task_id=n.task_id, reason=reason_text, provenance=provenance)
    return msg, None, reason_text


def _fmt_block_loop_detected(ev, n) -> tuple:
    """Re-blocked for the same cause past the limit and routed to `triage`.

    It emits no blocked/status event, so ping loudly here. A repeated-block
    circuit breaker establishes that orchestration attention is needed; it
    does NOT establish that a human decision or owner input exists. Use
    neutral orchestration wording unless the block was typed as a genuine
    owner-input request (`needs_input`, the only kind that carries a concrete
    question for the owner).
    """
    kind = _payload(ev, "kind")
    decision = kind == "needs_input"
    msg = t(
        "gateway.kanban.ping.triage", head=n.head,
        why=t("gateway.kanban.ping.triage_decision" if decision else "gateway.kanban.ping.triage_attention"),
        recurrences=_clip(ev, "recurrences", "gateway.kanban.ping.triage_recurrences", 200),
        reason=_clip(ev, "reason", "gateway.kanban.ping.reason_suffix", 160),
    )
    return msg, None, None


def _fmt_gave_up(ev, n) -> tuple:
    # The dispatcher auto-blocked the task after ``failures`` consecutive non-success attempts
    # (spawn failure, crash, or timeout alike): it is now Blocked and waiting for a human.
    failures = _payload(ev, "failures")
    count = (t("gateway.kanban.ping.failed_n_times", count=int(failures)) if failures
             else t("gateway.kanban.ping.kept_failing"))
    last = _clip(ev, "error", "gateway.kanban.ping.last_error", 160)
    return t("gateway.kanban.ping.gave_up", head=n.head, count=count, last=last, task_id=n.task_id), None, None


def _fmt_timed_out(ev, n) -> tuple:
    error = _payload(ev, "error")
    if is_capped_error(error):
        # Iteration cap, not the wall clock: the capped wording has one owner, format_timed_out_notice.
        return format_timed_out_notice(
            ev.payload, task_id=n.task_id, board_tag=n.board_tag, tag=n.assignee_tag,
        ), None, None
    limit = int(_payload(ev, "limit_seconds") or 0)
    minutes = max(1, round(limit / 60)) if limit else 0
    span = t("gateway.kanban.ping.limit_minutes", minutes=minutes) if minutes else t("gateway.kanban.ping.limit_generic")
    return t("gateway.kanban.ping.timed_out", head=n.head, span=span), None, None


# archived / unblocked are claimed (so the cursor advances past them) but
# intentionally silent (no formatter), and excluded from _WAKE_KINDS so they
# never wake the creator.
_EVENT_FORMATTERS: dict[str, Callable[[Any, _KanbanNotification], tuple]] = {
    "completed": _fmt_completed,
    "blocked": lambda ev, n: (
        t("gateway.kanban.ping.blocked", head=n.head, reason=_clip(ev, "reason", "gateway.kanban.ping.reason_suffix", 160)),
        None, None,
    ),
    "gave_up": _fmt_gave_up,
    "crashed": lambda ev, n: (t("gateway.kanban.ping.crashed", head=n.head), None, None),
    "timed_out": _fmt_timed_out,
    "status": lambda ev, n: (t("gateway.kanban.ping.status", head=n.head, status=_payload(ev, "status") or ""), None, None),
    "review_requested": _fmt_review_requested,
    "changes_requested": _fmt_changes_requested,
    "block_loop_detected": _fmt_block_loop_detected,
}


# --- Delivery of one claimed batch (one subscription, N events) ---


class _KanbanNotification:
    """Deliver one subscription's claimed events, then settle the cursor.

    Both legs of notify+wake must succeed before settling. Sent pings have a
    separate durable checkpoint so wake retries do not resend them. Admission
    is at-least-once queueing, not an execution or final-response receipt.
    """

    def __init__(self, runner: Any, d: dict, *, platform_cls: Any, sub_fail_counts: dict) -> None:
        self.runner = runner
        self.d = d
        self.platform_cls = platform_cls
        self.sub_fail_counts = sub_fail_counts
        self.sub = sub = d["sub"]
        self.task = task = d["task"]
        self.board_slug = d.get("board")
        self.platform_str = (sub["platform"] or "").lower()
        self.task_id = sub["task_id"]
        self.sub_profile = sub.get("notifier_profile") or ""
        self.title = (task.title if task else sub["task_id"])[:120]
        self.board_tag = t("gateway.kanban.ping.board_tag", board=self.board_slug) if self.board_slug else ""
        # Attribute the ping to the worker that did the work.
        tag = t("gateway.kanban.ping.assignee_tag", assignee=task.assignee) if task and task.assignee else ""
        self.assignee_tag = tag
        self.head = t("gateway.kanban.ping.head", board_tag=self.board_tag, assignee_tag=tag, task_id=self.task_id)
        # The wake self-post path needs the key even when every event was skipped.
        self.sub_key = (sub["task_id"], sub["platform"], sub["chat_id"], sub.get("thread_id") or "")
        mode = sub.get("delivery_mode") or "notify"
        self.wake_agent = mode in ("notify+wake", "wake")
        self.send_passive = mode != "wake"
        # Worker handoff carried into the synthetic wake turn so the woken
        # creator doesn't re-decompose work already on the board.
        self.wake_handoff = self.wake_review_detail = self.session_key = self.synth = ""
        self.plat: Any = None
        self.adapter: Any = None
        self.is_push_adapter = True
        self.wake_kinds: set = set()

    # -- cursor / subscription ops (blocking, run in a fresh-context thread) --

    async def rewind(self) -> None:
        await _to_thread_process_service(
            self.runner._kanban_rewind, self.sub, self.d["cursor"], self.d.get("old_cursor", 0), self.board_slug,
        )

    async def advance(self) -> None:
        await _to_thread_process_service(self.runner._kanban_advance, self.sub, self.d["cursor"], self.board_slug)

    async def unsub(self) -> None:
        await _to_thread_process_service(self.runner._kanban_unsub, self.sub, self.board_slug)

    def clear_failures(self) -> None:
        self.sub_fail_counts.pop(self.sub_key, None)

    async def delivery_failed(self, fmt: str, prefix: tuple, drop_fmt: str, exc: Exception, exc_info: bool) -> None:
        """Bump the failure counter; drop the sub past the limit, else rewind the claim so the next tick retries."""
        fails = self.sub_fail_counts.get(self.sub_key, 0) + 1
        self.sub_fail_counts[self.sub_key] = fails
        logger.warning(fmt, *prefix, fails, MAX_SEND_FAILURES, exc, exc_info=exc_info)
        if fails >= MAX_SEND_FAILURES:
            logger.warning(drop_fmt, self.task_id, self.platform_str, fails)
            await self.unsub()
            self.clear_failures()
        else:
            await self.rewind()

    async def _wake_failed(self, fmt: str, exc: Exception) -> None:
        drop_fmt = "kanban notifier: dropping subscription %s on %s after %d consecutive wake failures"
        await self.delivery_failed(fmt, (self.task_id,), drop_fmt, exc, True)

    # -- formatting --

    def format_event(self, ev: Any) -> Optional[str]:
        """Render one event; accumulates wake handoff/review detail. None → silent kind."""
        formatter = _EVENT_FORMATTERS.get(ev.kind)
        if formatter is None:
            return None
        msg, handoff, review_detail = formatter(ev, self)
        if handoff is not None:
            self.wake_handoff = handoff
        if review_detail is not None:
            self.wake_review_detail = review_detail
        return msg

    def build_wake_text(self) -> None:
        """Set ``wake_kinds`` / ``session_key`` / ``synth`` for the wake paths."""
        task, sub = self.task, self.sub
        self.wake_kinds = {ev.kind for ev in self.d["events"] if ev.kind in _WAKE_KINDS} if self.wake_agent else set()
        self.wake_diagnostic = all(diagnostic_event(ev) for ev in self.d["events"] if ev.kind in self.wake_kinds)
        if not self.wake_kinds:
            return
        if self.is_push_adapter:
            self.session_key = getattr(task, "session_id", None) or ""
        else:
            # Non-push wakes target sub["chat_id"] (the raw session id the
            # subscriber registered). task.session_id may be a WORKER session
            # for child tasks; use it only for legacy rows.
            self.session_key = sub["chat_id"] or getattr(task, "session_id", None) or ""
        # i18n keys: gateway.kanban.wake.<kind> for each _WAKE_KINDS entry.
        _parts = [t(f"gateway.kanban.wake.{k}") for k in _WAKE_KINDS if k in self.wake_kinds]
        _status = t("gateway.kanban.wake.status_joiner").join(_parts) or t("gateway.kanban.wake.status_default")
        synth = t(
            "gateway.kanban.wake.message",
            task_id=sub["task_id"], status=_status, title=self.title,
            assignee=task.assignee if task else "", board=self.board_slug,
        )
        # Label as an automatic notification and carry the handoff so the
        # creator inspects the board instead of re-decomposing.
        if self.wake_handoff:
            synth += "\n" + t("gateway.kanban.wake.handoff", summary=self.wake_handoff)
        if self.wake_review_detail:
            synth += "\n" + t("gateway.kanban.wake.review_detail", reason=self.wake_review_detail)
        self.synth = synth + "\n\n" + t("gateway.kanban.wake.guidance")

    def _log_woke(self) -> None:
        logger.info("kanban notifier: woke agent for %s on %s/%s profile=%s events=%s",
                    self.task_id, self.platform_str, self.sub["chat_id"], self.sub_profile or "default", self.wake_kinds)

    def _served_wake_profile(self) -> Optional[str]:
        """The subscription's profile when THIS gateway is a multiplexer serving it, else ``None``.

        ``None`` keeps the historical path: a standalone ``hermes -p <name>`` gateway owns its own
        listener and key, so its api_server wakes keep using the HTTP self-post.
        """
        return _served_wake_profile_for(self.runner, self.sub_profile)

    def _owner_scope(self):
        """Runtime scope of the subscription's profile under multiplex, else a no-op context."""
        return _served_profile_scope(self.runner, self.plat, self.sub, self.sub_profile)

    async def wake(self) -> None:
        """Wake the creator session (raises on failure): push adapters get a full SessionSource, non-push a raw self-post."""
        from gateway.wake import deliver_wake
        from gateway.wake_kind import KANBAN, kanban_wake_sub, wake_meta
        sub = self.sub
        if not self.is_push_adapter:
            # A served profile's raw-session wake runs in THAT profile's scope, in-process: the
            # shared listener's /p/<profile>/ self-post would need the profile's own
            # API_SERVER_KEY, which a route-only profile legitimately does not have, and an
            # unprefixed self-post would resume the session in the DEFAULT profile's store.
            async with self._owner_scope():
                await deliver_wake(self.adapter, text=self.synth, session_id=self.session_key,
                                   profile=self._served_wake_profile(), wake_kind=KANBAN,
                                   notification_category="diagnostic" if self.wake_diagnostic else "result")
            self._log_woke()
            return
        from gateway.session import SessionSource
        # Rebuild the creator's real session scope from the persisted chat_type:
        # build_session_key() keys DMs differently from group/thread, so a
        # hardcoded "group" mis-routed DM/thread creators into a fresh session.
        # Legacy rows may carry chat_type in delivery_metadata; last resort is
        # "group". A mismatch only degrades to a fresh session.
        # Legacy rows written before the column existed may still carry chat_type in delivery_metadata
        # (#60600 rows) — fall back to that, then to "group" (the historical default that suits the
        # dashboard/group flows). handle_message() get_or_create_session's the target, so a mismatch only
        # ever degrades to a fresh session, never an exception.
        _delivery_meta = sub.get("delivery_metadata") or {}
        _chat_type = str(sub.get("chat_type") or _delivery_meta.get("chat_type") or "").strip()
        _source = SessionSource(
            platform=self.plat, chat_id=sub["chat_id"], chat_type=_chat_type or "group",
            thread_id=sub.get("thread_id") or None, user_id=sub.get("user_id"), user_id_alt=sub.get("user_id_alt"),
            profile=self.sub_profile or None, scope_id=_wake_scope_id(self.adapter, sub),
            parent_chat_id=_delivery_meta.get("parent_chat_id"),
        )
        _source._transport_adapter_ref = weakref.ref(self.adapter)
        await off_loop(self.runner, share_as_stored, self.runner, _source)
        from gateway.run import _async_profile_runtime_scope
        if self.sub_profile and getattr(getattr(self.runner, "config", None), "multiplex_profiles", False):
            from hermes_cli.profiles import profile_exists
            if not profile_exists(self.sub_profile):
                raise RuntimeError(f"Kanban wake profile {self.sub_profile!r} no longer exists")
        async with _async_profile_runtime_scope(self.runner._resolve_profile_home_for_source(_source)):
            await deliver_wake(self.adapter, text=self.synth, session_id=self.session_key, source=_source,
                               notification_category="diagnostic" if self.wake_diagnostic else "result",
                               wake_kind=KANBAN,
                               metadata=wake_meta(sub=kanban_wake_sub(self.wake_kinds), card_id=self.task_id),
                               display_text=self.synth.partition("\n")[0])
        self._log_woke()

    async def _send_event(self, ev: Any, msg: str) -> bool:
        """Send one text ping; raises on adapter exception or SendResult(success=False)."""
        from gateway.warning_notifications import present_notification
        sub, adapter = self.sub, self.adapter
        delivery_metadata = sub.get("delivery_metadata")
        metadata: dict[str, Any] = dict(delivery_metadata) if isinstance(delivery_metadata, dict) else {}
        if sub.get("thread_id") and not metadata.get("thread_id"):
            metadata["thread_id"] = sub["thread_id"]
        _send_res = None
        async def send_ping():
            nonlocal _send_res
            _send_res = await adapter.send(sub["chat_id"], msg, metadata=metadata)
        if not await present_notification(send_ping, platform=self.platform_str, diagnostic=diagnostic_event(ev),
                                          chat_id=sub.get("chat_id"), thread_id=metadata.get("thread_id")):
            return False
        # SendResult(success=False) without an exception is a FAILED delivery
        # (else the event is lost); None / non-SendResult keeps the
        # "no exception == delivered" contract.
        if getattr(_send_res, "success", True) is False:
            raise RuntimeError(f"adapter send() reported failure: {getattr(_send_res, 'error', None) or 'unknown error'}")
        logger.debug("kanban notifier: delivered %s event for %s to %s/%s on board %s",
                     ev.kind, self.task_id, self.platform_str, sub["chat_id"], self.board_slug)
        # Upload artifact paths from the handoff payload / legacy result as
        # native files. Both handoff kinds stage files for exactly this: a
        # review-bound card's files exist precisely so the human sees them at
        # handoff time. Retry exposure matches ``completed`` (the sub cursor is
        # rewound only when a send failed).
        if ev.kind in ("completed", "review_requested"):
            try:
                await self.runner._deliver_kanban_artifacts(
                    adapter=adapter, chat_id=sub["chat_id"], metadata=metadata,
                    event_payload=getattr(ev, "payload", None),
                    task=self.task if self.d.get("result_files", True) else None,
                )
            except Exception as art_exc:
                logger.debug("kanban notifier: artifact delivery for %s failed: %s", self.task_id, art_exc)
        return True

    async def _send_pings(self) -> bool:
        """Send every text ping; False when a send failed (claim already rewound/dropped)."""
        for ev in self.d["events"]:
            msg = self.format_event(ev)
            if msg is None:
                continue
            # Non-push adapters (api_server) always report SendResult(success=False)
            # from send(); treating that as failure would drop the sub forever and
            # make the wake path unreachable. Skip the doomed send; the self-post
            # IS the delivery and resolves the failure counter.
            if not self.is_push_adapter and self.wake_agent:
                logger.debug(
                    "kanban notifier: adapter %s has no push channel; skipping text ping for %s, relying "
                    "on wake self-post instead", self.platform_str, self.task_id,
                )
                continue
            if not self.send_passive:
                # Wake-only: the wake path is the sole delivery and resolves the counter.
                continue
            if ev.id <= self.sub.get("last_ping_event_id", 0):
                continue
            try:
                if await self._send_event(ev, msg) is False:
                    continue
                await _to_thread_process_service(partial(
                    self.runner._kanban_sub_op, self.board_slug, "record_notify_ping", self.sub,
                    event_id=ev.id,
                ))
                self.clear_failures()
            except Exception as exc:
                await self.delivery_failed(
                    "kanban notifier: send failed for %s on %s (attempt %d/%d): %s", (self.task_id, self.platform_str),
                    "kanban notifier: dropping subscription %s on %s after %d consecutive send failures", exc, False,
                )
                return False
        return True

    async def deliver(self) -> None:
        try:
            self.plat = self.platform_cls(self.platform_str)
        except ValueError:
            await self.advance()
            return
        # Recheck the exact route after claiming: config/adapters can change between ticks. The
        # recheck reads the served profile's session store for a stateless destination, so it runs
        # off the event loop (the claim path already collects in a worker thread).
        adapter = await asyncio.to_thread(
            _adapter_for_subscription, self.runner, self.plat, self.sub, self.sub_profile or None)
        if adapter is None:
            logger.debug("kanban notifier: adapter %s disconnected before delivery for %s; rewinding claim",
                         self.platform_str, self.task_id)
            await self.rewind()
            return
        self.adapter = adapter
        from gateway.wake import adapter_supports_push
        self.is_push_adapter = adapter_supports_push(adapter)

        # Pings, artifact uploads (media policy) and the wake text (display.language) all read the
        # SUBSCRIBER profile's config; the notifier thread itself runs in the launch profile's scope.
        from gateway.profile_routing import ProfileRouteRejected
        try:
            owner_scope = self._owner_scope()
        except ProfileRouteRejected as exc:
            # Never ping/wake under the launch profile. A parked profile may be served again; a
            # deleted one counts as a failure so its subscription is eventually dropped.
            from hermes_cli.profiles import profile_exists
            if profile_exists(self.sub_profile):
                await self.rewind()
            else:
                await self.delivery_failed(
                    "kanban notifier: profile of %s on %s is not served (attempt %d/%d): %s",
                    (self.task_id, self.platform_str),
                    "kanban notifier: dropping subscription %s on %s after %d refusals", exc, False)
            return
        async with owner_scope:
            if not await self._send_pings():
                return
            # All text pings delivered (or skipped for non-push / wake-only).
            original_events = self.d["events"]
            from gateway.warning_notifications import warning_notifications_enabled
            split = not warning_notifications_enabled(self.platform_str)
            wake_groups = ([original_events] if not split else [
                [ev for ev in original_events if diagnostic_event(ev)],
                [ev for ev in original_events if not diagnostic_event(ev)],
            ])
            wake_payloads = []
            for events in wake_groups:
                if not events:
                    continue
                self.d = {**self.d, "events": events}
                self.wake_handoff = self.wake_review_detail = ""
                for ev in events:
                    self.format_event(ev)
                self.build_wake_text()
                if self.wake_kinds:
                    wake_payloads.append((self.synth, self.wake_diagnostic, self.wake_kinds))
            self.d = {**self.d, "events": original_events}
        is_push = self.is_push_adapter
        from gateway.wake import WakeNotAccepted

        # A requested wake is required even when its passive ping already landed.
        if wake_payloads:
            try:
                for self.synth, self.wake_diagnostic, self.wake_kinds in wake_payloads:
                    await self.wake()
                self.clear_failures()
            except WakeNotAccepted:
                # Startup / full queue is not a dead destination. Keep the durable
                # subscription alive regardless of how long admission takes.
                await self.rewind()
                return
            except Exception as _wk_err:
                await self._wake_failed(
                    "kanban notifier: wake-only delivery failed for %s (attempt %d/%d): %s" if is_push
                    else "kanban notifier: wake self-post failed for %s (attempt %d/%d): %s",
                    _wk_err,
                )
                return

        # Delivery complete: advance the cursor (the dedup mechanism).
        await self.advance()
        if not is_push:
            self.clear_failures()
        # Unsubscribe only on archive; ``done`` is reversible.
        if self.task and self.task.status == "archived":
            await self.unsub()
