"""Gateway half of final_author (design r3 §§6-7; card t_e0499ad8).

The label never travels on ``message.complete``: the successful completion emit stores one
``AuthorshipRecord`` keyed by (boot id, runtime session id, seq of the frame actually written), and the
``message.authorship`` RPC answers from it. Behind ``final_author.enabled`` (default off): with the switch
off no holder is bound, nothing mints, and every answer is ``runtime``.
"""

from __future__ import annotations

import contextvars
import logging
import os
import threading
from dataclasses import dataclass
from typing import Any, Callable

from agent.final_author_proof import MODEL, MUTATOR_LATCH, RUNTIME, latch_status, managed_relay_active

logger = logging.getLogger(__name__)

_LOCK_KEY = "_authorship_lock"
_RECORD_KEY = "_authorship_record"
_CAPTURE: contextvars.ContextVar[list | None] = contextvars.ContextVar("hermes_final_author_capture", default=None)
_boot_logged = False
_boot_logged_lock = threading.Lock()


@dataclass(frozen=True)
class AuthorshipRecord:
    boot_id: str
    session_id: str
    seq: int
    label: str


def enabled(cfg: Any) -> bool:
    """``final_author.enabled`` from the effective user config; anything but a literal true is off."""
    section = cfg.get("final_author") if isinstance(cfg, dict) else None
    return isinstance(section, dict) and section.get("enabled") is True


def _session_lock(session: dict) -> threading.Lock:
    return session.setdefault(_LOCK_KEY, threading.Lock())


def note_frame(frame: dict) -> None:
    """Called by ``server._event_frame`` for every ``message.complete`` frame it builds."""
    frames = _CAPTURE.get()
    if frames is not None:
        frames.append(frame)


def emit_message_complete(sid: str, session: dict, payload: dict, label: str, *,
                          emit: Callable[[str, str, dict], Any]) -> Any:
    """Emit the (unchanged) ``message.complete`` frame through the normal ``_emit`` and record its label
    by the seq ``write_json`` stamped on it, under the session's lock. A record means "this frame was
    handed to the transport", never "the client received it"."""
    from tui_gateway.event_replay import replay_epoch, replay_epoch_owned
    with _session_lock(session):
        frames: list = []
        token = _CAPTURE.set(frames)
        try:
            written = emit("message.complete", sid, payload)
        finally:
            _CAPTURE.reset(token)
        params = frames[0].get("params") if len(frames) == 1 and isinstance(frames[0], dict) else None
        seq = params.get("seq") if isinstance(params, dict) else None
        if (written is True and type(seq) is int and params.get("session_id") == sid
                and params.get("payload") is payload and replay_epoch_owned()):
            session[_RECORD_KEY] = AuthorshipRecord(
                boot_id=replay_epoch(), session_id=sid, seq=seq, label=MODEL if label == MODEL else RUNTIME)
        else:
            session[_RECORD_KEY] = None
        return written


def lookup(session: dict, session_id: str, boot_id: str, seq: int) -> dict:
    """``message.authorship`` result. ``model`` only for the exact frame of this live process."""
    from tui_gateway.event_replay import replay_epoch, replay_epoch_owned
    live = replay_epoch()
    label = RUNTIME
    with _session_lock(session):
        record = session.get(_RECORD_KEY)
        if (type(record) is AuthorshipRecord and replay_epoch_owned()
                and type(boot_id) is str and boot_id == live and record.boot_id == live
                and record.session_id == session_id and type(seq) is int and record.seq == seq
                and record.label == MODEL and not MUTATOR_LATCH.is_set()):
            label = MODEL
    return {"final_author": label, "boot_id": live, "seq": seq}


def log_boot_once(cfg: Any) -> None:
    """One line per process so the live gateway can settle the managed-execution premise."""
    global _boot_logged
    with _boot_logged_lock:
        if _boot_logged:
            return
        _boot_logged = True
    from tui_gateway.event_replay import replay_epoch
    latch = latch_status()
    logger.warning(
        "final_author boot: enabled=%s managed_execution=%s latch_set=%s latch_reason=%s boot_id=%s pid=%s",
        enabled(cfg), managed_relay_active(), latch["set"], latch["reason"], replay_epoch(), os.getpid())


__all__ = ["AuthorshipRecord", "emit_message_complete", "enabled", "log_boot_once", "lookup", "note_frame"]
