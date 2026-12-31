"""Start new worker cards on the Duet twin of their model while Duet promo credit is about to lapse (t_e57b78b9).

The credit lapses weekly per seat and pays for nothing but Duet. The duet lane's ``/health`` says how many dollars lapse
within 24 h (``lapsing.h24``, claude-pool); nothing is projected here. While that is at least
``kanban.duet_credit.min_lapse_usd``, a card's FIRST run may start on ``claude-duet``. It is the last step of a start:
placement and every gate have judged the card's normal route, and any doubt leaves it there, so nothing waits.

At most ``lapsing / min_lapse_usd`` cards run on Duet at once, and never more than half the usable seats: the PR
reviewer picks from the same seats.
"""
from __future__ import annotations

import copy
import logging
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional

from hermes_cli import kanban_provider_health as health
from hermes_cli.kanban_tick_steps import route_memo

_log = logging.getLogger(__name__)

PROVIDER = "claude-duet"
REASON = "duet_credit"
TWINS = {"opus": "opus-t", "fable": "fable-t", "sonnet": "sonnet-t"}
LANE_HEALTH = "http://127.0.0.1:18823/health"     # the seats: credit, usable seats, the promo's end
CHAT_HEALTH = "http://127.0.0.1:18824/health"     # the provider's own door: its kill switch and models
_OPT_OUT = re.compile(r"\bno-duet\b", re.IGNORECASE)


@dataclass(frozen=True)
class Credit:
    """What the lane has to give away now."""
    lapsing: float
    cap: int                    # cards on Duet at once
    models: frozenset[str]


@dataclass(frozen=True)
class _Profile:
    provider: Optional[str]
    twin: Optional[str]         # None: this profile's cards never move


def twin_of(model: Any) -> Optional[str]:
    """The Duet model that serves the same slot. None for an id that is not a slot's current one: Duet serves only that."""
    from hermes_cli.model_ref import parse_ref, same_served
    try:
        ref = parse_ref(model)._replace(lane=None)
        return TWINS.get(ref.name) or next((t for slot, t in TWINS.items() if same_served(ref, parse_ref(slot))), None)
    except ValueError:
        return None


def _number(value: Any) -> Optional[float]:
    return float(value) if type(value) in (int, float) and 0 < value < float("inf") else None


def credit(lane: Optional[dict], chat: Optional[dict], min_lapse: float, now: float) -> Optional[Credit]:
    """None unless both doors serve, the promo runs, and at least ``min_lapse`` dollars lapse within 24 h. A lane too
    old to say what lapses is None too."""
    if not lane or lane.get("ok") is not True or lane.get("refusing"):
        return None
    if not chat or chat.get("ok") is not True or chat.get("killed") is not False:
        return None
    lapsing = _number((lane.get("lapsing") or {}).get("h24"))
    seats = _number(lane.get("seatsUsable"))
    try:
        ends = datetime.fromisoformat(lane["switchOff"]).timestamp()
    except (KeyError, TypeError, ValueError):
        return None
    if lapsing is None or seats is None or lapsing < min_lapse or now >= ends:
        return None
    return Credit(lapsing, min(int(lapsing // min_lapse), int(seats // 2)), frozenset(chat.get("models") or ()))


def _settings() -> Optional[float]:
    """``min_lapse_usd`` while the switch is on, else None. Read on every start, so a change needs no restart."""
    from hermes_cli.config import load_config_readonly
    cfg = (load_config_readonly().get("kanban") or {}).get("duet_credit")
    return _number(cfg.get("min_lapse_usd")) if isinstance(cfg, dict) and cfg.get("enabled") is True else None


def _read_profile() -> _Profile:
    """The bound profile's route. Its cards move only from a shared subscription pool, and only when its first fallback
    is the same model: that is where a refusal in the middle of a run lands. A foreign lane's brain is Claude Code."""
    from hermes_cli.config import load_config_readonly
    from hermes_cli.fallback_config import get_fallback_chain
    cfg = load_config_readonly()
    model = cfg.get("model")
    if not isinstance(model, dict) or cfg.get("foreign_lane"):
        return _Profile(None, None)
    provider, twin = model.get("provider"), twin_of(model.get("default"))
    route, chain = health.pool_route(provider), get_fallback_chain(cfg)
    same = route is not None and route[1] is None and bool(chain) and twin_of(chain[0].get("model")) == twin
    return _Profile(provider, twin if same else None)


def _profile(assignee: str) -> _Profile:
    from hermes_cli.config_backend import ConfigBackendUnavailable
    from hermes_cli.profiles import resolve_profile_env
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    try:
        home = resolve_profile_env(assignee)
        token = set_hermes_home_override(home)
        try:
            return route_memo("duet_profile", home, _read_profile)
        finally:
            reset_hermes_home_override(token)
    except (OSError, ValueError, ConfigBackendUnavailable):   # the last is a SystemExit: it would end the tick
        return _Profile(None, None)


def _may_move(conn: sqlite3.Connection, task: Any) -> bool:
    """A plain card that never ran and names no route. A card whose Duet run failed has run, so its retry is normal."""
    from hermes_cli.kanban_delegations_board import work_policy
    if task.model_override or task.provider_override or task.pin_sub_reason or task.brain:
        return False
    if work_policy(task).unit_runner or _OPT_OUT.search(task.body or ""):
        return False
    return conn.execute(
        "SELECT 1 FROM task_runs WHERE task_id = ? UNION ALL "
        "SELECT 1 FROM task_attachments WHERE task_id = ? AND content_type LIKE 'image/%' LIMIT 1",
        (task.id, task.id)).fetchone() is None


def running(conn: sqlite3.Connection) -> int:
    """Open runs of this board that this rule started. The event is written with the claim, so a start still on its way
    counts."""
    return conn.execute(
        "SELECT COUNT(DISTINCT r.id) FROM task_runs r JOIN task_events e ON e.run_id = r.id "
        "WHERE r.status = 'running' AND r.ended_at IS NULL AND e.kind = 'dispatch_provider_fallback' "
        "AND json_extract(e.payload, '$.reason') = ?", (REASON,)).fetchone()[0]


def selection(conn: sqlite3.Connection, task_id: str, assignee: str, host: Any, *, lane: Any, cache: dict,
              now: float) -> Optional[tuple[tuple[str, str], dict]]:
    """``((model, provider), why)`` for a start on the twin, in the shape of the dispatcher's fallback selection; None
    leaves the card on its route. ``host``: the pool host it is placed on, or None. ``lane``: an operator's lane
    override, which is a route somebody chose. ``cache``: the tick's health reads."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_loop_host import loops_on_host
    min_lapse = _settings()
    if min_lapse is None or lane is not None:
        return None
    have = credit(health._fetch(LANE_HEALTH, cache, PROVIDER), health._fetch(CHAT_HEALTH, cache, PROVIDER),
                  min_lapse, now)
    task = kb.get_task(conn, task_id) if have else None
    if have is None or task is None or not _may_move(conn, task):
        return None
    profile, on_duet = _profile(assignee), running(conn)
    if profile.twin not in have.models or on_duet >= have.cap:
        return None
    task.assignee = assignee
    moved = copy.copy(task)
    moved.model_override, moved.provider_override = profile.twin, PROVIDER
    if host is not None and loops_on_host(conn, moved, host) != loops_on_host(conn, task, host):
        _log.info("kanban duet credit: %s stays on %s, %s cannot run a Duet loop", task_id, profile.provider, host.name)
        return None
    return (profile.twin, PROVIDER), {
        "reason": REASON, "provider": profile.provider, "lapsing_24h_usd": have.lapsing, "min_lapse_usd": min_lapse,
        "on_duet": on_duet + 1, "cap": have.cap}
