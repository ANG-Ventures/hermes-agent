"""Plumbing shared by the kanban notifier and dispatcher loops.

Thread offload, board enumeration, live-config coercers and the singleton
dispatcher lock live here so the notifier, dispatcher and mixin modules read
them from one place.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from contextvars import Context
from pathlib import Path
from typing import Any, Callable, Optional

# Keep the logger name run.py used so extracted log records are unchanged.
logger = logging.getLogger("gateway.run")


def _run_in_fresh_context(func: Callable[..., Any], /, *args: Any) -> Any:
    """Run *func* in an empty ``Context`` so request-local ContextVars stay behind.

    ``asyncio.to_thread`` copies the caller's context; a lingering
    ``delegate_task`` child marker would make ``write_txn`` false-trip for
    these process-owned writers. An empty Context keeps the DB guard intact
    for real children without exempting dispatcher writes.
    """
    return Context().run(func, *args)


def _wake_downgrade_reason(owner: Any, profile: Optional[str], human_owner: bool = False) -> Optional[str]:
    """Per-event wake -> notify reason from the owner's lazily-built WakeGate.

    Fails open toward WAKE: a gate that cannot be built or read must not
    silence the wake (the notify line is delivered either way).
    ``human_owner``: see ``WakeGate.downgrade_reason`` (t_b7b31563).
    """
    try:
        gate = getattr(owner, "_kanban_wake_gate", None)
        if gate is None:
            from hermes_cli.kanban_wake_gate import gate_from_config

            gate = gate_from_config()
            setattr(owner, "_kanban_wake_gate", gate)
        return gate.downgrade_reason(profile, human_owner=human_owner)
    except Exception:
        logger.debug("kanban notifier: wake gate unavailable", exc_info=True)
        return None


async def _to_thread_process_service(func: Callable[..., Any], /, *args: Any) -> Any:
    """Offload blocking process-service work without inheriting request ContextVars."""
    return await asyncio.to_thread(_run_in_fresh_context, func, *args)


def _board_slugs(kb: Any) -> list:
    return [b.get("slug") or kb.DEFAULT_BOARD for b in kb.sweep_boards()]


def _cap_int(raw: Any) -> Optional[int]:
    """Parse one ``kanban.*`` concurrency cap: a positive int, else None (unset, invalid or < 1).

    Silent so the dispatcher's per-tick re-read cannot log every tick;
    :func:`_positive_int_setting` adds the one-time boot log lines.
    """
    if raw is None:
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value >= 1 else None


def _positive_int_setting(kanban_cfg: dict, key: str) -> Optional[int]:
    """Parse an optional ``kanban.<key>`` int cap at boot, logging the outcome once."""
    raw = kanban_cfg.get(key)
    value = _cap_int(raw)
    if raw is not None and value is None:
        logger.warning("kanban dispatcher: invalid kanban.%s=%r (must be an integer >= 1); ignoring", key, raw)
    elif value is not None:
        logger.info("kanban dispatcher: %s=%d", key, value)
    return value


def _resolve_auto_decompose_settings(load_config: Callable[[], Any]) -> tuple[bool, int]:
    """Live (enabled, per_tick) auto-decompose settings, re-read every dispatcher tick.

    Fails safe: a config read error returns ``(False, 3)`` rather than
    re-enabling a feature the user turned off. ``per_tick`` is clamped to ``>= 1``.

    Read fresh from config on every dispatcher tick (#49638) so that flipping ``kanban.auto_decompose:
    false`` to STOP runaway fan-out takes effect on the next tick instead of requiring a gateway restart.
    Auto-decompose is a safety toggle — a user who sees it create and launch tasks they didn't intend
    reaches for this flag to halt it, and a stale boot-captured value silently ignoring that change is the
    bug reported in #49638.
    """
    try:
        cfg = load_config()
    except Exception:
        return False, 3
    kcfg = cfg.get("kanban", {}) if isinstance(cfg, dict) else {}
    try:
        per_tick = int(kcfg.get("auto_decompose_per_tick", 3) or 3)
    except (TypeError, ValueError):
        per_tick = 3
    return bool(kcfg.get("auto_decompose", True)), max(per_tick, 1)


def _gc_retention_days() -> int:
    """``kanban.done_sub_retention_days`` (default 30; 0 disables), re-read per sweep; fails safe to 30."""
    try:
        from hermes_cli.config import load_config

        return int(((load_config() or {}).get("kanban") or {}).get("done_sub_retention_days", 30))
    except Exception:
        return 30


def _kanban_dispatch_allowed() -> bool:
    """False while the global emergency stop (`hermes pause`) or the dispatcher-only
    pause (`hermes kanban dispatch-pause`, t_86945556) is engaged.

    Checked every tick before spawning, so a pause applies on the next tick;
    in-flight workers are never touched. Fails open if a reader is unimportable.
    """
    try:
        from agent.estop import check_paused
    except ImportError:
        pass
    else:
        if check_paused("kanban", logger):
            return False
    from gateway.kanban_pointer_fault import board_is_here
    if not board_is_here():  # the board lives on another computer (t_5eb5b001), or the pointer cannot be read
        return False
    try:
        from hermes_cli.kanban_dispatch_pause import check as dispatch_paused
    except ImportError:
        return True
    return not dispatch_paused(logger)


def _tick_step_failed(log, message: str, exc: Exception) -> None:
    """One line for a step of a notifier tick that failed. A board's home that did not answer is the silence
    ``kanban_home_link.HomeLink`` counts, says once and pages: each step that asked it says so at debug only
    (three of them made about 12 warnings a minute, t_91a5a276)."""
    from hermes_cli.kanban_coordinator import KanbanBoardAway
    log.log(logging.DEBUG if isinstance(exc, KanbanBoardAway) else logging.WARNING, message, exc)


def _board_arrived() -> bool:
    from gateway.kanban_pointer_fault import arrived
    return arrived()


def _home_unfed() -> Optional[str]:
    """Why this home places no card, for the tick line; None when it may (``kanban_home_files.fault``)."""
    from gateway import kanban_pointer_fault
    return f"no card is placed: {kanban_pointer_fault._unfed}" if kanban_pointer_fault._unfed else None


def _acquire_singleton_lock(lock_path) -> tuple[Optional[object], str]:
    """Take the exclusive, non-blocking advisory lock for the sole dispatcher.

    Only one gateway machine-wide may run the embedded dispatcher: concurrent
    dispatchers double reclaim frequency and claim events, and with
    ``wal_autocheckpoint=0`` concurrent manual checkpoints can corrupt index
    pages. ``dispatch_in_gateway`` is the primary control; this is the backstop.

    Returns ``(handle, "held")`` (release via :func:`_release_singleton_lock`),
    ``(None, "contended")`` when another process holds it (caller must NOT
    dispatch), or ``(None, "unavailable")`` when locking cannot be performed
    (caller falls back to config control).
    """
    try:
        from gateway.status import _try_acquire_file_lock  # deferred; same package
    except ImportError:
        return None, "unavailable"
    try:
        Path(lock_path).parent.mkdir(parents=True, exist_ok=True)
        handle = open(str(lock_path), "a+", encoding="utf-8")  # windows-footgun: ok (append-mode lock handle, write not read)
    except OSError:
        return None, "unavailable"
    if not _try_acquire_file_lock(handle):
        handle.close()
        return None, "contended"
    return handle, "held"


def _release_singleton_lock(handle) -> None:
    """Release a lock acquired via :func:`_acquire_singleton_lock`."""
    if handle is None:
        return
    with contextlib.suppress(Exception):
        from gateway.status import _release_file_lock

        _release_file_lock(handle)
    with contextlib.suppress(Exception):
        handle.close()
