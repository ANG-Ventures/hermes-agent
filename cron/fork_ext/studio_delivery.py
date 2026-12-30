"""A pool host's cron deliveries are made by the Studio's notifier (t_087e291a).

A second scheduler (``hermes cron tick --named-rows-only``, cron/runs_on.py) runs on a computer with no chat
platform and no bot token: a line for a person ended in "platform 'discord' not configured" and reached nobody.
The command that starts that tick (hermes-home ``scripts/fabric/cron_rows.py``) names the sender in
``HERMES_CRON_DELIVERY_COMMAND``, an absolute path to its ``pool-notify.py``. Then a run's Discord and Telegram output
goes to that program, which hands it to the Studio over ssh. The request names the job, never a chat: the Studio takes
the destinations from its own store, makes all of them in one go, and decides as it does for a job of its own (#alerts,
the agent inbox, #logs or the agent log; a failure notice its profile mutes is not posted). So this runs BEFORE the
audience gates and the mute of this computer, whose inbox, logs and config nobody keeps.

Script jobs only: that tick runs ``--lane script``. An agent job's result goes through cron/delivery_queue.py to a
gateway, which does not have the variable.

The Studio's end is ``deliver_here`` (``hermes cron deliver-run``): that computer's own ``_deliver_result``, for a job of its
own store. The text comes from another computer, so it may name no file, reaches chats only, notifies nobody by a
mention, and every message says which computer it is from (gateway/platforms/on_behalf.py).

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

from gateway.platforms import on_behalf

logger = logging.getLogger(__name__)

PLATFORMS = ("discord", "telegram")
ENV_COMMAND = "HERMES_CRON_DELIVERY_COMMAND"
_TIMEOUT_S = 90  # pool-notify.py gives up at 60 s and says why


def hand_over(job: dict, target: dict, handed: dict, *, success: bool, for_failure: bool, has_media: bool,
              text: str) -> Optional[str]:
    """None = not this lane's target; ``""`` = the Studio took the line; else why it did not. ``text`` is the
    output alone; the Studio adds the footer. ``handed``: a dict of this one
    delivery; the first target asks, and the answer holds for the others."""
    if not os.environ.get(ENV_COMMAND, "").strip() or str(target["platform"]).lower() not in PLATFORMS:
        return None
    if "answer" not in handed:
        handed["answer"] = _ask(job, success=success, for_failure=for_failure, has_media=has_media, text=text)
    return handed["answer"]


def deliver_here(request: dict, host: str) -> tuple[Optional[str], int]:
    """Deliver what a run on ``host`` printed, as this scheduler would its own. ``{id, success, failure, text}``;
    returns the delivery error and how many messages went out."""
    with on_behalf.sending_for(host) as behalf:
        error = _deliver(request, behalf)
    return error, behalf.posted


def _deliver(request: dict, behalf: on_behalf.OnBehalf) -> Optional[str]:
    from cron.jobs import get_job
    from cron.scheduler_delivery import _deliver_result, _resolve_delivery_targets
    from gateway.platforms.base import BasePlatformAdapter

    job, text, failure = get_job(str(request["id"])), str(request["text"]), bool(request["failure"])
    if job is None:
        return f"no job {request['id']} here"
    if BasePlatformAdapter.extract_media(text)[0]:
        return "an attachment named by another computer is not read here"
    skipped: list = []
    chats = [":".join(str(t[k]) for k in ("platform", "chat_id", "thread_id") if t.get(k))
             for t in _resolve_delivery_targets(job, for_failure=failure, skipped=skipped)
             if str(t["platform"]).lower() in PLATFORMS]
    if not chats:
        return "; ".join(["this job has no Discord or Telegram chat here", *skipped])
    behalf.chats = len(chats)
    job = {**job, "deliver": ",".join(chats), "failure_deliver": None, "attach_to_session": False}
    return _deliver_result(job, text, success=bool(request["success"]), for_failure=failure)


def _ask(job: dict, *, success: bool, for_failure: bool, has_media: bool, text: str) -> str:
    sender = os.environ[ENV_COMMAND].strip()
    if not os.path.isabs(sender):
        return f"{ENV_COMMAND} is not an absolute path: {sender}"
    if has_media:
        return "this computer cannot hand attachments to the Studio's notifier"
    request = {"id": job.get("id"), "success": bool(success), "failure": bool(for_failure), "text": text}
    try:
        done = subprocess.run([sys.executable, sender, "--cron-delivery"], input=json.dumps(request),
                              capture_output=True, text=True, encoding="utf-8", timeout=_TIMEOUT_S)
        rc, said = done.returncode, (done.stdout if done.returncode == 0 else done.stderr).strip()
    except (OSError, subprocess.SubprocessError) as exc:
        rc, said = 1, repr(exc)
    if rc:
        return f"the Studio's notifier did not deliver the whole line (rc={rc}): {said[-300:]}"
    logger.info("Job '%s': delivered by the Studio (%s)", job.get("id"), said[-200:])
    return ""
