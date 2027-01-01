"""Start new worker cards on the Duet twin of their model while Duet promo credit is about to lapse (t_e57b78b9).

The credit lapses weekly per seat and pays for nothing but Duet. The duet lane's ``/health`` says how many dollars lapse
within 24 h (``lapsing.h24``, claude-pool); nothing is projected here. While that is at least
``kanban.duet_credit.min_lapse_usd``, a card's FIRST run may start on ``claude-duet``. It is the last step of a start:
placement and every gate have judged the card's normal route, and any doubt leaves it there, so nothing waits.

Sizing: one card at once for each ``USD_PER_CARD`` that lapses, and never more than half the usable seats, because the
PR reviewer picks from the same seats. What the cards spend lowers the lane's figure, so the number falls by itself.
"""
from __future__ import annotations

import copy
import logging
import mimetypes
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Optional

from hermes_cli import kanban_provider_health as health
from hermes_cli.kanban_tick_steps import route_memo

_log = logging.getLogger(__name__)

PROVIDER = "claude-duet"
REASON = "duet_credit"
TWINS = {"opus": "opus-t", "fable": "fable-t", "sonnet": "sonnet-t"}
LANE_HEALTH = "http://127.0.0.1:18823/health"     # the seats: credit, usable seats, the promo's end
CHAT_HEALTH = "http://127.0.0.1:18824/health"     # the provider's own door: its kill switch and models
# An opus-t room spent about $12 per active hour (31 rooms, 14 h, 2026-12-31), so a card uses this up in about 8 hours.
USD_PER_CARD = 100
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
    view, models = lane.get("lapsing"), chat.get("models")
    if not isinstance(view, dict) or not isinstance(models, list):
        return None
    lapsing, seats = _number(view.get("h24")), _number(lane.get("seatsUsable"))
    try:
        ends = datetime.fromisoformat(lane["switchOff"]).timestamp()
    except (KeyError, TypeError, ValueError):
        return None
    if lapsing is None or seats is None or lapsing < min_lapse or now >= ends:
        return None
    cap = min(max(1, int(lapsing // USD_PER_CARD)), int(seats // 2))
    return Credit(lapsing, cap, frozenset(m for m in models if isinstance(m, str)))


def _settings() -> Optional[float]:
    """``min_lapse_usd`` while the switch is on, else None. Read on every start, so a change needs no restart."""
    from hermes_cli.config import load_config_readonly
    from hermes_cli.config_backend import ConfigBackendUnavailable
    try:
        cfg = (load_config_readonly().get("kanban") or {}).get("duet_credit")
    except ConfigBackendUnavailable:        # a SystemExit: it would end the tick
        return None
    return _number(cfg.get("min_lapse_usd")) if isinstance(cfg, dict) and cfg.get("enabled") is True else None


def _read_profile() -> _Profile:
    """The bound profile's route. Its cards move only from a shared subscription pool, and only when its first fallback
    is the same model: that is where a refusal in the middle of a run lands. A foreign lane's brain is Claude Code.
    The model is the one the worker runs: startup sends ``model.default`` through the profile's own aliases."""
    from hermes_cli.config import load_config_readonly
    from hermes_cli.fallback_config import get_fallback_chain
    from hermes_cli.model_switch import resolve_startup_model_route
    cfg = load_config_readonly()
    model = cfg.get("model")
    if not isinstance(model, dict) or cfg.get("foreign_lane"):
        return _Profile(None, None)
    provider, served = model.get("provider"), model.get("default")
    started = resolve_startup_model_route(served, current_provider=provider or "", alias_config=cfg,
                                          user_providers=cfg.get("providers"), custom_providers=cfg.get("custom_providers"),
                                          saved=True)
    if started is not None:
        provider, served = started.provider or provider, started.model
    twin = twin_of(served)
    route, chain = health.pool_route(provider), get_fallback_chain(cfg)
    same = route is not None and route[1] is None and bool(chain) and twin_of(chain[0].get("model")) == twin
    return _Profile(provider, twin if same else None)


def _profile(assignee: str) -> _Profile:
    from hermes_cli.config_backend import ConfigBackendUnavailable
    from hermes_cli.kanban_db_dispatch import _worker_profile_scope
    from hermes_cli.profiles import resolve_profile_env
    try:
        home = resolve_profile_env(assignee)
        with _worker_profile_scope(home):
            return route_memo("duet_profile", home, _read_profile)
    except (OSError, ValueError, ConfigBackendUnavailable):   # the last is a SystemExit: it would end the tick
        return _Profile(None, None)


def _is_image(attachment: Any) -> bool:
    """By name too: most images on the board carry no content type (1,161 of 1,936 on 2026-12-31)."""
    kinds = (attachment.content_type, mimetypes.guess_type(attachment.filename)[0])
    return any((kind or "").startswith("image/") for kind in kinds)


def _may_move(conn: sqlite3.Connection, task: Any) -> bool:
    """A plain card that never ran and names no route. A card whose Duet run failed has run, so its retry is normal; a
    start held at the door (``door_held``, no worker pid) ran nowhere and does not count (t_934ff55f)."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_delegations_board import work_policy
    if task.model_override or task.provider_override or task.pin_sub_reason or task.brain:
        return False
    if work_policy(task).unit_runner or _OPT_OUT.search(task.body or ""):
        return False
    if any(run.outcome != "door_held" or run.worker_pid for run in kb.list_runs(conn, task.id)):
        return False
    return not any(map(_is_image, kb.list_attachments(conn, task.id)))


def selection(conn: sqlite3.Connection, task_id: str, assignee: str, host: Any, *, lane: Any, cache: dict,
              now: float, banned: Callable[[str, str, str], bool]) -> Optional[tuple[tuple[str, str], dict]]:
    """``((model, provider), why)`` for a start on the twin, in the shape of the dispatcher's fallback selection; None
    leaves the card on its route. ``host``: the pool host it is placed on, or None. ``lane``: an operator's lane
    override, which is a route somebody chose. ``cache``: the tick's health reads. ``banned``: the dispatcher's
    worker-model ban for a route it picks itself; a profile's standing grant covers the twin of its own model."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_graph import running_rerouted
    from hermes_cli.kanban_loop_host import loops_on_host
    from hermes_cli.model_policy import profile_flagship_allowance
    min_lapse = _settings()
    if min_lapse is None or lane is not None:
        return None
    have = credit(health._fetch(LANE_HEALTH, cache, PROVIDER), health._fetch(CHAT_HEALTH, cache, PROVIDER),
                  min_lapse, now)
    task = kb.get_task(conn, task_id) if have else None
    if have is None or task is None or not _may_move(conn, task):
        return None
    profile, on_duet = _profile(assignee), running_rerouted(conn, REASON)
    if profile.twin not in have.models or on_duet >= have.cap:
        return None
    if banned(task_id, profile.twin, assignee) and not profile_flagship_allowance(assignee, profile.twin):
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
