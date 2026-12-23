"""``records.<name>``: the one switch family of the typed card records (ontology D1, D2, D3).

======== ==================== =============================================
value    kernel writes rows   readers use
======== ==================== =============================================
off      no                   the old path (shipped default)
shadow   yes                  the old path, and compare
on       yes                  the rows
======== ==================== =============================================

Each name has ONE owner, and only that file is read, as written:

* :data:`NAMES` (board records) from the board owner's ``config.yaml`` (``kanban_home()``): a board is shared by every
  profile, so two profiles must never write one board under different modes.
* :data:`PROFILE_NAMES` (agent-core records, ontology A1) from the ACTIVE profile's ``config.yaml``, resolved per call.

An absent, unreadable or unknown value is ``off``. Re-read when the file changes: no restart needed.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Literal, Mapping

Mode = Literal["off", "shadow", "on"]
MODES: tuple[Mode, ...] = ("off", "shadow", "on")

NAMES = (
    # D1
    "prs", "reviews", "holds", "decisions", "changes", "close", "links",
    # D2 (placement: the dispatcher reads task_attrs instead of the card body)
    "waits", "attrs", "placement", "actors", "landing",
    # D3
    "run_workers", "run_claims", "workspaces", "conversations", "card_homes", "owed_wakes",
    "delegation_units", "executions", "board_refs",
)
PROFILE_NAMES = ("lane_facts", "message_origin", "cron_outcome", "cron_occurrences")   # A1

_log = logging.getLogger(__name__)
_OFF: Mapping[str, Mode] = {name: "off" for name in (*NAMES, *PROFILE_NAMES)}
_CACHE: dict[str, tuple[Any, Mapping[str, Mode]]] = {}


def _parse(section: Any) -> Mapping[str, Mode]:
    if section is None:
        return _OFF
    if not isinstance(section, dict):
        _log.warning("records is not a mapping; every record switch reads off")
        return _OFF
    out = dict(_OFF)
    for name, value in section.items():
        if isinstance(value, bool):   # YAML 1.1 reads a bare on / off as a boolean
            value = "on" if value else "off"
        if name in out and value in MODES:
            out[name] = value
        else:
            _log.warning("records.%s: %r is not a known switch and value; ignored (reads off)", name, value)
    return out


def _read(path: Path) -> Mapping[str, Mode]:
    from utils import file_signature
    from hermes_cli import kanban_db as kb

    try:
        sig = file_signature(os.stat(path))
    except OSError:
        return _OFF
    cached = _CACHE.get(str(path))
    if cached is not None and cached[0] == sig:
        return cached[1]
    try:
        out = _parse(kb._board_home_config_raw(path).get("records"))
    except Exception as exc:
        _log.warning("records unreadable in %s (%s); every record switch reads off", path, type(exc).__name__)
        out = _OFF
    _CACHE[str(path)] = (sig, out)
    return out


def modes() -> Mapping[str, Mode]:
    """The board records' switches, from one ``stat`` of the board owner's config."""
    from hermes_cli import kanban_db as kb

    found = _read(kb.kanban_home() / "config.yaml")
    return {name: found[name] for name in NAMES}


def mode(name: str) -> Mode:
    if name in PROFILE_NAMES:
        from hermes_cli.config import get_config_path

        return _read(get_config_path())[name]
    if name not in NAMES:
        raise KeyError(f"unknown record switch {name!r}")
    return modes()[name]
