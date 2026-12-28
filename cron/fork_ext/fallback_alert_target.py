"""Where the cron fallback alert goes (``scheduler._emit_cron_fallback_alert``; t_27c41751).

The built-in targets are the fleet's own Discord channels. An install without Discord lost every
alert to them ("platform 'discord' not configured/enabled"), so an install can name its own target
and an alert whose target reached nobody goes to the profile's home channel.
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Optional

from cron.jobs_normalize import _normalize_failure_deliver as _deliver_text

logger = logging.getLogger("cron.scheduler")


def resolve(job: dict, load_config: Callable[[], Any], built_in: str) -> str:
    """The job's ``fallback_alert_deliver``, else ``cron.fallback_alert_deliver``, else *built_in*."""
    if own := _deliver_text(job.get("fallback_alert_deliver")):
        return own
    try:
        cron_cfg = (load_config() or {}).get("cron") or {}
        return _deliver_text(cron_cfg.get("fallback_alert_deliver")) or built_in
    except Exception:  # health: allow BLE001 -- an unreadable config must not cost the alert
        logger.warning("cron.fallback_alert_deliver unreadable, using the built-in target", exc_info=True)
        return built_in


def deliver(job: dict, target: str, send: Callable[[dict], Optional[str]]) -> tuple[Optional[str], str]:
    """Send the alert to *target*; when that reached nobody, to the first home channel that takes it.

    Returns ``(error, where the alert went)``, the second "" when the alert must be sent again next
    run. Each destination is its own send, so its own result says whether the alert landed there: one
    that took it is never sent a repeat, and a send that only may have landed is retried next run."""
    alert_job = {
        "id": f"{job.get('id', 'cron')}-fallback-alert",
        "name": f"{job.get('name', job.get('id', '?'))} · fallback alert",
        "deliver": target,
        # Not only for a literal ``origin``: a bare platform or a chat without a thread also reads it.
        "origin": job.get("origin"),
        # An alert about the run is not part of the chat it lands in.
        "attach_to_session": False,
    }
    errors, landed, may_have_landed = [], False, False
    for part, reaches_a_chat in _destinations(alert_job):
        # _deliver_result writes its bookkeeping onto the dict it is given: send copies.
        attempt = dict(alert_job, deliver=part)
        if part_error := send(attempt):
            errors.append(part_error)
            may_have_landed |= not attempt.get("last_delivery_reached_none")
        else:
            landed |= reaches_a_chat
    error = "; ".join(errors) or None
    if landed or not error:
        return error, target
    if may_have_landed:
        return error, ""
    for home in _other_homes(alert_job):
        if not (home_error := send(dict(alert_job, deliver=home))):
            logger.warning("Job '%s': fallback alert not delivered to %s (%s); sent to the %s home channel",
                           job.get("id", "?"), target, error, home)
            return None, home
        error = f"{error}; {home} home channel: {home_error}"
    return error, ""


def _destinations(alert_job: dict) -> list[tuple[str, bool]]:
    """The parts of ``deliver`` to send one by one, and whether each names a chat (``local`` does
    not). ``all`` is one part per saved home channel, those of an unloaded plugin included so their
    error is reported; a part that adds no new chat is left out."""
    from cron.delivery_outcome import _target_key
    from cron.scheduler_delivery import _ROUTING_TOKENS, _expand_routing_tokens, _resolve_delivery_targets
    from cron.scheduler_delivery_unloaded import _unloaded_home_platforms

    parts, seen = [], set()
    for raw in filter(None, (piece.strip() for piece in alert_job["deliver"].split(","))):
        unloaded = _unloaded_home_platforms() if raw.lower() in _ROUTING_TOKENS else []
        for part in [*_expand_routing_tokens(raw), *unloaded] or [raw]:
            keys = {_target_key(t) for t in _resolve_delivery_targets(dict(alert_job, deliver=part))}
            if not keys or keys - seen:
                parts.append((part, bool(keys)))
            seen |= keys
    return parts


def _other_homes(alert_job: dict) -> list[str]:
    """Platforms whose home channel is not a chat the alert was already refused by."""
    from cron.delivery_outcome import _target_key
    from cron.scheduler_delivery import _expand_routing_tokens, _resolve_delivery_targets

    refused = {_target_key(t) for t in _resolve_delivery_targets(alert_job)}
    return [home for home in _expand_routing_tokens("all")
            if any(_target_key(t) not in refused
                   for t in _resolve_delivery_targets(dict(alert_job, deliver=home)))]
