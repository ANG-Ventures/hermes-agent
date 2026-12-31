"""Shared worker-model policy for Kanban creation and dispatch.

Main's configurable flagship ban (``kanban.banned_worker_model_substrings``)
is the ONE predicate.  The batch/lane routing helpers further down layer on
top of it (alias canonicalisation, route classification, audit text) and never
define a second ban list.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, NamedTuple, Optional

from agent.lane_facts import _current_seats, lane_of, pools
from agent.relay_lanes import box_pin
from hermes_cli.kanban_tick_steps import route_memo


# Mythos carries Fable's worker and cron restrictions (Ace M1 A, 2026-12-16, t_0b70dfb6).
FLAGSHIP_MODEL_SUBSTRINGS = ("fable", "astra", "mythos")
FLAGSHIP_OVERRIDE_COMMENT_PREFIX = "flagship override:"
FLAGSHIP_REFUSAL_COMMENT_PREFIX = "flagship dispatch refused:"


def banned_worker_model_substrings(
    config: Optional[Mapping[str, Any]] = None,
) -> tuple[str, ...]:
    """Return the configured case-insensitive worker-model ban list."""
    if config is None:
        try:
            from hermes_cli.config import load_config

            loaded = load_config()
            config = loaded if isinstance(loaded, Mapping) else {}
        except Exception:
            config = {}
    kanban = config.get("kanban", {}) if isinstance(config, Mapping) else {}
    configured = (
        kanban.get("banned_worker_model_substrings")
        if isinstance(kanban, Mapping)
        else None
    )
    if configured is None:
        return FLAGSHIP_MODEL_SUBSTRINGS
    if not isinstance(configured, (list, tuple)):
        return FLAGSHIP_MODEL_SUBSTRINGS
    normalized = tuple(
        str(item).strip().casefold()
        for item in configured
        if str(item).strip()
    )
    return normalized or FLAGSHIP_MODEL_SUBSTRINGS


def profile_flagship_allowance(
    assignee: Optional[str],
    model: Optional[str],
    config: Optional[Mapping[str, Any]] = None,
) -> Optional[str]:
    """The standing reason ``kanban.flagship_profile_allowances`` records for
    ``assignee``'s profile DEFAULT route, or ``None``.

    A per-profile grant written once by the operator in the root config (a
    file no caller can write through a kanban verb), e.g. Tiresias on Fable
    per Ace's PRD-astrology-tiresias D1 ruling. It admits only a RESOLVED
    flagship default: an unresolved route still fails closed, and a pin or
    lane model is never covered (callers consult it on the profile-default
    branch only). Every other flagship-default profile stays refused.
    """
    if assignee_route_unresolved(model) or not flagship_model_match(model, config):
        return None
    if config is None:
        # The ROOT config (the dispatcher's), never the caller's profile
        # config: a profile cannot grant its own route.
        try:
            from hermes_constants import get_default_hermes_root

            config = _profile_effective_config(get_default_hermes_root() / "config.yaml")
        except Exception:
            config = {}
    kanban = config.get("kanban", {}) if isinstance(config, Mapping) else {}
    grants = (
        kanban.get("flagship_profile_allowances")
        if isinstance(kanban, Mapping)
        else None
    )
    if not isinstance(grants, Mapping):
        return None
    name = str(assignee or "").strip()
    reason = grants.get(name) if name else None
    reason = str(reason).strip() if isinstance(reason, str) else ""
    return reason or None


def flagship_model_match(
    model: Optional[str],
    config: Optional[Mapping[str, Any]] = None,
    provider: Optional[str] = None,
) -> Optional[str]:
    """Return the banned substring matched by ``model``, else ``"tier: flagship"`` when its registry
    row says so, else ``None``.

    A slot name (``opus``) is also matched as the id it resolves to, so a slot pin cannot step
    around the ban. A list the operator configured is the whole ban: the tier then adds nothing.
    The tier is read for the id ``provider`` would send; without one, for what any provider would."""
    folded = (model or "").casefold()
    if not folded:
        return None
    from hermes_cli.model_registry import registry_tier, slot_resolve
    resolved = slot_resolve(model)[0]
    names = (folded, str(resolved or "").casefold())
    banned = banned_worker_model_substrings(config)
    word = next((part for part in banned if any(part in n for n in names)), None)
    # Identity, not equality: the constant itself comes back only when no list is configured.
    if word or banned is not FLAGSHIP_MODEL_SUBSTRINGS:
        return word
    return "tier: flagship" if registry_tier(resolved, provider) == "flagship" else None


def flagship_model_error(model: str) -> str:
    # Name the slots, never an id: an id in this text retires (it said gpt-5.6-sol long after that
    # id was retired; t_91d3ca1d).
    return (
        f"flagship model '{model}' is orchestrator-only (Ace 2026-09-17). "
        "Workers: the opus slot on claude-apr, or the sol slot on openai-codex "
        "when Claude is capped. Override with --allow-flagship \"<reason>\" "
        "(logged)."
    )


def validate_worker_model(
    model: Optional[str],
    *,
    allow_flagship_reason: Optional[str] = None,
    config: Optional[Mapping[str, Any]] = None,
) -> Optional[str]:
    """Validate a worker model and return a normalized override reason."""
    if not flagship_model_match(model, config):
        return None
    reason = (allow_flagship_reason or "").strip()
    if not reason:
        raise ValueError(flagship_model_error(str(model)))
    return reason


def override_comment(reason: str) -> str:
    return f"{FLAGSHIP_OVERRIDE_COMMENT_PREFIX} {reason.strip()}"


FLAGSHIP_AUTHORITY_ERROR = (
    "allow_flagship is operator/orchestrator-only; ask Apollo to assign"
)


class FlagshipAssigneeRefused(ValueError):
    """A flagship route (a flagship ``--model``, or an assignee whose profile
    default is one) was asked for without an authorized reason."""


def flagship_actor(explicit: Optional[str] = None) -> str:
    """The ONE actor definition (t_9e7ba884): the explicit override author a
    caller passes, else the acting identity the way ``kanban comment``
    persists it (``verified_profile_author``: a dispatched worker is its own
    profile; an unproven operator name is ``unverified:<name>``). Never a
    literal ``operator``.

    An explicit actor is a CLAIM, not a proof: it is accepted only when the
    caller could persist that label as itself (``operator_label_proven``,
    the same proof ``verified_profile_author`` demands of an implicit one).
    Otherwise it is discarded and the caller's own verified identity is used,
    so an unproven process cannot mint a trusted row by naming ``apollo``
    (Prism c5514fd79fb5)."""
    from hermes_cli.kanban_identity import operator_label_proven, verified_profile_author
    from hermes_cli.profiles import current_profile_name

    claimed = str(explicit or "").strip()
    if claimed and operator_label_proven(claimed):
        return claimed
    return verified_profile_author(current_profile_name("user") or "user")


def flagship_authority(actor: Optional[str]) -> bool:
    """The ONE definition of flagship authority: ``actor`` is an operator
    label (``is_operator_label``) and this process is not a dispatched worker.
    A worker is recognised by EITHER signal: the env marker (so an inheriting
    subprocess fails closed) OR a dispatched worker in the process ancestry
    (``worker_ancestor_profile``: the ``task_runs`` row whose ``worker_pid``
    is this process, a parent, or its session id). The env marker alone is
    removable (``env -u HERMES_KANBAN_TASK``, Prism 5e978e7740dd); the
    ancestry is the same evidence ``verified_profile_author`` already walks.
    Every write path grants a reason through it; the read side
    (``kanban_db._card_flagship_authorized``) trusts exactly the authors it
    admits, so a recorded override is always one dispatch honours."""
    from hermes_cli.kanban_identity import is_operator_label, worker_ancestor_profile
    from hermes_cli.kanban_worker_policy import is_dispatched_worker

    if not is_operator_label(actor) or is_dispatched_worker():
        return False
    return worker_ancestor_profile() is None


def require_flagship_authority(
    reason: Optional[str], actor: Optional[str] = None,
) -> tuple[str, str]:
    """``(actor, reason)`` a flagship override may be recorded under, or
    ``("", "")`` when no reason was given. ``actor`` is resolved with
    :func:`flagship_actor`; raises :class:`FlagshipAssigneeRefused` when it
    holds no flagship authority. Call it BEFORE any mutation."""
    reason = (reason or "").strip()
    if not reason:
        return "", ""
    actor = flagship_actor(actor)
    if not flagship_authority(actor):
        raise FlagshipAssigneeRefused(FLAGSHIP_AUTHORITY_ERROR)
    return actor, reason


def _profile_effective_config(config_path: Any) -> dict:
    """``config_path`` the way worker startup (``load_cli_config``) sees it:
    root-model normalization, ``${VAR}`` expansion, then the managed overlay.
    The parsed file is mtime-cached; expansion and overlay run per call so an
    env or managed-scope change is never served stale."""
    import copy

    from hermes_cli.config import (
        _expand_env_vars,
        _normalize_root_model_keys,
        read_user_config_raw,
    )
    from hermes_cli import managed_scope
    from hermes_cli.profiles import _cached_profile_read

    parsed = _cached_profile_read(
        config_path, "config-effective-src",
        lambda: _normalize_root_model_keys(read_user_config_raw(config_path)),
    )
    cfg = _expand_env_vars(copy.deepcopy(parsed or {}))
    return managed_scope.apply_managed_overlay(cfg if isinstance(cfg, dict) else {})


def assignee_default_model(assignee: Optional[str]) -> Optional[str]:
    """The model an unpinned worker on ``assignee`` will RUN (fail-soft ``None``).

    The profile's effective ``model.default`` (``${VAR}`` expanded, managed
    overlay applied), resolved through that profile's own ``model_aliases`` /
    ``model.aliases`` the way worker startup does (Prism 22663f69a1d3,
    9e7596b4c0ed). ``${VAR}`` refs and aliases resolve under the ASSIGNEE's
    secret scope (its ``.env`` + secret sources), bound by the same helper the
    dispatcher uses for the worker's spawn env, never the caller's env
    (Prism 858c7319e28f, 13a34c96f1e2). A missing profile or the human
    sentinel resolves to ``None`` (no route to gate). Any error reading an
    EXISTING profile (OSError, bad YAML, scope bind) is an unknown route and
    returns the unresolved sentinel, which the gate fails closed on (Prism r8
    7018f089fcce): "could not read" must never mean "nothing to gate".
    """
    name = str(assignee or "").strip()
    if not name or name == "human" or name.startswith("human:"):
        return None
    from hermes_cli.profiles import resolve_profile_env

    try:
        home = resolve_profile_env(name)
    except (FileNotFoundError, ValueError):
        return None  # no such (or no valid) profile: no route to gate
    try:
        from hermes_cli.kanban_db_dispatch import _worker_profile_scope

        def resolve() -> Optional[str]:
            with _worker_profile_scope(home, bind_home=False):
                return _resolve_profile_default_model(home)
        return route_memo("profile_default_model", home, resolve)     # a read that raised is not kept
    except Exception as exc:
        return f"{UNRESOLVED_ROUTE_PREFIX} {type(exc).__name__} reading {name} config>"


def _resolve_profile_default_model(profile_home: str) -> Optional[str]:
    from pathlib import Path

    cfg = _profile_effective_config(Path(profile_home) / "config.yaml")
    section = cfg.get("model")
    if isinstance(section, str):
        model = section
    elif isinstance(section, dict):
        model = section.get("default") or section.get("model")
    else:
        model = None
    model = str(model or "").strip()
    provider = section.get("provider") if isinstance(section, dict) else None
    provider = str(provider or "").strip()
    hit = _alias_hit(cfg, model, profile_home) if model else None
    if hit is not None and hit.from_plugin:
        # Startup asks the plugins before it reads the default as a provider's name.
        return hit.model
    if not model or _names_the_provider(cfg, model, provider):
        # Worker startup adopts the named provider's default_model when
        # model.default is empty (cli_agent_setup_mixin), so that IS the route
        # (Prism r6 7018f089fcce). It does the same when model.default is
        # just the provider's slug / display name (Prism 10d1b746c9aa:
        # ``default: fleet, provider: fleet`` runs the entry's default_model,
        # not a model called "fleet"). A provider with no findable default is
        # an unknown route and fails closed.
        if not provider or provider.casefold() == "auto":
            return None
        model = _provider_default_model(cfg, provider)
        if not model:
            return f"{UNRESOLVED_ROUTE_PREFIX} provider {provider!r} names no default_model>"
        # Startup adopts default_model literally, never through model aliases
        # (Prism r9 00f1687144ac).
        return model
    return _alias_model(hit, model)


def _names_the_provider(cfg: Mapping[str, Any], model: str, provider: str) -> bool:
    """True when ``model`` is the provider's own name rather than a model id:
    the configured ``provider`` string itself, or any identity of the custom
    entry startup resolves it to (display name, config key, ``custom:`` slug;
    ``custom_provider_aliases``), the test ``cli_agent_setup_mixin`` applies
    before substituting the entry's ``default_model``."""
    if not provider or provider.casefold() == "auto":
        return False
    if model.casefold() == provider.casefold():
        return True
    from hermes_cli.providers import custom_provider_aliases
    from hermes_cli.runtime_provider_custom import _get_named_custom_provider

    entry = _get_named_custom_provider(provider, dict(cfg))
    if not entry:
        return False
    return model.strip().lower() in custom_provider_aliases(
        str(entry.get("name") or ""), str(entry.get("provider_key") or ""))


def _alias_hit(cfg: Mapping[str, Any], model: str, profile_home: str) -> Any:
    """The ``DirectAlias`` that ``model`` names in the profile's
    ``model_aliases`` / ``model.aliases`` or its provider plugins' alias hooks,
    else ``None``: ``startup_alias_for``, the lookup worker startup resolves
    ``-m`` through. The callers' scope leaves the CALLER's home bound, so the
    assignee's is bound here: the hooks that count are the ones the worker
    will load."""
    from agent.runtime_scope import bind_profile_scope
    from hermes_cli.model_switch import startup_alias_for
    from hermes_cli.providers import custom_provider_ids

    with bind_profile_scope(profile_home, hydrate_secrets=False):
        return startup_alias_for(
            model, dict(cfg), custom_provider_ids(cfg.get("providers"), cfg.get("custom_providers")))


def validate_worker_alias_pin(assignee, model, provider):
    """An assignee-only alias cannot authorize a pin. Require a concrete,
    audited provider on the board; an explicit provider wins at startup.
    """
    if provider or not _runs_as_worker(assignee):
        return
    from hermes_cli.profiles import resolve_profile_env
    from hermes_cli.kanban_db_dispatch import _worker_profile_scope
    from hermes_cli.kanban_native_worker import worker_command

    try:
        home = resolve_profile_env(assignee)
    except (FileNotFoundError, ValueError):
        return
    from hermes_cli.config_backend import ConfigBackendUnavailable
    try:
        if worker_command(home) is None:
            with _worker_profile_scope(home):
                validate_profile_alias_pin(home, model)
    except ConfigBackendUnavailable:
        # A write can proceed: preflight rechecks before launch and defers outages.
        return


def validate_profile_alias_pin(home, model):
    """Check a chat worker's alias inside its bound profile scope."""
    from pathlib import Path

    try:
        cfg = _profile_effective_config(Path(home) / "config.yaml")
    except Exception:
        # The flagship gate reports unreadable profiles as unresolved routes.
        return
    section = cfg.get("model") or {}
    raw = model or (section if isinstance(section, str) else section.get("default") or section.get("model"))
    hit = _alias_hit(cfg, raw, home) if isinstance(raw, str) and raw else None
    if hit is not None:
        validate_route_provider(hit.model, hit.provider)


def _alias_model(hit: Any, model: str) -> str:
    if hit is not None and str(hit.model or "").strip():
        return str(hit.model).strip()
    return model


def assignee_pinned_model(assignee: Optional[str], model: Optional[str]) -> Optional[str]:
    """The model a worker on ``assignee`` RUNS for the stored pin ``model``.

    The dispatcher passes a pin as ``-m <model>`` and worker startup resolves
    it through the WORKER's own ``model_aliases`` / ``model.aliases``
    (``resolve_startup_model_route``), so a profile aliasing
    ``claude-opus-5-5`` to a flagship runs the flagship from an Opus pin
    (Prism a1f3096286e2). Resolved in the assignee's scope exactly like
    :func:`assignee_default_model`; returns the pin itself when nothing remaps
    it, ``None`` for no pin, and the unresolved sentinel (fail closed) when an
    existing profile's config cannot be read.
    """
    pin = str(model or "").strip()
    if not pin:
        return None
    name = str(assignee or "").strip()
    if not name or name == "human" or name.startswith("human:"):
        return pin
    from hermes_cli.profiles import resolve_profile_env

    try:
        home = resolve_profile_env(name)
    except (FileNotFoundError, ValueError):
        return pin
    try:
        from pathlib import Path

        from hermes_cli.kanban_db_dispatch import _worker_profile_scope

        def resolve() -> Optional[str]:
            with _worker_profile_scope(home, bind_home=False):
                return _alias_model(_alias_hit(_profile_effective_config(Path(home) / "config.yaml"), pin, home), pin)
        return route_memo("profile_pinned_model", home, resolve, pin)
    except Exception as exc:
        return f"{UNRESOLVED_ROUTE_PREFIX} {type(exc).__name__} reading {name} config>"


def _runs_as_worker(assignee: Optional[str]) -> bool:
    """The dispatcher's own test (``kanban_db.is_worker_assignee``)."""
    from hermes_cli.kanban_db import is_worker_assignee

    return is_worker_assignee(assignee)


def pin_run_route_error(
    assignee: Optional[str],
    model: Optional[str],
    config: Optional[Mapping[str, Any]] = None,
) -> Optional[str]:
    """Error text when the pin ``model`` is a flagship itself, or RUNS as one
    (or an unknown route) under ``assignee``'s aliases, else ``None``. The
    dispatcher refuses either without the card's override, so an assign
    reason must be judged (and recorded) on both (Prism 0cfef50d081b).
    ``None`` for a target nothing can run (unassigned, ``human``,
    ``human:<name>``): unassigning or parking needs no flagship permission
    (Prism cc3a960e76a8)."""
    if not _runs_as_worker(assignee):
        return None
    pin = str(model or "").strip()
    if flagship_model_match(pin, config):
        return flagship_model_error(pin)
    run = assignee_pinned_model(assignee, pin)
    if not run or run.casefold() == pin.casefold() or not assignee_route_gated(run, config):
        return None
    if assignee_route_unresolved(run):
        return (
            f"cannot resolve the model pin {pin!r} under {assignee} ({run!r}); "
            "pass --allow-flagship \"<reason>\" or reassign"
        )
    return (
        f"model pin {pin!r} runs as {run!r} through the profile aliases of "
        f"'{assignee}': {flagship_model_error(run)}"
    )


UNRESOLVED_ROUTE_PREFIX = "<unresolved:"


def _provider_default_model(cfg: Mapping[str, Any], provider: str) -> Optional[str]:
    """The ``default_model`` of the entry worker startup resolves ``provider``
    to, through the SAME lookup startup uses
    (``runtime_provider_custom._get_named_custom_provider`` on ``cfg``), never
    a parallel scan (Prism 8aa2ca1bca8a: a ``providers:`` entry with no
    endpoint is skipped by startup, which then runs the legacy
    ``custom_providers`` entry of the same name; a side lookup that accepted
    the endpoint-less entry read Opus while the worker ran Fable)."""
    from hermes_cli.runtime_provider_custom import _get_named_custom_provider

    entry = _get_named_custom_provider(provider, dict(cfg))
    if not entry:
        return None
    return str(entry.get("model") or "").strip() or None


def assignee_flagship_error(assignee: str, model: str) -> str:
    if assignee_route_unresolved(model):
        return (
            f"cannot resolve {assignee} model default ({model!r}); pass "
            "--allow-flagship \"<reason>\" or pin a model"
        )
    return (
        f"assignee profile default of '{assignee}' is a flagship route: "
        f"{flagship_model_error(model)}"
    )


def assignee_route_unresolved(model: Optional[str]) -> bool:
    """A default still carrying ``${...}`` after the assignee's scope was bound
    (an unhydrated secret source) is an UNKNOWN route; the gate fails closed on
    it instead of running a foreign profile's secret commands (Prism
    69a5d42a9476). So is a provider-only default with no findable
    ``default_model`` (Prism r6 7018f089fcce)."""
    text = str(model or "")
    return "${" in text or text.startswith(UNRESOLVED_ROUTE_PREFIX)


def assignee_route_gated(
    model: Optional[str], config: Optional[Mapping[str, Any]] = None,
) -> bool:
    """True when an unpinned card on this profile route needs a reason."""
    return assignee_route_unresolved(model) or bool(flagship_model_match(model, config))


def validate_assignee_route(
    assignee: Optional[str],
    *,
    model_override: Optional[str] = None,
    allow_flagship_reason: Optional[str] = None,
    config: Optional[Mapping[str, Any]] = None,
) -> Optional[str]:
    """Flagship gate for the route an ASSIGNEE implies (t_9e7ba884).

    With ``model_override`` set the route is that pin AS THE ASSIGNEE RUNS
    IT (:func:`pin_run_route_error`: the pin string itself went through
    :func:`validate_worker_model`; here only the assignee's alias remap of it
    is judged). Otherwise the assignee's profile default is held to the same
    ban as ``--model``. Returns the normalized reason, ``None`` when the
    route is not flagship, or raises :class:`FlagshipAssigneeRefused` when a
    flagship route has no reason. The reason's authority is the caller's
    check (:func:`require_flagship_authority`, before any mutation).
    A target nothing can run is never judged (:func:`pin_run_route_error`).
    """
    if not _runs_as_worker(assignee):
        return None
    if str(model_override or "").strip():
        error = pin_run_route_error(assignee, model_override, config)
        if error is None:
            return None
    else:
        model = assignee_default_model(assignee)
        if not assignee_route_gated(model, config):
            return None
        if profile_flagship_allowance(assignee, model):
            # Standing operator grant for this profile's default route: no
            # caller authority and no per-card override comment needed.
            return None
        error = assignee_flagship_error(str(assignee), str(model))
    reason = (allow_flagship_reason or "").strip()
    if not reason:
        raise FlagshipAssigneeRefused(error)
    return reason


# ---------------------------------------------------------------------------
# Single-sub pin refusal (t_141135aa, Ace 2026-09-25) + deliberate opt-in
# (t_957ca870, Ace 2026-09-27).  Kanban routes ride the POOLS (claude-bpr /
# claude-apr) by default.  WHY #1116 refused every pin: cards/lanes pinned to
# claude-apx-0 -- Ace's PERSONAL Mac sub, also reachable under the alias
# claude-api-proxy -- put workers on his personal sub (95x 429 + 46x 401 in one
# day).  The hole was an UNDECLARED route onto sub 0 (hidden behind an alias),
# not pinning itself.  So any provider + model + effort may be pinned again
# with --pin-sub "<reason>" (supported operator capability) for a sub the usage
# registry admits -- sub 0 included, as a last resort; its protection is that
# the registry reserves it out of every pool.  The aliases stay refused even
# with the flag (name the real provider).  Do not re-ban pins wholesale.  Which lanes pin one sub is the lane record's answer; the
# pre-rename aliases (``claude-api-proxy`` = claude-apx-0 = Ace's personal Mac
# sub, ``claude-bridge`` = claude-bpx-0, ``-fN`` = sub N) are the same pins
# under a name that hides it.  Same patterns as the home fleet-config-lint
# ``provider_naming_floor`` rule.
# ---------------------------------------------------------------------------

PRE_RENAME_PROVIDER_ALIAS_RE = re.compile(
    r"^(?:claude-api-proxy(?:-f\d+|-failover\d+)?|claude-proxy(?:-f\d+)?"
    r"|claude-subscription-proxy|claude-bridge(?:-f\d+|-failover\d+|-fallback\d+)?"
    r"|claude-cli-bridge)$"
)


def _route_provider_names(model: Optional[str], provider: Optional[str]) -> list[str]:
    names = []
    head, *rest = re.split("[/:]", model or "", maxsplit=1)
    for value in (provider, head if rest else None):
        name = str(value or "").strip().casefold()
        if name:
            names.append(name)
    return names


def model_names_claude_route(model: Optional[str]) -> bool:
    """True for ``claude-dtlx-7/claude-opus-5-5`` (or ``:``): the caller named the lane, so no default
    provider may be put beside it (an explicit provider beats the prefix when the pair is stored).
    Claude names only: ``anthropic/...`` is a model id on an aggregator."""
    name = str(model or "").strip().lower()
    if not name.startswith("claude") or "/" in name:
        return name.startswith("claude")
    head, colon, _ = name.partition(":")
    if not colon:
        return False
    if lane_of(head):
        return True
    from hermes_cli.model_switch import resolve_startup_model_arg

    return bool(resolve_startup_model_arg(name, "")[0])  # what the store will make of it


# A one-seat lane by its spelling: a seat number, or the letter name of a usage-registry row.
_SEAT_SPELLING_RE = re.compile(r"(claude-([a-e])[thsa]?[pl]x[fs]?)-(?:(\d+)|[a-z]+)")


class _SeatPin(NamedTuple):
    name: str
    family: str
    seat: str             # usage-registry key; "" when no row has the letter name
    pool: Optional[str]


def _seat_pin(name: Optional[str]) -> Optional[_SeatPin]:
    """What ``name`` pins when it names one seat, else None (a pool, or no lane).

    The lane record answers. It has none for a home with no readable lane-names.json, whose
    ``providers:`` can still serve a seat, nor for a letter name the registry does not hold.
    There the spelling keeps the guard closed.
    """
    lane = lane_of(name)
    if lane is not None:
        return _SeatPin(lane.name, lane.family, lane.seat or "", lane.pool) if lane.face == "pin" else None
    text = str(name or "").strip().lower()
    m = _SEAT_SPELLING_RE.fullmatch(text)
    if m is None:
        return None
    stem, family, n = m.groups()
    if n:
        seat = f"sub-vps-{int(n)}" if int(n) else "local"
    else:
        seat = _current_seats().get(text.rsplit("-", 1)[1], "")
    if seat:
        text = f"{stem}-{0 if seat == 'local' else seat.removeprefix('sub-vps-')}"
    return _SeatPin(text, family, seat, f"claude-{family}pr" if family in "ab" and box_pin(text) else None)


def pinned_sub_provider_error(
    model: Optional[str],
    provider: Optional[str] = None,
    *,
    pin_sub_reason: Optional[str] = None,
    reason_arg: str = '--pin-sub "<reason>"',
) -> Optional[str]:
    """Refusal text when a route pins one Claude sub (or a pre-rename alias of one).

    Checks the explicit provider and a ``provider/`` prefix on the model.
    Returns ``None`` for pool / non-Claude routes.

    Every one-seat lane needs a reason, for a card and a scheduled job alike; a
    person's own ``/model`` choice never comes here (Ace, Discord 1586254259731697754).
    ``pin_sub_reason`` is that opt-in (t_957ca870, Ace 2026-09-27): with a non-empty
    reason the pin (any N, sub 0 included) is allowed when
    :func:`sub_pin_admission_error` admits it. Every pre-rename alias stays
    refused even with the flag -- name the real provider. So is a pin name with
    no seat (``claude-apx``, :func:`seatless_pin_error`). ``reason_arg`` is how
    this caller's user states the reason.
    """
    reason = (pin_sub_reason or "").strip()
    for name in _route_provider_names(model, provider):
        if PRE_RENAME_PROVIDER_ALIAS_RE.match(name):
            pool = "claude-bpr" if "bridge" in name else "claude-apr"
            text = (
                f"provider '{name}' is a pre-rename alias of a single-sub pin "
                "(claude-api-proxy = claude-apx-0 = Ace's personal Mac sub). "
                f"Workers ride the pool ({pool}) by default; to pin one sub "
                f"name it as claude-bpx-N / claude-apx-N with {reason_arg}."
            )
            if reason:
                text += (" A reason never admits a pre-rename alias; name the "
                         "sub as claude-bpx-N / claude-apx-N.")
            return text
        lane = _seat_pin(name)
        if lane is None:
            seatless = seatless_pin_error(name)
            if seatless:
                return seatless
            continue
        if not reason:
            return (
                f"provider '{name}' pins one Claude subscription. Workers ride "
                f"{f'the pool provider {lane.pool}' if lane.pool else 'a pool provider'} by default; "
                f"a deliberate pin needs {reason_arg} (the sub must be enabled in the "
                "usage registry; sub 0 is a last-resort pin)."
            )
        admission = sub_pin_admission_error(name)
        if admission:
            return admission
    return None


# A one-seat lane's name without its seat: ``claude-apx``, ``claude-bpx``, ``claude-alx``.
_SEATLESS_PIN_RE = re.compile(r"(claude-[a-e][thsa]?[pl])x([fs]?)")


def seatless_pin_error(name: str) -> Optional[str]:
    """Why no job or card may be stored on ``claude-apx``: it names a pin but no seat, so it is no lane, and no
    provider serves it. A home that gives the name an endpoint of its own in config.yaml keeps it."""
    m = _SEATLESS_PIN_RE.fullmatch(name)
    if m is None or lane_of(name) is not None:
        return None
    from hermes_cli.runtime_provider_custom import has_named_custom_provider

    if has_named_custom_provider(name):
        return None
    pool = f"{m[1]}r{m[2]}"
    return (f"provider '{name}' names no lane: a one-seat lane carries its seat ({name}-N). "
            f"Use {f'the pool provider {pool}' if pool in pools() else 'a pool provider'} instead.")


def pinned_job_route_error(
    job: Mapping[str, Any], reason: Optional[str], before: Optional[Mapping[str, Any]] = None,
    *, asked: tuple[Any, Any] = (None, None),
) -> Optional[str]:
    """Why a scheduled job may not be stored on its routes (its own and its ``fallback`` chain).

    Only a route this write adds is judged, so a stored job keeps the one it has. But a new
    ``reason`` replaces the stored one, so it must fit the owner's seat on a kept route too. A
    fallback seat made the job's own route is an added one: every run then tries it.
    A script job runs on no route.

    ``asked`` is the primary ``(model, provider)`` as the caller wrote it. The store turns
    ``claude-bridge/<model>`` into claude-bpx-0, so only this pair still shows the alias.
    """
    model, provider = asked
    if not job.get("no_agent") and not provider:  # an explicit provider wins over the model's prefix
        alias = next(filter(PRE_RENAME_PROVIDER_ALIAS_RE.match, _route_provider_names(model, None)), None)
        if alias:
            return pinned_sub_provider_error(None, alias, pin_sub_reason=reason)

    def routes(record: Mapping[str, Any]) -> list[tuple[Any, Any]]:
        if record.get("no_agent"):
            return []
        chain = record.get("fallback") or []
        entries = [record, *(chain if isinstance(chain, list) else [chain])]
        return [(e.get("model"), e.get("provider")) for e in entries if isinstance(e, Mapping)]

    stored = [_route_provider_names(*route) for route in routes(before or {})]
    reworded = reason != (before or {}).get("model_repin_reason")
    own, held = set(stored[0] if stored else ()), {n for names in stored for n in names}
    for i, (model, provider) in enumerate(routes(job)):
        if (held if i else own).issuperset(_route_provider_names(model, provider)):
            error = personal_seat_pin_reason_error(model, provider, reason) if reworded else None
            if error:
                return error
            continue
        error = pinned_sub_provider_error(
            model, provider, pin_sub_reason=reason,
            reason_arg='pin_sub_reason="<why>" on the cronjob_manage call or --pin-sub "<reason>" on hermes cron')
        error = error or personal_seat_pin_reason_error(model, provider, reason)
        if error:
            return error
    return None


def is_sub_pin_route(model: Optional[str], provider: Optional[str] = None) -> bool:
    """True when the route names one seat of any Claude lane (``claude-alx-7``), also by a pre-rename
    alias: ``claude-bridge`` is claude-bpx-0, so the pickers hide it like the pin it is."""
    return any(_seat_pin(n) or PRE_RENAME_PROVIDER_ALIAS_RE.match(n) for n in _route_provider_names(model, provider))


def sub_pin_family_pool(provider: Optional[str]) -> Optional[str]:
    """The pool a pinned sub belongs to: alx-N -> claude-alr. None for a pin of no pool (cpx-N)."""
    lane = _seat_pin(provider)
    return lane.pool if lane else None


def _usage_registry_subs() -> Optional[list]:
    """``subs[]`` of the usage registry the relay pool and the claude-apx/bpx
    provider plugins read (``kanban_provider_health._usage_registry_path``).
    ``None`` when it cannot be read."""
    import json

    from . import kanban_provider_health

    try:
        data = json.loads(
            kanban_provider_health._usage_registry_path().read_text(encoding="utf-8-sig")
        )
    except Exception:
        return None
    subs = data.get("subs") if isinstance(data, dict) else None
    return subs if isinstance(subs, list) else None


def sub_pin_admission_error(provider: str) -> Optional[str]:
    """Why ``provider`` (a one-seat lane) may NOT be pinned.

    Its seat must be a row in the usage registry (the same file the relay pool
    loads, never a hand list) with ``enabled: true``, and must be serving the
    lane being pinned:

    * family ``a`` (``claude-apx-N``, ``claude-alx-N``, ``claude-alxf-N``) -- the
      direct lane is OFF during burn-in (the sub-vps-21 ban), whichever host
      runs the proxy, so a row whose ``burn_in_until`` is still in the future is
      refused.
    * every other family -- an enabled row is admitted, burn-in or not: the
      bridge, CLI and TUI lanes serve a sub from its first day, and the credit
      lane (``claude-elx-N``) spends API credit, not the subscription.

    Sub 0 (Ace's own Max 20x, ``local``) IS pinnable with the same --pin-sub
    (Ace 2026-09-27 08:45): its protection lives on the POOL side (the registry
    reserves it out of every pool: pool_enabled false, pool_lb_exclude true),
    so no worker reaches it without an explicit pin. Standing rule: sub 0 is a
    LAST-RESORT pin -- only when Ace asks or every other sub is capped.

    The registry is read fresh; an unreadable registry refuses (fail closed:
    this is a write-time gate an operator can retry, not the dispatch loop).
    """
    name = str(provider or "").strip().casefold()
    lane = _seat_pin(name)
    if lane is None:
        return f"a pin needs a one-seat provider (claude-bpx-N, claude-apx-N, claude-alx-N, ...), not '{provider}'"
    subs = _usage_registry_subs()
    if subs is None:
        return (
            f"cannot pin {name}: cannot read the usage registry to check the sub is "
            "admitted for worker traffic; refusing (fail closed)."
        )
    key = lane.seat or f"seat name '{name.rsplit('-', 1)[1]}'"
    row = next((r for r in subs if isinstance(r, dict) and r.get("key") == key), None)
    if row is None:
        return (
            f"cannot pin {name}: {key} is not in the usage registry; only registered, "
            "enabled subs are pinnable."
        )
    if row.get("enabled") is not True:
        return f"cannot pin {name}: {key} is disabled in the usage registry (enabled != true)."
    if lane.family == "a":
        from datetime import datetime, timezone

        until = row.get("burn_in_until")
        try:
            ends = datetime.fromisoformat(str(until).replace("Z", "+00:00")) if until else None
        except ValueError:
            ends = None
        if ends is not None and ends > datetime.now(timezone.utc):
            return (
                f"cannot pin {name}: {key} is in burn-in until {until}; the direct (a) lane is off "
                f"during burn-in. Pin claude-bpx-{lane.name.rsplit('-', 1)[1]} instead."
            )
    return None


def pin_sub_arg_error(
    model: Optional[str], provider: Optional[str], pin_sub_reason: Optional[str],
    *, pin_sub_fallback: bool = False,
) -> Optional[str]:
    """``--pin-sub`` / ``--pin-sub-fallback`` given on a route that pins nothing."""
    if (pin_sub_reason is not None and not str(pin_sub_reason).strip()):
        return "--pin-sub requires a non-empty reason"
    if pin_sub_fallback and not (pin_sub_reason or "").strip():
        return "--pin-sub-fallback requires --pin-sub <reason>"
    names = _route_provider_names(model, provider)
    if any(PRE_RENAME_PROVIDER_ALIAS_RE.match(n) for n in names):
        return None  # pinned_sub_provider_error names the alias and the fix
    if (pin_sub_reason or "").strip() and not is_sub_pin_route(model, provider):
        return (
            "--pin-sub needs a single-sub route (--provider claude-bpx-N, "
            "claude-apx-N, claude-alx-N, ...); pool and non-Claude routes are not pins"
        )
    return None


def validate_route_provider(
    model: Optional[str],
    provider: Optional[str] = None,
    *,
    pin_sub_reason: Optional[str] = None,
) -> None:
    """Raise ``ValueError`` for a single-sub pin route (see above)."""
    error = pinned_sub_provider_error(model, provider, pin_sub_reason=pin_sub_reason)
    if error:
        raise ValueError(error)


# Owner-seat pin reason (t_7a440fc1). claude-apx-0 is Ace's own sub. The daily
# lane cache audit exempts a card pinned to it only when the pin reason names the
# owner AND a ruling; any other reason reads as leakage and pages RED every day.
# The ONE definition of that form is RULING_RE in hermes-skills
# llm-subscriptions/sub-lane-cache-audit/scripts/lane-cache-audit.py, applied to
# the text after ``reason=`` in the ``sub pin:`` comment. The repos share no code,
# so this is a verbatim copy; both sides pin the same example strings
# (tests/hermes_cli/test_kanban_seat0_pin_reason.py here, scripts/
# test_lane_cache_audit_pin_reason.py there). Change both in one go.
PERSONAL_SEAT_PIN_PROVIDERS = frozenset({"claude-apx-0"})
PERSONAL_SEAT_PIN_REASON_RE = re.compile(
    r"\b(?:Ace|owner)\b[^;\n]*?(?:Discord\s+\d{6,}|ruling)", re.I
)
PERSONAL_SEAT_PIN_REASON_EXAMPLE = (
    "Ace Discord 1580367843327873079: Ares build runs on the Opus seat 0"
)


def personal_seat_pin_reason_error(
    model: Optional[str], provider: Optional[str], pin_sub_reason: Optional[str],
) -> Optional[str]:
    """Refusal when a --pin-sub onto the owner's seat carries a reason the lane
    cache audit will not honour (it would count every call as leakage)."""
    reason = (pin_sub_reason or "").strip()
    if not reason:
        return None
    names = [n for n in _route_provider_names(model, provider) if n in PERSONAL_SEAT_PIN_PROVIDERS]
    if not names or PERSONAL_SEAT_PIN_REASON_RE.search(reason):
        return None
    return (
        f"--pin-sub {names[0]} is the owner's personal seat: the lane cache audit counts "
        "every call as leakage unless the reason names the owner (Ace) and the ruling "
        "(Discord <message id>, or the word 'ruling'), with no ';' between them. "
        "Accepted form: 'Ace Discord <id>: <why>'. Example: "
        f"--pin-sub \"{PERSONAL_SEAT_PIN_REASON_EXAMPLE}\". Got: {reason!r}"
    )


SUB_PIN_COMMENT_PREFIX = "sub pin:"


def sub_pin_comment(provider: Optional[str], reason: str, *, fallback: bool = False) -> str:
    """Audit comment written with every deliberate pin (card or lane)."""
    tail = f"; fallback={(sub_pin_family_pool(provider) if fallback else None) or 'wait'}"
    return f"{SUB_PIN_COMMENT_PREFIX} {provider}{tail}; reason={reason.strip()}"


def format_pin_badge(provider: Optional[str], reason: Optional[str]) -> str:
    """``[PIN claude-bpx-N: <reason>]`` for show/list/pins, or ``""``."""
    reason = (reason or "").strip()
    if not reason or not provider:
        return ""
    return f"[PIN {provider}: {reason}]"


# ---------------------------------------------------------------------------
# Batch / lane routing helpers (set-model --where, lane-model).  These consume
# ``flagship_model_match`` above; they add alias resolution so a config alias
# that expands to a flagship id cannot slip past the substring check.
# ---------------------------------------------------------------------------


def canonical_model_pair(
    model: Optional[str], provider: Optional[str] = None
) -> tuple[Optional[str], Optional[str]]:
    """Resolve config aliases before any policy, persistence, or audit decision."""

    if not model:
        return model, provider
    try:
        from hermes_cli.model_switch import resolve_model_pair_for_storage

        return resolve_model_pair_for_storage(model, provider)
    except Exception:
        return model, provider


def is_firepower_model(
    model: Optional[str],
    config: Optional[Mapping[str, Any]] = None,
) -> bool:
    """Return whether *model* (raw or alias-resolved) hits the flagship ban."""

    if not str(model or "").strip():
        return False
    if flagship_model_match(model, config):
        return True
    canonical_model, provider = canonical_model_pair(model)
    return bool(flagship_model_match(canonical_model, config, provider))


def route_kind(route: Optional[str]) -> str:
    """Classify a route for dispatcher announcements."""

    return "firepower" if is_firepower_model(route) else "standard"


def firepower_guard_error(
    model: Optional[str],
    reason: Optional[str],
    *,
    reason_field: str = "--firepower",
    config: Optional[Mapping[str, Any]] = None,
) -> Optional[str]:
    """Return an actionable refusal message, or ``None`` when allowed."""

    if not is_firepower_model(model, config):
        return None
    if str(reason or "").strip():
        return None
    message = flagship_model_error(str(model))
    if reason_field != "--allow-flagship":
        message += f" ({reason_field} is accepted as an alias.)"
    return message


def format_firepower_audit(
    model: str,
    provider: Optional[str],
    reason: str,
) -> str:
    """Human-readable audit LOG line naming the route (delegate_task, lane-model).

    Kanban card comments use :func:`override_comment` instead, byte-identical
    to main's create/set-model writers, which is what the dispatcher's
    ``flagship override:`` gate authorizes on.
    """

    canonical_model, canonical_provider = canonical_model_pair(model, provider)
    route = (
        f"{canonical_provider}/{canonical_model}"
        if canonical_provider
        else canonical_model
    )
    return override_comment(f"route={route}; reason={reason.strip()}")
