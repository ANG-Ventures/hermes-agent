"""How far back the reconnect backfill scans, and when the current Discord outage began."""
from __future__ import annotations

import logging
import math
import time
from typing import Any, Optional

logger = logging.getLogger(__name__)


def anchor_epoch(
    *, now: float, lookback_s: float, margin_s: float,
    shutdown_ts: Optional[float], connection_lost_ts: Optional[float],
) -> float:
    """``max(min(shutdown_ts, connection_lost_ts) - margin, now - lookback)``; the floor alone when neither is known.

    - ``shutdown_ts`` is stamped at drain-END, after the up-to-180s agent drain in which messages were
      already dropped, so ``margin`` (300 s) must exceed that drain. It is also re-stamped by the teardown
      of every failed reconnect attempt, so alone it says when the LAST adapter stopped, not when Discord
      was lost.
    - ``connection_lost_ts`` is the start of the current outage. An adapter can be dead for minutes before
      its process stops (2026-12-27: lost 09:09:16, stopped 09:17:40, three messages in between missed).
    - ``now - lookback`` bounds a long outage: messages older than it are not recovered.

    Too broad is safe: the session transcript dedups what was already processed.
    """
    starts = [ts for ts in (shutdown_ts, connection_lost_ts) if ts is not None]
    floor = now - lookback_s
    return max(min(starts) - margin_s, floor) if starts else floor


def warn_uncovered_span(name: str, *, now: float, lookback_s: float, connection_lost_ts: Optional[float]) -> None:
    """One content-free line when the outage began before the lookback floor.

    The outage may have ended long ago and stayed open because a re-inject failed.
    """
    floor = now - lookback_s
    if connection_lost_ts is not None and connection_lost_ts < floor:
        logger.warning(
            "[%s] PHASE=restart_backfill_uncovered uncovered_s=%d lost_ts=%d scan_from=%d: the outage began "
            "before the backfill lookback; messages still missing from this span are not recovered",
            name, floor - connection_lost_ts, connection_lost_ts, floor,
        )


async def read_missed_window(channel: Any, *, anchor: Any, restart_anchor: Any, limit: int) -> tuple[list[Any], bool]:
    """``channel``'s messages after ``anchor``, oldest first, and whether every read worked.

    The span after ``restart_anchor`` (the window without the outage) is read on its own ``limit``, so
    traffic from before it cannot use up the page. The older span the outage adds has a second ``limit``
    and is read newest first: its early part is the margin before the loss, mostly answered already.
    """
    recent = [msg async for msg in channel.history(after=restart_anchor, oldest_first=True, limit=limit)]
    if anchor.id >= restart_anchor.id:
        return recent, True
    try:
        earlier = [msg async for msg in channel.history(
            after=anchor, before=restart_anchor, oldest_first=False, limit=limit)]
    except Exception:
        logger.debug("backfill: reading the outage span failed", exc_info=True)
        return recent, False
    return sorted(earlier + recent, key=lambda msg: int(msg.id)), True


def already_taken(store: Any, session_id: Optional[str], message_id: str, bot: Optional[str]) -> tuple[bool, bool]:
    """``(answered, present)``: whether a gateway session holds this message, so it must not run again.

    The channel's own session is asked first, because it also knows the messages that came in by /steer. Then every
    session: a mention answered in a new thread is stored under that thread, not under the channel it was read from.
    ``bot`` (``receiving_bot``) leaves out the sessions of this gateway's other bots.
    """
    if session_id is not None:
        answered, present = store.has_platform_message_id_answerable(session_id, message_id)
        if not answered or present:
            return answered, present
    return store.knows_platform_message_id_answerable(message_id, bot)


def receiving_bot(adapter: Any) -> Optional[str]:
    """The ``transport_profile`` the sessions of ``adapter``'s bot carry; ``None`` when the gateway has one bot."""
    from gateway.session_identity import transport_profile_of
    source = adapter.build_source(chat_id="")
    adapter._canonicalize(source)
    return transport_profile_of(source)


class ConnectionOutageState:
    """The first loss of the current outage, kept in the restart-recovery state file.

    A base for the state class that owns ``_lock`` and the ``_writer`` persisting ``outage_snapshot()``.
    Every method is loop-safe: writes go through the coalescing writer thread.
    """

    _lock: Any
    _writer: Any
    _lost_ts: Optional[float] = None
    _losses = 0  # losses seen by this instance, so a sweep can tell that one happened while it ran

    def _load_outage(self, raw: Any) -> None:
        try:
            lost_ts = None if raw is None else float(raw)
        except (TypeError, ValueError, OverflowError):
            lost_ts = None
        self._lost_ts = lost_ts if lost_ts is not None and math.isfinite(lost_ts) else None

    def _outage_snapshot(self) -> dict[str, float]:
        return {} if self._lost_ts is None else {"connection_lost_ts": self._lost_ts}

    def mark_connection_lost(self, now: float) -> None:
        """Only the first loss of an outage sets the time."""
        with self._lock:
            self._losses += 1
            if self._lost_ts is None:
                self._lost_ts = now
        self._writer.schedule()

    def mark_outage_swept(self, losses: int, *, floor: float, recovered: bool = True) -> None:
        """A sweep ended: close the outage unless Discord was lost again after ``losses`` was read.

        A sweep that left messages behind (``recovered`` False) keeps it open for the next one, until the
        loss is older than ``floor``, the lookback bound no scan reaches past.
        """
        with self._lock:
            if losses != self._losses:
                return
            if not recovered and self._lost_ts is not None and self._lost_ts >= floor:
                return
            self._lost_ts = None
        self._writer.schedule()

    @property
    def connection_losses(self) -> int:
        with self._lock:
            return self._losses

    @property
    def connection_lost_ts(self) -> Optional[float]:
        with self._lock:
            return self._lost_ts


class DiscordOutageMixin:
    """Records when the adapter lost Discord."""

    def _set_fatal_error(self: Any, code: str, message: str, *, retryable: bool) -> None:
        super()._set_fatal_error(code, message, retryable=retryable)  # ty: ignore[unresolved-attribute]
        self._note_connection_lost(time.time())

    def _note_connection_lost(self: Any, now: float) -> None:
        """Fail-open: this runs inside fatal handling and teardown, which must go on without it."""
        try:
            self._restart_recovery.mark_connection_lost(now)
        except Exception:
            logger.debug("[%s] could not record the lost connection", self.name, exc_info=True)
