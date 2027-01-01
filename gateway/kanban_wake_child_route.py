"""The model a kanban boomerang-wake child runs on, and the operator's override of it (t_54bbaca0).

Default (no override anywhere): a WARM wake is a fork of the live parent on the parent's model
(Ace msg 1573512367600308385). A COLD wake (the home chat has no live agent) has no prompt cache to
reuse: it is a fresh child on the written brief, on the parent's route, except that a flagship parent
(Fable, Mythos, Astra) is swapped for the ``opus`` slot (:func:`cold_route`; Ace msg 1585300001263718491).
An override wins over that swap: it is read against the home session's own lane, and a cold wake with no
usable Opus lane still runs its override.

Precedence, first set wins:

1. card: a body line ``wake-model: <slot>`` on the woken card. A model-routing SLOT name only:
   a worker can edit a card body, so the card cannot pick a provider the operator never chose;
2. session: ``delegation.boomerang.wake_child.sessions.<home session id>: <value>``;
3. global: ``delegation.boomerang.wake_child.model`` (lane: ``wake_child.provider``);
4. the parent's route.

Session and global values take a slot, a bare model id or ``provider/model``. ``inherit`` = the parent.
A slot's target id stays whole. Its lane is ``wake_child.provider`` when set; else the parent's when that
lane lists the id and is not a one-seat pin made for another model (``lane_for_child``, t_afe3da49); else
the one ``model.aliases`` names for the slot (:func:`_slot_verdict`, t_e9167996:
a claude-duet home lists no Opus, so ``opus`` runs on the alias's claude-alr). A one-seat lane whose seat
is reserved for Fable lists Opus but answers it 503 ``fable_reserved``: it is passed over (t_a88e2722).

An override that cannot be used (unknown slot or model, a lane that does not list it, an unreadable
value; any MODEL override while a provider routing filter is configured or unreadable) is NOT
dropped: the wake runs on the parent and its line says ``wake-model <x> not usable (<why>)``. An
overridden child is a fresh child (no history) with no fallback chain; any non-success reruns it on
the parent.

``delegation.boomerang.wake_child.fallback`` (a list, same values as ``model``) gives an override its own
chain (t_406e8f48): the dispatcher tries each entry in order after the override's route, and an override that
cannot be used starts on the first entry. With the key set, a flagship parent (Fable, Mythos, Astra) never runs
such a wake: once the chain is spent the home is told which routes were tried. Key absent = the two rules above.
A child the provider's safety filter refuses ends the wake on that route. No child's own fallback list holds a
flagship model (``agent.subagents.card_event``).

Effort: ``wake-effort: <level>`` on the card, ``wake_child.effort_sessions.<home sid>`` and
``wake_child.effort``, same precedence; ``none`` or a ``hermes_constants.VALID_REASONING_EFFORTS``
level. Alone it keeps the parent's model and lane (a changed level runs a fresh child: it changes
the fork's request fingerprint); it reaches the child as ``delegate_task(reasoning_effort=)``.
"""
from __future__ import annotations

import contextvars
import logging
import re
from types import SimpleNamespace
from typing import Any, Iterable, Optional

from agent.fable_seat_route import lane_for_child, on_another_endpoint, wake_lane
from agent.subagents.progress import SUBAGENT_FAILURE_STATUSES, describe_subagent_failure

logger = logging.getLogger(__name__)

_CARD_LINE = re.compile(r"^[ \t]*wake-model:[ \t]*(\S+)[ \t]*$", re.IGNORECASE | re.MULTILINE)
_EFFORT_LINE = re.compile(r"^[ \t]*wake-effort:[ \t]*(\S+)[ \t]*$", re.IGNORECASE | re.MULTILINE)
_PARENT = ("inherit", "parent")

def _efforts() -> tuple:
    """Every level the runtime accepts: ``none`` plus ``VALID_REASONING_EFFORTS`` (not restated)."""
    from hermes_constants import VALID_REASONING_EFFORTS

    return ("none", *VALID_REASONING_EFFORTS)
# Parent attributes a pinned provider resets (tools/delegate_tool_config._ROUTING_FILTER_DEFAULTS).
_FILTERS = ("providers_allowed", "providers_ignored", "providers_order", "provider_sort",
            "provider_require_parameters", "provider_data_collection")
_EMPTY = (None, "", False, [], (), {})

#: The resolved override of the wake whose child runs in this context (set by the dispatcher;
#: ``asyncio.to_thread`` copies it into the worker thread). None = the parent's route.
CURRENT_ROUTE: contextvars.ContextVar = contextvars.ContextVar("wake_child_route", default=None)


class Unusable(ValueError):
    """An override value that cannot be used; ``str(exc)`` is the reason for the wake line."""


def card_wake_model(body: Any) -> Optional[str]:
    """The ``wake-model:`` value on a card body (the last such line), else None."""
    found = _CARD_LINE.findall(body) if isinstance(body, str) else []
    return found[-1] if found else None


def card_wake_effort(body: Any) -> Optional[str]:
    """The ``wake-effort:`` value on a card body (the last such line), else None."""
    found = _EFFORT_LINE.findall(body) if isinstance(body, str) else []
    return found[-1] if found else None


def requested_effort(card_value: Optional[str], home_sids: Any,
                     delegation_cfg: Optional[dict] = None) -> tuple[Any, Optional[str]]:
    """``(value, source)`` of the first effort override (card, session, global), else ``(None, None)``."""
    return requested(card_value, home_sids, delegation_cfg, key="effort", sessions_key="effort_sessions")


def resolve_effort(value: Any, *, source: str = "") -> Optional[str]:
    """The effort word for an override value (``none`` or a ``VALID_REASONING_EFFORTS`` level), None
    for the parent's effort (no value or ``inherit``). Raises :class:`Unusable` for anything else: a
    fixed word list, so a card line cannot send anything but a known effort."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise Unusable(f"unreadable {source or 'config'} value {type(value).__name__}")
    word = value.strip().lower()
    if not word or word in _PARENT:
        return None
    if word not in _efforts():
        raise Unusable(f"effort must be one of {'|'.join(_efforts())}")
    return word


def same_effort(effort: str, parent: Any) -> bool:
    from hermes_constants import parse_reasoning_effort

    return parse_reasoning_effort(effort) == getattr(parent, "reasoning_config", None)


def _delegation_cfg() -> dict:
    from agent.subagents.config import _load_config

    cfg = _load_config()
    return cfg if isinstance(cfg, dict) else {}


def wake_child_cfg(delegation_cfg: Optional[dict] = None) -> dict:
    """The ``delegation.boomerang.wake_child`` mapping; ``{}`` when absent. A section that is set but
    is not a mapping raises :class:`Unusable` (surfaced like a bad value inside it)."""
    cfg = _delegation_cfg() if delegation_cfg is None else delegation_cfg
    boom = cfg.get("boomerang") if isinstance(cfg, dict) else None
    wc = boom.get("wake_child") if isinstance(boom, dict) else None
    if wc is not None and not isinstance(wc, dict):
        raise Unusable(f"unreadable wake_child section {type(wc).__name__}")
    return wc or {}


def requested(card_value: Optional[str], home_sids: Any, delegation_cfg: Optional[dict] = None, *,
              key: str = "model", sessions_key: str = "sessions") -> tuple[Any, Optional[str]]:
    """``(value, source)`` of the first override set (card, session, global), or ``(None, None)``.

    ``home_sids``: the home session ids to look the session override up by, resolved id first
    (one id or an iterable). A set value that is not a non-empty string is returned as is, so
    :func:`resolve_route` reports it unusable instead of skipping it."""
    wc = wake_child_cfg(delegation_cfg)
    sessions = wc.get(sessions_key)
    ids: Iterable = (home_sids,) if isinstance(home_sids, str) or home_sids is None else home_sids
    session_value = None
    if isinstance(sessions, dict):
        session_value = next((sessions[s] for s in (str(i) for i in ids if i) if s in sessions), None)
    for value, source in ((card_value, "card"), (session_value, "session"), (wc.get(key), "global")):
        if source == "session" and sessions is not None and not isinstance(sessions, dict):
            raise Unusable(f"unreadable {sessions_key} map {type(sessions).__name__}")
        if value is None or (isinstance(value, str) and not value.strip()):
            continue
        return (value.strip() if isinstance(value, str) else value), source
    return None, None


def shown(value: Any) -> str:   # a value echoed to the home line (card comment 443064 item 4)
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9._:/-]{1,64}", value) else "<invalid value>"


def read_provider_routing() -> Any:
    """The config's ``provider_routing`` (None when absent); a read error raises, never ``{}``."""
    from gateway.run import _gateway_config_home
    from hermes_cli.config_effective import load_user_config_effective

    return load_user_config_effective(_gateway_config_home() / "config.yaml", fail_closed=True).get("provider_routing")


def _refuse_if_filtered(parent: Any, live_routing: Any) -> None:
    """A model override pins a provider, which resets the parent's routing/privacy filters: refuse it
    while ANY filter is configured (a non-empty ``provider_routing`` key in the config or the
    gateway's in-memory copy, ``models`` included, or a filter attribute on the parent)."""
    try:
        sources = (read_provider_routing(), live_routing)
        if not all(src is None or isinstance(src, dict) for src in sources):
            raise TypeError("provider_routing is not a mapping")
    except Exception as exc:
        raise Unusable("provider routing could not be read") from exc
    if (any(v not in _EMPTY for src in sources if src for v in src.values())
            or any(getattr(parent, a, None) not in _EMPTY for a in _FILTERS)):
        raise Unusable("provider routing filters are configured")


#: Stands in for ``model.provider`` while the alias table is read, to tell an inherited provider from a named one.
_INHERITED = "<model.provider>"


def _slot_alias(slot: str) -> Any:
    """The operator's alias row for ``slot``, or None when there is none or it names no provider: the loader
    fills that one in with the profile's ``model.provider``, a lane nobody named for the slot (Prism f75a7bc17581)."""
    from hermes_cli.config import load_config
    from hermes_cli.model_switch import _load_direct_aliases

    cfg = load_config()
    if isinstance(cfg.get("model"), dict):
        cfg = {**cfg, "model": {**cfg["model"], "provider": _INHERITED}}
    alias = _load_direct_aliases(cfg)[0].get(slot)
    return None if alias is None or alias.provider == _INHERITED else alias


def _alias_lane(slot: str) -> str:
    """The lane the operator's ``model.aliases`` names for ``slot``, else "". An alias with its own
    endpoint names no lane: a wake child is pinned by provider only."""
    alias = _slot_alias(slot)
    lane = str(alias.provider or "").strip().lower() if alias and not alias.base_url else ""
    return "" if lane in ("custom", "auto") else lane


def _reserved(verdict: Any) -> bool:
    """The lane lists the model, but its one seat is held for Fable and refuses it (t_a88e2722)."""
    from hermes_cli.kanban_provider_health import seat_fable_reserved

    return verdict.ok and seat_fable_reserved(verdict.provider, verdict.model)


def _slot_verdict(slot: str, model_id: str, wc_lane: str, lane: str) -> tuple[Any, bool]:
    """``(verdict, usable)`` of a slot on ``lane`` (``wake_child.provider``, else the parent's), else on
    the lane ``model.aliases`` names for it (never when ``wake_child.provider`` names one).

    A lane the config names for the slot is also used while its model list cannot be read
    (``unverifiable``): that says nothing about the model, and a child that fails there is rerun on
    the parent with its own line. The parent's lane is not: it may serve another vendor. Nor is
    ``wake_child.provider: auto``, which names no lane (Prism cfdbf7db2a60)."""
    from hermes_cli.model_registry import resolve

    verdict = resolve(lane or None, model_id, resolve_aliases=False)
    if verdict.verified and not _reserved(verdict):
        return verdict, True
    configured = wc_lane.lower() or _alias_lane(slot)
    if configured and configured != verdict.provider:
        other = resolve(configured, model_id, resolve_aliases=False)
        if other.ok:   # held for Fable: still the verdict, so the refusal names the lane that is held
            return other, not _reserved(other)
    return verdict, configured not in ("", "auto") and configured == verdict.provider and verdict.ok


def resolve_route(value: Any, parent_provider: Optional[str], *, source: str = "", task_id: str = "",
                  delegation_cfg: Optional[dict] = None, parent: Any = None,
                  live_routing: Any = None) -> Optional[dict]:
    """``{"model", "provider", "label", "source"}`` for an override value, or None for the parent's
    route (no value or ``inherit``). Raises :class:`Unusable` for a value that cannot be used."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise Unusable(f"unreadable {source or 'config'} value {type(value).__name__}")
    spec = value.strip()
    if not spec or spec.lower() in _PARENT:
        return None
    from hermes_cli.model_registry import resolve, slot_view

    slots = slot_view()
    wc_lane = str(wake_child_cfg(delegation_cfg).get("provider") or "").strip()
    lane = wc_lane or str(parent_provider or "").strip()
    if spec in slots:
        model_id = slots[spec]              # a slot's target is one model id, never split (Prism bd8cd36ed8a8)
    elif source == "card":
        raise Unusable("the card line takes a model-routing slot name only")
    elif "/" in spec:
        lane, model_id = spec.split("/", 1)   # an explicit provider/model (operator config)
        model_id = slots.get(model_id, model_id)
    else:
        model_id = spec
    try:
        if not wc_lane and (spec in slots or "/" not in spec):   # the lane is the parent's, not one the operator named
            home_model = getattr(parent, "_wake_home_model", None) or getattr(parent, "model", None)
            lane = lane_for_child(lane, home_model, model_id)
        if spec in slots:
            verdict, usable = _slot_verdict(spec, model_id, wc_lane, lane)
        else:
            verdict = resolve(lane or None, model_id, resolve_aliases=False)
            usable = verdict.verified   # only a model its lane lists
    except Exception as exc:
        raise Unusable(f"not resolvable: {exc}") from exc
    reserved = _reserved(verdict)
    if reserved or not usable:
        raise Unusable(f"{'fable_reserved' if reserved else verdict.reason}: {shown(verdict.model)} on {shown(verdict.provider) if verdict.provider else 'no lane'}")
    # Prism 3d5c62bd0009 / card comment 443064: never drop the parent's routing or privacy filters.
    _refuse_if_filtered(parent, live_routing)
    return {"model": verdict.model, "provider": verdict.provider, "label": spec, "source": source}


def fallback_chain(lane: Optional[str], *, parent: Any = None, live_routing: Any = None) -> Optional[list]:
    """The usable routes of ``wake_child.fallback``, in order; None when the key is absent (or the section
    cannot be read). An entry that cannot be used, or names a flagship model, is skipped with one warning."""
    from hermes_cli.model_policy import flagship_model_match

    try:
        entries = wake_child_cfg().get("fallback")
    except Exception:   # health: allow BLE001 -- an unreadable config never drops the wake
        return None   # the model override's own line already reports an unreadable section
    if entries is None:
        return None
    if not isinstance(entries, list):
        logger.warning("kanban boomerang-wake: wake_child.fallback is not a list (%s); no fallback route",
                       type(entries).__name__)
        return []
    chain = []
    for entry in entries:
        try:
            route = resolve_route(entry, lane, source="fallback", parent=parent, live_routing=live_routing)
            if route is None:
                raise Unusable("names no model")
            if flagship_model_match(route["model"], {}):
                raise Unusable("a flagship model is never a wake fallback")
        except Exception as exc:   # health: allow BLE001 -- one bad entry never drops the wake or the next entry
            logger.warning("kanban boomerang-wake: wake_child.fallback entry %s skipped (%s)", shown(entry), exc)
            continue
        chain.append(route)
    return chain


def ran_on(parent: Any) -> str:
    return f"{getattr(parent, 'provider', None) or '?'}/{getattr(parent, 'model', None) or '?'}"


def route_name(route: dict) -> str:
    return f"{shown(route['provider'])}/{shown(route['model'])}"


def attempt_name(route: dict) -> str:
    """An override as the home line names it: its route when a chain is set, else the value as written."""
    if not route.get("model"):
        return f"wake-effort {route.get('effort')}"
    return f"wake-model {shown(route['label']) if route.get('chain') is None else route_name(route)}"


def next_route(route: dict, parent: Any) -> tuple[Optional[dict], bool, str]:
    """``(next, barred, ending)`` once ``route`` failed or was not usable. ``next``: the next chain entry (one
    equal to the route that just failed is passed over), None = the parent's route. ``barred``: a configured
    chain is spent and the parent is a flagship (or has no usable lane), so nothing more may run. ``ending``:
    how the home line ends."""
    from hermes_cli.model_policy import flagship_model_match

    chain = route.get("chain")
    while chain:
        step = chain.pop(0)
        if (step["provider"], step["model"]) != (route.get("provider"), route.get("model")):
            return step, False, f", ran on fallback {route_name(step)}"
    if chain is not None and (getattr(parent, "_cold_refusal", None)
                              or flagship_model_match(getattr(parent, "model", None), {})):
        return None, True, f"; not run on flagship parent {ran_on(parent)}"
    return None, False, f", ran on parent {ran_on(parent)}"


def planned(line: str) -> str:
    """``line`` as logged BEFORE the next route starts: its start can still be refused (t_5f9a53d4)."""
    return re.sub(r", ran (on|at) ", r", to run \1 ", line)


def no_helper_note(note: str, tried: bool, interrupted: bool = False) -> str:
    """The home's note once the parent's fork was refused: the ``ran on parent`` / ``ran at the parent's
    effort`` it was written with did not happen. ``tried``: another route's helper did run, so the line says where none did.
    ``interrupted``: the parent's helper did run, and it was its one rerun that was refused (Prism ee7004fc3c16)."""
    if interrupted:
        return f"{note}; that helper was interrupted and not run again, the home chat took the wake"
    parent = re.search(r", ran on parent ([^\s;]+)", note)
    where = f" on parent {parent[1]}" if parent and tried else ""
    said = re.sub(r", ran (?:on parent [^\s;]+|at the parent's effort)", "", note)
    return f"{said}; no helper ran{where}, the home chat took the wake"


def apply_chain(out: dict, bad: Optional[str], lane: Optional[str], *, parent: Any, live_routing: Any) -> list:
    """Put the configured chain on the wake's route ``out``. ``bad``: why its model override is not usable; the
    wake then starts on the next route. Returns the note for the home ([] when the override is usable). With no
    route left, ``out["fell_back"]`` holds the note and :func:`start_refusal` keeps the child from starting."""
    chain = fallback_chain(lane, parent=parent, live_routing=live_routing)
    if chain is not None:
        out["chain"] = chain
    if not bad:
        return []
    step, barred, ending = next_route(out, parent)
    out.update({"fell_back": bad + ending} if barred else step or {})
    return [bad + ending]


def start_refusal(route: Optional[dict], parent: Any) -> Optional[str]:
    """Why no child may start: no usable route is left for the override, or (t_fdefac57) a cold flagship
    parent has no Opus lane and no model override runs the wake off it."""
    if route and route.get("fell_back"):
        return "no usable model for the wake child"
    return None if route and route.get("model") else getattr(parent, "_cold_refusal", None)


#: The slot a cold wake runs on. A slot name, never an id: a rollout moves it.
COLD_WAKE_SLOT = "opus"


class NoColdLane(RuntimeError):
    """A flagship session's cold wake has no usable Opus lane; it is never run on the flagship."""


def session_of(model: Any, runtime: dict) -> SimpleNamespace:
    """A home session with no live agent, as the lane rules of ``agent.fable_seat_route`` read one."""
    return SimpleNamespace(**{"provider": None, "base_url": None, "api_mode": None, **runtime, "model": model})


def cold_route(model: Any, runtime: dict, chain: Optional[list],
               live_routing: Any = None) -> tuple[Any, dict, Optional[list]]:
    """``(model, runtime, chain)`` of a cold wake, from the home session's (t_fdefac57).

    Only a flagship session (Fable, Mythos, Astra) is re-routed; any other keeps its model and lane, and its chain
    loses the flagship rungs (t_c5b7a0f1).
    The re-routed model is the ``opus`` slot, on the session's own lane (a one-seat pin: the lane
    :func:`lane_for_child` gives) when that lane runs the same vendor and does not refuse the id (nor holds its
    one seat for Fable), else on the lane ``model.aliases`` names for ``opus``. It moves to no other lane while
    provider routing filters are configured: that lane would drop them. The chain is the gateway's,
    re-aimed at the slot like any pinned child's, minus every flagship rung. With no usable Opus lane this
    raises :class:`NoColdLane`. A home with no ``opus`` slot is unchanged.
    """
    from gateway.run import _resolve_runtime_agent_kwargs_for_provider
    from agent.subagents.card_event import without_flagships
    from hermes_cli.fallback_config import remodel_chain_for_child
    from hermes_cli.model_normalize import detect_vendor
    from hermes_cli.model_policy import flagship_model_match
    from hermes_cli.model_registry import resolve, slot_resolve

    model_id, slot = slot_resolve(COLD_WAKE_SLOT)
    if not flagship_model_match(model, {}):
        return model, runtime, without_flagships(chain)
    if not slot or not model_id:
        return model, runtime, chain

    def lane_of(rt: dict) -> str:
        return str(rt.get("requested_provider") or rt.get("provider") or "")

    same_vendor = detect_vendor(str(slot_resolve(model)[0] or "")) == detect_vendor(model_id)
    home_lane = lane_of(runtime)
    lane = lane_for_child(home_lane, model, model_id)
    # A chat on its own endpoint is on no seat, whatever its lane is called: it stays there.
    elsewhere = lane != home_lane and on_another_endpoint(session_of(model, runtime), home_lane)
    if elsewhere:
        lane = home_lane
    # Another vendor's lane is never asked for its model list: that can be a network read. Nor is the seat asked
    # for a chat on its own endpoint: its list says nothing of that endpoint.
    own = resolve(lane, model_id, resolve_aliases=False) if same_vendor and not elsewhere else None
    usable = (same_vendor and elsewhere) or (own is not None and own.ok and not _reserved(own))
    if not usable or lane != home_lane:
        try:
            _refuse_if_filtered(None, live_routing)
            runtime = (_resolve_runtime_agent_kwargs_for_provider(lane, target_model=model_id) if usable
                       else _configured_slot_runtime(model_id))
        except Exception as exc:
            raise NoColdLane(f"cold wake: no usable lane for the {slot} slot ({exc}); "
                             f"not run on {shown(model)}") from exc
    if chain:
        chain = without_flagships(remodel_chain_for_child(
            chain, child_provider=lane_of(runtime), child_model=slot, owner="cold wake")) or None
    return slot, runtime, chain


def _configured_slot_runtime(model_id: str) -> dict:
    """Runtime kwargs of the lane ``model.aliases`` names for :data:`COLD_WAKE_SLOT`."""
    from gateway.run import _resolve_runtime_agent_kwargs_for_provider
    from hermes_cli.kanban_provider_health import seat_fable_reserved

    alias = _slot_alias(COLD_WAKE_SLOT)
    if alias is None or str(alias.provider or "").strip().lower() in ("", "auto"):
        raise Unusable(f"model.aliases names no lane for {COLD_WAKE_SLOT}")
    if seat_fable_reserved(alias.provider, model_id):
        raise Unusable(f"fable_reserved: {shown(model_id)} on {shown(alias.provider)}")
    return _resolve_runtime_agent_kwargs_for_provider(alias.provider, target_model=model_id)


def naming_moved(live: dict) -> dict:
    """``live``, its note naming the route the parent's helper ended on when its own list moved it (t_c5b7a0f1)."""
    from gateway.kanban_wake_queue import moved_to

    note, to = live.get("wake_model_fallback"), moved_to()
    if not note or not to:
        return live
    return {**live, "wake_model_fallback": re.sub(r", ran on parent [^\s;]+", lambda m: f"{m[0]} and then on {to}", note)}


def refused_reason(entry: dict, status: str) -> str:
    """The owner line for a child the provider's safety filter refused: what was lost, on which route, the card's
    unchanged state (the deadman still covers it) and the command to read it by hand."""
    from hermes_cli.kanban_db import render_operator_command

    tid = str(entry.get("task_id") or "?")
    cmd = render_operator_command(str(entry.get("board") or "default"), "show", tid)
    where = f" on {entry['child_route']}" if entry.get("child_route") else ""
    return (f"child refused by the model provider's safety filter{where}; the {entry.get('row') or 'wake'} on {tid} "
            f"was not read and the card stays {status}. Read it yourself: {cmd}")


def child_text(result: dict) -> str:
    """What a finished child left for the home: its answer, or why it failed in the shared words (never the chat
    copy it wrote about itself, which names its seat and says to pick another model; t_afe3da49)."""
    text = result.get("summary") or result.get("error") or ""
    if result.get("status") in SUBAGENT_FAILURE_STATUSES:
        return describe_subagent_failure(result.get("failure_reason"), text)
    return str(text)


def delegate_kwargs(route: Optional[dict], mode: str) -> dict:
    """``delegate_task`` kwargs. ``mode == "fork"`` with no model override: a fork on the parent's
    route. Any other mode: a fresh child (none of the parent's history) on the parent's route and
    chain, or on the model override pinned with NO fallback chain of its own (its failure falls back
    to the parent's route). Never a fold of the parent (t_cbd87e59). An effort override
    (``route["effort"]``) rides along either way."""
    effort = {"reasoning_effort": route["effort"]} if route and route.get("effort") else {}
    if not route or not route.get("model"):
        if mode == "fork":
            return {"inherit_context": True, "inherit_mode": "fork", **effort}
        return {"parent_route_only": True, **effort}
    creds = {"provider": route["provider"], "model": route["model"], "base_url": "", "api_key": "",
             "api_mode": "", "fallback_providers": []}
    return {"model": route["model"], "provider": route["provider"], "credentials_cfg": creds, **effort}
