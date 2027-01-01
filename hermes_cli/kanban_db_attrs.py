"""D2 card declarations. Only the eleven names below belong to this projection.

In particular, started_by may also have source=body. Never retire it here.

Before a reader decides on rows: code without this module leaves a card it creates with no rows and one it edits with
stale rows, and no reader can tell. Code with an older :func:`card_lines` reads examples as declarations. So every
gateway and CLI that writes the board must run this version of the module, and
``python -m hermes_cli.kanban_attr_backfill --check`` must say ``different=0`` on each board, again at the cutover.

A ``repo`` row from a body may be a word that is not ``owner/name`` (``none``, a bare name): :func:`is_repo` is False.
It means "names something we cannot resolve". It counts when a reader asks whether every repo of the card is in some
set, so the answer is no. It never matches a repo, and nothing clones it or shows it as one.
"""
from __future__ import annotations

import logging
import re
import sqlite3
import textwrap
import time
from dataclasses import dataclass, field, replace
from itertools import accumulate, pairwise
from typing import Callable, Iterable, NamedTuple, Optional

from hermes_cli import kanban_records as records, record_switch

_log = logging.getLogger(__name__)

NAMES = ("repo", "work_kind", "scope_path", "no_pr", "keep_alive", "publish_ok", "factory_fallback",
         "capability_gap", "requires", "host", "reach")
SOURCES = ("flag", "body", "inherited", "skill", "reroute", "operator", "backfill")
STRENGTHS = ("hard", "soft")
PLACEMENT = ("host", "requires", "reach")
PLACEMENT_DIFFS_PER_DAY = 4   # per card; a pair holds host lists that move with the pool
BY_HAND = "removed by hand"   # ``set_by`` of a closed row a person took out; a row the code closes carries no mark
STUDIO_NOTE = "auto: card names "   # kanban_studio_pin.prepare_body's reason: the word was generated, nobody wrote it


class ProsePaths(list):
    """The handback scope of a card that declares none: the repo-relative paths its prose names (t_9b1f298d).

    Only these can limit a handback. A name without a directory (``model.default``, ``agent.log``) or a path that is
    not repo-relative limits nothing. It is kept in ``also``: next to a path that does limit, its file stays allowed.
    """

    def __init__(self, tokens: Iterable[str]):
        tokens = sorted(tokens)
        super().__init__(t for t in tokens if "/" in t.strip("/") and t[0] not in "/~" and ".." not in t.split("/"))
        self.also = [t for t in tokens if t not in self]


@dataclass(frozen=True)
class Attr:
    name: str
    value: str
    strength: str
    source: str
    reason: Optional[str]
    set_by: Optional[str]
    set_at: int

    def __str__(self):
        soft = " (soft)" if self.strength == "soft" else ""
        why = f": {textwrap.shorten(self.reason, 160)}" if self.reason else ""
        return f"{self.name}={self.value}{soft}  [{self.source}]{why}"


@dataclass(frozen=True)
class Requirements:
    hard: tuple[str, ...]
    soft: tuple[str, ...]
    host: Optional[str]
    reach: tuple[str, ...]
    none_declared: bool
    host_from_body: bool = field(default=False, compare=False, repr=False)


class AttrRefused(ValueError):
    """Unknown name, source or strength, or an empty value. Nothing was written."""


_KINDS = {"code", "fix_round", "review", "measure", "operator", "host", "multi_repo", "research", "other"}
_NO_PR = re.compile(r"^[ \t]*no[- _]pr(?:[ \t]*:[ \t]*(.*?))?[ \t\r]*$", re.I | re.M)
_HOST = re.compile(r"[a-z0-9][a-z0-9._-]*")


def _reason(value):
    return value


_VALIDATORS = {
    "repo": re.compile(r"[a-z0-9_-][a-z0-9_.-]*/[a-z0-9_.-]+").fullmatch,
    "work_kind": _KINDS.__contains__,
    "scope_path": lambda v: not v.startswith(("/", "~")) and ".." not in v.split("/"),
    "no_pr": _reason, "keep_alive": _reason, "publish_ok": _reason,
    "factory_fallback": _reason, "capability_gap": _reason,
    "requires": re.compile(r"[a-z0-9][a-z0-9._-]*").fullmatch,
    "host": _HOST.fullmatch, "reach": _HOST.fullmatch,
}


def _check(name: str, value: str) -> str:
    if name not in NAMES or not isinstance(value, str):
        raise AttrRefused(f"invalid card attribute {name!r}")
    value = value.strip()
    if name in ("repo", "host", "reach", "requires", "work_kind"):
        value = value.lower()
    if name == "work_kind":
        value = value.replace("-", "_")
    if not value or len(value.splitlines()) != 1 or "\0" in value or not _VALIDATORS[name](value):
        raise AttrRefused(f"invalid value for {name}")
    return value


def is_repo(value: str) -> bool:
    return bool(_VALIDATORS["repo"](value))


class CardLine(NamedTuple):
    text: str
    top: bool         # it stands in no list item and is not indented like code
    bullet: bool      # a list item begins on it, and it is no heading
    example: bool     # from a heading inside a list item or quote to the end of that container; no scope entry unless ``top``
    underlined: int   # the level of the underlined heading at the top level it is part of (``===`` 1, ``---`` 2), or 0
    headings: int     # how many headings of the card begin on or above it, also those in a quote, whose lines are left out


def card_lines(body: Optional[str], *declarations: re.Pattern) -> list[CardLine]:
    """Each line of a card that can declare something: not one in a code block (fenced or indented), an HTML comment or
    a block quote. CommonMark says where a block ends, so nothing begun inside a container reaches past it. Empty if no
    line reads as one of ``declarations``. Raises when markdown-it is missing or fails: a caller must not take that for
    a card that declares nothing."""
    lines = (body or "").splitlines()
    if not any(rule.match(line) for line in lines for rule in declarations):
        return []
    from markdown_it import MarkdownIt   # slow to import, and few bodies get here

    indent = [len(text) - len(text.lstrip()) for text in (line.expandtabs(4) for line in lines)]
    markdown, tokens = MarkdownIt("commonmark"), []
    markdown.block.parse("\n".join(lines).replace("\0", " "), markdown, {}, tokens)
    hidden, nested, bullets, examples, underlined, containers = set(), set(), set(), set(), {}, []
    begins = [0] * len(lines)
    for token in tokens:
        if token.type == "heading_open":
            begins[token.map[0]] += 1
        if token.type in ("fence", "code_block") or token.type == "html_block" and token.content.lstrip().startswith("<!--"):
            hidden.update(range(*token.map))
        elif token.type == "blockquote_open":
            # a line that only goes on with the quote's text, at the margin, was meant as a line of the card
            hidden.update(i for i in range(*token.map) if indent[i] or lines[i].lstrip().startswith(">"))
            containers.append([*token.map, False])   # a heading in the quote says nothing about the item around it
        elif token.type == "list_item_open":
            first, end = token.map
            containers.append([*token.map, False])
            nested.update(i for i in range(first, end) if i == first or indent[i])   # so was this one
            bullets.add(first)
        elif token.type in ("list_item_close", "blockquote_close"):
            containers.pop()
        elif token.type == "heading_open" and containers:
            (own, end, seen), start = containers[-1], token.map[0]
            if seen:
                continue   # the first heading's lines reach to the end of the container
            containers[-1][2] = True
            # underlining makes the item's own line a heading too: `- src/a.py` over `---` still names a path, but
            # `- any` there is no bullet that lifts the limit
            examples.update(i for i in range(start, end) if i != own or token.markup.startswith("#"))
            if start == own:
                bullets.discard(own)
        elif token.type == "heading_open" and not token.markup.startswith("#"):
            underlined.update(dict.fromkeys(range(*token.map), int(token.tag[1:])))
    return [CardLine(line, i not in nested and indent[i] < 4, i in bullets, i in examples, underlined.get(i, 0), above)
            for i, (line, above) in enumerate(zip(lines, accumulate(begins))) if i not in hidden]


_HEADING = re.compile(r"^\s{0,3}#{1,6}\s")
_ENTRY_TEXT = re.compile(r"^\s*(?:[-*+]\s+)*[^\s*+-]")   # its text begins with no sign glued to it
_MARKERS = re.compile(r"^\s*(?:[-*+]\s+)*")
_HTML_HEADING = re.compile(r"<h[1-6]\b", re.I)
_EMPHASIS = re.compile(r"([*_])\1{0,2}[^\s/*_]")   # not a glob: `*/x`, `**/x`


def _words(line: str) -> list[str]:
    return line.strip().lstrip("-*+").strip().replace("`", " ").replace(",", " ").split()


def _like_heading(line: str) -> bool:
    """Whether people read the line as a heading though CommonMark does not: ``##Options``, ``<h2>``, a line that is
    all bold, ``Options:``."""
    text = _MARKERS.sub("", line, count=1).rstrip()
    emphasis = _EMPHASIS.match(text)
    return (text.startswith("#") or bool(_HTML_HEADING.match(text)) or text.rstrip("*_` \t").endswith(":")
            or bool(emphasis) and text.endswith(emphasis[1]))


def _begins_with_path(line: str, is_path: Callable[[str], object]) -> bool:
    """Whether a line reads as a scope entry, not as a heading that mentions a path (``Any src/x.py``)."""
    tokens = _words(line)
    if not tokens:
        return False
    first = tokens[1] if tokens[0].endswith(":") and len(tokens) > 1 else tokens[0]
    # ``is_path`` is made for prose: it knows no ``scripts/`` and no ``evals/**``
    return bool(is_path(first)) or first.endswith("/") or "/*" in first


def scope_entries(section: list[CardLine], level: int, is_path: Callable[[str], object]) -> Optional[list[str]]:
    """The entries of a ``## Declared file scope`` section, or None when ``any`` lifts the limit. ``section``: the lines
    from its own heading on. ``level``: of that heading."""
    entries: list[str] = []
    nested = False   # below another heading, also one inside a bullet or a quote: a bare ``any`` there declares nothing
    below = False    # below a heading of the section itself: no ``any`` there does, a bullet neither
    # an underlined heading may span lines, and is judged once: by the line right above its underline (the last write
    # per heading wins here), and by whether the section had an entry where it begins
    above_rule = {line.headings: before.text for before, line in pairwise(section) if line.underlined}
    judged, had_entry = 0, False
    for ln, top, bullet, example, underlined, headings in section[1:]:
        nested = nested or headings > section[0].headings
        if example and not top:
            continue
        if _HEADING.match(ln):
            if top and len(ln.strip()) - len(ln.strip().lstrip("#")) <= level:
                break
            nested, below = True, below or top
            continue  # a nested sub-heading (``### repo``) stays inside the section
        if _like_heading(ln):
            nested, below = True, below or top
        if underlined and headings != judged:
            judged, had_entry = headings, bool(entries)
        tokens = _words(ln)
        if not tokens:
            continue
        # a heading too, but ``---`` right under a path was meant as a rule: the lines above it stay entries;
        # and an empty scope is unrestricted, so a section does not end before its first entry
        if underlined and not (
                underlined == 2 and any(_begins_with_path(text, is_path) for text in (ln, above_rule[headings]))):
            if had_entry and underlined <= level:
                break
            below = True
            if had_entry or not ln.strip("= \t"):
                continue   # ``===`` itself is no entry
        if tokens[0].endswith(":"):
            # A label (``owner/repo:`` / ``Files:``). Paths on the same line
            # are still entries; dropping them emptied the scope, and an empty
            # scope is unrestricted (Prism 994ce9334b80).
            entries.extend(t for t in tokens[1:] if is_path(t))
            continue
        if tokens[0].lower() == "any":
            if len(tokens) == 1 and not below and (bullet or top and not nested) and _ENTRY_TEXT.match(ln):
                return None
            continue   # more words, text inside a bullet, below a heading, or a flag (`-any`): too little to lift the limit
        entries.append(tokens[0])
    return entries


def declared_no_pr(body: Optional[str]) -> Optional[str]:
    """The reason of the card's own ``no-pr`` line, or None. A line in a code block, fenced or indented, is an example."""
    for line, *_ in card_lines(body, _NO_PR):   # one under a heading in a list item counts
        if not line.expandtabs(4).startswith("    ") and (m := _NO_PR.fullmatch(line)):
            return (m[1] or "").strip() or "no-pr"
    return None


def says_no_pr(rows: Iterable[Attr], body: Optional[str]) -> bool:
    """Whether ``no_pr`` rows declare it. A body row needs its line in the text: code from before :func:`card_lines`
    writes one for an example too. A row somebody set needs nothing."""
    return any(row.source != "body" or declared_no_pr(body) for row in rows)


_DIFFERED: set[tuple[str, str]] = set()


def differs(name: str, task_id: str) -> None:
    """Shadow found another answer in the rows: one line per card and name in a process, not one per call."""
    if (name, task_id) not in _DIFFERED:
        _DIFFERED.add((name, task_id))
        _log.warning("records.attrs shadow: %s differs for %s", name, task_id)


def _declarations(text, aliases, pin):
    from hermes_cli import kanban_db as kb, kanban_worker_pool as pool, kanban_host_capabilities as caps
    from hermes_cli import kanban_publish_line as publish, kanban_resources, kanban_studio_gap

    # Preserve unresolved repo tokens and unknown capability words: the existing
    # parsers deliberately return them to prevent a false subset match.
    for repo in sorted(kb.body_repos(text)):
        yield "repo", repo
    paths, source = kb.card_declared_scope(text)
    if source == "any":
        yield "scope_path", "any"
    elif source == "heading":
        for path in paths:
            yield "scope_path", path
    for m in publish._KIND_LINE.finditer(text):
        for token in m[1].split(","):
            kind = token.strip().lower().replace("-", "_")
            if kind in _KINDS:
                yield "work_kind", kind
    for m in kb._FACTORY_FALLBACK_RE.finditer(text):
        if len(m[1].strip()) >= kb.FACTORY_FALLBACK_MIN_CHARS:
            yield "factory_fallback", m[1].strip()
    if m := publish._PUBLISH_OK.search(text):
        yield "publish_ok", text[m.end():].partition("\n")[0].strip() or "publish-ok"
    if reason := declared_no_pr(text):
        yield "no_pr", reason
    if m := kanban_studio_gap._GAP_LINE.search(text):
        yield "capability_gap", m[1].strip()
    if reason := kanban_resources.keep_alive_reason(text):
        yield "keep_alive", reason
    if pin:
        yield "host", pin
    for word in caps.declared_words(text):
        yield "requires", word
    for host in pool.declared_reach(text, aliases):
        yield "reach", host


def attrs_from_body(body: Optional[str], *, aliases: Iterable[str] = (),
                    pin: Optional[str] = None) -> tuple[Attr, ...]:
    """Pure; supply the pool vocabulary to filter reach exactly as placement does."""
    from hermes_cli import kanban_worker_pool as pool

    return tuple(Attr(k, v, "hard", "body", None, None, 0)
                 for k, v in dict.fromkeys(_declarations(body or "", aliases, pin or pool.card_pin(body))))


def board_attrs(body):
    from hermes_cli import kanban_worker_pool as pool

    if not (pool.PIN_LINE_RE.search(body or "") or pool.REACH_LINE_RE.search(body or "")):
        return attrs_from_body(body)
    cfg, hosts, aliases = pin_registry()
    pin, ignored = pool.resolve_pin(body, hosts, aliases)
    return attrs_from_body(body, aliases=(*cfg.reach_aliases, *cfg.hosts), pin=pin or ignored)


def pin_registry():
    from hermes_cli import kanban_db as kb, kanban_worker_pool as pool

    fleet = kb.kanban_home() / "fleet"
    cfg = pool.read_pool(fleet, kanban_cfg=kb._board_home_kanban_cfg())
    # No-plan placement still knows registry pins when pool validation fails.
    hosts = cfg.hosts or pool.known_host_ids(fleet)
    aliases = cfg.pin_aliases or pool.pin_aliases(fleet)
    if not cfg.reach_aliases:   # nor may it drop the reach words: a rewrite would retire their rows
        cfg = replace(cfg, reach_aliases=(*pool.read_reach(fleet)[1], *hosts))
    return cfg, hosts, aliases


def check_place(name, value, body):
    """Refuse a host or reach flag the same words in the body would not place. Returns the clash of a host flag with
    the body's own host line, or None. A home with no pool files knows no name, so there is nothing to check."""
    from hermes_cli import kanban_worker_pool as pool

    cfg, hosts, aliases = pin_registry()
    if name == "reach":
        words = (*cfg.reach_aliases, *cfg.hosts)
        if words and not pool.declared_reach(f"reach: {value}", words):
            raise AttrRefused(f"reach {value!r} is no pool host or alias in fleet/{pool.REACH_FILE}")
        return None
    pin, unknown = pool.resolve_pin(f"host: {value}", hosts, aliases)
    if hosts and not pin:
        raise AttrRefused(f"host {value!r} is no host the pool knows; one of any, studio, {', '.join(sorted(hosts))}")
    said = next(filter(None, pool.resolve_pin(body, hosts, aliases)), None)
    if said in (None, pin or unknown):
        return None
    return f"host {value} (flag) decides where the card runs, but its body says host: {said}"


def read_attrs(conn: sqlite3.Connection, task_id: str, *names: str) -> tuple[Attr, ...]:
    names = names or NAMES
    if not set(names) <= set(NAMES):
        raise AttrRefused("unknown card attribute")
    with records._reading("task_attrs"):
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_attrs'").fetchone():
            raise records.RecordsAbsent("no table task_attrs")
        rows = conn.execute("SELECT name,value,strength,source,reason,set_by,set_at FROM task_attrs "
                            f"WHERE task_id=? AND removed_at IS NULL AND name IN ({','.join('?' * len(names))}) "
                            "ORDER BY id", (task_id, *names))
        return tuple(Attr(*row) for row in rows)


def handback_scope(conn: sqlite3.Connection, task_id: str) -> list[str]:
    """The paths a handback may touch; empty is unrestricted."""
    paths = {a.value for a in read_attrs(conn, task_id, "scope_path")}
    return [] if paths == {"any"} else sorted(paths)


def text_scope(task, recorded: Optional[list[str]]) -> tuple[list[str], Optional[str]]:
    """``(the paths the card's text allows, why it could not be read)``. ``recorded``: the rows' answer, in shadow."""
    from hermes_cli import kanban_db as kb

    try:
        scope = kb.card_declared_scope(task.body)[0]
    except Exception as exc:  # health: allow BLE001 -- whatever it is, the guard refuses the handback with it
        _log.exception("the declared scope of %s cannot be read", task.id)
        return [], f"{type(exc).__name__}: {exc}"
    if recorded is not None and recorded != scope:
        differs("scope_path", task.id)
    return scope, None


def requirements(conn: sqlite3.Connection, task_id: str) -> Requirements:
    return from_attrs(read_attrs(conn, task_id, "requires", "host", "reach"))


def batch_requirements(conn, ids):
    grouped = {tid: [] for tid in ids}
    if not grouped:
        return {}
    marks = ','.join('?' * len(grouped))
    for tid, *values in conn.execute(
        "SELECT task_id,name,value,strength,source,reason,set_by,set_at FROM task_attrs "
        f"WHERE task_id IN ({marks}) AND removed_at IS NULL AND name IN ('requires','host','reach') "
        "ORDER BY id", tuple(grouped)
    ):
        grouped[tid].append(Attr(*values))
    return {tid: from_attrs(rows) for tid, rows in grouped.items()}


def placement_lines(req: Requirements, *, include_host: bool = True) -> str:
    """Read-only view for legacy parsers. Body writes delegate the pin to pin_body."""
    fields = (
        ("host", (req.host,) if include_host and req.host else ()),
        ("requires", req.hard + (("none",) if req.none_declared else ())),
        ("reach", req.reach),
    )
    return "\n".join(f"{name}: {', '.join(values)}" for name, values in fields if values)


def own_body(row):
    """The card's own text: a routing view's ``body`` holds only declarations, not the commands the work runs."""
    return getattr(row, "original", row)["body"]


def from_attrs(rows) -> Requirements:
    need = [a for a in rows if a.name == "requires" and a.value != "none"]
    hosts = [a.value for a in rows if a.name == "host" and a.source != "body"] or [
        a.value for a in rows if a.name == "host"]
    return Requirements(
        hard=tuple(a.value for a in need if a.strength == "hard"),
        soft=tuple(a.value for a in need if a.strength == "soft"),
        host=hosts[-1] if hosts else None,
        host_from_body=bool(hosts) and not any(a.name == "host" and a.source != "body" for a in rows),
        reach=tuple(a.value for a in rows if a.name == "reach"),
        none_declared=any(a.name == "requires" and a.value == "none" for a in rows))


def set_attr(conn: sqlite3.Connection, task_id: str, name: str, value: str, *, source: str,
             strength: str = "hard", reason: Optional[str] = None) -> None:
    value = _check(name, value)
    if source not in SOURCES or strength not in STRENGTHS:
        raise AttrRefused(f"unknown source {source!r} or strength {strength!r}")
    # A fresh id, even for A -> B -> A in the same second. Keep history.
    from hermes_cli import kanban_db as kb

    with kb.write_txn(conn, allow_nested=True):
        if source == "body" and any(row.value == value and row.source != "body"
                                    for row in read_attrs(conn, task_id, name)):
            return
        _close(conn, task_id, name, value)
        _insert(conn, task_id, name, value, strength, source, reason)


def _insert(conn, task_id, name, value, strength, source, reason):
    conn.execute("INSERT INTO task_attrs(task_id,name,value,strength,source,reason,set_at) VALUES(?,?,?,?,?,?,?)",
                 (task_id, name, value, strength, source, reason, int(time.time())))


def remove_attr(conn: sqlite3.Connection, task_id: str, name: str, value: Optional[str] = None) -> int:
    """A person takes the row out: it stays out while the text keeps its line (:func:`removed_by_hand`)."""
    return _close(conn, task_id, name, value, BY_HAND)


def _close(conn, task_id, name, value=None, mark=None):
    if name not in NAMES:
        raise AttrRefused("unknown card attribute")
    sql = "UPDATE task_attrs SET removed_at=?, set_by=COALESCE(?,set_by) WHERE task_id=? AND name=? AND removed_at IS NULL"
    args = (int(time.time()), mark, task_id, name)
    if value is not None:
        sql += " AND value=?"
        args += (_check(name, value),)
    return conn.execute(sql, args).rowcount


def projection(conn, task_id, body):
    return project(read_attrs(conn, task_id), body)


def project(rows, body):
    """``(body rows there are, body rows the text asks for)``."""
    owned = {(r.name, r.value) for r in rows if r.source != "body"}
    actual = [(r.name, r.value, r.strength) for r in rows if r.source == "body"]
    wanted = [(r.name, r.value, r.strength) for r in board_attrs(body) if (r.name, r.value) not in owned]
    return actual, wanted


def replace_body(conn, task_id, wanted):
    conn.execute("UPDATE task_attrs SET removed_at=? WHERE task_id=? AND source='body' AND removed_at IS NULL "
                 f"AND name IN ({','.join('?' * len(NAMES))})", (int(time.time()), task_id, *NAMES))
    for name, value, strength in wanted:
        _insert(conn, task_id, name, value, strength, "body", None)


def archive_stub(body) -> bool:
    """Whether ``body`` is the stub retention leaves, not a text that quotes one; ``get_task`` returns one only when the
    original cannot be read."""
    from hermes_cli.kanban_archive_read import ARCHIVE_NAME

    return re.search(rf"^\[retention-stub: \d+ chars moved to {re.escape(ARCHIVE_NAME)} \([a-z]+\); [^\n]*\]"
                     r"(?:\nrefs: [^\n]*)?\Z", body or "", re.M) is not None


def body_before(conn, task_id) -> Optional[str]:
    """The stored text, read in the edit's own transaction ahead of its UPDATE. None: nothing records it."""
    if record_switch.mode("attrs") == "off":
        return None
    from hermes_cli import kanban_db as kb

    task = kb.get_task(conn, task_id)
    return (task.body if task else None) or ""


def _marked(conn, task_id) -> dict:
    """``{placement pair: (ids of its rows marked BY_HAND, whether a person took the pair out)}``. Taken out: the newest
    row of the text's own line has the mark, whatever became of a flag beside it; or no row is left, and the newest has
    it. A host is one pair under all its names, however each row stored it."""
    rows = conn.execute("SELECT id, name, value, source, set_by, removed_at FROM task_attrs WHERE task_id=? "
                        "AND name IN (?,?,?) ORDER BY id", (task_id, *PLACEMENT)).fetchall()
    if not any(mark == BY_HAND for *_, mark, _ in rows):
        return {}   # nearly every card: no need to read the registry
    pairs, registry = {}, pin_registry()[1:]
    for rid, name, value, source, mark, removed_at in rows:
        pair = name, _host_id(value, registry) if name == "host" else value
        pairs.setdefault(pair, []).append((rid, source == "body", mark == BY_HAND, removed_at is None))
    return {pair: ([rid for rid, _, by_hand, _ in found if by_hand],
                   [by_hand for _, line, by_hand, _ in found if line][-1:] == [True]
                   or found[-1][2] and not any(live for *_, live in found))
            for pair, found in pairs.items()}


def removed_by_hand(conn, task_id) -> set:
    """The placement pairs a person took out. A pair no row ever recorded is not among them, nor one an edit closed:
    with records.attrs off for a while the text may have it again (Prism 46327d2057dd, 5f8299595c1a)."""
    return {pair for pair, (_, taken_out) in _marked(conn, task_id).items() if taken_out}


def before_edit(conn, task_id, body, studio):
    """``(text to store, stored text)`` of an edit. With placement on, a generated Studio reason is a row only."""
    if studio and record_switch.mode("placement") != "on":
        from hermes_cli.kanban_studio_pin import add_studio_reason  # the pool code: no import for a plain read

        body = add_studio_reason(body, studio)
    return body, body_before(conn, task_id) if body is not None else None


def _placement_pairs(body):
    return {(r.name, r.value) for r in board_attrs(body) if r.name in PLACEMENT}


def _reason_removed_by_hand(conn, task_id, old, before, note):
    """The old text gave the pin this same reason, and the row generated for it is gone: a person took it out."""
    from hermes_cli.kanban_studio_pin import studio_note

    return (("host", "studio") in before and ("requires", "studio-state") not in before and studio_note(old) == note
            and conn.execute("SELECT 1 FROM task_attrs WHERE task_id=? AND name='requires' AND value='studio-state' "
                             "AND source='reroute' AND reason=? AND set_by=? AND removed_at IS NOT NULL LIMIT 1",
                             (task_id, note, BY_HAND)).fetchone() is not None)


def generated(conn, task_id, pairs) -> bool:
    """Whether the dispatcher wrote every live row of ``pairs``: taking those out gives back what stood before them, a
    bare Studio pin too (the undo a re-route names)."""
    return all(r.source == "reroute" for r in read_attrs(conn, task_id) if (r.name, r.value) in pairs)


def pinned_by_hand(rows) -> bool:
    """Whether a person set the pin that counts. Such a pin was never taken without a reason, so no undo leaves it bare."""
    return [r.source in ("flag", "operator") for r in rows if r.name == "host" and r.source != "body"][-1:] == [True]


def _generated(row):
    return row.source == "reroute" and (row.reason or "").startswith(STUDIO_NOTE)


def _host_id(value, registry):
    """The name the router resolves a host to: a pin by alias is the same pin."""
    from hermes_cli import kanban_worker_pool as pool

    return pool._resolve_pin_words((value,), *registry)[0] or value


def _resolved(rows):
    """Each row with its ``(name, value)``, a host by :func:`_host_id`."""
    registry = pin_registry()[1:] if any(r.name == "host" and r.source != "body" for r in rows) else ((), {})
    for row in rows:
        yield row, (row.name, _host_id(row.value, registry) if row.name == "host" else row.value)


def _retired(rows, before, after, body):
    """The rows an edit takes out: what it changed outranks an older row, except one an operator or a flag set
    (a soft flag word it declares does turn hard)."""
    from hermes_cli.kanban_studio_pin import studio_note

    pins = {value for name, value in after - before if name == "host"}
    for row, pair in _resolved(rows):
        hardened = pair in after - before and row.strength == "soft"
        if row.source == "flag" and hardened or row.source not in ("body", "operator", "flag") and (
                hardened or pair in before - after or row.name == "host" and pins and pair[1] not in pins
                or _generated(row) and pair not in after and (("host", "studio") not in after or not studio_note(body))):
            yield row


def after_edit(rows, old, body, by_hand=frozenset()):
    """The rows an edit will leave, for a check that runs before it. A generated Studio reason is not among them.
    ``by_hand``: :func:`removed_by_hand`."""
    before, after = _placement_pairs(old), _placement_pairs(body)
    gone = set(_retired(rows, before, after, body))
    kept = [r for r in rows if r.source != "body" and r not in gone]
    out = {(r.name, r.value) for r in kept} | before & after & by_hand
    return kept + [r for r in board_attrs(body) if (r.name, r.value) not in out]


def _apply_edit(conn, task_id, old, body, studio):
    """Retire what the edit outranks; what it left alone keeps its row, or keeps having none. Returns the
    declarations of the second kind: their row was removed by hand."""
    from hermes_cli.kanban_studio_pin import studio_note

    before, after = _placement_pairs(old), _placement_pairs(body)
    for row in _retired(read_attrs(conn, task_id, *PLACEMENT), before, after, body):
        _close(conn, task_id, row.name, row.value)
    for row in read_attrs(conn, task_id, "requires"):   # the reason follows the work: a removal is remembered by it
        if _generated(row) and ("host", "studio") in after and ("requires", row.value) not in after \
                and (note := studio_note(body)) not in ("", row.reason):
            set_attr(conn, task_id, "requires", row.value, source="reroute", reason=note)
    if studio and ("requires", "studio-state") not in after and not any(
            r.value == "studio-state" and (r.source in ("operator", "flag") or r.source != "body" and r.strength == "hard")
            for r in read_attrs(conn, task_id, "requires")
    ) and not _reason_removed_by_hand(conn, task_id, old, before, studio):
        set_attr(conn, task_id, "requires", "studio-state", source="reroute", reason=studio)
    marked = _marked(conn, task_id)
    for pair in (before - after) & marked.keys():   # the line is gone, and with it what a person said about it
        conn.executemany("UPDATE task_attrs SET set_by=NULL WHERE id=?", [(rid,) for rid in marked[pair][0]])
    return {pair for pair in before & after & marked.keys() if marked[pair][1]}


def sync_body(conn: sqlite3.Connection, task_id: str, body: Optional[str], old: Optional[str] = None,
              *, studio: Optional[str] = None) -> None:
    """Project ``body`` into rows. An edit passes ``old`` (:func:`body_before`), and in ``studio`` the
    reason generated for a bare Studio pin, if any."""
    mode = record_switch.mode("attrs")
    if mode == "off":
        return
    from hermes_cli import kanban_db as kb

    try:
        with kb.write_txn(conn, allow_nested=True):  # savepoint inside the body writer
            removed = _apply_edit(conn, task_id, old, body, studio) if old is not None else ()
            actual, wanted = projection(conn, task_id, body)
            wanted = [w for w in wanted if w[:2] not in removed]
            if actual != wanted:
                replace_body(conn, task_id, wanted)
    except Exception as exc:
        if mode == "on" or record_switch.mode("placement") == "on" or not conn.in_transaction:  # SQLite may have aborted the outer write
            raise
        records.failed("attrs", exc)


def sync_reopened(conn, task_id):
    """A closed card is outside the backfill: bring its rows level with its text as it goes back to work."""
    body = body_before(conn, task_id)
    if not archive_stub(body):   # the original cannot be read: its rows may be right, and nothing here can tell
        sync_body(conn, task_id, body, body)
