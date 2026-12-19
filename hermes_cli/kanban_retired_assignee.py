"""Refuse a kanban card assigned to a deleted or retired profile (t_beec8937).

A profile retired from the fleet keeps a tombstone at ``profiles/.deleted/<name>`` (``hermes profile
delete`` writes it; a retirement writes it by hand after archiving the profile dir). The dispatcher
cannot spawn such an assignee, so the card would sit in ``ready`` with no signal. Refusing at create
time says so while the creator is still there to pick a live profile.
"""
from __future__ import annotations

from typing import Optional


def refusal(assignee: Optional[str]) -> Optional[str]:
    """The refusal text when ``assignee`` names a tombstoned profile, else None."""
    if not assignee:
        return None
    try:
        from hermes_cli.profiles import get_profile_dir
        from hermes_constants import named_profile_is_deleted, profile_tombstone_path

        home = get_profile_dir(assignee)
    except Exception:  # not a profile id (human lane, sentinel): nothing to judge here
        return None
    if not named_profile_is_deleted(home):
        return None
    tomb = profile_tombstone_path(home)
    try:
        note = tomb.read_text(encoding="utf-8").strip()
    except OSError:
        note = ""
    return (
        f"kanban: refused create: assignee {assignee!r} is a deleted/retired profile "
        f"(tombstone {tomb}{': ' + note if note else ''}); no worker can ever spawn it. "
        "Assign a live profile (hermes profile list)."
    )
