"""``records.<name>``: the one switch family of the typed card records (ontology D1, D2, D3).
For ``conversations`` the writer is the gateway and *shadow* and *on* are the same to it. A ``card_homes`` row that
fails never fails the board write, in *on* either.

======== ==================== =============================================
value    kernel writes rows   readers use
======== ==================== =============================================
off      no                   the old path (shipped default)
shadow   yes                  the old path, and compare
on       yes                  the rows
======== ==================== =============================================

Read from the board owner's ``config.yaml`` (``kanban_home()``) only, as written: a board is shared by every profile,
so two profiles must never write one board under different modes. A record in ``PROFILE_NAMES`` is not on a board: it
belongs to one profile and follows that profile's own ``config.yaml`` (:func:`profile_mode`).

An absent, unreadable or unknown value is ``off``. A YAML boolean is not a mode: write ``'on'`` quoted, because YAML
1.1 reads a bare ``on``, ``yes`` and ``true`` as the same value. Re-read when the file changes: no restart needed,
except ``executions``: ``agent/delegation_context.py`` asks once per process and profile.
"""
from __future__ import annotations

import json
import logging
import os
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Literal, Mapping

Mode = Literal["off", "shadow", "on"]
MODES: tuple[Mode, ...] = ("off", "shadow", "on")

# Only ``prs``, ``reviews`` and D3's have a writer yet: the slice that writes a record
# reads its switch at the write, and adds the default row in config_defaults.py. A slice with a new record adds its
# name here.
NAMES = ("prs", "reviews", "holds", "decisions", "changes", "close", "links",   # D1
         "waits", "attrs", "actors", "landing",                                 # D2
         "run_workers", "workspaces", "conversations", "card_homes", "owed_wakes")            # D3
PROFILE_NAMES = ("executions",         # D3, agent/delegation_context.py
                 "turn_facts",         # G1, gateway/session_results.py
                 "cron_occurrences")   # A1, cron/jobs.py: the profile that owns the cron store
# Switches that are gone: the record is always on. A config.yaml may still name one.
RETIRED = frozenset({"delegation_units"})   # D3-20, tools/delegation_store/units.py

_log = logging.getLogger(__name__)
_OFF: Mapping[str, Mode] = {name: "off" for name in NAMES + PROFILE_NAMES}
_CACHE: dict[str, tuple[Any, Mapping[str, Mode]]] = {}
_WARNED: dict[str, Any] = {}   # path -> signature of the unreadable file already logged


def _parse(section: Any) -> Mapping[str, Mode]:
    if section is None:
        return _OFF
    if not isinstance(section, dict):
        _log.warning("records is not a mapping; every record switch reads off")
        return _OFF
    out = dict(_OFF)
    for name, value in section.items():
        if value is False:   # a bare off
            value = "off"
        if name in RETIRED:
            if value != "on":
                _log.warning("records.%s: %r has no effect: the switch is gone and the rows are the only store", name, value)
        elif name in out and value in MODES:
            out[name] = value
        elif name in out and value is True:
            _log.warning("records.%s: a YAML boolean is not a mode; write 'on' in quotes (reads off)", name)
        else:
            _log.warning("records.%s: %r is not a known switch and value; ignored (reads off)", name, value)
    return out


def _read(path: Path, read_config: Callable[[Path], Any]) -> Mapping[str, Mode]:
    from utils import file_signature
    from hermes_cli.config_backend import ConfigBackendUnavailable

    try:
        sig = file_signature(os.stat(path))
    except OSError:
        return _OFF
    cached = _CACHE.get(str(path))
    if cached is not None and cached[0] == sig:
        return cached[1]
    try:
        out = _parse(read_config(path).get("records"))
    except (Exception, ConfigBackendUnavailable) as exc:  # health: allow BLE001 -- off is the safe mode; logged below. The backend's outage is a SystemExit
        # Not cached: a transient failure must not keep a writer off (Prism b487ee6273cb).
        if _WARNED.get(str(path)) != sig:
            _WARNED[str(path)] = sig
            _log.warning("records unreadable in %s (%s); every record switch reads off", path, type(exc).__name__)
        return _OFF
    _CACHE[str(path)] = (sig, out)
    return out


def modes() -> Mapping[str, Mode]:
    """Every board switch, from one ``stat`` of the board owner's config."""
    from hermes_cli import kanban_db as kb

    found = _read(kb.kanban_home() / "config.yaml", kb._board_home_config_raw)
    return {name: found[name] for name in NAMES}


def mode(name: str) -> Mode:
    if name not in NAMES:
        raise KeyError(f"unknown record switch {name!r}")
    return modes()[name]


def profile_mode(name: str, home: Path) -> Mode:
    """The switch of a per-profile record, from the ``config.yaml`` of the profile whose record it is."""
    if name not in PROFILE_NAMES:
        raise KeyError(f"unknown profile record switch {name!r}")
    return _read(home / "config.yaml", _profile_config)[name]


def active_mode(name: str) -> Mode:
    """:func:`profile_mode` of the active profile, as this process may read its config: a managed worker keeps the
    config it was started with, and ``--ignore-user-config`` reads none."""
    from agent import safe_worker_policy
    from hermes_cli.config_backend import user_config_ignored
    from hermes_constants import get_hermes_home

    policy = safe_worker_policy._policy   # not worker_config_snapshot(): it raises in a forked child
    if policy is not None:
        return _frozen(policy.config_json)[name]
    return "off" if user_config_ignored() else profile_mode(name, get_hermes_home())


@lru_cache(maxsize=1)
def _frozen(config_json: str) -> Mapping[str, Mode]:
    return _parse(json.loads(config_json).get("records"))


def _profile_config(path: Path) -> Any:
    from hermes_cli.config import read_user_config_raw   # slow to import: only when there is a changed file to parse

    return read_user_config_raw(path)
