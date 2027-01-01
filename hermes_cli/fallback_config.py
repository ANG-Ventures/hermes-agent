"""Helpers for reading the effective fallback provider chain from config.

A chain is normally a hand-written list of ``{provider, model}`` rungs. That is
fine when the rungs are stable, but it rots badly when the rungs name pooled
credentials whose health changes on its own schedule: the list is a snapshot of
health taken on the day it was written, and nothing re-checks it. A chain whose
every rung has since become unusable fails in the worst possible way — the
primary errors, the chain is walked, every rung errors too, and the run dies
having "used its fallbacks", while usable routes sit outside the list.

So an entry may instead be **derived**: ``{source: <name>}`` names a resolver
registered via :func:`register_chain_source`, which is called at read time and
returns the rungs to splice in at that position. Core ships the mechanism and
no resolvers — deployments register their own from a plugin, so the policy
("prefer the least-utilised seat") lives with the thing that knows about
utilisation, and ``config.yaml`` stays declarative.
"""

from __future__ import annotations

import hashlib
import logging
import time
from typing import Any, Callable

import hermes_time

logger = logging.getLogger(__name__)

# name -> callable(entry) -> list of chain entries. Populated by plugins.
_CHAIN_SOURCES: dict[str, Callable[[dict[str, Any]], Any]] = {}

#: A derived source that expands to nothing leaves no trace in the chain, which
#: is indistinguishable from a healthy expansion in a config dump. Record the
#: most recent expansion so operators (and a lint) can tell the two apart.
_LAST_EXPANSION: dict[str, Any] = {}


def register_chain_source(name: str, resolver: Callable[[dict[str, Any]], Any]) -> None:
    """Register ``resolver`` as the expansion for ``{source: name}`` entries.

    ``resolver`` receives the raw entry dict (so it can read its own options,
    e.g. a model to pin on each generated rung) and returns an iterable of
    ``{provider, model}`` dicts. Re-registering a name replaces it, which keeps
    plugin reloads idempotent.
    """
    name = str(name or "").strip()
    if not name:
        raise ValueError("chain source name must be a non-empty string")
    if not callable(resolver):
        raise TypeError("chain source resolver must be callable")
    _CHAIN_SOURCES[name] = resolver


def unregister_chain_source(name: str) -> None:
    """Remove a registered source. No-op when it was never registered."""
    _CHAIN_SOURCES.pop(str(name or "").strip(), None)


def registered_chain_sources() -> tuple[str, ...]:
    """Names currently registered, for diagnostics and `hermes fallback` output."""
    return tuple(sorted(_CHAIN_SOURCES))


def last_expansion_report() -> dict[str, Any]:
    """Per-source outcome of the most recent :func:`get_fallback_chain` call.

    Maps source name -> ``{"count": int, "error": str | None}``. An entry with
    ``count == 0`` is the case worth alerting on: the chain silently lost the
    rungs that source was supposed to provide.
    """
    return dict(_LAST_EXPANSION)


# Fingerprints (sha256 of the dropped-entry descriptions) of configs already warned
# about. ``get_fallback_chain`` runs on per-turn hot paths (gateway, TUI, cron, aux client),
# so warning per call would spam once per turn; warn once per distinct set of rejections,
# and again when that set changes.
_WARNED_DROPPED_FINGERPRINTS: set[str] = set()


def _normalized_base_url(value: Any) -> str:
    return value.strip().rstrip("/") if isinstance(value, str) else ""


def _normalize_provider_id(value: str) -> str:
    """Collapse provider aliases to the canonical id (lazy to avoid import cycles).

    ``opencode-zen`` is the legacy pre-rename id of ``opencode``; ``zen`` is a
    short alias. Without normalization, two fallback entries naming the same
    backend under different ids are kept as separate slots, shifting the chain
    and letting an alias slip past the same-backend skip (#85235).
    """
    try:
        from hermes_cli.providers import normalize_provider
    except Exception:  # pragma: no cover - import resilience
        # Silent degradation: alias collapse is disabled and we fall back to a
        # bare lowercase. Log so a future import cycle/refactor can't regress
        # the dedup invisibly.
        logger.warning(
            "fallback provider alias collapse degraded to lowercase: "
            "could not import hermes_cli.providers.normalize_provider",
            exc_info=True,
        )
        return value.lower()
    return normalize_provider(value)


def resolve_entry_api_key(entry: dict[str, Any] | None) -> str | None:
    """API key for one fallback entry: inline ``api_key``, else ``key_env``.

    Mirrors the custom-provider convention (``api_key_env`` accepted as alias); None when neither
    yields a value so ``resolve_runtime_provider`` falls through to standard credential resolution.
    ``key_env`` goes through ``agent.secret_scope.get_secret``, not raw ``os.getenv``: in a
    multiplexed gateway a bare env read ignores the active profile's scope and can return another
    profile's credential.
    """
    if not isinstance(entry, dict):
        return None
    if inline := str(entry.get("api_key") or "").strip():
        return inline
    if key_env := str(entry.get("key_env") or entry.get("api_key_env") or "").strip():
        from agent.secret_scope import get_secret
        return (get_secret(key_env) or "").strip() or None
    return None


def fallback_entry_runtime_kwargs(entry: dict[str, Any], label: str = "fallback entry") -> dict[str, Any]:
    """``resolve_runtime_provider`` kwargs for one fallback entry: its provider pin, model, and the key and
    ``base_url`` ``pair_entry_key`` gives it (``AuthError`` when the entry must be skipped). The one shape every
    resolution-time walker (CLI, gateway, TUI, cron) and ``hermes fallback check`` resolve an entry with, so a
    readiness verdict is the switch's. The curator and background-review routes use it for their task block."""
    from agent.auxiliary_chain_entry import pair_entry_key

    kwargs: dict[str, Any] = {
        "requested": str(entry.get("provider") or "").strip(), "target_model": str(entry.get("model") or "").strip()}
    if (route := pair_entry_key(entry, label)) is None:
        from hermes_cli.auth import AuthError  # what every walker skips an entry on
        raise AuthError(f"no endpoint is known for the {label}'s own key; add base_url to it",
                        provider=kwargs["requested"])
    if route.get("base_url"):
        kwargs["explicit_base_url"] = route["base_url"]
    if route.get("api_key"):
        kwargs["explicit_api_key"] = route["api_key"]
    return kwargs


def effective_runtime_provider(
    entry: dict[str, Any] | None, runtime: dict[str, Any] | None
) -> str:
    """Provider identity to persist/display for a resolved fallback entry.

    ``resolve_runtime_provider`` returns the bare billing class ``"custom"``
    for every named ``providers:`` / ``custom_providers:`` entry; the entry's
    configured id only survives in ``requested_provider``. Fallback resolvers
    that persist ``runtime["provider"]`` as the agent identity therefore label
    sessions/billing rows ``custom`` instead of the configured provider name —
    while the manual ``/model`` switch path correctly persists the named id
    (#98739). Same class as the delegation fix in ``agent/subagents/spawn.py``.

    Returns the entry's requested identity when the resolved provider is the
    bare ``custom`` class; a genuinely ad-hoc endpoint (requested provider IS
    ``custom``) keeps the bare class unchanged.
    """
    runtime = runtime or {}
    resolved = str(runtime.get("provider") or "").strip()
    if resolved.lower() != "custom":
        return resolved
    requested = str(
        runtime.get("requested_provider")
        or (entry or {}).get("provider")
        or ""
    ).strip()
    if requested and requested.lower() != "custom":
        return requested
    return resolved


_NO_LOGIN_CODES = frozenset({"missing_credentials", "missing_api_key", "no_aws_credentials"})


def pre_agent_fallback_reason(error: BaseException | None) -> str:
    """Why the primary could not be used, in plain words, from the error its resolution raised (callers
    wrap the ``AuthError``, so the cause chain is read). Never quotes the error: it can carry a credential."""
    from hermes_cli.auth import _ENTITLEMENT_ERROR_CODES, AuthError, is_rate_limited_auth_error

    while error is not None and not isinstance(error, AuthError):
        error = error.__cause__
    if not isinstance(error, AuthError):
        return "it could not be set up"
    code = str(error.code or "")
    if is_rate_limited_auth_error(error):
        return "rate or usage limit reached"
    if code in _ENTITLEMENT_ERROR_CODES:
        return "out of credits or no active subscription"
    if code == "missing_external_process_cli":
        return "its command-line tool is not installed"
    if code == "temporarily_unavailable" or error.retryable is True:
        return "its sign-in service is not answering"
    if code == "not_logged_in":  # raised for no login and for one whose dead tokens were wiped
        return "it is not signed in"
    # ``*_auth_missing_access_token`` and its siblings are a login that lost its tokens: revoked, not never set up.
    if code in _NO_LOGIN_CODES or code.endswith("_auth_missing"):
        return "no API key or login is set up"
    if error.relogin_required:
        return "its login expired or was revoked"
    return "login failed"


def pre_agent_fallback_notice(
    primary_provider: Any, primary_model: Any, fallback_provider: Any, fallback_model: Any,
    away: dict[str, Any],
) -> str:
    """User-visible one-shot line for a provider switch made during credential resolution, before
    any AIAgent exists (#74349). Shared by the messaging gateway, the TUI/Desktop gateway and cron
    so the three pre-agent fallback paths cannot drift in wording. ``away`` (``resolution_away``, or a
    bare ``{"why": <plain words>}``) says why and rides on the line; a rate or usage limit also gets the
    time of the next try."""
    from agent.primary_auth_fallback import PreAgentFallbackNotice
    primary_desc = "/".join(str(p).strip() for p in (primary_provider, primary_model) if p) or "primary"
    fallback_desc = "/".join(str(p).strip() for p in (fallback_provider, fallback_model) if p) or "fallback"
    why = away["why"]
    if away.get("limited"):
        from agent.fallback_cause import away_reason_text
        why = away_reason_text(away, time.time())
    return PreAgentFallbackNotice(
        f"⚠️ Provider fallback: {primary_desc} unavailable ({why}); using {fallback_desc} for this response.", away)



def _is_blank(entry: Any) -> bool:
    return entry is None or entry == {} or (isinstance(entry, str) and not entry.strip())


def _fallback_candidates(key: str, raw: Any) -> list[tuple[str, Any]]:
    """Declared entries before normalization, each with its config location (``key[i]``): a lone
    dict is one entry, a list is many, and any other scalar is one (unusable) declared entry.
    ``None``, ``{}`` and a blank string declare nothing, matching how ``hermes config`` reads an
    unconfigured fallback."""
    if not isinstance(raw, list):
        return [] if _is_blank(raw) else [(key, raw)]
    return [(f"{key}[{index}]", entry) for index, entry in enumerate(raw) if not _is_blank(entry)]


def _is_source_entry(entry: Any) -> bool:
    """A derived ``{source: <name>}`` entry (see :func:`register_chain_source`)."""
    return isinstance(entry, dict) and bool(str(entry.get("source") or "").strip())


def _dropped_description(where: str, entry: Any) -> str | None:
    """Why the entry at ``where`` is dropped, or ``None`` when it is usable. Names the location,
    the rejected field and the reason, never the entry's values: a dropped entry can still carry
    an inline credential in any shape (an unquoted numeric ``api_key`` included)."""
    if not isinstance(entry, dict):
        kind = "a string" if isinstance(entry, str) else f"a {type(entry).__name__}"
        return f"{where}: {kind}, not a {{provider, model}} mapping"
    missing = [
        key for key in ("provider", "model") if not str(entry.get(key) or "").strip()
    ]
    if not missing:
        return None
    return f"{where}: missing {' and '.join(repr(key) for key in missing)}"


def describe_dropped_fallback_entries(config: dict[str, Any] | None) -> list[str]:
    """Declared fallback entries (both config keys) that normalization drops, each named by
    location and reason (no entry values). Empty when nothing is declared or everything declared
    is usable. Used by the CLI to distinguish 'nothing declared' from 'declared but 0 usable'."""
    config = config or {}
    return [
        description
        for key in ("fallback_providers", "fallback_model")
        for where, entry in _fallback_candidates(key, config.get(key))
        if not _is_source_entry(entry) and (description := _dropped_description(where, entry)) is not None
    ]


def _warn_dropped_once(dropped: list[str]) -> None:
    """Warn about dropped entries once per profile home per distinct set of rejections (see
    ``_WARNED_DROPPED_FINGERPRINTS``): one process serving several profiles warns each of them.
    The descriptions carry no entry values, so neither the log nor the set holds a credential."""
    from hermes_constants import hermes_home_key

    fingerprint = hashlib.sha256("\n".join([hermes_home_key(), *dropped]).encode()).hexdigest()
    if fingerprint in _WARNED_DROPPED_FINGERPRINTS:
        return
    _WARNED_DROPPED_FINGERPRINTS.add(fingerprint)
    noun = "entry" if len(dropped) == 1 else "entries"
    logger.warning(
        "Ignoring %d unusable fallback %s declared in config: %s. Each entry must be a "
        "mapping with non-empty 'provider' and 'model' keys; a string entry must be a "
        "{provider, model} mapping.",
        len(dropped), noun, "; ".join(dropped),
    )


def _iter_fallback_entries(key: str, raw: Any, *, expand_sources: bool = False) -> list[dict[str, Any]]:
    """Usable entries of *raw*, normalized. *expand_sources* splices ``{source: name}`` entries in place;
    a resolver's own output is read without it, so a source cannot expand into another one."""
    entries: list[dict[str, Any]] = []
    dropped: list[str] = []
    for where, entry in _fallback_candidates(key, raw):
        if expand_sources and _is_source_entry(entry):
            entries.extend(_expand_source(entry))
            continue
        if (description := _dropped_description(where, entry)) is not None:
            dropped.append(description)
            continue
        provider = str(entry.get("provider") or "").strip()
        model = str(entry.get("model") or "").strip()
        normalized = {**entry, "provider": provider, "model": model}
        base_url = _normalized_base_url(entry.get("base_url"))
        if base_url:
            normalized["base_url"] = base_url
        entries.append(normalized)
    if dropped:
        _warn_dropped_once(dropped)
    return entries


def _entry_identity(entry: dict[str, Any]) -> tuple[str, str, str]:
    return (
        _normalize_provider_id(str(entry.get("provider") or "").strip()),
        str(entry.get("model") or "").strip().lower(),
        _normalized_base_url(entry.get("base_url")).lower(),
    )


def _expand_source(entry: dict[str, Any]) -> list[dict[str, Any]]:
    """Expand one ``{source: name}`` entry via its registered resolver.

    Never raises: a chain is the failure path, so a broken resolver must not be
    able to take down the request that is already failing over. A resolver that
    errors or returns nothing contributes no rungs, and the outcome is recorded
    in :func:`last_expansion_report` and logged at WARNING so the silence is
    attributable rather than invisible.
    """
    name = str(entry.get("source") or "").strip()
    resolver = _CHAIN_SOURCES.get(name)
    if resolver is None:
        _LAST_EXPANSION[name] = {"count": 0, "error": "no resolver registered"}
        logger.warning(
            "fallback chain source %r is not registered; contributing no rungs "
            "(registered: %s)",
            name,
            ", ".join(registered_chain_sources()) or "none",
        )
        return []
    try:
        produced = _iter_fallback_entries(f"source:{name}", list(resolver(dict(entry))))
    except Exception as exc:  # noqa: BLE001 - see docstring
        _LAST_EXPANSION[name] = {"count": 0, "error": f"{type(exc).__name__}: {exc}"}
        logger.warning("fallback chain source %r failed to resolve: %s", name, exc)
        return []
    _LAST_EXPANSION[name] = {"count": len(produced), "error": None}
    if not produced:
        logger.warning("fallback chain source %r resolved to zero rungs", name)
    return produced


def get_fallback_chain(config: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Return the effective fallback chain merged across old and new config keys.

    ``fallback_providers`` remains the primary source of truth and keeps its
    order. Legacy ``fallback_model`` entries are appended afterwards unless
    they target the same provider/model/base_url route as an earlier entry.
    The returned list always contains fresh dict copies.

    An entry of the form ``{source: <name>}`` is expanded in place by its
    registered resolver (see :func:`register_chain_source`), so a derived block
    of rungs keeps the position the author gave it relative to the literal ones
    around it. De-duplication applies across both kinds, which means a literal
    rung written before a derived block wins and the derived copy is dropped
    rather than the route being tried twice.
    """
    config = config or {}
    chain: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    _LAST_EXPANSION.clear()
    for key in ("fallback_providers", "fallback_model"):
        for entry in _iter_fallback_entries(key, config.get(key), expand_sources=True):
            identity = _entry_identity(entry)
            if identity not in seen:
                seen.add(identity)
                chain.append(entry)
    return chain


#: ``delegation.fallback_providers: auto`` — reuse the parent's fallback lanes with the child's model.
AUTO_CHAIN = "auto"


def is_auto_chain(declared: Any) -> bool:
    return isinstance(declared, str) and declared.strip().lower() == AUTO_CHAIN


def remodel_chain_for_child(
    inherited: list[dict[str, Any]] | None, *, child_provider: Any, child_model: Any, owner: str,
    child_base_url: Any = None,
) -> list[dict[str, Any]] | None:
    """The parent's chain re-aimed at the child's model (``fallback_providers: auto``).

    Each rung keeps its lane (provider, endpoint, credentials) and takes the child's model, when
    the rung's model is from the child's model vendor (a slot name such as ``fable`` counts as the id
    it resolves to). A rung from another vendor (a cross-vendor
    terminal rung such as ``cpa/gpt-6.1-sol``) is kept as-is, so the chain can still leave the
    vendor; so is any rung whose vendor or the child's vendor is unknown. A rung whose full route
    (provider, model, endpoint) is the child's own primary is dropped; ``child_base_url`` is the
    child's explicit endpoint (None = provider default, matching a rung with no ``base_url``), so a
    same-provider rung on a backup endpoint survives. Order is kept and routes are de-duplicated.
    """
    from hermes_cli.model_normalize import detect_vendor
    from hermes_cli.model_registry import slot_resolve

    rungs = _iter_fallback_entries("inherited", list(inherited or []))
    if not rungs:
        logger.warning("%s fallback_providers is 'auto' but the parent has no fallback chain; "
                       "the child runs without fallback", owner)
        return None
    model = str(child_model or "").strip()
    child_vendor = detect_vendor(slot_resolve(model)[0]) if model else None
    primary = _entry_identity({"provider": child_provider, "model": model, "base_url": child_base_url})
    chain: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for rung in rungs:
        if child_vendor and detect_vendor(slot_resolve(rung["model"])[0]) == child_vendor:
            rung = {**rung, "model": model}
        identity = _entry_identity(rung)
        if identity == primary or identity in seen:
            continue
        seen.add(identity)
        chain.append(rung)
    return chain or None


def apply_fallback_chain_to_agent(agent: Any, chain: list | None) -> None:
    """Keep a cached agent's fallback chain aligned with current config.

    Skips the rewrite while a cooldown holds the agent on an activated fallback provider
    (``restore_primary_runtime`` owns that lifecycle); otherwise replaces the chain so
    mid-uptime ``fallback_providers`` edits apply without a restart.

    When primary is active (or cooldown expired), replace the chain so mid-uptime ``fallback_providers``
    edits take effect without requiring a gateway restart (#60955).

    Lives here, not on ``GatewayRunner``: the classic CLI calls it on every turn, and importing
    ``gateway.run`` for it cost the first Enter of every chat ~100 ms.
    """
    if agent is None:
        return
    new_chain = list(chain or [])
    if getattr(agent, "_fallback_activated", False):
        # Fork: the one restore rule (per-class cooldowns and holds), not the bare rate-limit clock.
        from agent.fallback_wiring import restore_allowed
        if not restore_allowed(agent, probe=False).allowed:
            return
    old_chain = list(getattr(agent, "_fallback_chain", []) or [])
    agent._fallback_chain = new_chain
    agent._fallback_model = new_chain[0] if new_chain else None
    if not getattr(agent, "_fallback_activated", False):
        agent._fallback_index = 0
    # A config edit means the user changed something — drop the session-scoped unavailability
    # memo so re-configured entries (e.g. credentials added mid-uptime) get retried. Only on real
    # content change, so the per-message no-op refresh keeps the memo's rate-limiting benefit.
    # See #60955.
    if new_chain != old_chain:
        unavailable = getattr(agent, "_unavailable_fallback_keys", None)
        if unavailable:
            unavailable.clear()


def scoped_fallback_chain(
    inherited: list[dict[str, Any]] | None, declared: Any, *, pinned: bool, owner: str,
) -> list[dict[str, Any]] | None:
    """Fallback chain for a route owner that can pin its own primary (delegated child, cron job).

    A pinned owner (explicit provider, endpoint or model) never borrows the *inherited* chain: the
    operator chose that route, and a chain entry is a different provider and usually a different
    model. Predictability beats liveness for an explicit pin. An unpinned owner inherits the chain
    when *declared* is absent/None. An explicit ``[]`` disables fallback either way; any other
    *declared* value is the owner's own chain, normalized by :func:`get_fallback_chain` (malformed
    entries are dropped; nothing usable left falls back to the pinned/inherited default).
    """
    default = None if pinned else (inherited or None)
    if declared is None:
        return default
    if declared == []:
        return None
    normalized = get_fallback_chain({"fallback_providers": declared})
    if not normalized:
        logger.warning("%s fallback_providers has no usable routes; using the %s default",
                       owner, "pinned" if pinned else "inherited")
    return normalized or default
