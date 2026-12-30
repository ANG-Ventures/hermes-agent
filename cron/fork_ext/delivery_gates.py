"""The fleet's off-channel routes for one cron delivery target, in the order the scheduler asks them (t_087e291a).

``None`` = none of them took the target: the scheduler posts it. Each gate's own module says what it takes and why.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from cron.fork_ext import alerts_audience_gate, logs_audience_gate, logs_digest_gate, studio_delivery
from gateway.platforms import on_behalf

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Filed:
    """The target needs no post. ``error``: why the hand-over failed. ``landed``: the line counts as delivered to the
    target's chat, so a host-down copy is ledgered."""

    error: str = ""
    landed: bool = False


def file_elsewhere(job: dict, target: dict, handed: dict, *, success: bool, for_failure: bool, has_media: bool,
                   prefix: Optional[str], planned: Optional[dict], text: str,
                   get_home: Callable[[], Path]) -> Optional[Filed]:
    """``text`` is the output alone; ``prefix`` marks a host-down copy.
    ``handed``: see studio_delivery.hand_over."""
    # A pool host has no platform of its own: the Studio's notifier decides and delivers. First, because the gates
    # below would file on this computer.
    refused = studio_delivery.hand_over(
        job, target, handed, success=success, for_failure=for_failure, has_media=has_media,
        text=text)
    if refused is not None:
        return Filed(error=refused, landed=not refused)
    behalf = on_behalf.current()  # the output of another computer: what is filed says so, as what is posted does
    text = behalf.filed(text) if behalf else text
    line = {"platform": target["platform"], "chat_id": target["chat_id"], "thread_id": target.get("thread_id"),
            "success": success, "has_media": has_media, "text": text, "get_home": get_home}
    # #logs carries only human lines (t_2b76e2d8): an agent-audience delivery is one agent-log row (a failed run also
    # an inbox item), as notify.py's are. Held planned fallout counts as the #logs copy it replaces.
    logs_audience = logs_audience_gate.logs_audience(job, demoted=bool(prefix), planned=planned, **line)
    if logs_audience == "agent":
        return Filed(landed=bool(planned))
    # #logs is a digest, not a stream (t_42a9c32b): a green no_agent run bound for #logs joins notify.py's digest spool
    # while it is armed. A human-audience line posts now (t_b3cb7cf7): the digest rollup is agent-audience. So does
    # another computer's: the digest is posted later, by a sender that knows nothing of it.
    if not behalf and logs_audience != "human" and logs_digest_gate.maybe_spool(job, demoted=bool(prefix), **line):
        logger.info("Job '%s': spooled for the #logs digest", job["id"])
        return Filed()
    # #alerts carries only what a human acts on (t_6a4c207a): the rest goes to the agent inbox, as notify.py's sends do.
    return Filed() if alerts_audience_gate.maybe_inbox(job, **line) else None
