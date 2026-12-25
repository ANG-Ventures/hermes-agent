"""The session lease, on the computer that runs the session (FAB-S2; fabric spec v2.1, section 4.3).

Off unless the profile's ``placement.sessions`` reads ``fabric``: ``lease_client`` then returns None and nothing is
sent.

* ``clock``: the clock the stops are measured on. It keeps counting while the computer sleeps.
* ``client``: ``LeaseClient``. One renew call per computer every 15 s, for the sessions the gateway confirmed in
  the last 15 s; ``may_work`` is False from 45 s after the last acknowledged renewal (unless the chat's holder
  says the coordinator is unreachable for it too); a release is sent only after the loop has ended.
"""
from .client import (
    CONFIRM_WITHIN_S,
    ORPHAN_GRACE_S,
    RENEW_EVERY_S,
    STOP_AFTER_S,
    HolderWord,
    LeaseClient,
    LoopStillRunning,
    http_post,
    lease_client,
)
from .clock import sleep_counting_clock

__all__ = [
    "CONFIRM_WITHIN_S",
    "ORPHAN_GRACE_S",
    "RENEW_EVERY_S",
    "STOP_AFTER_S",
    "HolderWord",
    "LeaseClient",
    "LoopStillRunning",
    "http_post",
    "lease_client",
    "sleep_counting_clock",
]
