"""Wake an existing agent session from a background completion event. Push-capable adapters
(``supports_async_delivery``) get a synthetic ``MessageEvent(internal=True)`` via handle_message;
stateless adapters (API server) would run that under a ``build_session_key()`` key that never
matches the raw ``X-Hermes-Session-Id`` real turns use (invisible parallel session), so we self-POST
``/v1/chat/completions`` with the raw id header to resume the REAL session. Exception:
async-delegation completions: the CLIENT owns the next turn, so they are never self-POSTed as a
new ``role=user`` prompt (could cross a pending human-confirmation gate); instead
``persist_delegation_delivery`` writes a durable DELIVERY row (``display_kind=
"async_delegation_complete"``, read by TUI/desktop pollers). Failures RAISE (after bounded retries
on transient errors) so callers can rewind cursors / retry instead of silently losing the event."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Callable, Optional

from agent.memory_provider import spawn_context_thread

logger = logging.getLogger(__name__)

# A wake self-post runs the whole agent turn synchronously (stream=false); generous ceiling so long
# tool-using turns aren't killed mid-flight.
WAKE_TURN_TIMEOUT_SECONDS = 600.0

# Backoff between retries on transient failures. The API server has no per-session lock (concurrent
# turns are last-writer-wins) but DOES enforce a global max_concurrent_runs cap via HTTP 429, which
# is worth waiting out.
_RETRY_DELAYS_SECONDS = (2.0, 5.0, 10.0)

_RECEIPT_CHARS = 200


def adapter_supports_push(adapter: Any) -> bool:
    """Whether this adapter can push a message to the user after a turn ends. Reads
    ``supports_async_delivery`` off the adapter class rather than the request-scoped contextvar
    (background watchers run outside any bound session context). Adapters that don't declare
    the flag are push-capable."""
    return bool(getattr(adapter, "supports_async_delivery", True))


# Store refusal codes (``AuthorityRefusal.reason``) that refuse a notice for good by themselves: the
# route has no session (``not_found``) or the payload is malformed (``invalid_params``). A bare
# ``admission_conflict`` proves nothing: an unowned completion, or one pinned to a live session the
# route does not run, may still find its owner (d6635ffe03b), so it is permanent only when the
# authority's state proves the pin gone (``refusal_proven_permanent``). Every other refusal
# (``runtime_draining`` during a restart's after-turn wait or a parked profile, ``queue_full``,
# ``session_busy``, ``stale_epoch``, ...) clears on its own: back off, never give the notice up.
PERMANENT_REFUSAL_REASONS = frozenset({'not_found', 'invalid_params'})


class WakeNotAccepted(RuntimeError):
    """No adapter admission: retry without treating a healthy chat as dead. ``reason`` is the
    store's refusal code when the session authority refused it, ``runtime_draining`` when the
    adapter path refused it during a drain (None: the adapter did not accept);
    ``permanent`` is set once the refusal is proven final (``refusal_proven_permanent``)."""

    def __init__(self, message: str = "internal wake not accepted by adapter", *, reason: Optional[str] = None):
        super().__init__(message)
        self.reason = reason
        self.permanent = False


class WakeRefused(WakeNotAccepted):
    """The chat is alive and refused by name (its saved queue, or a drain): no failed delivery, however often. A plain
    ``WakeNotAccepted`` names nothing and still counts, or a chat that never accepts would be asked forever."""


class StoredRouteUnread(WakeRefused):
    """The stored chat was not found while state.db's routing index cannot be read: that is no proof it is gone."""


WAKE_REFUSAL_PRODUCER = "gateway-busy-queue"


# While a session's item is open, another card in the same busy queue adds nothing to it for this long.
SUPPRESSION_REFILE_S = 24 * 3600


def _filed_lately(lib: Any, inbox: Any, text: str) -> bool:
    """The item *text* would go to is still open and was sent within SUPPRESSION_REFILE_S."""
    item = inbox.get(lib.item_id(WAKE_REFUSAL_PRODUCER, lib.family_key(text))) or {}
    return (item.get("state") not in (None, "resolved")
            and time.time() - float(item.get("counted_ts") or 0) < SUPPRESSION_REFILE_S)


def _file_in_agent_inbox(what: str, build_text: Callable[[Any], str], *, once: bool = False) -> None:
    """File one agent-inbox item, on its own thread: the callers run on the event loop, and the library is loaded and
    the inbox read and written with plain file I/O (over 20 s on 2026-12-31, t_ab37987a). *build_text* gets the
    library. *once*: nothing is sent while its item is open (``_filed_lately``). Loads ``scripts/lib/agent_inbox.py`` from the fleet root the way the cron #alerts gate does; no fleet
    root or any error only logs (fail open)."""
    def _file() -> None:
        try:
            from pathlib import Path
            from cron.fork_ext.alerts_audience_gate import _fleet_root, _load_lib
            from hermes_constants import get_hermes_home
            root = _fleet_root(Path(get_hermes_home()))
            lib = _load_lib(root) if root is not None else None
            if lib is None:
                logger.warning("%s not filed: no agent inbox library", what)
                return
            inbox, text = lib.Inbox(lib.inbox_dir(root)), build_text(lib)
            if once and _filed_lately(lib, inbox, text):
                logger.info("%s: the session's agent inbox item is already open", what)
                return
            item = inbox.record(WAKE_REFUSAL_PRODUCER, "warn", text)
            logger.warning("%s: agent inbox item %s", what, item.get("id"))
        except Exception as exc:
            logger.warning("%s not filed in the agent inbox: %r", what, exc)

    spawn_context_thread(_file, name="wake-agent-inbox").start()


def record_wake_refusal(session_key: str, depth: int, cap: int, event: Any) -> None:
    """File ONE agent-inbox item for a session whose busy queue is at its cap and refuses wakes
    (t_4a891379). The caller latches it per episode; its sender still gets ``WakeNotAccepted``.
    The fault key makes it one item per session."""
    meta = getattr(event, "metadata", None) or {}
    what = " ".join(str(v) for v in (getattr(event, "wake_kind", None) or "internal",
                                     meta.get("wake_sub"), meta.get("wake_name"), meta.get("card_id")) if v)
    _file_in_agent_inbox(f"wake refused at cap for {session_key}", lambda lib: (
        f"gateway: session {session_key} cannot take wakes: busy queue at cap ({depth}/{cap})\n"
        f"Refused a wake ({what}) with WakeNotAccepted; its sender retries, and every further wake "
        "is refused until the session's running turn drains the queue. The session is the fault, "
        "not the sender.\n"
        f"-# fault={lib.stamp_key(session_key)}\n-# family=gateway:busy-queue-wake-refused"))


def record_deadman_suppression(session_key: str, card: str) -> None:
    """File ONE agent-inbox item per busy session when a review-deadman tier-2 page is suppressed because the card's
    wake is still waiting, unread, in the session's queue (t_fae510f4). The caller latches it per card (the queued
    slot); the fault is the session, so the other cards waiting there join its open item (t_181fc8cd: one busy thread
    filed six in a day). A session that is still, or again, not reading is filed again after SUPPRESSION_REFILE_S;
    each card is one line in gateway.log."""
    _file_in_agent_inbox(f"deadman tier 2 for {card} suppressed in {session_key}", lambda lib: (
        f"gateway: session {session_key} has not read its card wakes past review deadman tier 2\n"
        f"First card: {card}. Nothing is lost: the card's handback waits in this session's queue and is read when the "
        "running turn ends. Until then nobody has read it, so a card that cannot wait needs its owner to act on it "
        "directly. The session is the fault, not the card. Other cards waiting there: "
        "grep 'deadman tier 2' gateway.log.\n"
        f"-# fault={lib.stamp_key(session_key)}\n-# family=gateway:deadman-suppressed-queued"), once=True)


def session_owned_by_profile(config: Any, profile: Optional[str], session_id: Any) -> bool:
    """True when a stateless (``api_server``) destination's raw session id is canonically owned by
    served *profile*'s own session store.

    A shared-listener mirror platform has no chat/thread/guild anchor a ``profile_routes`` entry
    could match, so the session store itself is the ownership proof: the row must exist in that
    profile's ``state.db`` under its own home and carry that profile's stamp (a NULL legacy stamp
    belongs to the store's own profile — the same rule the dashboard's session routes apply). An
    unserved profile, a missing row, a row stamped for another profile, or an unreadable store all
    fail closed. Shared by the Kanban notifier and the background-process wake path.
    """
    from pathlib import Path
    if not session_id or not profile:
        return False
    profile = str(profile)
    try:
        from gateway.run import _multiplex_profile_homes
        home = dict(_multiplex_profile_homes(config)).get(profile)
        if home is None:
            return False
        from persistence_assembly import open_persistence_reader
    except Exception as exc:
        logger.debug("wake: session ownership check unavailable for %s/%s: %s", profile, session_id, exc)
        return False
    try:
        with open_persistence_reader(Path(home)) as store:
            row = store.sessions.get(str(session_id))
    except Exception as exc:
        logger.debug("wake: session ownership lookup failed for %s/%s: %s", profile, session_id, exc)
        return False
    return row is not None and (row.profile_name or profile) == profile


async def offer(adapter: Any, event: Any) -> bool:
    """Hand *event* to the adapter; whether it was accepted. ``WakeRefused``: the chat is alive, its saved queue
    refused the wake, and the caller keeps it. A card wake a drain overtakes is stored here, before the answer: the
    drain gates store it only after an idle chat has accepted it, too late to tell the caller that the write failed."""
    from gateway import kanban_wake_freshness, kanban_wake_window
    from gateway.drain_notice import keeps_card_wake, store_card_wake
    from persistence.core.errors import STORE_FAILURES, AuthorityRefusal
    event._gateway_accepted = False
    if await kanban_wake_window.take(adapter, event):
        kanban_wake_freshness.note_accepted(event)
        return True
    runner: Any = getattr(adapter, "gateway_runner", None)
    overtaken = False

    def _admit(_session_key: str) -> bool:  # the adapter asks right before it claims or queues the event
        nonlocal overtaken
        overtaken = _runner_draining(adapter) and keeps_card_wake(runner, event)
        return not overtaken

    event._admission_check = _admit
    try:
        await adapter.handle_message(event)
    except (AuthorityRefusal, *STORE_FAILURES) as exc:
        raise WakeRefused(str(exc), reason=getattr(exc, "reason", None)) from exc
    if overtaken:
        if not await store_card_wake(runner, event, runner._session_key_for_source(event.source)):
            raise WakeRefused("gateway is draining and could not store the wake", reason="runtime_draining")
    if event._gateway_accepted is True:
        kanban_wake_window.note_direct(adapter, event)
        kanban_wake_freshness.note_accepted(event)
    return event._gateway_accepted is True


async def admit_internal_event(adapter: Any, event: Any) -> None:
    """Require a concrete adapter admission, not merely a handler returning None.

    The public handler return stays unchanged. This receipt means scheduled/queued,
    not model execution, authorization of a later turn, or successful outbound delivery.
    """
    event._gateway_accepted = False
    # A draining gateway answers new work with a drain notice and discards queued follow-ups,
    # so a wake admitted now would never run. Refuse it so the caller keeps it for a retry. Fork: a chat
    # on the in-process queue spools it for the next boot instead (t_cff27691).
    if _runner_draining(adapter) and not _drain_spools_wake(adapter, event):
        raise WakeRefused("gateway is draining; retry after restart", reason="runtime_draining")
    if not await offer(adapter, event):
        raise WakeNotAccepted()
    if getattr(event, "_in_wake_window", False):
        return  # on disk: a drain that begins now sends it after the boot
    # handle_message can await before it claims or queues the event (Telegram topic recovery, the
    # busy handler's profile scope). A drain seen here dooms the stored event: the drain gate refuses
    # a claimed turn and the pending discard drops a queued follow-up. Refuse it so the producer
    # retries it after the restart.
    if _runner_draining(adapter):
        from gateway.drain_notice import keeps_card_wake
        if _drain_spools_wake(adapter, event) or keeps_card_wake(adapter.gateway_runner, event):
            return  # stored by ``offer``, or left unmarked so the drain gates and the stop spool it, not run it
        raise WakeRefused("gateway began draining during admission; retry after restart",
                          reason="runtime_draining")
    # No drain began before or during admission, so the producer takes this receipt as final and
    # will not retry: a drain that begins later must run the wake rather than drop it (#138123).
    event._admitted_before_drain = True


def _runner_draining(adapter: Any) -> bool:
    return getattr(getattr(adapter, "gateway_runner", None), "_draining", False) is True


def _drain_spools_wake(adapter: Any, event: Any) -> bool:
    """Fork: True when the draining runner keeps *event* in the restart spool, answered after the boot."""
    from gateway.run_busy import chat_queue_in_process
    runner = getattr(adapter, "gateway_runner", None)
    if not chat_queue_in_process(runner, event.source):
        return False
    return bool(runner._queue_during_drain_enabled(runner._effective_busy_input_mode(event.source)))


# Marks a deliver_wake event, so the busy path admits it as the gateway's own wake (identityless,
# ahead of auth) although allow_gateway_control is False (t_11ed88d7).
GATEWAY_WAKE_META = "hermes_gateway_wake"


def _local_receipt(source: Any, display_text: str) -> dict:
    from gateway.config import Platform
    receipt = " ".join(str(display_text or "").split())[:_RECEIPT_CHARS]
    if not receipt or getattr(source, "platform", None) != Platform.LOCAL:
        return {}
    from gateway.response_filters import INTERNAL_NOTIFICATION_DISPLAY_KIND
    return {"display_kind": INTERNAL_NOTIFICATION_DISPLAY_KIND, "display_text": receipt}


async def deliver_wake(adapter: Any, *, text: str, session_id: str = "", source: Any = None,
                       notification_category: str = "result", profile: Optional[str] = None,
                       metadata: Optional[dict] = None, wake_kind: Optional[str] = None,
                       display_text: str = "") -> bool:
    """Deliver a wake turn to the session behind ``adapter``. ``session_id`` is the RAW session id
    (``X-Hermes-Session-Id`` / state.db key) — required for non-push adapters. ``source`` is the
    ``SessionSource`` for the synthetic event — required for push-capable adapters. ``profile``
    names the served profile that canonically owns a non-push destination; a non-default value is
    delivered in-process under the caller's profile scope (see ``_self_post_chat_completion``).
    ``wake_kind`` (``gateway.wake_kind``) names the wake for its progress header; detail rides
    ``metadata`` (``wake_sub`` / ``wake_name`` / ``card_id``).
    ``display_text`` (collapsed to one line of at most 200 characters; blank means none) becomes the
    card on a LOCAL source's authority-admitted wake, which an idle classic CLI needs to open the turn.
    Raises on failure so the caller can rewind/retry. Returns True only when the adapter accepted THIS
    event as a dead-home diversion (recorded and inboxed, no turn: ``gateway/dead_home_wake.py``);
    False otherwise (t_f428d1c8)."""
    if adapter_supports_push(adapter):
        if source is None:
            raise ValueError("deliver_wake: push-capable adapter requires a SessionSource")
        from gateway.platforms.event import MessageEvent, MessageType
        # Upstream commits a wake to the session authority's FIFO, whose snapshot keeps only
        # ``_AUTOMATION_METADATA`` and runs as the committed human source. A labelled fork wake lives on
        # what that drops (progress header kind and card id, card freshness, obligations, digest and
        # coalescing keys), and a deleted home must still reach the adapter's diversion, so only a bare
        # wake takes the FIFO; the others keep the adapter path, which queues behind a running turn.
        # A LOCAL chat's adapter has no message handler: its FIFO is the only way in, labels or not.
        from gateway.config import Platform
        local = getattr(source, "platform", None) == Platform.LOCAL
        from gateway.dead_home_wake import dead_home_of
        runner = getattr(adapter, "gateway_runner", None)
        is_dead = getattr(adapter, "_is_dead_channel", None)
        from gateway.run_busy import chat_queue_in_process
        if (runner is not None and (local or (wake_kind is None and not metadata))
                and not chat_queue_in_process(runner, source)
                and not (callable(is_dead) and dead_home_of(source, is_dead))):
            from gateway.session_automation import admit_route_wake
            from persistence.core.errors import AuthorityRefusal
            category = {"notification_category": notification_category} if notification_category != "result" else {}
            try:
                if await admit_route_wake(runner, adapter, source, text, "kanban-wake",
                                          category | _local_receipt(source, display_text)):
                    return False  # committed to the session FIFO: never interrupts the admitted turn
            except AuthorityRefusal as exc:
                raise WakeRefused(str(exc), reason=exc.reason) from exc
        # A wake's text is a prompt whatever it starts with: a title "/boomerang ..." ran as /boomerang
        # (t_11ed88d7). allow_gateway_control=False keeps it out of command and control-prompt dispatch.
        synth_event = MessageEvent(text=text, message_type=MessageType.TEXT, source=source, internal=True,
                                   allow_gateway_control=False, wake_kind=wake_kind,
                                   metadata={**(metadata or {}),
                                             "notification_category": notification_category,
                                             GATEWAY_WAKE_META: True})
        synth_event.set_turn_origin("kanban_wake")
        await admit_internal_event(adapter, synth_event)
        return getattr(synth_event, "_dead_home_diverted", False) is True
    if not session_id:
        raise ValueError("deliver_wake: non-push adapter (supports_async_delivery=False) "
                         "requires the raw session id to self-post the wake turn")
    extra: dict = {}
    if profile:
        extra["profile"] = profile
    if notification_category == "diagnostic":
        extra["notification_category"] = notification_category
    await _self_post_chat_completion(adapter, text=text, session_id=session_id, **extra)
    return False


def _delegation_display_metadata(evt: dict) -> dict:
    """Display-only metadata for a persisted delegation delivery row. Mirrors
    ``tui_gateway.server._async_delegation_display_metadata`` (same ``display_kind`` consumer
    contract) without importing the TUI stack."""
    raw_results = evt.get("results")
    results = [r for r in raw_results if isinstance(r, dict)] if isinstance(raw_results, list) else []
    task_count = len(results) or 1
    completed_count = sum(1 for r in results if r.get("status") in {"completed", "success"})
    failed_count = sum(1 for r in results if r.get("status") in {"failed", "error"})
    metadata = {"delegation_id": str(evt.get("delegation_id") or ""), "task_count": task_count,
                "completed_count": completed_count or task_count - failed_count,
                "failed_count": failed_count}
    if evt.get("task_failure_notice"):
        metadata["delivery_notice"] = f"task_failure:{results[0].get('task_index', '') if results else ''}"
        metadata["notification_category"] = "diagnostic"
        from gateway.warning_notifications import warning_notifications_enabled
        if not warning_notifications_enabled("api_server"):
            metadata["presentation_suppressed"] = True
    duration = evt.get("total_duration_seconds") or evt.get("duration_seconds")
    if isinstance(duration, (int, float)):
        metadata["duration_seconds"] = duration
    return metadata


async def persist_delegation_delivery(adapter: Any, *, text: str, session_id: str, evt: Optional[dict] = None) -> None:
    """Persist an async-delegation completion as a durable DELIVERY row (see module docstring)
    WITHOUT running any agent turn. Raises on failure so the caller can release the durable claim
    and retry.

    85957: on stateless api_server sessions the client owns the turn after ``event.complete`` — a completion
    must never become a new ``role=user`` prompt via the self-post (that starts an unauthorized agent turn
    and can cross a pending human-confirmation gate). Instead, append the completion to the session
    transcript as a timeline bookkeeping row (``display_kind="async_delegation_complete"`` + display
    metadata — the exact shape the TUI/desktop delivery path persists), WITHOUT running any agent turn.
    Clients polling ``GET /api/sessions/{id}/messages`` see it immediately; the pre-request repair belt
    folds it into the next real client turn as context. See #85957.
    """
    if not session_id:
        raise ValueError("persist_delegation_delivery: raw session id required to persist "
                         "the completion on the api_server session transcript")
    ensure = getattr(adapter, "_ensure_store", None)
    db: Any = await asyncio.to_thread(ensure) if callable(ensure) else None
    store = adapter._store_beside(db) if db is not None else None
    if store is None:
        raise RuntimeError("persist_delegation_delivery: api_server SessionDB unavailable — "
                           f"cannot persist completion for session {session_id}")
    # #98619: the parent run may have compressed/rotated between dispatch and this detached
    # completion — the captured origin id is then a closed parent and the append below is
    # rejected with CompressionSessionClosedError forever (the watcher retries the same stale
    # id). Adopt the live continuation tip first, the same canonical resolution
    # /api/sessions/{id}/messages reads use, so the delivery row lands where the next run and
    # the messages endpoint both resolve. Fails open to the original id.
    try:
        resolved = await store.aio.lineage.resolve_resume_target(session_id)
        if resolved:
            session_id = str(resolved)
    except Exception:
        logger.debug("delegation delivery continuation resolve failed for %s", session_id, exc_info=True)
    from persistence.conversation.messages import DelegationDelivery
    await store.aio.messages.append_delegation_delivery(
        session_id, DelegationDelivery(text, _delegation_display_metadata(evt or {})))
    logger.info(
        "async delegation completion persisted as delivery row for api_server session %s (no wake turn)", session_id
    )


async def _self_post_chat_completion(adapter: Any, *, text: str, session_id: str,
                                      notification_category: str = "result",
                                      profile: Optional[str] = None) -> None:
    """POST the wake text to the in-pod API server as a normal session turn, using the adapter's
    own bind host/port/key. Session continuation via ``X-Hermes-Session-Id`` is 403-gated on
    ``API_SERVER_KEY``, so a missing key is a hard error rather than a wake in a fresh session
    nobody watches.

    ``profile`` (a served secondary under ``gateway.multiplex_profiles``) takes the IN-PROCESS
    route instead of the HTTP one: the shared listener's ``/p/<profile>/`` mirror authenticates
    with that profile's own ``API_SERVER_KEY`` — which a route-only profile legitimately does not
    have — and an unprefixed self-post would resume the session in the DEFAULT profile's store.
    The caller already holds the owner profile's runtime scope, so the turn lands in that profile's
    own session. A non-default profile whose adapter cannot run in-process fails closed.
    """
    if profile and str(profile) != "default":
        in_process: Any = getattr(adapter, "run_internal_session_turn", None)
        if not callable(in_process):
            raise RuntimeError(
                f"wake self-post for served profile {profile!r} requires in-process session "
                "delivery; refusing to self-post as the default profile")
        await in_process(session_id=session_id, text=text, profile=str(profile),
                         notification_category=notification_category)
        return
    import aiohttp
    host = str(getattr(adapter, "_host", "") or "127.0.0.1")
    if host in ("0.0.0.0", "::", "*"):
        host = "127.0.0.1"  # wildcard bind — connect over loopback
    port = int(getattr(adapter, "_port", 0) or 8642)
    api_key = str(getattr(adapter, "_api_key", "") or "")
    if not api_key:
        raise RuntimeError("wake self-post requires API_SERVER_KEY: session continuation via "
                           "X-Hermes-Session-Id is rejected (403) on an unauthenticated API "
                           "server, so the wake cannot reach the target session")
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"  # bare IPv6 literal
    url = f"http://{host}:{port}/v1/chat/completions"
    headers = {"Authorization": f"Bearer {api_key}", "X-Hermes-Session-Id": session_id}
    payload = {"model": str(getattr(adapter, "_model_name", "") or "hermes-agent"),
               "messages": [{"role": "user", "content": text}], "stream": False}
    if notification_category == "diagnostic":
        payload["hermes_notification_category"] = "diagnostic"
    last_err: Optional[BaseException] = None
    attempts = 1 + len(_RETRY_DELAYS_SECONDS)
    for attempt in range(attempts):
        if attempt:
            await asyncio.sleep(_RETRY_DELAYS_SECONDS[attempt - 1])
        try:
            timeout = aiohttp.ClientTimeout(total=WAKE_TURN_TIMEOUT_SECONDS)
            async with aiohttp.ClientSession(timeout=timeout) as http:
                async with http.post(url, json=payload, headers=headers) as resp:
                    if resp.status == 429:  # concurrency cap — transient; back off and retry
                        last_err = RuntimeError(
                            f"wake self-post got HTTP 429 (concurrency cap) for session {session_id}"
                        )
                        logger.warning("%s; attempt %d/%d", last_err, attempt + 1, attempts)
                        continue
                    if resp.status >= 400:  # non-transient (auth/validation): fail immediately
                        body = (await resp.text())[:300]
                        raise RuntimeError(
                            f"wake self-post failed for session {session_id}: HTTP {resp.status}: {body}"
                        )
                    await resp.read()
                    logger.info("wake self-post delivered for session %s (attempt %d)", session_id, attempt + 1)
                    return
        except (TimeoutError, aiohttp.ClientError, OSError) as exc:
            last_err = exc
            logger.warning("wake self-post transient failure for session %s (attempt %d/%d): %s",
                           session_id, attempt + 1, attempts, exc)
    raise RuntimeError(
        f"wake self-post gave up for session {session_id} after {attempts} attempts: {last_err}"
    ) from last_err
