"""The one fold of the per-call usage ledger into the figures the dashboard shows.

Owners: tokens, calls and costs belong to the per-call rows (``session_model_usage``, keyed by the model, provider and
task that served the call). The sessions row owns only what is not per call: that the session started, on which day, and
its tool-call count. Its token counters are a second copy, main loop plus some tasks, under one model label, so they are
read only for usage that has no per-call row (:func:`unattributed`).

The Usage header, its days, its model rows, its task rows and the Models page are groupings of the same cells here, so
they add up to each other. Do not add a second aggregation beside it.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import Any, Callable, Hashable, Iterable, Iterator, Mapping, Optional

__all__ = ["UsageRollup", "roll_up", "unattributed"]

# Figure name -> stored counter.
_FIGURES = {
    "input_tokens": "input_tokens", "output_tokens": "output_tokens", "cache_read_tokens": "cache_read_tokens",
    "reasoning_tokens": "reasoning_tokens", "estimated_cost": "estimated_cost_usd", "actual_cost": "actual_cost_usd",
    "api_calls": "api_call_count",
}
_MODEL_FIGURES = ("input_tokens", "output_tokens", "estimated_cost", "api_calls")
# Dollar sums of the same calls added in another order differ in the last bits; that is not usage.
_COST_NOISE_USD = 1e-6


def unattributed(session: Mapping[str, Any], attributed: Mapping[str, Any], keys: Iterable[str]) -> dict[str, Any]:
    """What the session counters hold beyond the sum of ALL its per-call rows, per counter; ``{}`` when nothing.

    Covers sessions from before the per-call rows and absolute counter updates. Subtracting every task's rows, also those
    the counters never included, can only understate: a call is never counted twice."""
    rest = {key: max(0, (session.get(key) or 0) - (attributed.get(key) or 0)) for key in keys}
    return rest if any(value > (_COST_NOISE_USD if key.endswith("_usd") else 0) for key, value in rest.items()) else {}


@dataclass(frozen=True)
class _Cell:
    """The usage of one session on one (model, provider, task)."""

    session_id: str
    day: Optional[str]
    model: str
    provider: str
    task: str
    figures: Mapping[str, Any]
    last_used_at: Optional[float]


@dataclass(frozen=True)
class UsageRollup:
    """One window's usage, every member a grouping of the same cells."""

    totals: dict[str, Any]
    daily: list[dict[str, Any]]
    by_model: list[dict[str, Any]]
    by_route: list[dict[str, Any]]
    by_task: list[dict[str, Any]]


def _provider(row: Mapping[str, Any]) -> str:
    """The provider a per-call row is shown under: its billing name (a named custom endpoint), else its route's."""
    return row.get("billing_name") or row["billing_provider"] or ""


def _session_provider(session: Mapping[str, Any]) -> str:
    """The session row keeps only its route: shown under the name its own calls on that route carry."""
    route = (session["model"], session["billing_provider"] or "")
    return next((_provider(row) for row in session["usage"]
                 if row.get("billing_name") and (row["model"], row["billing_provider"] or "") == route), route[1])


def _cells(session: Mapping[str, Any]) -> Iterator[_Cell]:
    def cell(row: Mapping[str, Any], provider: str, counters: Mapping[str, Any], last_used_at: Optional[float]) -> _Cell:
        return _Cell(session["session_id"], session["day"], row["model"] or "unknown", provider,
                     row.get("task") or "", {name: counters[key] or 0 for name, key in _FIGURES.items()}, last_used_at)

    attributed: dict[str, Any] = defaultdict(int)
    for row in session["usage"]:
        for key in _FIGURES.values():
            attributed[key] += row[key] or 0
        yield cell(row, _provider(row), row, row["last_seen"])
    if rest := unattributed(session, attributed, _FIGURES.values()):
        yield cell(session, _session_provider(session), rest, session["started_at"])


def _sums(cells: Iterable[_Cell], names: Iterable[str] = tuple(_FIGURES)) -> dict[str, Any]:
    cells = list(cells)
    return {name: sum(cell.figures[name] for cell in cells) for name in names}


def _grouped(cells: Iterable[_Cell], key: Callable[[_Cell], Hashable]) -> dict[Any, list[_Cell]]:
    groups: dict[Any, list[_Cell]] = defaultdict(list)
    for cell in cells:
        groups[key(cell)].append(cell)
    return groups


def _sessions(cells: Iterable[_Cell]) -> int:
    """Distinct contributing sessions: the only denominator that matches the tokens of the same cells."""
    return len({cell.session_id for cell in cells})


def _by_volume(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(rows, key=lambda row: row["input_tokens"] + row["output_tokens"], reverse=True)


def _daily(sessions: list[dict[str, Any]], cells: list[_Cell]) -> list[dict[str, Any]]:
    """One row per local day on which a session started, sessions without usage included."""
    started: dict[Any, int] = defaultdict(int)
    for session in sessions:
        started[session["day"]] += 1
    used = _grouped(cells, lambda cell: cell.day)
    return [{"day": day, **_sums(used.get(day, ())), "sessions": started[day]} for day in sorted(started, key=lambda day: day or "")]


def _model_row(model: str, cells: list[_Cell]) -> dict[str, Any]:
    row = {"model": model, **_sums(cells, _MODEL_FIGURES), "sessions": _sessions(cells)}
    tasks = _grouped((cell for cell in cells if cell.task), lambda cell: cell.task)
    if tasks:
        row["aux_tasks"] = _by_volume([{"task": task, **_sums(of_task, _MODEL_FIGURES)} for task, of_task in tasks.items()])
    return row


def _task_row(task: str, cells: list[_Cell]) -> dict[str, Any]:
    models = _by_volume([{"model": model, **_sums(of_model, _MODEL_FIGURES)}
                         for model, of_model in _grouped(cells, lambda cell: cell.model).items()])
    return {"task": task, **_sums(cells, _MODEL_FIGURES), "models": [row["model"] for row in models]}


def _route_row(model: str, provider: str, cells: list[_Cell]) -> dict[str, Any]:
    """One card of the Models page. A session that used the model through two providers is on two cards, so
    :func:`roll_up` adds ``model_sessions``: the distinct sessions of the model when its cards count one twice, else None."""
    figures, sessions = _sums(cells), _sessions(cells)
    return {"model": model, "billing_provider": provider, **figures, "sessions": sessions, "tool_calls": 0,
            "last_used_at": max((cell.last_used_at for cell in cells if cell.last_used_at is not None), default=None),
            "avg_tokens_per_session": (figures["input_tokens"] + figures["output_tokens"]) / sessions}


def _attribute_tool_calls(routes: list[dict[str, Any]], sessions: list[dict[str, Any]]) -> None:
    """Add each session's tool calls to a route row, in place. They are session-level, not per call (#71778), so they go
    to the route the session row records, else to the largest row of that model, else to the one route that served the
    session: a voice turn runs on its own model and leaves the session under its main one, which then has no row."""
    by_route = {(row["model"], row["billing_provider"]): row for row in routes}
    by_model: dict[str, dict[str, Any]] = {}
    for row in routes:
        by_model.setdefault(row["model"], row)
    for session in sessions:
        model = session["model"] or ""
        row = by_route.get((model, _session_provider(session))) or by_model.get(model)
        if row is None and len(served := {(cell.model, cell.provider) for cell in _cells(session)}) == 1:
            row = by_route[served.pop()]
        if row is not None:
            row["tool_calls"] += session["tool_call_count"] or 0


def roll_up(sessions: list[dict[str, Any]]) -> UsageRollup:
    """Fold ``UsageAnalytics.usage_ledger`` rows into every figure of the Usage and Models pages."""
    cells = [cell for session in sessions for cell in _cells(session)]
    total = _sums(cells)
    routes = _by_volume([_route_row(model, provider, of_route)
                         for (model, provider), of_route in _grouped(cells, lambda cell: (cell.model, cell.provider)).items()])
    _attribute_tool_calls(routes, sessions)
    by_model = _by_volume([_model_row(model, of_model) for model, of_model in _grouped(cells, lambda cell: cell.model).items()])
    model_sessions = {row["model"]: row["sessions"] for row in by_model}
    on_cards = Counter()
    for route in routes:
        on_cards[route["model"]] += route["sessions"]
    for route in routes:
        distinct = model_sessions[route["model"]]
        route["model_sessions"] = distinct if on_cards[route["model"]] > distinct else None
    return UsageRollup(
        totals={"total_input": total["input_tokens"], "total_output": total["output_tokens"],
                "total_cache_read": total["cache_read_tokens"], "total_reasoning": total["reasoning_tokens"],
                "total_estimated_cost": total["estimated_cost"], "total_actual_cost": total["actual_cost"],
                "total_sessions": len(sessions), "total_api_calls": total["api_calls"]},
        daily=_daily(sessions, cells),
        by_model=by_model,
        by_route=routes,
        by_task=_by_volume([_task_row(task, of_task)
                            for task, of_task in _grouped((cell for cell in cells if cell.task), lambda cell: cell.task).items()]),
    )
