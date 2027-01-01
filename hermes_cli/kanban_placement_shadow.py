"""records.placement in shadow: what a dispatcher tick would decide from the rows, told where the text decides otherwise."""
from __future__ import annotations


def tell(conn, typed, shadow, routes, held, cache, row_route, result, plan, caps, default_assignee) -> None:
    """Tell where the rows' ``routes`` differ from the text's ``row_route``, both past the pause gate: a resume pin can
    make the same start a wait. ``shadow``: ``(card, its rules, limits, ports)`` of the text and of the rows, per card;
    empty outside shadow. ``held``, ``cache``: the pre-route pause pass over the rows (``typed``)."""
    if not shadow:
        return
    from hermes_cli import kanban_db_dispatch as kbd, kanban_pause_hold  # the dispatcher imports this module

    routes.update(held)
    kanban_pause_hold.gate_rows(conn, typed, result, routes, True, cache, lane="ready", planned=plan is not None,
                                pool=getattr(plan, "config", None), caps=caps)
    default = (default_assignee or "").strip() or None

    def answer(card, rules, limits, ports, route):
        if plan is None:
            return route
        only = limits.get("only", {}).get(card["id"])
        if route[0] == "portable":
            only, _ = kbd._portable_only(conn, card, card["assignee"] or default, plan, caps, only, ports.get(card["id"]))
        preferred = tuple(only) if isinstance(only, kbd._ProsePreferred) else None
        return route, rules.get(card["id"]), {"hard": getattr(only, "fallback", only), "preferred": preferred}

    for text, rows in shadow:
        tid = rows[0]["id"]
        kbd._placement_diff(conn, tid, answer(*text, row_route.get(tid, ("local", None))),
                            answer(*rows, routes.get(tid, ("local", None))))
