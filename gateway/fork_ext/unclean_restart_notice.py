"""Tell a boot-resumed session WHY the gateway was restarted (fork).

Incident 2026-09-20 16:01 (Apollo). The event loop was blocked ~30s inside
``utils.py:230`` ``atomic_replace`` writing ``sessions.json``; the loop-liveness
watchdog fired ``os._exit(75)`` from its own thread at 16:01:08. launchd
relaunched the gateway at 16:04:16 and three Discord sessions were boot-resumed
(``reason=restart_interrupted``). Their replies landed 16:08-16:09 with **no
explanation of the seven-minute silence**.

The existing user-facing notice
(``gateway/run.py::_INTERRUPT_REASON_GATEWAY_RESTART = "Gateway restarting"``)
is emitted only from the GRACEFUL drain path -- SIGTERM, ``/restart``, a safe
restart. An ``os._exit`` from a watchdog thread runs *no* drain, so there is no
in-process moment left in which to speak. The only surface that can still
explain the gap is the **next boot**, on the resume path, immediately before the
resumed turn runs.

This module owns the three decidable pieces of that, kept out of
``gateway/run.py`` so they are unit-testable without constructing a runner:

* :func:`classify_prior_life` -- did the PREVIOUS life end uncleanly, and what
  do we know about how? Reads the lifecycle sentinel
  (``gateway/lifecycle_ledger.py``) which already carries the killer/sender
  attribution (``prior_killer`` / ``prior_kill_sender`` /
  ``prior_kill_sender_label``) and the watchdog's own ``mark_exited`` record.
* :func:`format_restart_notice` -- ONE short line, or ``None`` when the prior
  life exited cleanly (the drain already told them).
* :func:`claim_restart_notice` -- a durable once-per-session-per-boot claim, so
  a re-scheduled resume or a crash loop cannot spam a channel.

Everything here is best-effort and read-mostly: a notice failure must never
delay boot or take the resumed turn down with it.
"""

from __future__ import annotations

import json
import logging
import math
import os
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

# Only these boot-resume reasons mean "we killed a live turn and the user is
# owed an explanation". A CLEAN self-restart (``restart_consumed``) already
# told the session what was happening before it went down.
UNCLEAN_NOTICE_RESUME_REASONS = frozenset(
    {
        "restart_interrupted",
        "reboot_interrupted",
        "restart_timeout",
        "shutdown_timeout",
    }
)

# Exit reasons recorded by the two ``os._exit`` sites in
# gateway/shutdown_watchdog.py. These write ``phase=exited`` via
# ``mark_exited`` -- so ``detect_unclean_exit`` (which keys on a *stale*
# ``phase=running`` sentinel) correctly does NOT flag them, yet from the user's
# point of view they are exactly as unclean as a SIGKILL: no drain ran.
_WATCHDOG_EXIT_REASONS = frozenset({"loop_liveness_watchdog", "shutdown_watchdog"})

_NOTICE_LEDGER_RELATIVE = ("state", "gateway.restart-notice.json")


@dataclass(frozen=True)
class PriorLifeVerdict:
    """What the current boot can say about how the previous life ended."""

    unclean: bool
    boot_id: Optional[str] = None
    exit_code: Optional[int] = None
    exit_reason: Optional[str] = None
    killer: Optional[str] = None
    kill_sender: Optional[str] = None
    kill_sender_label: Optional[str] = None
    ended_at: Optional[str] = None
    site: Optional[str] = None
    planned: bool = False          # a safe-restart we REQUESTED explains the death
    planned_by: Optional[str] = None
    planned_detail: Optional[str] = None   # ledger `detail` (e.g. 'kickstart -k', 'full-reload')
    planned_event: Optional[str] = None    # ledger `event` of the row that explains the death


def _as_int(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _as_str(value: Any) -> Optional[str]:
    return value if isinstance(value, str) and value else None


def prior_life_reference_at(sentinel: Optional[Dict[str, Any]]) -> Optional[str]:
    """Best ISO timestamp for WHEN the previous life ended.

    ``prior_exited_at`` only exists when an exit path ran. A SIGKILL at
    launchd ``ExitTimeOut`` (the normal end of a busy safe-restart) runs none,
    so fall back to the last loop heartbeat, then to THIS boot's start -- both
    are within seconds/minutes of the death. Never ``prior_started_at``: that is
    when the previous life BEGAN, possibly hours earlier (incident 2026-09-24
    12:12: a 70-minute-old reference pushed the kickstart row out of the window
    and a requested restart was announced as UNPLANNED).
    """
    data = sentinel if isinstance(sentinel, dict) else {}
    return (
        _as_str(data.get("prior_exited_at"))
        or _as_str(data.get("prior_last_heartbeat_at"))
        or _as_str(data.get("started_at"))
    )


def classify_prior_life(
    sentinel: Optional[Dict[str, Any]],
    *,
    site: Optional[str] = None,
    planned: Optional[Dict[str, Any]] = None,
) -> PriorLifeVerdict:
    """Read the CURRENT life's sentinel for the PREVIOUS life's verdict.

    ``gateway.lifecycle_ledger._claim_sentinel`` carries the previous life's
    outcome forward onto the new sentinel -- that is the only machine-readable
    place the finding survives. Three shapes count as unclean:

    * ``prior_unclean_exit`` -- no exit path ran at all (SIGKILL / OOM / VM
      death), already attributed by the ledger's boot-time probe;
    * a watchdog ``mark_exited`` record (``loop_liveness_watchdog`` /
      ``shutdown_watchdog``) -- an ``os._exit`` with no drain;
    * any non-zero exit code on a recorded prior exit.

    Never raises: a malformed sentinel yields ``unclean=False`` rather than
    taking the boot-resume path down with it.
    """
    try:
        data = sentinel if isinstance(sentinel, dict) else {}
        exit_code = _as_int(data.get("prior_exit_code"))
        exit_reason = _as_str(data.get("prior_exit_reason"))
        killer = _as_str(data.get("prior_killer"))
        if killer == "unattributed":
            killer = None

        unclean = bool(data.get("prior_unclean_exit"))
        if not unclean and _as_str(data.get("prior_phase")) == "exited":
            if exit_reason in _WATCHDOG_EXIT_REASONS:
                unclean = True
            elif exit_code is not None and exit_code != 0:
                unclean = True

        return PriorLifeVerdict(
            unclean=unclean,
            boot_id=_as_str(data.get("started_at")),
            exit_code=exit_code,
            exit_reason=exit_reason,
            killer=killer,
            kill_sender=_as_str(data.get("prior_kill_sender")),
            kill_sender_label=_as_str(data.get("prior_kill_sender_label")),
            ended_at=prior_life_reference_at(data),
            site=site if isinstance(site, str) and site else None,
            planned=bool(planned),
            planned_by=_as_str((planned or {}).get("initiator_profile")) if planned else None,
            planned_detail=planned_restart_detail(planned) if planned else None,
            planned_event=_as_str((planned or {}).get("event")) if planned else None,
        )
    except Exception:  # pragma: no cover - classification is fail-quiet
        logger.debug("Prior-life classification failed", exc_info=True)
        return PriorLifeVerdict(unclean=False)


def _local_hhmm(iso: Optional[str]) -> Optional[str]:
    """Render an ISO timestamp as local ``HH:MM`` -- what the user experienced."""
    if not iso:
        return None
    try:
        parsed = datetime.fromisoformat(iso)
    except ValueError:
        return None
    try:
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone()
        return parsed.strftime("%H:%M")
    except Exception:  # pragma: no cover
        return None


def _cause_phrase(verdict: PriorLifeVerdict) -> Optional[str]:
    """The parenthetical: the most specific honest thing we can say."""
    if verdict.exit_reason == "loop_liveness_watchdog":
        code = verdict.exit_code if verdict.exit_code is not None else 75
        phrase = "exit %s: event loop blocked" % code
        if verdict.site:
            phrase += " at %s" % verdict.site
        return phrase
    if verdict.exit_reason == "shutdown_watchdog":
        code = verdict.exit_code if verdict.exit_code is not None else 1
        return "exit %s: shutdown watchdog fired" % code
    if verdict.killer:
        by = verdict.kill_sender_label or verdict.kill_sender
        return "%s by %s" % (verdict.killer, by) if by else verdict.killer
    if verdict.exit_code is not None and verdict.exit_code != 0:
        if verdict.exit_reason:
            return "exit %d: %s" % (verdict.exit_code, verdict.exit_reason)
        return "exit %d" % verdict.exit_code
    return None


def format_restart_notice(verdict: PriorLifeVerdict) -> Optional[str]:
    """ONE short line, or ``None`` when no notice is owed.

    ``None`` for a clean prior exit is load-bearing: the graceful drain path
    already sent "Gateway restarting" before going down, and a second notice on
    the way back up would be noise.
    """
    if not verdict.unclean:
        return None
    if verdict.planned:
        # A death our own safe-restart caused. 2026-09-22 22:5x, Ace: "can we get a
        # notification in chat if it's related to a safe restart or what caused this
        # freeze?" — silence read as a mystery freeze. So: ONE short line that names
        # the initiator and the mechanism, no "resuming" scare-phrasing, no exit code.
        who = verdict.planned_by or "fleet"
        how = (verdict.planned_detail or "safe-restart").strip()
        when = _local_hhmm(verdict.ended_at)
        if verdict.planned_event == "reboot":
            why = "by %s: %s" % (who, verdict.planned_detail) if verdict.planned_detail else "by %s" % who
            return "\U0001f504 Restarted%s \u2014 planned machine reboot (%s); resuming where I left off." % (
                (" at %s" % when) if when else "", why)
        head = "\U0001f504 Restarted%s by %s (%s)" % ((" at %s" % when) if when else "", who, how)
        return head + " — planned; resuming where I left off."
    when = _local_hhmm(verdict.ended_at)
    head = ("\u26a0\ufe0f Restarted at %s" % when) if when else "\u26a0\ufe0f Restarted"
    cause = _cause_phrase(verdict)
    head += " — UNPLANNED (%s)" % cause if cause else " — UNPLANNED"
    return head + "; resuming where I left off."


# --------------------------------------------------------------------------
# Idempotency: once per session per boot
# --------------------------------------------------------------------------


def _process_home() -> Path:
    val = os.environ.get("HERMES_HOME", "").strip()
    if val:
        return Path(val)
    from hermes_constants import get_hermes_home

    return get_hermes_home()


def get_restart_notice_ledger_path(home: Optional[Path] = None) -> Path:
    """``<HERMES_HOME>/state/gateway.restart-notice.json``."""
    base = home if home is not None else _process_home()
    return base.joinpath(*_NOTICE_LEDGER_RELATIVE)


def claim_restart_notice(
    boot_id: Optional[str], session_key: str, home: Optional[Path] = None
) -> bool:
    """Claim the right to post ONE notice to ``session_key`` this boot.

    ``True`` exactly once per (boot_id, session_key). The ledger is keyed on
    the boot id, so a NEW boot re-arms every session -- which is the behaviour a
    crash loop needs (each restart is a fresh unexplained silence) while a
    second resume attempt inside one boot stays silent.

    Fail-OPEN on a corrupt/unreadable ledger: it is better to risk a duplicate
    notice than to silently swallow the only explanation the user gets.
    """
    path = get_restart_notice_ledger_path(home)
    payload: Dict[str, Any] = {"boot_id": boot_id, "notified": []}
    try:
        existing = json.loads(path.read_text(encoding="utf-8-sig"))
        if isinstance(existing, dict) and existing.get("boot_id") == boot_id:
            notified = existing.get("notified")
            if isinstance(notified, list):
                if session_key in notified:
                    return False
                payload["notified"] = [n for n in notified if isinstance(n, str)]
    except (OSError, ValueError):
        pass
    except Exception:  # pragma: no cover
        logger.debug("Restart-notice ledger read failed", exc_info=True)

    payload["notified"].append(session_key)
    try:
        from utils import atomic_json_write

        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_json_write(path, payload, indent=None)
    except Exception:
        # Persisting is best-effort; the claim still stands for this process so
        # two resumes in one boot do not both send even if the disk is wedged.
        logger.debug("Restart-notice ledger write failed", exc_info=True)
    return True


# --------------------------------------------------------------------------
# Planned-restart suppression: a REQUESTED bounce is not an unexplained death
# --------------------------------------------------------------------------

_RESTART_LEDGER_RELATIVE = ("logs", "gateway-restart-ledger.jsonl")
_LEDGER_TAIL_BYTES = 64 * 1024


def _restart_ledger_path(home: Optional[Path] = None) -> Path:
    base = home if home is not None else _process_home()
    return base.joinpath(*_RESTART_LEDGER_RELATIVE)


# ``in_band`` is written by the gateway ITSELF right before an in-band restart
# enters ``stop()`` (SIGUSR1 / ``/restart`` / deferred arm). Incident 2026-09-23
# 04:31: the in-band requester wrote no row, so the boot notice read
# ``planned=False by=-`` for a restart the gateway had asked for itself.
# ``reboot`` is written by safe-reboot's watcher into every running gateway's
# ledger right before ``shutdown -r``; a refused shutdown appends
# ``reboot_cancelled`` with the same token, which voids it.
PLANNED_RESTART_EVENTS = ("kickstart", "intent", "in_band", "reboot")
REBOOT_CANCELLED_EVENT = "reboot_cancelled"

# busy_policy=interrupt means "restart now". The gateway honours it by capping
# its after-turn wait to at most this many seconds after it first SEES the
# intent row, instead of sitting out ``restart_after_turn_timeout`` (1800 s).
INTERRUPT_DRAIN_CAP_MAX_S = 60.0
# An intent row older than this is a previous bounce, never the current one.
INTERRUPT_INTENT_MAX_AGE_S = 3600.0


def _current_profile(home: Optional[Path] = None) -> str:
    # hermes --profile sets HERMES_HOME, not HERMES_PROFILE. The ledger is
    # written into that profile's home; derive identity from the same root.
    base = Path(home) if home is not None else _process_home()
    if base.parent.name == "profiles":
        return base.name
    return (os.environ.get("HERMES_PROFILE") or "").strip() or "default"


def _read_ledger_tail(home: Optional[Path] = None) -> Optional[str]:
    path = _restart_ledger_path(home)
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > _LEDGER_TAIL_BYTES:
                fh.seek(size - _LEDGER_TAIL_BYTES)
                fh.readline()  # drop the partial first line
            return fh.read().decode("utf-8", errors="replace")
    except OSError:
        return None


def read_interrupt_restart_intent(
    pid: Optional[int] = None,
    *,
    now: Optional[float] = None,
    home: Optional[Path] = None,
) -> Optional[Dict[str, Any]]:
    """The newest fresh ``busy_policy=interrupt`` intent aimed at THIS process.

    safe-restart.py writes an ``intent`` row into the target's ledger before it
    spawns the watcher, carrying ``busy_policy`` and ``pid_before`` (the
    target's pid). Incident 2026-09-23: the deploy lane ran with
    ``--busy-policy interrupt`` at 04:05 while the gateway was already 6 min
    into an 1800 s after-turn wait; nothing in the gateway read the policy, so
    it waited until 04:29 and the watcher paged a false quiesce timeout.

    Matching is deliberately strict (event, policy, profile, pid, freshness): a
    stale row or one aimed at a previous pid must never cut a live wait short.
    Fail-closed to ``None`` on any read/parse problem (= old behaviour).
    """
    pid = os.getpid() if pid is None else int(pid)
    current = time.time() if now is None else float(now)
    tail = _read_ledger_tail(home)
    if not tail:
        return None
    profile = _current_profile(home)
    for line in reversed(tail.splitlines()):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        if row.get("event") != "intent" or row.get("busy_policy") != "interrupt":
            continue
        if (row.get("target_profile") or "default") != profile:
            continue
        try:
            if int(row.get("pid_before")) != pid:
                continue
            age = current - float(row.get("epoch"))
        except (TypeError, ValueError):
            continue
        if -60.0 <= age <= INTERRUPT_INTENT_MAX_AGE_S:
            return row
    return None


def interrupt_drain_cap(row: Optional[Dict[str, Any]]) -> float:
    """Seconds of after-turn grace an interrupt intent allows (0..60)."""
    cap = INTERRUPT_DRAIN_CAP_MAX_S
    try:
        raw = float((row or {}).get("drain_cap_s"))
        if math.isfinite(raw) and raw >= 0:
            cap = raw
    except (TypeError, ValueError):
        pass
    return min(cap, INTERRUPT_DRAIN_CAP_MAX_S)


def in_band_restart_id(requester: str, home: Optional[Path] = None) -> str:
    """Bind once at admission: ledger timestamps can tie across the drain."""
    if requester == "signal" or requester.startswith("restart_signal_handler@run.py:"):
        from gateway.lifecycle_ledger import get_lifecycle_sentinel_path, _read_json

        current = _read_json(get_lifecycle_sentinel_path(home)) or {}
        if current.get("pid") == os.getpid() and current.get("started_at"):
            intent = read_planned_restart(
                datetime.now(timezone.utc).isoformat(), home,
                prior_pid=os.getpid(), prior_started_at=current["started_at"],
                signal_intent=True)
            if intent:
                return intent["token"]
    return uuid.uuid4().hex


def record_in_band_restart(
    requester: str,
    *,
    detail: str = "",
    home: Optional[Path] = None,
    restart_id: Optional[str] = None,
) -> bool:
    """Append an ``in_band`` row so the next boot reads the restart as planned."""
    try:
        from datetime import datetime as _dt

        token = restart_id or in_band_restart_id(requester, home)

        rec = {
            "ts": _dt.now().isoformat(timespec="seconds"),
            "epoch": time.time(),
            "event": "in_band",
            "token": token,
            "target_profile": _current_profile(home),
            "initiator_profile": f"self:{requester or 'unknown'}",
            "origin_mode": "in_band",
            "pid_before": os.getpid(),
        }
        if detail:
            rec["detail"] = str(detail)[:500]
        path = _restart_ledger_path(home)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, sort_keys=True) + "\n")
        return True
    except Exception:
        logger.debug("in-band restart ledger row failed", exc_info=True)
        return False


def shutdown_restart_id(current: dict, home: Optional[Path]) -> Optional[str]:
    """Join an external request (including SIGUSR1) or our own committed restart."""
    if not current.get("started_at"):
        return None
    now = datetime.now(timezone.utc).isoformat()
    row = read_planned_restart(now, home, prior_pid=os.getpid(),
                               prior_started_at=current["started_at"], prefer_commit=True)
    return _as_str((row or {}).get("token"))


def _legacy_stop(row: dict) -> bool:
    # These writers can lose the PID probe. Only an actual stop command
    # qualifies, never a bare intent or the wrapper's --no-k start.
    mode = row.get("origin_mode")
    detail = _as_str(row.get("detail")) or ""
    if mode == "wrapper":
        return detail.startswith("gateway-kickstart label=")
    return mode in ("self", "external") and detail in (
        "kickstart -k", "full-reload", "fleet-gateway-restart idle direct kickstart")


_ATTRIBUTION_FIELDS = ("initiator_profile", "origin_mode", "detail", "full_reload", "reason")


def _credit_requester(best: Optional[dict], candidates: list) -> Optional[dict]:
    """A SIGUSR1 commit reuses the outside request's token: the commit proves the
    restart, the outside rows say who asked and how. Later rows win per field; a
    field none of them recorded stays absent, never the signal handler's own."""
    token = _as_str((best or {}).get("token"))
    if not best or not token or best["event"] != "in_band":
        return best
    outside = [row for _, other, row in candidates if other == token and row["event"] != "in_band"]
    if not outside:
        return best
    credited = {key: value for key, value in best.items() if key not in _ATTRIBUTION_FIELDS}
    for row in outside:
        credited.update({key: row[key] for key in _ATTRIBUTION_FIELDS if row.get(key)})
    return credited


def read_planned_restart(
    ended_at: Optional[str],
    home: Optional[Path] = None,
    *,
    prior_pid: Any = None,
    boot_at: Optional[str] = None,
    prior_started_at: Optional[str] = None,
    restart_id: Optional[str] = None,
    signal_intent: bool = False,
    prefer_commit: bool = False,
) -> Optional[Dict[str, Any]]:
    """Match an exact restart, or the newest request aimed at the prior PID in that life.

    A heartbeat is not an upper bound: the request can arrive after the loop froze.
    Old exited sentinels lack started_at; enforce every available life boundary.
    """
    pid = _as_pid(prior_pid)
    start = _iso_epoch(prior_started_at)
    end = _iso_epoch(boot_at or ended_at)
    if end is None or (prior_started_at is not None and start is None):
        return None
    if restart_id is None and pid is None:
        return None
    profile = _current_profile(home)
    cancelled = set()
    finished = set()
    stopped = set()
    reasons = {}
    candidates = []
    legacy = []
    reference = _iso_epoch(ended_at)
    for line in (_read_ledger_tail(home) or "").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or (row.get("target_profile") or "default") != profile:
            continue
        token = _as_str(row.get("token"))
        event = row.get("event")
        # A launchctl wait can time out while the target is still draining.
        # Close admission, but retain the actual kickstart as boot evidence.
        if (token and event == "kickstart_failed" and _as_pid(row.get("pid_before")) == pid
                and (_as_str(row.get("detail")) or "").startswith("TimeoutExpired:")
                and isinstance(row.get("epoch"), (int, float)) and 0 <= end - row["epoch"] <= 180):
            finished.add(token)
            continue
        if token and event in (REBOOT_CANCELLED_EVENT, "aborted_quiesce_timeout", "kickstart_failed",
                               "approval_prepare_failed", "reload_prepare_failed",
                               "refused_now_no_consent", "refused_interrupt_no_consent"):
            cancelled.add(token)
        if token and event in ("reconnected", "kickstart_timeout_restarted", "restore_failed",
                               "handoff_gateway_committed"):
            finished.add(token)
        if event not in PLANNED_RESTART_EVENTS and event != "stop":
            continue
        if restart_id is not None:
            if not _as_str(restart_id) or token != restart_id:
                continue
        try:
            epoch = float(row["epoch"])
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if not math.isfinite(epoch) or epoch > end or (start is not None and epoch < start):
            continue
        if restart_id is None and _as_pid(row.get("pid_before")) != pid:
            if (not prefer_commit and not signal_intent and event == "kickstart"
                    and row.get("pid_before") is None and reference is not None
                    and abs(reference - epoch) <= 180 and _legacy_stop(row)):
                legacy.append((epoch, token, row))
            continue
        if event == "stop":
            if token:
                stopped.add(token)
            continue
        if event == "intent" and token and _as_str(row.get("reason")):
            reasons[token] = row["reason"]
        candidates.append((epoch, token, row))

    # Bind to the actual commit, not a newer request that arrived during
    # teardown. Keep the identity even if cancelled: boot must reject that
    # exact token rather than fall back to an unrelated pending request.
    for _, token, row in reversed(candidates):
        if prefer_commit and row["event"] == "in_band" and token:
            return row

    # Later lines win ties (external writers may use whole seconds).
    best = None
    best_epoch = -math.inf
    for epoch, token, row in candidates or legacy:
        # Completion closes the intent, not the evidence of an actual
        # kickstart or in-band commit that boot still needs to explain.
        if token in finished and (prefer_commit or signal_intent or
                                  (row["event"] == "intent" and token not in stopped)):
            continue
        if signal_intent and (row["event"] != "intent" or not token):
            continue
        if token not in cancelled and epoch >= best_epoch:
            best, best_epoch = row, epoch
    # Recovery commits carry an ID for the exit stamp above, not evidence
    # of a requested stop. Do not fall through to an older pending intent.
    if best and best["event"] == "in_band" and best.get("initiator_profile") == "self:loop_liveness_watchdog":
        return None
    if best and not _as_str(best.get("reason")):
        reason = reasons.get(_as_str(best.get("token")))
        if reason:
            best["reason"] = reason
    return _credit_requester(best, candidates)


def _iso_epoch(value: Optional[str]) -> Optional[float]:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    except (ValueError, OverflowError):
        return None


def _as_pid(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    try:
        pid = int(value)
    except (TypeError, ValueError):
        return None
    return pid if pid > 0 else None


def planned_restart_detail(row: Optional[Dict[str, Any]]) -> Optional[str]:
    """Human mechanism for the banner, from a ledger row.

    ``kickstart`` rows carry it (``full-reload`` / ``kickstart -k``). An
    ``intent`` row's ``detail`` is resolver plumbing (``origin_source=...``)
    that means nothing to a reader, so it is dropped in favour of
    ``full-reload`` / ``None`` (the formatter then says ``safe-restart``). A
    ``reason`` field, when a requester recorded one, is appended: banners must
    NAME the cause.
    """
    if not isinstance(row, dict):
        return None
    detail = _as_str(row.get("detail"))
    if detail and detail.startswith("origin_source="):
        detail = None
    if not detail and row.get("full_reload"):
        detail = "full-reload"
    reason = _as_str(row.get("reason"))
    if reason:
        detail = "%s: %s" % (detail, reason) if detail else reason
    return detail


def read_planned_restart_for_sentinel(
    sentinel: Optional[Dict[str, Any]], home: Optional[Path] = None
) -> Optional[Dict[str, Any]]:
    """The ledger row explaining the previous life's death, from this boot's sentinel.

    The ONE entry point the gateway uses, so the reference-time and
    pid-identity rules cannot drift between callers. Never raises.
    """
    try:
        data = sentinel if isinstance(sentinel, dict) else {}
        return read_planned_restart(
            prior_life_reference_at(data),
            home,
            prior_pid=data.get("prior_pid"),
            restart_id=data.get("prior_restart_id"),
            boot_at=data.get("prior_exited_at") or data.get("started_at"),
            prior_started_at=data.get("prior_started_at"),
        )
    except Exception:
        logger.debug("Planned-restart lookup failed", exc_info=True)
        return None


# --------------------------------------------------------------------------
# Optional enrichment: the site that blocked the loop
# --------------------------------------------------------------------------


def read_last_event_loop_blocked_site(home: Optional[Path] = None) -> Optional[str]:
    """Only use the previous life’s watchdog stamp, never unrelated log text."""
    from gateway.lifecycle_ledger import get_lifecycle_sentinel_path, _read_json

    try:
        claim = _read_json(get_lifecycle_sentinel_path(home)) or {}
        return _as_str(claim.get("prior_blocked_site"))
    except Exception:
        logger.debug("Watchdog site lookup failed", exc_info=True)
        return None
