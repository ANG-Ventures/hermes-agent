"""The window a chat's card wakes wait in, to leave as one ``[wake digest]`` (t_554dea85).

Owner's ruling (Discord 1588221909043118180): one combined message per chat on an adaptive wait, every number
tunable without a restart. ``kanban.wake_window``, seconds, read at every release:

* ``min_wait``: the message leaves this long after the first waiting wake. 0 (the default) = no window at all;
* ``per_event``: and not before this long after the latest wake that joined;
* ``max_wait``: but no later than this after the first one. 0 = no later than ``min_wait``;
* ``quiet_first``: a chat that got no card message for this long gets the next wake at once. 0 = off;
* ``max_cards`` (default 12): most cards in one message; the rest leave right behind it.

``straight_to_chat`` says which events come here with no helper (``kanban_wake_route``).

``sendback_line_only`` (default off, t_0671a813): the line of a send-back whose worker is on it again starts no message.
It waits (:data:`LINE_ONLY`) for the next card message its conversation gets for any other reason. :func:`_ask_board`
asks the board about it every ``ASK_S``, also after a restart, and once more right before a message leaves. A run that
ends without handing the work back makes the line an ordinary wake again, whose wait is counted from its arrival. Off,
or no window: every line is an ordinary wake.

A blocked worker's wake never waits and takes everything that waits for its chat along. A wake is a card wake when it
is a kanban wake or names a card.

``gateway.wake.offer`` hands every wake for a push chat to :func:`take`. A wake it takes is on disk first, in the file
of the deferred wakes (``kanban_wake_defer.PendingWakes.window``), so its producer may count it as delivered and a
restart loses nothing: the gateway's start goes on with it (:func:`resume`). One task releases, :func:`_watch`, which
runs while a wake waits. A release that crashes before its write sends twice, never not at all. The chat's own queue
rules come after the window and are unchanged.
"""
from __future__ import annotations

import asyncio
import contextvars
import dataclasses
import json
import logging
import math
import time
from types import SimpleNamespace
from typing import Any, Iterator, Optional

from gateway.dead_home_wake import wake_cards
from gateway.kanban_wake_freshness import META_KEY, STRAIGHT, filter_event, holds_read
from gateway.kanban_wake_route import is_sendback_line, worker_on_it
from gateway.wake_kind import CARD_ID_KEY, KANBAN, WAKE_SUB_KEY, kanban_wake_sub

logger = logging.getLogger(__name__)

DEFAULT_MAX_CARDS = 12
POLL_S = 1.0        # while a wake waits: how soon a due release, or a changed number, is seen
RETRY_S = 10.0      # a chat that refused a release is asked again after this
GIVE_UP_S = 24 * 3600.0     # from a wake's first refusal; as a boomerang handback's (``DEAD_LETTER_AFTER_S``)
_BLOCKED_KINDS = frozenset({"blocked", "block_loop_detected"})
_PIN = "gateway_session_id"
REFUSED_AT = "refused_at"   # a row's first failed delivery
TRIED_AT = "tried_at"       # and its last one: the chat is asked again ``RETRY_S`` later, also after a restart
LINE_ONLY = "line_only"     # in a row that starts no message by itself: why
ASKED_AT = "asked_at"       # when the board was last asked about that row
ASK_S = 10.0                # how soon a run that started, or died, is seen


@dataclasses.dataclass(frozen=True)
class Settings:
    min_wait: float = 0
    per_event: float = 0
    max_wait: float = 0
    quiet_first: float = 0
    max_cards: int = DEFAULT_MAX_CARDS
    sendback_line_only: bool = False

    def due(self, first: float, last: float, joined: bool) -> tuple[float, str]:
        """When a window that opened at ``first`` and was last joined at ``last`` releases, and by which rule."""
        if not self.min_wait:   # switched off: what still waits leaves now
            return first, "min"
        at, rule = first + self.min_wait, "min"
        if joined and last + self.per_event > at:
            at, rule = last + self.per_event, "per_event"
        if not self.max_wait:
            return first + self.min_wait, "min"
        return (first + self.max_wait, "max") if first + self.max_wait < at else (at, rule)


def read_settings() -> Settings:
    """``kanban.wake_window`` as the gateway's own config has it now (blocking). A bad value is its default."""
    from gateway.kanban_watchers_common import _run_in_fresh_context
    from hermes_cli.config import load_config_readonly

    try:
        raw = ((_run_in_fresh_context(load_config_readonly) or {}).get("kanban") or {}).get("wake_window") or {}
        given = {f.name: raw[f.name] for f in dataclasses.fields(Settings) if f.name in raw}
    except Exception as exc:  # health: allow BLE001 -- an unreadable config must not hold a wake
        logger.warning("kanban.wake_window not read (%s); no window", exc)
        return Settings()
    good = {}
    for name, value in given.items():
        number = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
        if isinstance(value, bool) if name == "sendback_line_only" else number and (
                value >= 0 if name != "max_cards" else value >= 1 and value == int(value)):
            good[name] = value
        else:
            logger.warning("kanban.wake_window.%s=%r is not usable; using the default", name, value)
    return Settings(**good)


def _store(runner: Any) -> Any:
    from gateway.kanban_wake_defer import _state
    from gateway.kanban_watchers_common import _run_in_fresh_context

    return _run_in_fresh_context(_state, runner)   # a caller inside another profile's scope: still this gateway's file


def _is_blocked(event: Any) -> bool:
    meta = event.metadata or {}
    return meta.get(WAKE_SUB_KEY) == "needs-input" or any(
        _BLOCKED_KINDS & set(card.get("kinds") or ()) for card in meta.get(META_KEY) or ())


def _ask_board(rows: list, cfg: Settings, now: float, max_age: float = ASK_S) -> bool:
    """Blocking. Set or clear :data:`LINE_ONLY` on the send-back lines among *rows*, and say so in the wake ledger. An
    answer younger than *max_age* stands.
    True when a row changed: the watch then writes the file, so that the next gateway knows what the ledger says."""
    from gateway import kanban_boomerang_wake as ah
    from gateway.kanban_watchers_common import _run_in_fresh_context

    on, changed = bool(cfg.sendback_line_only and cfg.min_wait), False
    for row in rows:
        cards, was = (row["event"].get("metadata") or {}).get(META_KEY) or (), row.get(LINE_ONLY)
        if len(cards) != 1 or not is_sendback_line(cards[0]) or (
                now - row.get(ASKED_AT, -math.inf) < max_age if on else not was):
            continue
        row[ASKED_AT] = now
        try:
            waits, why = worker_on_it(cards[0]) if on else (False, "kanban.wake_window.sendback_line_only is off")
        except Exception as exc:  # health: allow BLE001 -- unknown: the line is an ordinary wake, as before
            logger.warning("kanban wake window: runs of %s not read: %s", cards[0]["task_id"], exc)
            waits, why = False, "the board could not be read"
        if why == was or not (waits or was):
            continue
        changed = True
        if waits:
            row[LINE_ONLY] = why
        else:
            del row[LINE_ONLY]
        reason = f"{why} since this send-back: " + (
            "the line waits for the chat's next card message and starts no turn" if waits else "the line may start a turn again")
        logger.info("kanban wake window: %s %s", cards[0]["task_id"], reason)
        try:
            _run_in_fresh_context(lambda: ah.BoomerangWakeState().update_claim(cards[0]["claim_key"], reason=reason))
        except Exception as exc:  # health: allow BLE001 -- the log line above has it too
            logger.warning("kanban wake window: ledger row of %s not written: %s", cards[0]["claim_key"], exc)
    return changed


def _per_card(event: Any) -> list:
    """An owner wake that lists several cards, as one wake per card; any other wake as it is."""
    cards = (event.metadata or {}).get(META_KEY) or []
    if len(cards) < 2 or event.text != "\n\n".join(str(c.get("text") or "") for c in cards):
        return [event]
    return [dataclasses.replace(event, text=c["text"], metadata={
        **event.metadata, META_KEY: [c], CARD_ID_KEY: c["task_id"], WAKE_SUB_KEY: kanban_wake_sub(c.get("kinds") or ())})
        for c in cards]


def _row(key: str, event: Any, now: float) -> Optional[dict]:
    from gateway.fork_ext.restart_followups import event_fields
    from gateway.session_identity import transport_profile_of

    fields, _bad = event_fields(event)
    if fields is None:
        return None
    # A copy: the event goes on to its producer, the row to the file.
    return json.loads(json.dumps({"key": key, "at": now, "text": event.text or "", "source": event.source.to_dict(),
                                  "transport_profile": transport_profile_of(event.source), "event": fields,
                                  "origin": event.turn_origin()}))


def _event(runner: Any, row: dict) -> Any:
    from gateway.fork_ext.restart_followups import event_kwargs, restore_carried_flags
    from gateway.platforms.event import MessageEvent
    from gateway.session import SessionSource
    from gateway.session_identity import restore_identity

    source = SessionSource.from_dict(row["source"])
    restore_identity(source, runner=runner, transport_profile=row.get("transport_profile"))
    fields = json.loads(json.dumps(row["event"]))   # the release edits its event; a refused one is built again
    event = MessageEvent(text=row["text"], source=source, **event_kwargs(fields))
    restore_carried_flags(event, fields)
    if row.get("origin"):
        event.set_turn_origin(row["origin"])
    return event


async def take(adapter: Any, event: Any) -> bool:
    """True: the window has *event*, on disk or already sent. False: the caller offers it itself, as with no window."""
    runner = getattr(adapter, "gateway_runner", None)
    meta = getattr(event, "metadata", None) or {}
    if (runner is None or getattr(event, "_left_wake_window", False)
            or not (getattr(event, "wake_kind", None) == KANBAN or meta.get(CARD_ID_KEY))):
        return False
    key = event._wake_chat = runner._session_key_for_source(event.source)
    if getattr(event, "media_urls", None):
        return False
    cfg = await asyncio.to_thread(read_settings)
    if not cfg.min_wait:
        return False
    store, now = _store(runner), time.time()
    if store.unread:    # as below: it cannot be on disk, so it may not wait
        return False
    rows = [_row(key, one, now) for one in _per_card(event)]
    if None in rows:
        return False
    waiting = any(r["key"] == key and LINE_ONLY not in r for r in store.window)
    quiet = cfg.quiet_first and not waiting and now - store.window_sent.get(key, -math.inf) >= cfg.quiet_first
    store.window = [*store.window, *rows]
    try:
        await asyncio.to_thread(store.write)
    except OSError:   # logged there; only a wake that is on disk may wait
        store.window = [r for r in store.window if not any(r is mine for mine in rows)]
        return False
    event._gateway_accepted = event._in_wake_window = True
    if cfg.sendback_line_only and await asyncio.to_thread(_ask_board, rows, cfg, now):
        store.unsaved = True
    if _is_blocked(event) or (quiet and not all(LINE_ONLY in row for row in rows)):
        await _send(runner, store, key, cfg, "blocked" if _is_blocked(event) else "quiet_first")
    resume(runner)
    return True


def note_direct(adapter: Any, event: Any) -> None:
    """The chat took *event* itself. A card wake (:func:`take` named its chat) counts for ``quiet_first``."""
    if key := getattr(event, "_wake_chat", None):
        _store(adapter.gateway_runner).window_sent[key] = time.time()


def _open(store: Any) -> bool:
    """Wakes wait, are on their way, or left and are still in the file; or the file is not read yet."""
    return bool(store.window or store.window_sends or store.unsaved or store.unread)


def resume(runner: Any) -> None:
    """Watch the window until it is empty (no-op when it is, or is watched). At a boot: go on with what waited."""
    store = _store(runner)
    if _open(store) and (store.window_watch is None or store.window_watch.done()):
        # An empty context: this outlives the wake, whose profile scope must not leak into later ones.
        store.window_watch = asyncio.get_running_loop().create_task(_watch(runner, store), context=contextvars.Context())


async def _watch(runner: Any, store: Any) -> None:
    writing = None
    while _open(store) and not getattr(runner, "_draining", False):
        await asyncio.sleep(POLL_S)
        try:
            await release_due(runner)
            # The file still holds wakes that left. Not awaited: a stalled write holds up no release.
            if store.unsaved and (writing is None or writing.done()):
                writing = asyncio.ensure_future(_save(store))
        except Exception as exc:  # health: allow BLE001 -- the rows are on disk; the next pass tries again
            logger.warning("kanban wake window: pass failed: %s", exc, exc_info=True)


async def release_due(runner: Any) -> list[asyncio.Future]:
    """Start a send for every chat whose window is over. Not awaited here: a slow chat holds up no other."""
    store = _store(runner)
    if not store.window:
        return []
    cfg, now = await asyncio.to_thread(read_settings), time.time()
    if cfg.sendback_line_only or any(LINE_ONLY in row for row in store.window):
        # Not a row that is on its way: its ledger reason stays the one it left with.
        idle = [r for r in store.window if r["key"] not in store.window_sends]
        if await asyncio.to_thread(_ask_board, idle, cfg, now):
            store.unsaved = True
    chats: dict[str, list] = {}
    for row in store.window:
        if LINE_ONLY not in row:
            chats.setdefault(row["key"], []).append(row)
    sends = []
    for key, rows in chats.items():
        at, rule = cfg.due(rows[0]["at"], rows[-1]["at"], len(rows) > 1)
        if tried := max(row.get(TRIED_AT, row.get(REFUSED_AT, 0)) for row in rows):   # it had its release
            at, rule = tried + RETRY_S, "retry"
        if now >= at and key not in store.window_sends:
            sends.append(asyncio.ensure_future(_send(runner, store, key, cfg, rule)))
    return sends


async def _send(runner: Any, store: Any, key: str, cfg: Settings, rule: str) -> None:
    """Everything that waits for the chat ``key``, one send per chat at a time. Never raises: the wakes are on disk."""
    while (running := store.window_sends.get(key)) is not None:
        await asyncio.wait({running})
    send = store.window_sends[key] = asyncio.ensure_future(_release(runner, store, key, cfg, rule))
    try:
        await asyncio.wait({send})
        send.result()
    except Exception as exc:  # health: allow BLE001 -- the wakes stay and are tried again
        logger.warning("kanban wake window: release for %s failed: %s", key, exc, exc_info=True)
        await _refused(store, key, [row for row in store.window if row["key"] == key], exc)
    finally:
        if store.window_sends.get(key) is send:
            del store.window_sends[key]


async def _release(runner: Any, store: Any, key: str, cfg: Settings, rule: str) -> None:
    from gateway.wake import admit_internal_event

    if getattr(runner, "_draining", False):
        return   # they are on disk: the next gateway process sends them
    pairs, dropped, failed = [], [], []
    waiting = [r for r in store.window if r["key"] == key]
    # A worker may have started since the last look: an old answer starts no turn (Prism a52229daf200).
    if await asyncio.to_thread(_ask_board, waiting, cfg, time.time(), 0):
        store.unsaved = True
    for row in waiting:
        try:
            event = _event(runner, row)
            # A card may have closed while its wake waited: the check a queued wake gets before its turn.
            gone = await asyncio.to_thread(filter_event, event, stage="window")
        except Exception as exc:  # health: allow BLE001 -- one wake that cannot be checked stops no other
            failed.append((row, exc))
            continue
        if gone:
            dropped.append(row)
        else:
            pairs.append((row, event))
    try:
        current = await asyncio.to_thread(runner.session_store.peek_session_id, key)
    except Exception as exc:  # health: allow BLE001 -- unknown: a wake with no pin leaves in a message of its own
        logger.warning("kanban wake window: conversation of %s not read: %s", key, exc)
        current = None
    # Blocked first across the conversations too, and one that refuses its message stops no other's.
    for batch in sorted(_batches(pairs, cfg.max_cards, current),
                        key=lambda batch: not any(_is_blocked(event) for _row, event in batch)):
        rows, events, now = [r for r, _e in batch], [e for _r, e in batch], time.time()
        if all(LINE_ONLY in row for row in rows):   # what it would ride with is closed, or another conversation's
            continue
        try:
            event = _combined(events) if len(events) > 1 else events[0]
            event._left_wake_window = True
            adapter = runner._adapter_for_source(event.source)
            if adapter is None:
                raise RuntimeError("no live adapter")
            await admit_internal_event(adapter, event)
        except Exception as exc:  # health: allow BLE001 -- whatever refused it, the wakes stay and are tried again
            await _refused(store, key, rows, exc)
            continue
        store.window_sent[key] = now
        logger.info("kanban_wake_window release chat=%s events=%d cards=%d oldest_s=%.0f rule=%s "
                    "min_wait=%g per_event=%g max_wait=%g quiet_first=%g max_cards=%d", key, len(rows),
                    len({c for e in events for c in wake_cards(e)}), now - min(r["at"] for r in rows), rule,
                    cfg.min_wait, cfg.per_event, cfg.max_wait, cfg.quiet_first, cfg.max_cards)
        await _forget(store, rows)
    # Last, because each writes the file, and a stalled write must not hold up what goes to the chat.
    await _forget(store, dropped)
    for row, exc in failed:
        await _refused(store, key, [row], exc)


async def _refused(store: Any, key: str, rows: list, exc: Exception) -> None:
    """The producers count these wakes as delivered, so one given up is paged like any admitted wake that is lost: from
    its row, since the event may be what cannot be built (Prism a900f1036acb)."""
    from gateway import turn_error_pager

    now = time.time()   # of the refusal: the chat may have taken long to give it
    logger.warning("kanban wake window: %d wake(s) for %s not taken (%s); kept for retry", len(rows), key, exc)
    for row in rows:
        row.setdefault(REFUSED_AT, now)
        row[TRIED_AT] = now
    await _save(store)
    old = [row for row in rows if now - row[REFUSED_AT] > GIVE_UP_S]
    for row in old:
        event = SimpleNamespace(text=row["text"], source=SimpleNamespace(**row["source"]),
                                metadata=row["event"].get("metadata"))
        logger.error("KANBAN_WAKE_DROPPED card=%s key=%s: %s", ",".join(wake_cards(event)) or "?", key, exc)
        turn_error_pager.page_dropped_wake(event, f"not taken for 24 h: {exc}", key)
    await _forget(store, old)


async def _forget(store: Any, rows: list) -> None:
    if not rows:
        return
    store.window = [r for r in store.window if not any(r is gone for gone in rows)]
    await _save(store)


async def _save(store: Any) -> None:
    try:
        await asyncio.to_thread(store.write)
    except OSError:
        store.unsaved = True   # logged there; the watch writes it


def _batches(pairs: list, max_cards: int, current: Optional[str]) -> Iterator[list]:
    """The messages of one release. Wakes pinned to different conversations never share one (Prism 77c8e2481627); a
    wake with no pin goes with those of the chat's *current* one, never with a closed one's, whose message is dropped
    at its turn (Prism 11314b3c5ea3). A card's wakes stay together, and blocked cards come first: a second
    message can wait behind the first one's turn. Lines that start no message come last: they take the room that is
    left, not a message of their own, which would not leave (Prism cb4bddea4cea)."""
    pins = [(event.metadata or {}).get(_PIN) or "" for _row, event in pairs]
    messages: dict[str, dict] = {}
    for n, (pin, pair) in enumerate(zip(pins, pairs)):
        cards = wake_cards(pair[1])
        messages.setdefault(pin or current or "", {}).setdefault(cards[0] if len(cards) == 1 else n, []).append(pair)
    for by_card in messages.values():
        batch, size = [], 0
        for wakes in sorted(by_card.values(), key=lambda wakes: (
                not any(_is_blocked(e) for _r, e in wakes), all(LINE_ONLY in r for r, _e in wakes))):
            more = len(wake_cards(wakes[0][1]))
            if batch and size + more > max_cards:
                yield batch
                batch, size = [], 0
            batch, size = [*batch, *wakes], size + more
        yield batch


def _combined(events: list) -> Any:
    """The existing digest of *events*, oldest first, to the conversation the newest pinned one names."""
    from gateway.run_busy import _add_to_wake_digest, _new_wake_digest
    from gateway.wake import GATEWAY_WAKE_META
    from gateway.wake_digest import CHILD_READ_KEY, whole_line

    digest: Any = _new_wake_digest(next((e for e in reversed(events) if e.metadata.get(_PIN)), events[-1]))
    digest._wake_digest["waited"] = True
    cards = []
    for event in events:
        if any(holds_read(card) for card in event.metadata.get(META_KEY) or ()):
            event.metadata.update({CHILD_READ_KEY: True})   # also one without its producer's marker
        event.metadata = {**event.metadata, **whole_line(event)}
        if any(card.get("handback_action") == STRAIGHT for card in event.metadata.get(META_KEY) or ()):
            event.metadata[CHILD_READ_KEY] = False   # its line says all of it: no copy below the card lines
        _add_to_wake_digest(digest, event, released=True)
        cards += event.metadata.get(META_KEY) or []
    # The gateway's own wake, for the saved queue; its cards, for the release log and a deleted chat's record; and a
    # drop at the turn's route check is paged.
    digest.metadata.update({GATEWAY_WAKE_META: True, META_KEY: cards}, **(
        {"kanban_owner_wake": True} if any(e.metadata.get("kanban_owner_wake") for e in events) else {}))
    return digest
