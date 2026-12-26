"""One record per Claude lane: family, face, host, seat, pool, billing, capabilities.

Writer: the pin factory in hermes-home calls :func:`register` for every pool and pin it mints. Until
it has, :func:`lane_of` reads the name with the grammar of ``lane-names.json`` through the reader in
``agent.relay_lanes``. Design: docs/ontology/a1-providers-messages-cron.md, section 7.
"""

from __future__ import annotations

import logging
import re
import threading
from dataclasses import dataclass, replace
from typing import Any, Literal, Mapping, Optional

from agent.relay_lanes import _lane_table, grammar_pattern, unalias

logger = logging.getLogger(__name__)

CAPABILITIES = ("session_affinity", "lane_header", "error_class_v2", "seat_attribution",
                "eligibility", "anthropic_body_cap")

Host = Literal["box", "local"]


@dataclass(frozen=True)
class LaneFacts:
    name: str                                  # canonical lane name
    family: str                                # "a" | "b" | "c" | "d" | "e"
    face: Literal["pool", "pin"]
    host: Host
    mode: Optional[str]                        # the table's word ("tui"); None = the family's default
    harness: str                               # "slim" | "full"
    seat: Optional[str]                        # usage-registry key; None for a pool
    pool: Optional[str]                        # the table's pool a pin belongs to; None for a pool
    billing: Literal["subscription", "api"]
    capabilities: frozenset[str]


@dataclass(frozen=True)
class _Family:
    modes: Mapping[str, Optional[str]]         # mode letter as written -> canonical letter (None = bare)
    harness: str                               # default harness letter
    billing: Literal["subscription", "api"]


@dataclass(frozen=True)
class _Shape:
    """What a lane name says, apart from its seat."""
    family: str
    mode: Optional[str]
    host: str
    harness: Optional[str]                     # None = the family's default


@dataclass(frozen=True)
class _Pool:
    name: str
    capabilities: frozenset[str]


@dataclass(frozen=True)
class _Grammar:
    """``lane-names.json``, checked once so that reading a name cannot raise."""
    table: dict[str, Any]
    prefix: str
    pattern: re.Pattern[str]
    families: Mapping[str, _Family]
    modes: Mapping[str, str]
    harnesses: Mapping[str, str]
    pin_faces: frozenset[str]
    pools: Mapping[_Shape, _Pool]

    def shape(self, m: re.Match[str]) -> Optional[_Shape]:
        family = self.families[m["family"]]
        if m["mode"] and m["mode"] not in family.modes:
            return None                        # claude-atpx-3: family a has no modes
        return _Shape(m["family"], family.modes[m["mode"]] if m["mode"] else None, m["host"],
                      None if m["harness"] == family.harness else m["harness"])


_HOSTS: dict[str, Host] = {"p": "box", "l": "local"}
# A seat number, or the letter name a usage-registry row gives its seat (claude-alx-s).
_TAIL = r"(?:-(?:(?P<n>0|[1-9][0-9]*)|(?P<word>[a-z]+)))?"
_MALFORMED = (AttributeError, KeyError, TypeError, ValueError, re.error)

_lock = threading.Lock()
_published: dict[str, LaneFacts] = {}
_published_aliases: dict[str, str] = {}
_generation = 0
_grammar: Optional[_Grammar] = None            # the last good one
_table_read: Optional[dict[str, Any]] = None   # the table last compiled, good or bad
_seats: Optional[dict[str, str]] = None        # letter seat name -> registry key, the last good map
_seats_stamp: Optional[tuple[str, int]] = None
_warned: set[str] = set()


def _warn_once(what: str, why: str) -> None:
    """One line per outage: a good read of the same source clears it."""
    if what not in _warned:
        _warned.add(what)
        logger.warning("lane facts: %s unreadable (%s); the last good copy answers, if there is one",
                       what, why)


def _family(row: Mapping[str, Any], table: Mapping[str, Any]) -> _Family:
    retired = row.get("mode_aliases") or {}
    modes = {}
    for letter in row.get("modes") or ():
        canonical = retired.get(letter, letter)
        modes[letter] = None if canonical == row.get("default_mode") else canonical
    return _Family(modes, row.get("default_harness") or table["default_harness"],
                   "api" if row.get("kind") == "api" else "subscription")


def _row_capabilities(row: Mapping[str, Any]) -> frozenset[str]:
    listed = row.get("capabilities")
    # A name this runtime does not know comes from a newer table and has no reader here.
    return frozenset(listed).intersection(CAPABILITIES) if isinstance(listed, list) else frozenset()


def _compile(table: dict[str, Any]) -> _Grammar:
    """Raises one of ``_MALFORMED`` for a table that cannot answer every name it admits."""
    if set(table["hosts"]) - set(_HOSTS):
        raise ValueError(f"unknown host letter in {sorted(table['hosts'])}")
    unalias(table, "", floor=True)             # walks every alias row
    grammar = _Grammar(
        table=table, prefix=table["prefix"],
        pattern=re.compile(grammar_pattern(table) + _TAIL),
        families={letter: _family(row, table) for letter, row in table["families"].items()},
        modes={letter: row["value"] for letter, row in table["modes"].items()},
        harnesses={letter: row["value"] for letter, row in table["harnesses"].items()},
        pin_faces=frozenset(k for k, row in table["faces"].items() if row.get("takes_n")),
        pools={})
    for letter, family in grammar.families.items():
        if family.harness not in grammar.harnesses or not {
                m for m in family.modes.values() if m} <= set(grammar.modes):
            raise ValueError(f"family {letter} names an unknown mode or harness letter")
    pools: dict[_Shape, _Pool] = {}
    for row in table.get("pools") or ():
        m = grammar.pattern.fullmatch(row["name"])
        shape = grammar.shape(m) if m else None
        if m is None or shape is None or m["face"] in grammar.pin_faces:
            raise ValueError(f"{row['name']!r} is not a pooled lane name")
        pools[shape] = _Pool(row["name"], _row_capabilities(row))
    return replace(grammar, pools=pools)


def _current_grammar() -> Optional[_Grammar]:
    global _generation, _grammar, _table_read
    table = _lane_table()
    with _lock:
        if table is None:
            _table_read = None
            _warn_once("lane-names.json", "missing or not a JSON object")
        elif table != _table_read:             # by value: two profile homes read one file by two paths
            _table_read = table
            try:
                fresh = _compile(table)
            except _MALFORMED as exc:
                _warn_once("lane-names.json", f"malformed: {exc!r}")
            else:
                _generation += fresh != _grammar
                _grammar = fresh
                _warned.discard("lane-names.json")
        return _grammar


def _current_seats() -> dict[str, str]:
    """``{"s": "sub-vps-26"}``: the usage registry's letter seat names. Two seats with one name name none."""
    global _generation, _seats, _seats_stamp
    from hermes_cli.kanban_provider_health import _usage_registry_path
    from hermes_cli.model_policy import _usage_registry_subs

    path = _usage_registry_path()
    try:
        stamp = (str(path), path.stat().st_mtime_ns)
    except OSError as exc:
        _warn_once("usage registry", repr(exc))
        return _seats or {}
    with _lock:
        if stamp != _seats_stamp:
            subs = _usage_registry_subs()
            if subs is None:
                _warn_once("usage registry", "not a JSON object with subs[]")
                return _seats or {}
            named = [(r["seat_name"], str(r.get("key"))) for r in subs
                     if isinstance(r, dict) and isinstance(r.get("seat_name"), str)]
            words = [word for word, _ in named]
            seats = {word: key for word, key in named if words.count(word) == 1}
            _generation += seats != _seats
            _seats, _seats_stamp = seats, stamp
        _warned.discard("usage registry")
        return _seats or {}


def _seat_of(m: re.Match[str]) -> Optional[str]:
    if m["n"]:
        return "local" if m["n"] == "0" else f"sub-vps-{m['n']}"
    return _current_seats().get(m["word"]) if m["word"] else None


def _parse(grammar: _Grammar, name: str) -> Optional[LaneFacts]:
    m = grammar.pattern.fullmatch(unalias(grammar.table, name, floor=True))
    shape = grammar.shape(m) if m else None
    if m is None or shape is None:
        return None
    pinned, seat = m["face"] in grammar.pin_faces, _seat_of(m)
    # A pin names a known seat; a pool names none (claude-apr-2 is no lane).
    if pinned != (seat is not None) or (not pinned and (m["n"] or m["word"])):
        return None
    family = grammar.families[shape.family]
    pool = grammar.pools.get(shape)
    base = f"{grammar.prefix}{shape.family}{shape.mode or ''}{shape.host}{m['face']}{shape.harness or ''}"
    number = "" if seat is None else "-0" if seat == "local" else "-" + seat.removeprefix("sub-vps-")
    return LaneFacts(
        name=base + number, family=shape.family, face="pin" if pinned else "pool",
        host=_HOSTS[shape.host], mode=grammar.modes[shape.mode] if shape.mode else None,
        harness=grammar.harnesses[shape.harness or family.harness], seat=seat,
        pool=pool.name if pool and pinned else None, billing=family.billing,
        capabilities=pool.capabilities if pool else frozenset())


def register(facts: LaneFacts, aliases: tuple[str, ...] = ()) -> None:
    """Publish ``facts`` under its name and ``aliases``; the same name again replaces both."""
    global _generation
    with _lock:
        kept = {a: name for a, name in _published_aliases.items() if name != facts.name}
        new_aliases = {**kept, **{a.strip().lower(): facts.name for a in aliases}}
        if _published.get(facts.name) == facts and new_aliases == _published_aliases:
            return
        _published[facts.name] = facts
        _published_aliases.clear()
        _published_aliases.update(new_aliases)
        _generation += 1


def _published_facts(name: str) -> Optional[LaneFacts]:
    with _lock:
        return _published.get(name) or _published.get(_published_aliases.get(name, ""))


def lane_of(provider: Optional[str]) -> Optional[LaneFacts]:
    """The lane ``provider`` names, or None when it names none."""
    name = str(provider or "").strip().lower()
    if not name:
        return None
    published = _published_facts(name)
    if published is not None:
        return published
    grammar = _current_grammar()
    parsed = _parse(grammar, name) if grammar else None
    return (_published_facts(parsed.name) or parsed) if parsed else None


def generation() -> int:
    """Changes whenever an answer of :func:`lane_of` may have changed. For caches."""
    _current_grammar()
    _current_seats()
    with _lock:
        return _generation
