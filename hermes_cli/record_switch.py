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

``actors`` differs: every comment is stamped, in every mode and while no switch can be read (``kanban_actors``); its
switch only tells the readers whether to use the stamps.
``prs``, ``reviews`` and ``decisions`` (:data:`MANDATORY`) are written on every board, whatever their switch says, in the
transaction of the board write: for them the switch chooses only what the readers use (:func:`write_mode`).
``records.mandatory_writes: 'shadow'`` is the break-glass for a row that cannot be written: until it is taken out, the
rows of all three are written after the commit and a failure is only logged. Any other value, no key and a config that
cannot be read mean mandatory.

Read from the board owner's ``config.yaml`` (``kanban_home()``) only, as written: a board is shared by every profile,
so two profiles must never write one board under different modes. A record in ``PROFILE_NAMES`` is not on a board: it
belongs to one profile and follows that profile's own ``config.yaml`` (:func:`profile_mode`).

An absent, unreadable or unknown value is ``off``. A YAML boolean is not a mode: write ``'on'`` quoted, because YAML
1.1 reads a bare ``on``, ``yes`` and ``true`` as the same value. No restart needed: a board switch follows a
changed file within ``RECHECK_S``, or at once by ``mode(name, fresh=True)``; a profile's switch follows at once, except
``executions``: ``agent/delegation_context.py`` asks once per process and profile.
"""
from __future__ import annotations

import json
import logging
import os
import time
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Literal, Mapping

Mode = Literal["off", "shadow", "on"]
MODES: tuple[Mode, ...] = ("off", "shadow", "on")

# Only ``prs``, ``reviews`` and D3's have a writer yet: the slice that writes a record
# reads its switch at the write, and adds the default row in config_defaults.py. A slice with a new record adds its
# name here.
NAMES = ("prs", "reviews", "holds", "decisions", "changes", "close", "links",   # D1
         "waits", "attrs", "placement", "actors", "landing",                                 # D2
         "run_workers", "workspaces", "conversations", "conversation_address", "card_homes", "owed_wakes", "board_refs")            # D3
PROFILE_NAMES = ("delegation_units",   # D3, tools/delegation_store/units.py
                 "executions",         # D3, agent/delegation_context.py
                 "message_origin",     # A1, session readers
                 "turn_facts",         # G1, gateway/session_results.py
                 "cron_occurrences")   # A1, cron/jobs.py: the profile that owns the cron store

# D2 Z1 deleted the readers these switches turned back to, so their rows are the only record. A value in the config
# changes nothing; anything but ``on`` is logged. Undo: revert that change and deploy; the rows stay.
RETIRED = ("waits", "attrs", "placement")

_BOARD_NAMES = frozenset(NAMES)
MANDATORY = frozenset({"prs", "reviews", "decisions"})   # their writers have no switch of their own
BREAK_GLASS = "mandatory_writes"

_log = logging.getLogger(__name__)
_OFF: Mapping[str, Mode] = {**{name: "on" if name in RETIRED else "off" for name in NAMES + PROFILE_NAMES},
                            BREAK_GLASS: "on"}
# One ``stat`` of a config answers every read of it for this long. A stat is 2 to 5 us, so 0.1 s keeps it under 0.01 %
# of a caller's time, and under 1 % where the file system takes 1 ms for one.
RECHECK_S = 0.1
# path -> when it was last checked, the file's signature then (None: no file), and its switches
_CACHE: dict[str, tuple[float, Any, Mapping[str, Mode]]] = {}
_WARNED: dict[str, Any] = {}   # path -> signature of the unreadable file already logged

# What ``kanban_home()`` reads, with ``kanban_db._KANBAN_ISOLATION_ENV_VARS``: the same values give the same home.
_HOME_ENV = ("HERMES_HOME", "HERMES_KANBAN_HOME", "HERMES_KANBAN_SANDBOX", "HERMES_DATA_DIR_SUFFIX",
             *(("USERPROFILE", "LOCALAPPDATA", "HOMEDRIVE", "HOMEPATH") if os.name == "nt" else ("HOME",)))
# Those names as ``os.environ`` stores them, their values, and the board owner's config.yaml under those values
_BOARD_CONFIG: tuple[tuple, tuple, str] | None = None


def _board_config() -> str:
    """``kanban_home() / "config.yaml"``, resolved again (0.2 ms) only when one of its variables changed."""
    global _BOARD_CONFIG
    # The stored values, undecoded: eight ``os.environ.get`` calls cost more than the rest of a read.
    stored = getattr(os.environ, "_data", None)
    known = _BOARD_CONFIG
    if known is not None and stored is not None and tuple(map(stored.get, known[0])) == known[1]:
        return known[2]
    from hermes_cli import kanban_db as kb

    names = values = ()
    if stored is not None:
        names = tuple(map(os.environ.encodekey, (*_HOME_ENV, *kb._KANBAN_ISOLATION_ENV_VARS)))
        values = tuple(map(stored.get, names))
    path = str(kb.kanban_home() / "config.yaml")
    if names and not any(c in os.environ.get("HERMES_HOME", "") for c in "$%"):   # these may name any variable
        _BOARD_CONFIG = (names, values, path)
    return path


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
                _log.warning("records.%s: %r ignored; the switch is retired and always on", name, value)
        elif name == BREAK_GLASS and value not in ("on", "shadow"):
            _log.warning("records.%s: %r is neither 'on' nor 'shadow'; ignored (the rows stay mandatory)", name, value)
        elif name in out and value in MODES:
            out[name] = value
        elif name in out and value is True:
            _log.warning("records.%s: a YAML boolean is not a mode; write 'on' in quotes (reads off)", name)
        else:
            _log.warning("records.%s: %r is not a known switch and value; ignored (reads off)", name, value)
    return out


def _read(path: str, read_config: Callable[[Path], Any], *, fresh: bool = False) -> Mapping[str, Mode]:
    now = time.monotonic()   # before the stat: an edit after the stat is seen within RECHECK_S of it
    cached = _CACHE.get(path)
    if cached is not None and not fresh and now - cached[0] < RECHECK_S:
        return cached[2]
    from utils import file_signature
    from hermes_cli.config_backend import ConfigBackendUnavailable

    try:
        sig = file_signature(os.stat(path))
    except FileNotFoundError:
        _CACHE[path] = (now, None, _OFF)
        return _OFF
    except OSError:
        return _OFF
    if cached is not None and cached[1] == sig:
        _CACHE[path] = (now, sig, cached[2])
        return cached[2]
    try:
        out = _parse(read_config(Path(path)).get("records"))
    except (Exception, ConfigBackendUnavailable) as exc:  # health: allow BLE001 -- off is the safe mode; logged below. The backend's outage is a SystemExit
        # Not cached: a transient failure must not keep a writer off (Prism b487ee6273cb).
        _CACHE.pop(path, None)
        if _WARNED.get(path) != sig:
            _WARNED[path] = sig
            _log.warning("records unreadable in %s (%s); every record switch reads off", path, type(exc).__name__)
        return _OFF
    _CACHE[path] = (now, sig, out)
    return out


def modes() -> Mapping[str, Mode]:
    """Every board switch, from one state of the board owner's config."""
    found = _read(_board_config(), _board_owner_config)
    return {name: found[name] for name in NAMES}


def mode(name: str, *, home: Path | None = None, fresh: bool = False) -> Mode:
    """The switch of a board record. ``fresh`` looks at the file now, for a caller that cannot use an answer up to
    ``RECHECK_S`` old."""
    if name not in _BOARD_NAMES:
        raise KeyError(f"unknown record switch {name!r}")
    path = _board_config() if home is None else os.path.join(home, "config.yaml")
    return _read(path, _board_owner_config, fresh=fresh)[name]


def write_mode(name: str) -> Mode:
    """What the writer of a board record does. :func:`mode` is for its readers."""
    return _read(_board_config(), _board_owner_config)[BREAK_GLASS] if name in MANDATORY else mode(name)


def profile_mode(name: str, home: Path) -> Mode:
    """The switch of a per-profile record, from the ``config.yaml`` of the profile whose record it is: one ``stat`` a
    call, so an edit is seen at once."""
    if name not in PROFILE_NAMES:
        raise KeyError(f"unknown profile record switch {name!r}")
    return _read(os.path.join(home, "config.yaml"), _profile_config, fresh=True)[name]


def active_mode(name: str, home: Path | None = None) -> Mode:
    """:func:`profile_mode` of the active profile (or the one at *home*), as this process may read its config: a
    managed worker keeps the config it was started with, and ``--ignore-user-config`` reads none."""
    from agent import safe_worker_policy
    from hermes_cli.config_backend import user_config_ignored
    from hermes_constants import get_hermes_home

    policy = safe_worker_policy._policy   # not worker_config_snapshot(): it raises in a forked child
    if policy is not None:
        return _frozen(policy.config_json)[name]
    return "off" if user_config_ignored() else profile_mode(name, home or get_hermes_home())


@lru_cache(maxsize=1)
def _frozen(config_json: str) -> Mapping[str, Mode]:
    return _parse(json.loads(config_json).get("records"))


def _board_owner_config(path: Path) -> Any:
    from hermes_cli import kanban_db as kb

    return kb._board_home_config_raw(path)


def _profile_config(path: Path) -> Any:
    from hermes_cli.config import read_user_config_raw   # slow to import: only when there is a changed file to parse

    return read_user_config_raw(path)
