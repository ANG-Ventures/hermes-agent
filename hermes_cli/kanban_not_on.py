"""``not-on: <host>[, <host>]`` in a card's body: the hosts the card is never placed on (t_669cf653).

2026-12-30: the retry of a private card went to a laptop that leaves the house, and nothing in the card could say no.
The line is hard, on every start and every retry. The allocator is asked only for the other pool hosts (:func:`limit`).
A route that leaves no choice (a pin, the host that holds the card's files, a local start) and ``kanban admit`` are
refused by name (:func:`refuses`). The placement decides, not the agent loop: ``not-on: studio`` keeps the card's
workspace and commands off the Studio.

A word that names no host holds the card, as an unknown ``host:`` pin does: read past, a typo would place the card on the
host its author meant to leave out.
"""
from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from typing import Any, NamedTuple, Optional

from hermes_cli.kanban_db_attrs import own_body
from hermes_cli.kanban_host_limits import Limit

_LINE = re.compile(r"^[ \t]*not-on:[ \t]*(.*?)[ \t]*\r?$", re.IGNORECASE | re.MULTILINE)
REFUSED = "not_on_host"        # the one host the card could start on is left out, or the line names no host
LEFT_OUT = "not_on_left_out"   # no other host takes the card now


class NotOn(NamedTuple):
    hosts: tuple[str, ...]      # pool host ids and ``studio``, lower-case
    unknown: tuple[str, ...]    # words that name no host


def read(body: Optional[str]) -> Optional[NotOn]:
    """What the card's ``not-on:`` lines say, or None without one."""
    lines = _LINE.findall(body or "")
    if not lines:
        return None
    from hermes_cli import kanban_db as kb, kanban_worker_pool as kwp
    fleet = kb.kanban_home() / "fleet"
    known, aliases = kwp.known_host_ids(fleet), kwp.pin_aliases(fleet)
    hosts: dict[str, None] = {}
    unknown: dict[str, None] = {}
    for line in lines:
        for word in re.split(r"[,\s]+", kwp._REACH_NOTE_RE.split(line, maxsplit=1)[0]):
            word = word.strip("`'\".;").lower()
            if not word:
                continue
            host = kwp._resolve_pin_words((word,), known, aliases)[0]
            if host in (None, kwp.PIN_ANY):
                unknown[word] = None
            else:
                hosts[host.lower()] = None
    return NotOn(tuple(hosts), tuple(unknown))


def _names(said: NotOn, host: Optional[str]) -> bool:
    """Whether the line names ``host``; the dispatcher's own (None) goes by ``studio`` and by its hostname, which a
    registry may list as a host of its own (Prism d8e42cddb129)."""
    from hermes_cli.kanban_worker_pool import _studio_words
    own = _studio_words()       # also when the pool lists this machine by its hostname (Prism ae52ad01aeee)
    return bool((own if host is None or host.lower() in own else {host.lower()}) & {*said.hosts})


def leaves_out(body: Optional[str], host: Optional[str]) -> bool:
    """Whether the card's line names ``host`` (None: the dispatcher's own)."""
    said = read(body)
    return said is not None and _names(said, host)


def leaves_port_host(conn: Any, row: Any) -> bool:
    """The line names the host the card's ported clone is on: whether that clone can be handed over is asked before an
    enforced continuation sends the card back there (Prism ee2b68994c4a)."""
    from hermes_cli.kanban_db import _row_get
    from hermes_cli.kanban_worktree_port import ported_host
    origin = _row_get(row, "origin_host")       # not every caller's SELECT has the column
    return bool(origin) and leaves_out(own_body(row), origin) \
        and ported_host(conn, row["id"], row["workspace_path"]) is not None


def refuses(body: Optional[str], host: Optional[str]) -> Optional[str]:
    """Why the card may not start on ``host`` (None: the dispatcher's own), as its wait reason; None when it may."""
    said = read(body)
    if said is None:
        return None
    if said.unknown or not said.hosts:
        what = f"names {', '.join(said.unknown)}, which is no host the pool knows" if said.unknown else "names no host"
        return f"{REFUSED} (the card's `not-on:` line {what}: correct the line)"
    return f"{REFUSED} ({host or 'studio'}: left out by the card's `not-on:` line)" if _names(said, host) else None


def start_wait(row: Any, host: str, cache: dict) -> Optional[str]:
    """The last look before a start on pool host ``host``: the card's line, then the host's own hold."""
    from hermes_cli import kanban_pause_hold
    return refuses(own_body(row), host) or kanban_pause_hold.destination_wait(host, cache)


def hold(row: Any, route: tuple[str, Optional[str]], caps_out: Optional[dict] = None,
         pool_hosts: Iterable[str] = ()) -> tuple[str, Optional[str]]:
    """``route``, or the wait that replaces it when it leads to a host the card's line leaves out. A portable card that
    may not start here is limited to ``pool_hosts`` in ``caps_out["only"]``, as an operator pin limits it: no local slot,
    else it is offered one each tick, refused, and never asks the pool (Prism 2f90cc405eac)."""
    kind, arg = route
    if kind == "wait":
        return route
    body = own_body(row)
    if kind == "portable":      # :func:`limit` narrows it; here only a line that cannot be read holds it
        said = read(body)
        why = refuses(body, None) if said is not None and (said.unknown or not said.hosts) else None
        if why is None and caps_out is not None and said is not None and _names(said, None):
            left = tuple(h for h in pool_hosts if not _names(said, h))
            if not left:
                return "wait", f"{LEFT_OUT} (every host: the card's `not-on:` line)"
            caps_out.setdefault("only", {}).setdefault(row["id"], left)
    else:
        why = refuses(body, arg if kind in ("pin", "origin") else None)
    return ("wait", why) if why else route


def limit(row: Any, plan: Any) -> Optional[Limit]:
    """The pool hosts of ``plan`` the line leaves; None when it leaves out none of them."""
    if (said := read(own_body(row))) is None:
        return None
    pool = tuple(plan.hosts)
    left = tuple(h for h in pool if not _names(said, h))
    return None if len(left) == len(pool) else Limit(left, lambda _host: "the card's `not-on:` line")


def named(row: Any, route: str, plan: Any, only: Optional[Sequence[str]], refusal: str) -> str:
    """The pool's ``refusal`` of a card, with the hosts its line left out when the pool could choose (``portable``)."""
    left = limit(row, plan) if route == "portable" else None
    if left is None:
        return refusal
    out = ", ".join(h for h in plan.hosts if left.drops(h))
    return f"{LEFT_OUT} ({out}: the card's `not-on:` line; other hosts: {refusal if only else 'none the card can use'})"


def text(said: NotOn) -> str:
    """The line as ``kanban allocation <id>`` shows it."""
    unknown = f" (no host the pool knows: {', '.join(said.unknown)}; the card waits)" if said.unknown else ""
    return f"not-on: {', '.join(said.hosts) or '-'}{unknown}"
