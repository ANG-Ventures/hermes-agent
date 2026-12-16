"""Gateway half of final_author (design r3 §§6-7; card t_e0499ad8).

The label never travels on ``message.complete``: the successful completion emit stores one
``AuthorshipRecord`` keyed by (boot id, runtime session id, seq of the frame actually written), and the
``message.authorship`` RPC answers from it. Behind ``final_author.enabled`` (default off): with the switch
off the completion emit is the base ``_emit`` call, no holder is bound, nothing mints, nothing is recorded,
and ``message.authorship`` answers -32601 like an unknown method.
"""

from __future__ import annotations

import contextvars
import logging
import os
import threading
from dataclasses import dataclass
from typing import Any, Callable

from agent import final_author_proof as _fap
from agent.final_author_proof import MODEL, RUNTIME

logger = logging.getLogger(__name__)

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


def holder_for_turn(agent: Any, load_cfg: Callable[[], Any]) -> Any:
    """A fresh ``AuthorshipHolder`` when the switch is on at turn start, else None. Never raises."""
    try:
        if not enabled(load_cfg()):
            return None
        return _fap.AuthorshipHolder(agent)
    except Exception:
        logger.debug("final_author holder setup failed", exc_info=True)
        return None


def note_frame(frame: dict) -> None:
    """Called by ``server._event_frame`` for every ``message.complete`` frame it builds. Never raises."""
    try:
        frames = _CAPTURE.get()
        if frames is not None:
            frames.append(frame)
    except Exception:
        pass


def emit_message_complete(sid: str, session: dict, payload: dict, holder: Any, result: Any, raw: Any,
                          status: Any, *, emit: Callable[[str, str, dict], Any]) -> Any:
    """Switch-on completion emit. The frame goes out first, through the normal ``emit``, exactly once and
    unchanged; only then is its label recorded by the seq ``write_json`` stamped on it. Recording never
    raises, never emits, and holds no lock (a record means "handed to the transport", never "received")."""
    frames: list = []
    token = None
    try:
        token = _CAPTURE.set(frames)
    except Exception:
        token = None
    try:
        written = emit("message.complete", sid, payload)
    finally:
        if token is not None:
            try:
                _CAPTURE.reset(token)
            except Exception:
                pass
    try:
        _record(sid, session, payload, holder, result, raw, status, frames, written)
    except Exception:
        try:
            session[_RECORD_KEY] = None
        except Exception:
            pass
    return written


def _record(sid: str, session: dict, payload: dict, holder: Any, result: Any, raw: Any, status: Any,
            frames: list, written: Any) -> None:
    from tui_gateway.event_replay import replay_epoch, replay_epoch_owned
    label, reason = _fap.decide_label(holder, result, raw, status, payload)
    params = frames[0].get("params") if len(frames) == 1 and isinstance(frames[0], dict) else None
    seq = params.get("seq") if isinstance(params, dict) else None
    record = None
    if (written is True and type(seq) is int and params.get("session_id") == sid
            and params.get("payload") is payload and replay_epoch_owned()):
        # Re-read the latch and the managed-execution set at the moment of the write (C11).
        if label == MODEL and (_fap.MUTATOR_LATCH.is_set() or _fap.managed_relay_active()):
            label, reason = RUNTIME, "veto_at_record"
        record = AuthorshipRecord(boot_id=replay_epoch(), session_id=sid, seq=seq,
                                  label=MODEL if label == MODEL else RUNTIME)
    session[_RECORD_KEY] = record
    logger.info("final_author_decision label=%s reason=%s session=%s seq=%s", label, reason, sid, seq)


def lookup(session: dict, session_id: str, boot_id: str, seq: int, *, switch_on: bool) -> dict:
    """``message.authorship`` result. ``model`` only for the exact frame of this live process, with the switch
    on, the latch unset and no managed-execution consumer at lookup time. Reads one dict slot: never waits."""
    from tui_gateway.event_replay import replay_epoch, replay_epoch_owned
    live = replay_epoch()
    label = RUNTIME
    record = session.get(_RECORD_KEY)
    if (switch_on is True and type(record) is AuthorshipRecord and replay_epoch_owned()
            and type(boot_id) is str and boot_id == live and record.boot_id == live
            and record.session_id == session_id and type(seq) is int and record.seq == seq
            and record.label == MODEL and not _fap.MUTATOR_LATCH.is_set() and not _fap.managed_relay_active()):
        label = MODEL
    return {"final_author": label, "boot_id": live, "seq": seq}


def log_boot_once(load_cfg: Callable[[], Any]) -> None:
    """One line per process so the live gateway can settle the managed-execution premise. Never raises;
    reads the config only on the first call."""
    global _boot_logged
    try:
        with _boot_logged_lock:
            if _boot_logged:
                return
            _boot_logged = True
        from tui_gateway.event_replay import replay_epoch
        latch = _fap.latch_status()
        logger.warning(
            "final_author boot: enabled=%s managed_execution=%s latch_set=%s latch_reason=%s boot_id=%s pid=%s",
            enabled(load_cfg()), _fap.managed_relay_active(), latch["set"], latch["reason"], replay_epoch(),
            os.getpid())
    except Exception:
        logger.debug("final_author boot log failed", exc_info=True)


__all__ = [
    "AuthorshipRecord", "emit_message_complete", "enabled", "holder_for_turn", "log_boot_once", "lookup", "note_frame",
]
