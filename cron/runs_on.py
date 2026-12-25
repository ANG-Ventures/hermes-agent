"""``runs_on``: which computer's scheduler runs a row of jobs.json (fabric spec v2.1 section 4.13; card t_e39315a9).

* unset: the scheduler that runs the row today;
* a host id: the scheduler on that computer;
* ``coordinator``: the scheduler on the computer that holds the coordinator role in ``fleet/roles.json``.

A second scheduler beside today's one ticks with ``named_rows_only`` and leaves every unset row alone. A row this
computer does not run is dropped before the due scan can claim, advance or re-anchor it, so its owner finds it due.
"""
import json
import logging
import socket
from pathlib import Path
from typing import Any, Optional

from hermes_constants import get_hermes_home

logger = logging.getLogger("cron.scheduler")

COORDINATOR = "coordinator"
HOSTS_REL = Path("config") / "fleet-hosts.json"
ROLES_REL = Path("fleet") / "roles.json"

_warned: set[str] = set()


def _warn_once(message: str) -> None:
    if message not in _warned:
        _warned.add(message)
        logger.warning(message)


def _registry(rel: Path, key: str) -> dict[str, Any]:
    """*key* of the fleet registry *rel* under the nearest HERMES_HOME ancestor that has it, else ``{}``."""
    home = Path(get_hermes_home())
    path = next((p for p in (root / rel for root in (home, *home.parents)) if p.is_file()), None)
    if path is None:
        return {}
    try:
        return dict(json.loads(path.read_text(encoding="utf-8"))[key])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        _warn_once(f"cron runs_on: {path} is not readable ({type(exc).__name__})")
        return {}


def this_host(hosts: dict[str, Any]) -> str:
    """This computer's id in the host registry (matched on the id or an alias), else its short host name."""
    name = socket.gethostname().strip().lower()
    short = name.split(".", 1)[0]
    for host, row in hosts.items():
        if {name, short} & {str(n).lower() for n in (host, *((row or {}).get("aliases") or []))}:
            return host
    return short


def coordinator_host(hosts: dict[str, Any]) -> Optional[str]:
    """The holder of the coordinator role: the first host of its chain the registry carries as active. None while the
    role is switched off or the registry cannot be read, and then no scheduler runs a ``coordinator`` row."""
    role = _registry(ROLES_REL, "roles").get(COORDINATOR) or {}
    if role.get("enabled") is not True:
        return None
    return next((h for h in role.get("chain") or []
                 if ((hosts.get(h) or {}).get("lifecycle") or {}).get("state") == "active"), None)


def rows_for_this_host(jobs: list[dict[str, Any]], *, named_rows_only: bool = False) -> list[dict[str, Any]]:
    """The rows of *jobs* this computer's scheduler may run. With ``runs_on`` on no row, *jobs* itself: no registry
    is read. A value that is not a host id reads as unset (the contract); cron-config-lint refuses it."""
    if not named_rows_only and not any(job.get("runs_on") for job in jobs):
        return jobs
    from fabric.contracts import read_switch

    owners = [read_switch("runs_on", job) for job in jobs]
    if not any(owners):
        return [] if named_rows_only else jobs
    hosts = _registry(HOSTS_REL, "hosts")
    here = this_host(hosts)
    coordinator = coordinator_host(hosts) if COORDINATOR in owners else None
    if COORDINATOR in owners and coordinator is None:
        _warn_once("cron runs_on: rows say `coordinator` and no computer holds that role, so they do not run")

    def mine(owner: Optional[str]) -> bool:
        if owner is None:
            return not named_rows_only
        return here == (coordinator if owner == COORDINATOR else owner)

    return [job for job, owner in zip(jobs, owners) if mine(owner)]
