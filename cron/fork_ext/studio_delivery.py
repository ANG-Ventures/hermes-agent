"""A pool host's cron deliveries are made by the Studio's notifier (t_087e291a).

A second scheduler (``hermes cron tick --named-rows-only``, cron/runs_on.py) runs on a computer with no chat
platform and no bot token: a line for a person ended in "platform 'discord' not configured" and reached nobody.
The command that starts that tick (hermes-home ``scripts/fabric/cron_rows.py``) names the sender in
``HERMES_CRON_DELIVERY_COMMAND``, an absolute path to its ``pool-notify.py``. Then every Discord and Telegram line of the
tick goes to that program, which hands it to the Studio over ssh. The Studio decides as it does for a job of its own:
#alerts, the agent inbox, #logs or the agent log. So this runs BEFORE the audience gates, whose inbox and logs would be
this computer's, read by nobody. For the same reason this computer's ``suppress_warning_notifications`` is not asked.

Script jobs only: that tick runs ``--lane script``. An agent job's result goes through cron/delivery_queue.py to a
gateway, which does not have the variable.

Never silent: a line that was not taken comes back as this run's delivery error. Without the variable nothing here runs:
the sender is never searched for, and whether a platform works on this computer is never guessed.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from typing import Optional

logger = logging.getLogger(__name__)

PLATFORMS = ("discord", "telegram")
ENV_COMMAND = "HERMES_CRON_DELIVERY_COMMAND"
_TIMEOUT_S = 90  # pool-notify.py gives up at 60 s and says why


def hand_over(job: dict, target: dict, *, success: bool, has_media: bool, text: str, posted: str) -> Optional[str]:
    """None = not this lane's target; ``""`` = the Studio took the line; else why it did not. ``text`` is the
    output alone (what the inbox keeps), ``posted`` the message with the cron footer."""
    platform, sender = str(target["platform"]).lower(), os.environ.get(ENV_COMMAND, "").strip()
    if not sender or platform not in PLATFORMS:
        return None
    where = f"{platform}:{target['chat_id']}"
    if not os.path.isabs(sender):
        return f"{where}: {ENV_COMMAND} is not an absolute path: {sender}"
    if has_media:
        return f"{where}: this computer cannot hand attachments to the Studio's notifier"
    request = {"id": job.get("id"), "name": str(job.get("name") or job.get("id") or "unknown"),
               "audience": job.get("audience"), "no_agent": bool(job.get("no_agent")), "success": bool(success),
               "platform": platform, "chat_id": str(target["chat_id"]), "thread_id": target.get("thread_id"),
               "text": text, "posted": posted}
    try:
        done = subprocess.run([sys.executable, sender, "--cron-delivery"], input=json.dumps(request),
                              capture_output=True, text=True, encoding="utf-8", timeout=_TIMEOUT_S)
        rc, said = done.returncode, (done.stdout if done.returncode == 0 else done.stderr).strip()
    except (OSError, subprocess.SubprocessError) as exc:
        rc, said = 1, repr(exc)
    if rc:
        return f"{where}: the Studio's notifier did not take the line (rc={rc}): {said[-300:]}"
    logger.info("Job '%s': delivered by the Studio (%s)", job.get("id"), said[-200:])
    return ""
