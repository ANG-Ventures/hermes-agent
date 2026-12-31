"""``hermes backup --quick --leave-out <name>``: a state file the caller already holds a good copy of is not copied.

The snapshot's manifest names it under ``left_out_on_request``, apart from ``failed_dbs`` (a database that should be in
the snapshot and is not) and ``left_out`` (an unreadable old copy beside a database). The key is absent when nothing
was left out this way. A restore leaves the home's own file as it is, and says so.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

_KEY = "left_out_on_request"
# One store in two files: a snapshot with jobs.json alone would clear the live rows of the other at restore.
_CRON_PAIR = frozenset({"cron/jobs.json", "cron/runtime_state.db"})


def names_to_leave_out(asked: Iterable[str], known: tuple[str, ...]) -> list[str]:
    """The files of ``known`` a quick snapshot does not take when ``asked`` to leave some out. ``ValueError`` for a
    name that is not one of them: a typo would otherwise copy the file the caller meant to spare."""
    wanted = set(asked)
    if unknown := sorted(wanted.difference(known)):
        raise ValueError(f"not a file of a quick snapshot: {', '.join(unknown)} (choose from {', '.join(known)})")
    if wanted & _CRON_PAIR:
        wanted |= _CRON_PAIR
    return [name for name in known if name in wanted]


def manifest_record(names: list[str]) -> dict[str, list[str]]:
    """What the manifest says of ``names``; nothing when there are none."""
    return {_KEY: names} if names else {}


def left_out_on_request(meta: dict[str, Any]) -> list[str]:
    """The files the snapshot with the manifest ``meta`` was asked to leave out."""
    names = meta.get(_KEY)
    return [name for name in names if isinstance(name, str)] if isinstance(names, list) else []


def say_left_alone(meta: dict[str, Any]) -> None:
    """At a restore: name each file the snapshot was asked to leave out."""
    for name in left_out_on_request(meta):
        print(f"  Snapshot restore: {name} was left out of this snapshot on request; the home's own was not changed")
