"""The pool hosts a portable card may use, and which line of the card leaves a host out (t_f1b1a9c8).

Only what a card declares or attaches narrows its hosts: a ``reach:`` line, a skill, a ``requires:`` line, the mirror of
its worktree's repo. A word in its text (``kanban_worker_pool.CARD_NEEDS``: launchctl, a vault, a sub-vps, ...) is a
preference (:func:`preferences`). It used to narrow too: the one pool host with ``studio_launchd`` runs no worker loops,
so a card that quoted ``launchctl`` had no host while eight were free. ``kanban.placement.prose_pins_advisory: false``
brings the narrowing back. Each :class:`Limit` can say why it leaves a host out, which is what a card that waits prints.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Optional


@dataclass(frozen=True)
class Limit:
    """One rule that narrows a card's hosts: the ``hosts`` it leaves, and ``why`` it leaves out the host it is given."""

    hosts: tuple[str, ...]
    why: Callable[[str], str]

    def drops(self, host: str) -> bool:
        return host.lower() not in {h.lower() for h in self.hosts}


def _no_route(body: Optional[str], targets: dict, pool: Any) -> Callable[[str], str]:
    def why(host: str) -> str:
        from hermes_cli import kanban_worker_pool as kwp
        named = dict.fromkeys(kwp.declared_reach(body, (*pool.reach_aliases, *(h.lower() for h in pool.hosts))),
                              "the card's `reach:` line")
        named.update({t.lower(): f"skill {skill}" for skill, t in targets.items() if t})
        row = pool.reach.get(host.lower(), {})
        missing = [f"{alias} ({source})" for alias, source in named.items() if row.get(alias) != 0]
        return "no proven ssh route to " + (", ".join(missing) or "every host the card's ssh skill or `reach:` line needs")
    return why


def _no_need(body: Optional[str], pool: Any) -> Callable[[str], str]:
    def why(host: str) -> str:
        from hermes_cli import kanban_worker_pool as kwp
        has = pool.caps.get(host.lower(), frozenset())
        missing = [f'{need} (the card\'s text says "{word}")'
                   for need, word in kwp.card_need_evidence(body).items() if need not in has]
        return f"lacks {', '.join(missing)}" if missing else "away or draining"
    return why


def _no_capability(body: Optional[str], skills: Sequence[str], caps: Any,
                   requirements: Any = None) -> Callable[[str], str]:
    def why(host: str) -> str:
        from hermes_cli import kanban_host_capabilities as khc
        missing = [f"{r.cap} ({khc._source_text(r)})"
                   for r in khc.evaluate(body, skills, caps, requirements=requirements).enforced
                   if r.cap not in khc._host_caps(caps, host)] if caps is not None else []
        return f"does not offer {', '.join(missing)}" if missing else "not in the card's worktree pin"
    return why


def card_limits(body: Optional[str], skills: Sequence[str], targets: dict, plan: Any, caps: Any,
                cap_only: Optional[Sequence[str]], wt_port: Optional[tuple], *, prose: bool) -> list[Limit]:
    """Every rule that narrows this card's hosts; none = any pool host. ``prose``: words are preferences."""
    from hermes_cli import kanban_worker_pool as kwp
    pool, limits = plan.config, []
    reach = kwp.reach_allowed_hosts(body=body, skills=skills, pool=pool, targets=targets)
    if reach is not None:
        limits.append(Limit(tuple(reach), _no_route(body, targets, pool)))
    needs = kwp.needs_allowed_hosts(body, pool, honor_declared=caps is not None and not caps.legacy_body,
                                    prose_advisory=prose, absent=kwp.absent_hosts(plan))
    if needs is not None:
        limits.append(Limit(needs, _no_need(body, pool)))
    if cap_only:
        limits.append(Limit(tuple(cap_only), _no_capability(body, skills, caps)))
    if wt_port is not None:         # a worktree card lands only where its repo's mirror is
        limits.append(Limit(tuple(wt_port[2]), lambda host: "no mirror of the card's worktree repo"))
    return limits


def allowed(limits: Sequence[Limit]) -> Optional[tuple[str, ...]]:
    """The hosts every limit leaves; None = any pool host."""
    if not limits:
        return None
    return tuple(h for h in limits[0].hosts if not any(limit.drops(h) for limit in limits[1:]))


def preferences(body: Optional[str], skills: Sequence[str], targets: dict, plan: Any, caps: Any, *,
                prose: bool) -> list[tuple[str, ...]]:
    """The hosts the card's text prefers: those its ssh-shaped prose can reach (t_efd1497a), then those with the
    resources it names."""
    from hermes_cli import kanban_worker_pool as kwp
    reach = kwp.prose_reach_preference(body=body, skills=skills, pool=plan.config, targets=targets)
    needs = kwp.needs_allowed_hosts(body, plan.config, honor_declared=caps is not None and not caps.legacy_body,
                                    absent=kwp.absent_hosts(plan)) if prose else None
    return [hosts for hosts in (reach, needs) if hosts]


def preferred(only: Optional[Sequence[str]], prefer: Sequence[Sequence[str]]) -> list[tuple[str, ...]]:
    """``only`` narrowed by each preference that leaves a host: every set on the way, the narrowest first; none when
    no preference does. The pick tries them in that order before ``only``, so that a full host with the resource the
    text names does not send the card past the hosts its ssh words can reach (Prism 9e7960a1b6e6)."""
    left, steps = only, []
    for hosts in prefer:
        want = {h.lower() for h in hosts}
        kept = tuple(hosts) if left is None else tuple(h for h in left if h.lower() in want)
        if kept:
            left = kept
            if kept not in steps:
                steps.insert(0, kept)
    return steps


def left_out(limits: Sequence[Limit], excluded: Optional[tuple[str, int, str]], host: str) -> str:
    """Why ``host`` is none of the card's hosts: its first limit without it, else the capability block of its last run
    there (``excluded``, ``kanban_capability_exclude.failed_host``)."""
    for limit in limits:
        if limit.drops(host):
            return limit.why(host)
    return f"run {excluded[1]} blocked kind=capability there" if excluded else "not one of the card's hosts"


def placed_advisories(noted: dict, row: Any, host: Any, plan: Any, caps: Any) -> Optional[list[dict]]:
    """What the placement record says of a start on ``host`` (None: this one), from ``noted``, the tick's
    ``{card: advisories}``. A resource the text names, that another pool host has and this one lacks, is added there: the
    card's comment then tells its worker, and hermes-home's ``kanban_pool_lint`` reads such a run as a known one."""
    from hermes_cli import kanban_worker_pool as kwp
    from hermes_cli.kanban_db_dispatch import _prose_on
    body, said = row["body"], noted.get(row["id"], [])
    if host is not None and _prose_on(plan, caps) and kwp.needs_allowed_hosts(
            body, plan.config, honor_declared=caps is not None and not caps.legacy_body) is not None:
        has = plan.config.caps.get(host.name.lower(), frozenset()) | {a.get("need") for a in said}
        said = said + [{"source": "body", "rule": kwp.STUDIO_NEEDS_RULE, "need": need, "evidence": word}
                       for need, word in sorted(kwp.card_need_evidence(body).items()) if need not in has]
        if said:
            noted[row["id"]] = said
    return said or None
