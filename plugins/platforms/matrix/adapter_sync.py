"""Matrix sync-loop helpers split out of adapter.py: which sync errors are permanent, is it still syncing."""

import time
from typing import Any, Optional


# Auth errcodes that genuinely require re-authentication (never retried).
_MATRIX_PERMANENT_ERRCODES = frozenset({
    "m_unknown_token",
    "m_missing_token",
    "m_forbidden",
})


def _is_permanent_matrix_auth_error(exc: BaseException) -> bool:
    """Return True only for genuine auth failures that must stop the sync loop.

    A transient homeserver outage surfaces as a 5xx whose body may be an HTML
    error page (Umbrel's app-proxy returns one). Naive substring checks like
    ``"403" in str(exc)`` false-positive on digits embedded in that HTML (an SVG
    path coordinate such as ``1403.2`` contains ``403``) or in the ``since`` token
    echoed by a timeout message, which stopped the sync loop permanently on a
    passing blip. mautrix raises ``MatrixRequestError`` with ``errcode`` and
    ``http_status`` for every non-2xx, so classify on those alone; anything
    without a structured auth signal (timeouts, dropped connections, 5xx) is
    retried. Deliberately not ``.status``/``.status_code``/``.code``: those
    belong to unrelated exception shapes (aiohttp responses, OS errno) and can
    misclassify on a coincidental integer.
    """
    errcode = getattr(exc, "errcode", None)
    if isinstance(errcode, str) and errcode.strip().lower() in _MATRIX_PERMANENT_ERRCODES:
        return True
    status = getattr(exc, "http_status", None)
    return isinstance(status, int) and status in (401, 403)


class MatrixIntakeMixin:
    is_connected: bool
    _sync_read_at: Optional[float] = None  # when the last answered /sync was asked for (monotonic)

    def note_sync(self: Any, sync_data: dict[str, Any], snapshot: bool = False) -> None:
        """Every event of one /sync answer as the homeserver sent it: encrypted ones name their sender too.
        A ``snapshot`` also repeats old events. In one, a person was there when the homeserver dated the event, and an
        event without a date (a pending invite) tells nothing. Otherwise what comes is new, whatever its date."""
        now = time.time()
        for membership in (sync_data.get("rooms") or {}).values():
            for room in membership.values():
                if (room.get("timeline") or {}).get("limited"):
                    self.note_intake_gap("a Matrix sync was cut short")
                for part in ("state", "timeline", "invite_state", "knock_state", "ephemeral"):
                    for event in (room.get(part) or {}).get("events") or []:
                        content = event.get("content") or {}
                        people = [(event.get("sender"), event.get("origin_server_ts"))]
                        people += [(user, now * 1000) for user in content.get("user_ids") or []]  # typing now
                        if event.get("type") == "m.receipt":
                            people += [(user, receipt.get("ts")) for kinds in content.values()
                                       for users in kinds.values() for user, receipt in users.items()]
                        for person, sent_ms in people:
                            if person and (sent_ms is not None or not snapshot):
                                idle = max(0.0, now - sent_ms / 1000) if snapshot else 0.0
                                self.note_inbound(person, str(event.get("type")), idle)

    @property
    def intake_age(self) -> Optional[float]:
        """An answer holds what came before its request. None is asked for while a batch is handled, and a failing
        sync loop leaves the adapter "connected"."""
        return time.monotonic() - self._sync_read_at if self.is_connected and self._sync_read_at is not None else None
