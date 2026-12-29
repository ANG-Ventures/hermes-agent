"""Planned-restart marker: the CLI stamps it so the next boot says the gateway is back online.

The gateway writes one itself only when the restart is in-band (SIGUSR1 / pause-for-update). A CLI
``stop`` + ``start`` — always on Windows, which has no SIGUSR1 — is otherwise indistinguishable from
a plain stop, and the boot pass skips the "Gateway online" home-channel notice
(``gateway/run_notifications.py::_send_home_channel_startup_notifications``).

The reader is ``gateway/run.py::_planned_restart_notification_path``; the roundtrip test in
``tests/gateway/test_planned_restart_marker_cli.py`` pins the two together.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path

from gateway import drain_control
from hermes_constants import get_process_hermes_home
from utils import atomic_json_write

logger = logging.getLogger(__name__)

PLANNED_RESTART_MARKER_FILENAME = ".restart_pending.json"


def planned_restart_marker_path(home: Path | None = None) -> Path:
    return (home or get_process_hermes_home()) / PLANNED_RESTART_MARKER_FILENAME


def home_online_notice_owed(home_told: bool | None = None) -> bool:
    """Whether the next boot owes the home chats a "Gateway online"; every marker writer asks here.

    ``home_told`` is what this stop did: True once a home chat was told the gateway is going down, False
    when its broadcast was withheld. None when the caller cannot know (the CLI, or a stop whose broadcast
    reached nobody): then a drain that asked for quiet withheld it. A failing check fails toward louder.
    """
    if home_told is not None:
        return home_told
    try:
        return not drain_control.drain_notification_suppressed()
    except (OSError, ValueError):
        logger.debug("Drain marker check failed; the online notice stays owed", exc_info=True)
        return True


def write_planned_restart_marker(
    *, via_service: bool = False, detached: bool = False, home_told: bool | None = None,
    quiet_homes: tuple = (),
) -> None:
    """Record that the running gateway is going down FOR A RESTART; never blocks the restart.

    Writes nothing when no online notice is owed (:func:`home_online_notice_owed`). It does not remove a
    marker either: the stopping gateway leaves one behind when it did tell a home chat goodbye.

    ``quiet_homes`` are the home targets a quiet drain told nothing while another home was told. They are
    recorded as already settled (``delivered_targets``), so the boot replay skips them.

    One writer for both restart kinds: the gateway's own in-band shutdown (``via_service`` /
    ``detached`` from its shutdown context) and the CLI, which has no in-band path of its own.

    Best-effort like ``gateway.status.write_planned_stop_marker``: an unwritable home costs the
    notice, not the restart. Wider than ``OSError`` on purpose — a marker write that raises for any
    other reason must still not leave the caller's ``stop()`` un-run.
    """
    if not home_online_notice_owed(home_told):
        logger.info("Planned-restart marker not written: no online notice is owed to the home channels")
        return
    try:
        atomic_json_write(
            planned_restart_marker_path(),
            {
                "requested_at": time.time(),
                "via_service": bool(via_service),
                "detached": bool(detached),
                "delivered_targets": [list(target) for target in quiet_homes],
            },
            indent=None,
        )
    except Exception:
        logger.debug(
            "Could not record the planned restart; home channels get no online notice", exc_info=True
        )
