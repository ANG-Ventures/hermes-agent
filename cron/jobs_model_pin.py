"""The main agent's current ``(provider, model)``, which ``pinned=True`` locks onto a cron job."""

from __future__ import annotations

import contextlib
from typing import Any, Optional

from cron.jobs_normalize import _normalize_job_optional_text
from hermes_constants import get_hermes_home


def _main_model_pin() -> tuple[Optional[str], Optional[str]]:
    """``(provider, model)`` the main agent runs on right now (``model.default`` + the provider it
    resolves to), for ``pinned=True`` jobs: the lock is a plain per-job pin, so the scheduler needs
    no second precedence axis. ``(None, None)`` when nothing is configured (the job stays unpinned).

    ``ValueError`` when the config backend cannot serve the profile (``ConfigBackendUnavailable``):
    answering "nothing configured" would silently drop the lock the caller asked for, so the
    create/update is refused like any other invalid input, and the caller's process lives on."""
    from hermes_cli.config_backend import ConfigBackendUnavailable, config_exists
    from hermes_cli.config_effective import load_user_config_effective
    cfg_path = get_hermes_home() / "config.yaml"
    try:
        cfg = load_user_config_effective(cfg_path) if config_exists(cfg_path) else {}
    except ConfigBackendUnavailable as exc:
        raise ValueError(f"cannot pin the job to the main model: {exc.code}") from exc
    from hermes_cli.runtime_provider_custom import (
        configured_request, default_alias, expand_direct_api_alias, has_named_custom_provider, is_alias_pick)
    asked, model = configured_request(cfg)
    model = _normalize_job_optional_text(model)
    if not model:
        return None, None
    block = cfg["model"] if isinstance(cfg.get("model"), dict) else {}
    if default_alias(cfg) or is_alias_pick(block):
        # Bare ``custom`` plus this model is that alias's route (``configured_alias_runtime``); an entry that shares
        # its URL holds another account's key.
        saved_as_custom = not default_alias(cfg) and str(block.get("provider")).strip().lower() == "custom"
        if not saved_as_custom and has_named_custom_provider("custom"):
            raise ValueError("cannot pin the job to the main model: that is an alias with its own endpoint, and the "
                             "providers: entry named `custom` would be used for the job instead. Rename that entry, or "
                             "leave the job unpinned.")
        return "custom", model
    if asked and (asked.lower() != str(block.get("provider") or "").strip().lower()
                  or expand_direct_api_alias(asked, None)[0] != asked):
        # An alias without an endpoint, on another provider than ``model.provider``; or ``openai``, which resolves to a
        # bare ``custom`` that a fire would send to OpenRouter or to the entry named ``custom``.
        return asked.lower(), model
    provider = None
    with contextlib.suppress(Exception):
        from hermes_cli.runtime_provider import resolve_runtime_provider
        runtime = resolve_runtime_provider(requested=None)
        provider = _normalize_job_optional_text(runtime.get("provider"))
        if provider and provider.lower() == "custom":
            requested = _normalize_job_optional_text(runtime.get("requested_provider"))
            from hermes_cli.runtime_provider import canonical_custom_identity
            from hermes_cli.runtime_provider_custom import _get_named_custom_provider

            if requested and requested.lower() not in {"custom", "auto"} and _get_named_custom_provider(requested) is None:
                # The resolver was asked for a route no configured entry names (a detected llama-server,
                # an ``ollama``/``vllm`` alias): that name replays the same route; bare ``custom`` would
                # not (#158383), and an entry that merely shares the URL holds another key.
                provider = requested
            else:
                # Bare "custom" is the billing class shared by every named entry — pinning it loses the
                # identity, and replaying it falls through the ladder to OpenRouter (#109765). Pin the
                # durable identity, the same lookup session persistence heals with.
                with contextlib.suppress(Exception):
                    provider = canonical_custom_identity(
                        base_url=str(runtime.get("base_url") or ""),
                        config_provider=str(requested or ""),
                        requested=str(requested or ""),
                    ) or provider
    return (provider.lower() if provider else None), model


def _apply_pin_update(job: dict[str, Any], updates: dict[str, Any]) -> None:
    """``pinned`` is not stored; it rewrites the per-job pin. ``True`` with no explicit model locks
    the main agent's current provider+model onto the job, ``False`` releases both so the job follows
    the main model again (an explicit ``model`` in the same update wins over either)."""
    if "pinned" not in updates:
        return
    pinned = bool(updates.pop("pinned"))
    if "model" in updates:
        return
    if pinned:
        if not _normalize_job_optional_text(job.get("model")):
            updates["provider"], updates["model"] = _main_model_pin()
    else:
        updates["provider"], updates["model"] = None, None


def resolve_model_update(job: dict[str, Any], updates: dict[str, Any]) -> bool:
    """Rewrite *updates* to the ``(model, provider)`` pair the store saves for them; True when "auto" was pinned.

    ``update_job`` writes with this and ``job_as_stored`` checks with it, so both see one pair. The provider is
    written whenever a model is: only one THIS update asserts counts, never the stored one (the PREVIOUS model's
    provider), so a new model never inherits the old model's backend. No "only if the model string changed"
    narrowing: a self-named alias resolves the PROVIDER while leaving the model byte-identical. An empty model
    clears the pin and is untouched here. The "auto" sentinel is resolved (LLM job) or dropped (script job)
    against the EFFECTIVE no_agent of this update, never stored."""
    from cron.jobs import _is_auto_model_sentinel, _resolve_auto_model_sentinel, _resolve_stored_model_pair
    auto_pinned = False
    if _is_auto_model_sentinel(updates.get("model")):
        no_agent = updates["no_agent"] if "no_agent" in updates else job.get("no_agent")
        updates["model"], updates["provider"], auto_pinned = _resolve_auto_model_sentinel(
            updates["model"], updates.get("provider"), no_agent)
    model = updates.get("model")
    if isinstance(model, str) and model.strip():
        updates["model"], updates["provider"] = _resolve_stored_model_pair(
            model.strip(), _normalize_job_optional_text(updates.get("provider")))
    return auto_pinned


def job_as_stored(job: dict[str, Any], updates: dict[str, Any]) -> dict[str, Any]:
    """*job* as the store will save it with *updates*, for a check made before the write."""
    updates = dict(updates)
    _apply_pin_update(job, updates)
    if not job.get("id") and "model" not in updates:  # a new job: its own model is the one being written
        updates.update(model=job.get("model"), provider=job.get("provider"))
    resolve_model_update(job, updates)
    return {**job, **updates}


@contextlib.contextmanager
def route_lists_read_first(job_id: str, updates: dict[str, Any]):
    """Read the model lists ``update_job`` checks this edit's route against BEFORE it takes the store lock: a slow
    lane must not hold up the scheduler's own writes. The check under the lock decides, on the merged job and these
    lists, so an error here is left to it. Only a lane another writer put on the job in between is read there."""
    if not {"model", "provider", "fallback", "pinned"}.intersection(updates):
        yield
        return
    from cron.jobs import _require_known_job_route, get_job
    from hermes_cli.model_registry import catalogs_read_once, slot_canonicalise
    with catalogs_read_once():
        with contextlib.suppress(Exception):
            stored = job_as_stored(get_job(job_id) or {}, updates)
            _require_known_job_route(stored.get("model"), stored.get("provider"), stored.get("fallback"),
                                     force_model_reason=updates.get("force_model_reason"))
            slot_canonicalise(stored.get("model"), stored.get("provider"))
        yield
