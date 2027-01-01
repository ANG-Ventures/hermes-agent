"""One record per Claude lane: family, face, host, seat, pool, billing, capabilities.

Writer: the pin factory in hermes-home calls :func:`register` for every pool and pin it mints. Until
it has, :func:`lane_of` reads the name with the grammar of ``lane-names.json`` through the reader in
``agent.relay_lanes``. One process serves several profile homes, each with its own plugins and table, so
records and the last good table are kept per home, as ``providers`` keeps its own. Design: docs/ontology/a1-providers-messages-cron.md, section 7.
"""

from __future__ import annotations

import logging
import re
import threading
from dataclasses import dataclass, field, replace
from typing import Any, Literal, Mapping, NamedTuple, Optional
from urllib.parse import urlsplit

from agent.relay_lanes import _LANE_RE, _lane_table, box_pin, grammar_pattern, unalias
from hermes_constants import hermes_home_key

logger = logging.getLogger(__name__)

CAPABILITIES = ("session_affinity", "lane_header", "error_class_v2", "seat_attribution",
                "seat_receipt", "eligibility", "anthropic_body_cap", "conversation_envelope")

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
    name: str                                  # as its row spells it
    lane: str                                  # as lane_of spells it: claude-bapr for a row named claude-baprs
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

    def spell(self, shape: _Shape, face: str) -> str:
        return f"{self.prefix}{shape.family}{shape.mode or ''}{shape.host}{face}{shape.harness or ''}"


_HOSTS: dict[str, Host] = {"p": "box", "l": "local"}
# A seat number, or the letter name a usage-registry row gives its seat (claude-alx-s).
_TAIL = r"(?:-(?:(?P<n>0|[1-9][0-9]*)|(?P<word>[a-z]+)))?"
_TEXT_FIELDS = ("transport", "mode", "aux", "env_url_var", "env_key_var", "env_key_fallback", "live_when")
_MALFORMED = (AttributeError, KeyError, OverflowError, TypeError, ValueError, re.error)


_WORDS_KEPT = 512                              # names one home remembers an answer for; a full memory starts over


class _Reading(NamedTuple):
    """What one home answers from until its table or its published facts change. Never edited, except that
    ``words`` fills."""
    grammar: Optional[_Grammar]                # the last good one
    rows: Optional[Mapping[str, frozenset[str]]]  # each pool's words; None: the table on disk now is not to be trusted
    words: dict[str, Optional[frozenset[str]]]  # what :func:`_words_in` answered, by name


@dataclass
class _Home:
    """What one profile home has published and last read."""
    key: str
    generation: int
    published: dict[str, LaneFacts] = field(default_factory=dict)
    aliases: dict[str, str] = field(default_factory=dict)
    table_read: Optional[dict[str, Any]] = None  # the table ``reading`` was made from, good or bad
    reading: _Reading = field(default_factory=lambda: _Reading(None, None, {}))
    seats: Optional[dict[str, str]] = None     # the seat names ``generation`` last counted
    ever_pools: set[str] = field(default_factory=set)  # every pool published or read from a good table, in both spellings; only grows


_lock = threading.Lock()
_homes: dict[str, _Home] = {}
_generation = 0                                # the last number given out, to any home
# The usage registry is one file for every home.
_seats: Optional[dict[str, str]] = None        # letter seat name -> registry key, the last good map
_seats_stamp: Optional[tuple[str, int]] = None
_warned: set[str] = set()


def _next_generation() -> int:
    global _generation
    _generation += 1
    return _generation


def _bound_home() -> _Home:
    key = hermes_home_key()
    home = _homes.get(key)
    if home is None:
        with _lock:
            home = _homes.get(key) or _homes.setdefault(key, _Home(key, _next_generation()))
    return home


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
    """The row's list. Raises ValueError for a row with a field of the wrong kind, or with no list at all
    (a table older than capabilities): what such a table would grant is a guess."""
    name, listed = row["name"], row.get("capabilities")
    if not isinstance(listed, list) or not all(isinstance(word, str) for word in listed):
        raise ValueError(f"{name}: capabilities is not a list of words")
    relay, path = row.get("relay"), row.get("path")
    if not isinstance(relay, str) or not isinstance(path, str) or not path.startswith("/"):
        raise ValueError(f"{name}: relay or path is malformed")
    url = urlsplit(relay)
    if url.scheme not in ("http", "https") or not url.hostname or url.port == 0:   # .port raises for a bad one
        raise ValueError(f"{name}: relay is no URL")
    for key in _TEXT_FIELDS:
        if not isinstance(row.get(key), (str, type(None))):
            raise ValueError(f"{name}: {key} is not text")
    # A word this runtime does not know comes from a newer table and has no reader here.
    return frozenset(listed).intersection(CAPABILITIES)


def _compile(table: dict[str, Any]) -> _Grammar:
    """Raises one of ``_MALFORMED`` for a table that cannot answer every name it admits."""
    if set(table["hosts"]) - set(_HOSTS):
        raise ValueError(f"unknown host letter in {sorted(table['hosts'])}")
    unalias(table, "", floor=True)             # walks every alias row, but reads no min_n
    for row in table.get("alias_templates") or ():
        int(row.get("min_n") or 0)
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
        # The usage-registry field that carries a lane's address. claude-cpr has none: no seat can serve it.
        if not {f"{shape.family}.{shape.host}", f"{shape.family}.{shape.mode}.{shape.host}"} & set(table["url_fields"]):
            raise ValueError(f"{row['name']!r} is a lane the usage registry has no field for")
        if shape in pools:
            raise ValueError(f"{row['name']!r} and {pools[shape].name!r} are one lane")
        pools[shape] = _Pool(row["name"], grammar.spell(shape, m["face"]), _row_capabilities(row))
    return replace(grammar, pools=pools)


def _read(home: _Home) -> _Reading:
    """``home``'s answers for the table on disk now: one stat, and a compile only when the table changed."""
    table = _lane_table()
    if table is not None and table is home.table_read:
        return home.reading
    what = f"lane-names.json of {home.key}"
    with _lock:
        if table is None:
            home.reading = home.reading._replace(rows=None)
            _warn_once(what, "missing or not a JSON object")
        elif table != home.table_read:
            try:
                fresh = _compile(table)
            except _MALFORMED as exc:
                home.reading = home.reading._replace(rows=None)
                _warn_once(what, f"malformed: {exc!r}")
            else:
                if fresh != home.reading.grammar:
                    home.generation = _next_generation()
                _warned.discard(what)
                home.reading = _Reading(fresh, {p.name: p.capabilities for p in fresh.pools.values()}, {})
                home.ever_pools.update(name for pool in fresh.pools.values() for name in (pool.name, pool.lane))
        home.table_read = table                # last: whoever sees it without the lock finds its reading there
        return home.reading


def _current_seats() -> dict[str, str]:
    """``{"s": "sub-vps-26"}``: the usage registry's letter seat names. Two seats with one name name none."""
    global _seats, _seats_stamp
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
            named = [(r["seat_name"], r["key"]) for r in subs if isinstance(r, dict)
                     and isinstance(r.get("seat_name"), str) and r.get("key") and isinstance(r["key"], str)]
            words = [word for word, _ in named]
            _seats, _seats_stamp = {word: key for word, key in named if words.count(word) == 1}, stamp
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
    number = "" if seat is None else "-0" if seat == "local" else "-" + seat.removeprefix("sub-vps-")
    return LaneFacts(
        name=grammar.spell(shape, m["face"]) + number, family=shape.family, face="pin" if pinned else "pool",
        host=_HOSTS[shape.host], mode=grammar.modes[shape.mode] if shape.mode else None,
        harness=grammar.harnesses[shape.harness or family.harness], seat=seat,
        pool=pool.name if pool and pinned else None, billing=family.billing,
        capabilities=pool.capabilities if pool else frozenset())


def register(facts: LaneFacts, aliases: tuple[str, ...] = ()) -> None:
    """Publish ``facts`` under its name and ``aliases`` for the bound home; the same name again replaces both."""
    if not facts.capabilities <= set(CAPABILITIES):
        facts = replace(facts, capabilities=facts.capabilities.intersection(CAPABILITIES))
    home = _bound_home()
    with _lock:
        if facts.face == "pool":
            home.ever_pools.add(facts.name)
        kept = {a: name for a, name in home.aliases.items() if name != facts.name}
        new_aliases = {**kept, **{a.strip().lower(): facts.name for a in aliases}}
        if home.published.get(facts.name) == facts and new_aliases == home.aliases:
            return
        home.published[facts.name] = facts
        home.aliases = new_aliases
        home.reading = home.reading._replace(words={})
        home.generation = _next_generation()


def _published_facts(home: _Home, name: str) -> Optional[LaneFacts]:
    with _lock:
        return home.published.get(name) or home.published.get(home.aliases.get(name, ""))


def _name(provider: Optional[str]) -> str:
    return str(provider or "").strip().lower()


def _lane_in(home: _Home, reading: _Reading, name: str) -> Optional[LaneFacts]:
    if not name:                               # before the aliases: none of them may name "no provider"
        return None
    published = _published_facts(home, name)
    if published is not None:
        return published
    parsed = _parse(reading.grammar, name) if reading.grammar else None
    return (_published_facts(home, parsed.name) or parsed) if parsed else None


def lane_of(provider: Optional[str]) -> Optional[LaneFacts]:
    """The lane ``provider`` names in the bound home, or None when it names none."""
    name = _name(provider)
    home = _bound_home()
    return _published_facts(home, name) or _lane_in(home, _read(home), name) if name else None


def lane_family(provider: Optional[str]) -> Optional[str]:
    """The family letter of ``provider``. The spelling answers where the record names no lane: a home with
    no readable lane-names.json, whose ``providers:`` can still serve one."""
    facts = lane_of(provider)
    if facts is not None:
        return facts.family
    spelled = _LANE_RE.fullmatch(str(provider or "").strip().lower())
    return spelled[1] if spelled else None


def table_is_trusted() -> bool:
    """Whether the bound home's lane-names.json, as it is on disk now, was accepted whole. :func:`lane_of`
    may still answer from an older copy when it was not; a reader that grants something asks here first."""
    return _read(_bound_home()).rows is not None


# What the runtime did for each pool before it read the table (ontology A1 L3, L4). These answer while there
# is no table to trust, so a bad or missing file changes nothing. A new pool belongs in the table, not here.
_A_POOL = frozenset({"eligibility", "seat_attribution", "seat_receipt", "session_affinity", "lane_header",
                     "error_class_v2"})
_TUI_POOL = frozenset({"seat_receipt", "lane_header", "error_class_v2"})
WITHOUT_A_TABLE: Mapping[str, frozenset[str]] = {
    "claude-apr": _A_POOL | {"anthropic_body_cap"}, "claude-alr": _A_POOL, "claude-alrs": _A_POOL,
    "claude-alrf": _A_POOL, "claude-dalrs": _A_POOL, "claude-dalrf": _A_POOL,
    "claude-bpr": _A_POOL - {"session_affinity", "lane_header"},
    "claude-btpr": _TUI_POOL, "claude-bpr-tui": _TUI_POOL,
    "claude-dtlr": _TUI_POOL, "claude-dtlrs": _TUI_POOL, "claude-dtlrf": _TUI_POOL,
}


def _pool_rows() -> Mapping[str, frozenset[str]]:
    """Every pool and its words, from the table on disk now, not from what was published: a grant ends when
    its table is replaced, refused or deleted, and an edited row counts from the next question."""
    rows = _read(_bound_home()).rows
    return WITHOUT_A_TABLE if rows is None else rows


def pools(capability: Optional[str] = None) -> frozenset[str]:
    """The pools whose row lists ``capability``; every pool without one."""
    return frozenset(name for name, words in _pool_rows().items() if capability is None or capability in words)


def ever_pools() -> frozenset[str]:
    """Every pool this process has known in the bound home, also after its row or its table is gone. For a
    restriction, which must outlive the row; a grant asks :func:`pools`."""
    home = _bound_home()
    _read(home)
    with _lock:
        return frozenset(home.ever_pools)


def _words_in(home: _Home, reading: _Reading, name: str) -> Optional[frozenset[str]]:
    if reading.rows is None:
        return WITHOUT_A_TABLE.get(name)
    try:
        return reading.words[name]
    except KeyError:                           # a pin has none, whatever seat its letter names today
        facts = _lane_in(home, reading, name)
        if len(reading.words) >= _WORDS_KEPT:
            reading.words.clear()
        words = reading.words[name] = reading.rows.get(facts.name) if facts and facts.face == "pool" else None
        return words


def pool_words(provider: Optional[str]) -> Optional[frozenset[str]]:
    """What the row of the pool ``provider`` lists. None when the name has no row of its own: a pin, a vendor,
    a pool nobody described. That is "unknown", never "cannot"."""
    home = _bound_home()
    return _words_in(home, _read(home), _name(provider))


def pool_capabilities(provider: Optional[str]) -> frozenset[str]:
    """What the pool ``provider`` may be granted; empty for a pin and for a name that is no pool."""
    return pool_words(provider) or frozenset()


def lane_capabilities(provider: Optional[str]) -> frozenset[str]:
    """As :func:`pool_capabilities`, but a pin answers with its pool's row. A name the record does not know
    (no table to trust, ``claude-apx-07``) is read as the box pin it spells."""
    home, name = _bound_home(), _name(provider)
    reading = _read(home)
    facts = _lane_in(home, reading, name) if reading.rows is not None else None
    if facts and facts.face == "pin":
        name = _name(facts.pool)
    elif facts is None and (pin := box_pin(name)):
        name = {"a": "claude-apr", "b": "claude-bpr"}.get(pin[0], name)
    return _words_in(home, reading, name) or frozenset()


def generation() -> int:
    """Changes whenever an answer of :func:`lane_of` may have changed. For caches: no two homes share a
    number, so one cache may serve them all."""
    home = _bound_home()
    _read(home)
    seats = _current_seats()
    with _lock:
        if seats != home.seats:
            home.seats, home.generation = seats, _next_generation()
        return home.generation
