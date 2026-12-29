"""Reasoning-effort vocabulary of a custom (``providers.<name>`` / ``custom_providers``) endpoint.

A custom endpoint's level set is undiscoverable, so the generic custom profile forwards the
OpenAI-compatible vocabulary verbatim. An upstream with a closed set then 400s on the session's
effort (Refuseless Kimi K3.1: only low/high/max; ``medium``/``xhigh`` 400), and the turn used to
fall back to another provider. The entry may declare its levels::

    providers:
      refuseless:
        reasoning_efforts: [low, high, max]        # whole endpoint
        models:
          kimi-k3.1-pro-abliterated:
            reasoning_efforts: [low, high, max]    # or per model (wins over the entry)

A declared set on a Kimi K3 slug (``kimi-k3*``) takes the Moonshot K3 vendor mapping (``medium``->``high``,
``xhigh``->``max``); any other declared set clamps by :func:`agent.reasoning_effort.clamp_effort`
(nearest weaker level). Nothing is inferred for an undeclared entry: OpenAI-compatible relays in front
of kimi-k3 accept ``medium`` (tests/agent/test_unset_reasoning_effort_default.py), so only the entry
knows its upstream's set.
"""

from __future__ import annotations

from typing import Any, Optional

from agent.reasoning_effort import KIMI_K3_EFFORTS, KIMI_K3_OVERRIDES, clamp_effort, kimi_supported_efforts

EffortPolicy = tuple[tuple[str, ...], Optional[dict[str, str]]]


def normalize_reasoning_efforts(value: Any) -> tuple[str, ...]:
    """A declared ``reasoning_efforts`` list as lowercase level names (empty when malformed)."""
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(s for s in (str(v).strip().lower() for v in value if isinstance(v, str)) if s)


def _is_kimi_k3(model: str) -> bool:
    bare = (model or "").strip().lower().rsplit("/", 1)[-1]
    return "kimi" in bare and kimi_supported_efforts(bare) is KIMI_K3_EFFORTS


def _declared_for(model: str, entry: dict[str, Any]) -> tuple[str, ...]:
    models = entry.get("models")
    if isinstance(models, dict):
        want = (model or "").strip().lower()
        for model_id, meta in models.items():
            if str(model_id).strip().lower() == want and isinstance(meta, dict):
                per_model = normalize_reasoning_efforts(meta.get("reasoning_efforts"))
                if per_model:
                    return per_model
    return normalize_reasoning_efforts(entry.get("reasoning_efforts"))


def _lists_model(model: str, entry: dict[str, Any]) -> bool:
    """The entry names ``model`` explicitly (``model`` or a ``models`` key). Used when no base_url is
    known (the ``/reasoning`` label paths pass only provider + model), so an entry with no model at
    all never claims every model."""
    want = (model or "").strip().lower()
    if not want:
        return False
    models = entry.get("models")
    catalog = [str(m).strip().lower() for m in models] if isinstance(models, (dict, list, tuple)) else []
    return want in catalog or str(entry.get("model", "") or "").strip().lower() == want


def custom_effort_policy(
    provider: Optional[str], model: Optional[str], base_url: Optional[str] = None,
    custom_providers: Optional[list[dict[str, Any]]] = None,
) -> Optional[EffortPolicy]:
    """``(supported, overrides)`` for a custom route, or None (not a custom route / nothing declared).

    Entries match by provider key (``<name>`` or ``custom:<name>``; bare ``custom`` names none),
    base_url, then model. Without a base_url (display paths) an
    entry matches only when it lists the model by name. ``custom_providers`` None loads the
    compatible view from config; the request path passes the agent's cached list.
    """
    from agent.agent_init import _custom_provider_model_matches, _normalized_custom_base_url

    provider_norm = (provider or "").strip().lower()
    if not provider_norm:
        return None
    model = str(model or "")
    # A session on a ``providers.<name>`` entry carries the bare name (``refuseless``), not ``custom:<name>``.
    key_filter = "" if provider_norm == "custom" else provider_norm.removeprefix("custom:").strip()
    target_url = _normalized_custom_base_url(base_url)
    if custom_providers is None:
        try:
            from hermes_cli.config import get_compatible_custom_providers, load_config_readonly
            custom_providers = get_compatible_custom_providers(load_config_readonly())
        except Exception:
            custom_providers = []
    if not isinstance(custom_providers, (list, tuple)):
        custom_providers = []
    declared: tuple[str, ...] = ()
    for entry in custom_providers:
        if not isinstance(entry, dict):
            continue
        keys = {str(entry.get(k, "") or "").strip().lower() for k in ("provider_key", "name")}
        if key_filter and key_filter not in keys:
            continue
        if target_url:
            if _normalized_custom_base_url(entry.get("base_url")) != target_url:
                continue
            if not _custom_provider_model_matches(model, entry):
                continue
        elif not _lists_model(model, entry):
            continue
        declared = _declared_for(model, entry)
        if declared:
            break
    if not declared:
        return None
    return declared, (KIMI_K3_OVERRIDES if _is_kimi_k3(model) else None)


def clamp_custom_reasoning_config(
    reasoning_config: Optional[dict], provider: Optional[str], model: Optional[str],
    base_url: Optional[str], custom_providers: Optional[list[dict[str, Any]]] = None,
) -> Optional[dict]:
    """``reasoning_config`` with an enabled effort clamped onto the custom route's declared set.
    Disabled / unset configs and routes with nothing declared pass through unchanged."""
    if not isinstance(reasoning_config, dict) or reasoning_config.get("enabled") is False:
        return reasoning_config
    effort = str(reasoning_config.get("effort") or "").strip().lower()
    if not effort or effort == "none" or not str(base_url or "").strip():
        return reasoning_config
    policy = custom_effort_policy(provider, model, base_url, custom_providers or [])
    if policy is None:
        return reasoning_config
    clamped = clamp_effort(effort, *policy)
    return {**reasoning_config, "effort": clamped} if clamped != effort else reasoning_config
