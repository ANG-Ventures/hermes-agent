"""Session ``/yolo``: the one toggle / restore / carry contract every surface calls.

The bypass itself is ``approval.gate``'s in-memory per-key set, so every process starts with it empty.
Each surface persists it where its session identity lives: CLI, TUI and Desktop on the session row
(``model_config.yolo_mode``), the messaging gateway on the routing entry, whose key outlives compression
rotations; sessions the gateway owns for CLI/TUI/Desktop clients (``config.set key=yolo``) and their managed
workers use that same routing entry. The surface hands its writer in as ``persist(enabled)``; everything else
is decided here, so the CLI ``/yolo``, the TUI Shift+Tab, the Desktop zap and a Telegram ``/yolo`` behave the same.
"""

import logging
import threading
from typing import Any, Callable, Optional

from agent.i18n import t
from approval import gate as approval
from approval import preapproved

logger = logging.getLogger(__name__)

Persist = Optional[Callable[[bool], Any]]

# The switches of one gateway chat run one at a time: the store write and the live flip of an ON are two steps, and an
# OFF between them was undone by the second. A chat's last OFF or /new by its place in the order of arrival: an ON that
# came before it and runs after it does nothing.
_switching = tuple(threading.Lock() for _ in range(64))
_last_off: dict[str, int] = {}


def _switch_lock(session_key: str) -> threading.Lock:
    return _switching[hash(session_key) % len(_switching)]


def yolo_request(args: str) -> Optional[str]:
    """What the words behind a typed ``/yolo`` ask for: ``toggle`` (none), ``on``, ``off`` or ``status``. None for
    anything else, which changes nothing."""
    word = " ".join(args.split()).lower() or "toggle"
    return word if word in ("toggle", "on", "off", "status") else None


def plain_yolo(name: str) -> str:
    """The ``gateway.yolo`` message *name* without its chat markup, for a client that shows plain text."""
    return t(f"gateway.yolo.{name}").replace("**", "").replace("`", "")


def _persist(persist: Persist, enabled: bool, session_key: str) -> None:
    # Best-effort: the live flag is authoritative for this process; a failed write only costs the restore.
    if persist is None:
        return
    try:
        persist(enabled)
    except Exception:
        logger.warning("failed to persist session yolo=%s for %s", enabled, session_key, exc_info=True)


def toggle_session_yolo(session_key: str, enabled: Optional[bool] = None, *, persisted: bool = False,
                        persist: Persist = None) -> bool:
    """Flip (``enabled=None``) or set the bypass for *session_key*; returns the new state.

    *persisted* is the stored flag: after a restart only it is set and the user still sees ON, so a toggle
    turns it OFF. The write runs BEFORE the live flip, so a turn restoring in between never revives a
    bypass that is being switched off.
    """
    if enabled is None:
        enabled = not (persisted or approval.is_session_yolo_enabled(session_key))
    _persist(persist, enabled, session_key)
    (approval.enable_session_yolo if enabled else approval.disable_session_yolo)(session_key)
    return enabled


def switch_gateway_yolo(session_key: str, enabled: bool, store: Any, *, stored_only: bool = False,
                        arrival: Optional[int] = None) -> str:
    """Set the bypass of a route of the gateway's session *store* (None: there is none). Returns what to tell the
    owner, a ``gateway.yolo`` message: ``enabled``, ``disabled``; with ``_unsaved``: only until the next restart;
    ``enable_refused``: still off, because nothing took the ON, or with *stored_only* only until then; ``status_off``:
    an ON that an OFF or /new which *arrival* says came later has overtaken. As in ``toggle_session_yolo`` the write
    runs before the live flip."""
    with _switch_lock(session_key):
        if arrival is not None:
            if not enabled:
                _last_off[session_key] = max(arrival, _last_off.get(session_key, 0))
            elif arrival < _last_off.get(session_key, 0):
                return off_status(session_key, store)
        return _switch_gateway_yolo(session_key, enabled, store, stored_only)


def clear_gateway_yolo(session_key: str, store: Any, arrival: int) -> bool:
    """A conversation boundary: back to the launch policy, here and in *store*. False when that was not stored."""
    with _switch_lock(session_key):
        _last_off[session_key] = max(arrival, _last_off.get(session_key, 0))
        with approval._lock:  # an ON may have been flipped on since ``clear_session``
            approval._session_yolo.discard(session_key)
            approval._launch_yolo_applied.discard(session_key)
        return store is None or bool(store.set_session_yolo(session_key, None))


def off_status(session_key: str, store: Any) -> str:
    """The ``gateway.yolo`` message that is true of a chat whose bypass reads as off."""
    ask = getattr(store, "yolo_off_doubt", None)  # None: no store, or one that keeps no records
    doubt = ask(session_key) if ask is not None else ""
    return {"unread": "status_unread", "unsaved": "disabled_unsaved"}.get(doubt, "status_off")


def _switch_gateway_yolo(session_key: str, enabled: bool, store: Any, stored_only: bool) -> str:
    outcome = "enabled" if enabled else "disabled"
    if store is not None:
        try:
            stored = store.set_session_yolo(session_key, enabled)
            if not enabled and not stored:
                outcome = "disabled_unsaved"
            elif enabled and not (stored and store.yolo_on_is_stored()):
                outcome = "enabled_unsaved"
                if stored_only:
                    outcome = "enable_refused"
                    store.set_session_yolo(session_key, False)
        except Exception:
            logger.warning("failed to persist session yolo=%s for %s", enabled, session_key, exc_info=True)
            outcome = "enable_refused" if enabled else "disabled_unsaved"
    with approval._lock:  # the owner's word is newer than the stored value a turn starting now has read
        approval._launch_yolo_applied.add(session_key)
    (approval.enable_session_yolo if outcome.startswith("enabled") else approval.disable_session_yolo)(session_key)
    if outcome == "enable_refused" and off_status(session_key, store) == "status_unread":
        return "status_unread"  # an older ON may be stored
    return outcome


def restore_session_yolo(session_key: str, persisted: bool) -> bool:
    """Re-arm a persisted bypass in a fresh process; True when this call turned it on.

    Key it on the id approvals are checked under (the stored session id / routing key), never a
    transport-local id. Skipped under the frozen process ``--yolo``, which already bypasses everything.
    """
    if (not session_key or not persisted or approval._YOLO_MODE_FROZEN
            or approval.is_session_yolo_enabled(session_key)):
        return False
    approval.enable_session_yolo(session_key)
    return True


def apply_launch_yolo(session_key: str) -> None:
    """Seed a gateway-owned session's launch ``--yolo`` policy once per session boundary.

    Called every turn of such a route; only the first call (or the first after ``clear_session``) arms it,
    so a later ``/yolo`` off sticks instead of lasting one turn. Skipped under the frozen process ``--yolo``.
    """
    if not session_key or approval._YOLO_MODE_FROZEN:
        return
    with approval._lock:
        if session_key in approval._launch_yolo_applied:
            return
        approval._launch_yolo_applied.add(session_key)
    approval.enable_session_yolo(session_key)


def restore_gateway_yolo(session_key: str, persisted: Optional[bool], *, launch: bool = False) -> None:
    """Restore the authoritative routing value, including OFF, before frozen launch seeding.

    ``persisted`` None means nobody toggled this route: the ``--yolo`` launch policy (*launch*) is seeded
    once per boundary instead, so an untouched entry never reads as a revocation.
    """
    if not session_key:
        return
    if persisted is None:
        if launch:
            apply_launch_yolo(session_key)
        return
    with approval._lock:
        if session_key in approval._launch_yolo_applied:
            return  # after restoration, the live toggle remains authoritative in this process
        approval._launch_yolo_applied.add(session_key)
        (approval._session_yolo.add if persisted else approval._session_yolo.discard)(session_key)


def transfer_session_yolo(old_key: str, new_key: str) -> None:
    """Move the live bypass when the conversation continues under a new id (compression rotation, /branch).
    The new row records it at creation (``with_session_yolo``), so nothing is written here. Every
    continuation site calls this, so it also moves the chat's MCP spend total (a rotation must not hand a
    chat that spent its limit a fresh budget) and its ``/approvals preapproved`` mode with the skipped report
    (a rotation must not quietly bring prompts back)."""
    from tools.mcp.policy import transfer_session
    transfer_session(old_key, new_key)
    preapproved.transfer(old_key, new_key)
    if not old_key or not new_key or old_key == new_key or not approval.is_session_yolo_enabled(old_key):
        return
    approval.enable_session_yolo(new_key)
    approval.disable_session_yolo(old_key)


def with_session_yolo(model_config: Optional[dict], session_key: str) -> Optional[dict]:
    """``model_config`` for a session row being created, carrying a live bypass. Rows are created lazily on
    the first turn, so this is where a toggle made before the row existed gets recorded."""
    if not approval.is_session_yolo_enabled(session_key):
        return model_config
    return {**(model_config or {}), "yolo_mode": True}
