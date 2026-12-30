"""A pool host's cron deliveries are made by the Studio's notifier (t_087e291a).

A second scheduler (``hermes cron tick --named-rows-only``, cron/runs_on.py) runs on a computer with no chat
platform and no bot token: a line for a person ended in "platform 'discord' not configured" and reached nobody.
When the target's platform is not configured here and nobody lent a live adapter, the line goes to the fleet's
``<fleet root>/scripts/pool-notify.py --cron-delivery``, which hands it to the Studio over ssh. The Studio then
decides as it does for a job of its own: #alerts, the agent inbox, #logs or the agent log. So this runs BEFORE
the audience gates, whose inbox and logs would be this computer's, read by nobody.

Never silent: a line that was not taken comes back as this run's delivery error. Not used (None, today's path): a
platform configured here, a platform the notifier does not post to, and any install without that script.
"""

from __future__ import annotations

import json
import logging
import subprocess
import sys
from pathlib import Path
from typing import Callable, Optional

logger = logging.getLogger(__name__)

PLATFORMS = ("discord", "telegram")
_SCRIPT_REL = Path("scripts") / "pool-notify.py"
_TIMEOUT_S = 90  # pool-notify.py gives up at 60 s and says why


def _sender(home: Path) -> Optional[Path]:
    return next((c / _SCRIPT_REL for c in (home, *home.parents) if (c / _SCRIPT_REL).is_file()), None)


def _configured_here(config, platform: str) -> bool:
    from gateway.config import Platform

    own = config.platforms.get(Platform(platform))
    return bool(own and own.enabled)


def hand_over(job: dict, target: dict, *, config, adapters, success: bool, has_media: bool, text: str,
              posted: str, get_home: Callable[[], Path]) -> Optional[str]:
    """None = not this lane's target; ``""`` = the Studio took the line; else why it did not. ``text`` is the
    output alone (what the inbox keeps), ``posted`` the message with the cron footer."""
    platform = str(target["platform"]).lower()
    if platform not in PLATFORMS or adapters or _configured_here(config, platform):
        return None
    sender = _sender(Path(get_home()))
    if sender is None:
        return None
    where = f"{platform}:{target['chat_id']}"
    if has_media:
        return f"{where}: this computer cannot hand attachments to the Studio's notifier"
    request = {"id": job.get("id"), "name": str(job.get("name") or job.get("id") or "unknown"),
               "audience": job.get("audience"), "no_agent": bool(job.get("no_agent")), "success": bool(success),
               "platform": platform, "chat_id": str(target["chat_id"]), "thread_id": target.get("thread_id"),
               "text": text, "posted": posted}
    try:
        done = subprocess.run([sys.executable, str(sender), "--cron-delivery"], input=json.dumps(request),
                              capture_output=True, text=True, encoding="utf-8", timeout=_TIMEOUT_S)
        rc, said = done.returncode, (done.stdout if done.returncode == 0 else done.stderr).strip()
    except (OSError, subprocess.SubprocessError) as exc:
        rc, said = 1, repr(exc)
    if rc:
        return f"{where}: the Studio's notifier did not take the line (rc={rc}): {said[-300:]}"
    logger.info("Job '%s': delivered by the Studio (%s)", job.get("id"), said[-200:])
    return ""
