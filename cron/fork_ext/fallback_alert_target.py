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

    Returns ``(error, target the alert went to)``. A target list that reached one chat is not
    repeated at home."""
    alert_job = {
        "id": f"{job.get('id', 'cron')}-fallback-alert",
        "name": f"{job.get('name', job.get('id', '?'))} · fallback alert",
        "deliver": target,
    }
    if job.get("origin") and "origin" in (part.strip().lower() for part in target.split(",")):
        alert_job["origin"] = job["origin"]
    # _deliver_result writes its bookkeeping onto the dict it is given: send copies.
    attempt = dict(alert_job)
    error = send(attempt)
    if not error or not attempt.get("last_delivery_reached_none"):
        return error, target
    for home in _other_homes(alert_job):
        # Never mirrored into the home chat's history: the user did not address this target.
        if not (home_error := send(dict(alert_job, deliver=home, attach_to_session=False))):
            logger.warning("Job '%s': fallback alert not delivered to %s (%s); sent to the %s home channel",
                           job.get("id", "?"), target, error, home)
            return None, home
        error = f"{error}; {home} home channel: {home_error}"
    return error, target


def _other_homes(alert_job: dict) -> list[str]:
    """Platforms whose home channel is not a chat the alert was already refused by."""
    from cron.delivery_outcome import _target_key
    from cron.scheduler_delivery import _expand_routing_tokens, _resolve_delivery_targets

    refused = {_target_key(t) for t in _resolve_delivery_targets(alert_job)}
    return [home for home in _expand_routing_tokens("all")
            if any(_target_key(t) not in refused
                   for t in _resolve_delivery_targets(dict(alert_job, deliver=home)))]
