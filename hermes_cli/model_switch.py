"""Shared model-switching logic for the CLI and gateway /model commands.

Pipeline: parse flags -> alias resolution -> provider resolution -> credential resolution ->
normalize model name -> metadata lookup -> build result. Provider switching uses ``--provider``
exclusively; colons are reserved for OpenRouter variant suffixes (``:free``, ``:extended``)."""

from __future__ import annotations

import logging
import os
import re
from contextlib import suppress
from dataclasses import dataclass, field, replace
from typing import Any, Collection, NamedTuple, Optional

from hermes_cli.providers import (
    LLAMACPP_ALIASES, _inline_provider_matches_exact_id, bare_custom_provider_def, custom_provider_aliases, custom_provider_ids,
    determine_api_mode, get_label, host_mandated_api_mode, is_aggregator, normalize_provider, overlay_profile_id, resolve_provider_full)
from agent.fork_ext.relay_headers import LoopbackLaneRefused, require_loopback_lane
from hermes_cli import provider_seam
from hermes_cli.model_normalize import is_known_vendor_namespace, normalize_model_for_provider, split_version_suffix
from agent.models_dev import (
    ModelCapabilities, ModelInfo, get_model_capabilities, get_model_info, list_provider_models)
from utils import base_url_host_matches, base_url_hostname, base_url_origin, is_unrouted_base_url, same_base_url_origin
# Re-exported: callers/tests patch hermes_cli.model_switch.<name>.
from hermes_cli.model_switch_providers import (
    _NativePickerModelList, _collect_authed_provider_slugs, _credential_pool_is_usable,
    _extra_headers_from_config, _fetch_picker_live_models, _prefetch_provider_models_parallel,
    _prepend_moa_picker_provider, _save_discovered_models_to_config, _saved_entry_on_other_origin,
    AliasKeyBlank, alias_credential_on_disk, alias_route_provider, blank_key_aliases, list_authenticated_providers,
    list_picker_providers, named_alias_needs_custom_route, prewarm_picker_cache_async, startup_alias_request, typed_alias_route, user_alias_table)
from hermes_cli.route_identity import normalize_route_base_url


logger = logging.getLogger(__name__)


def _declared_model_ids(value: Any) -> list[str]:
    """Configured model IDs from ``{"id": {...}}``, ``["a", "b"]``, ``[{"id"|"name": ...}]`` or ``"a"``."""
    if isinstance(value, str):
        candidates: Any = [value]
    elif isinstance(value, dict):
        # Pre-fix Hermes wrote sentinel keys inside the user-facing ``models`` mapping.
        candidates = (k for k in value if k not in ("__explicit_model_allowlist__", "__discovered_model_catalog__"))
    elif isinstance(value, (list, tuple)):
        candidates = (_declared_item_id(item) if isinstance(item, dict) else item for item in value)
    else:
        return []
    ids: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        if not isinstance(candidate, str):
            continue  # non-str items are dropped
        model_id = candidate.strip()
        if model_id and model_id.lower() not in seen:
            seen.add(model_id.lower())
            ids.append(model_id)
    return ids


def _declared_item_id(item: dict) -> Any:
    """``id`` of a ``[{"id": ...}]`` entry, falling back to ``name`` when blank/missing."""
    model_id = item.get("id")
    return model_id if isinstance(model_id, str) and model_id.strip() else item.get("name")


def _entry_models_discovered(entry: Any) -> bool:
    """True when the entry's ``models`` mapping was auto-discovered by Hermes.

    Current shape: entry-level ``models_discovered: true``. Older versions wrote an in-mapping
    ``__discovered_model_catalog__: true`` sentinel — accepted on read (the next save migrates it)."""
    if not isinstance(entry, dict):
        return False
    models = entry.get("models")
    return entry.get("models_discovered") is True or (
        isinstance(models, dict) and models.get("__discovered_model_catalog__") is True)


def _models_config_is_allowlist(value: Any, discovered: bool = False) -> bool:
    """True when ``models:`` is an intentional ID allowlist.

    A mapping like ``{model_id: {context_length: N}}`` is per-model *metadata* written by
    ``_save_custom_provider`` / the wizard, not a catalog narrow (treating it as one made GUI
    pickers show only the saved default for keyless Ollama while the CLI live-probed). List and
    string shapes remain allowlists for no-key endpoints; pin a dict catalog with
    ``discover_models: false``. A catalog Hermes itself persisted (``discovered``) is never a pin."""
    if discovered:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple)):
        return bool(_declared_model_ids(value))
    return False  # None, dict (per-model metadata), or anything else


# --- Non-agentic model warning

_HERMES_MODEL_WARNING = (
    "Nous Research Hermes 3 & 4 models are NOT agentic and are not designed "
    "for use with Hermes Agent. They lack the tool-calling capabilities "
    "required for agent workflows. Consider using an agentic model instead "
    "(Claude, GPT, Gemini, DeepSeek, etc.).")

# Match only the real Nous Research Hermes 3 / 4 chat families; a bare substring check
# false-positived on tool-capable local Modelfiles like ``hermes-brain:qwen3-14b-ctx16k``.
#   match:    NousResearch/Hermes-3-Llama-3.1-70B, hermes-4-405b, openrouter/hermes3:70b
#   no match: hermes-brain:qwen3-14b-ctx16k, qwen3:14b, claude-opus-4-6
_NOUS_HERMES_NON_AGENTIC_RE = re.compile(r"(?:^|[/:])hermes[-_ ]?[34](?:[-_.:]|$)", re.IGNORECASE)

# Opaque proxy model IDs (Palantir Foundry: ``ri.language-model-service..language-model.<slug>``)
# are noise in status output; the provider_label already carries the routing context. Stripped
# for DISPLAY ONLY — never for wire-side comparison, persistence, config writes or alias lookup.
_OPAQUE_MODEL_PREFIXES: tuple[str, ...] = ("ri.language-model-service..language-model.",)


def format_model_for_display(model_name: str) -> str:
    """Human-friendly form of *model_name* for CLI status output (display only, never wire-side)."""
    for prefix in _OPAQUE_MODEL_PREFIXES:
        if model_name and model_name.startswith(prefix):
            return model_name[len(prefix):] or model_name
    return model_name


def format_switch_target(model_name: str) -> str:
    """/model confirmation text: ``sol -> gpt-6.2-sol`` for a slot, else :func:`format_model_for_display`."""
    from hermes_cli.model_registry import slot_resolve
    resolved, slot = slot_resolve(model_name)
    if slot:
        return f"{format_model_for_display(slot)} -> {format_model_for_display(resolved)}"
    return format_model_for_display(model_name)


def is_nous_hermes_non_agentic(model_name: str) -> bool:
    """True if *model_name* is a real Nous Hermes 3/4 chat model (single owner; cli.py uses it too)."""
    return bool(model_name and _NOUS_HERMES_NON_AGENTIC_RE.search(model_name))


def _check_hermes_model_warning(model_name: str) -> str:
    """Warning string if *model_name* is a Nous Hermes 3/4 chat model, else ""."""
    return _HERMES_MODEL_WARNING if is_nous_hermes_non_agentic(model_name) else ""


# --- Model aliases -- short names -> (vendor, family) with NO version numbers,
# resolved dynamically against the live models.dev catalog.

class ModelIdentity(NamedTuple):
    """Vendor slug and family prefix used for catalog resolution."""
    vendor: str
    family: str


MODEL_ALIASES: dict[str, ModelIdentity] = {
    "sonnet":    ModelIdentity("anthropic", "claude-sonnet"),
    "opus":      ModelIdentity("anthropic", "claude-opus"),
    "haiku":     ModelIdentity("anthropic", "claude-haiku"),
    "claude":    ModelIdentity("anthropic", "claude"),
    "gpt5":      ModelIdentity("openai", "gpt-5"),
    "gpt":       ModelIdentity("openai", "gpt"),
    "codex":     ModelIdentity("openai", "codex"),
    "o3":        ModelIdentity("openai", "o3"),
    "o4":        ModelIdentity("openai", "o4"),
    "gemini":    ModelIdentity("google", "gemini"),
    "deepseek":  ModelIdentity("deepseek", "deepseek-chat"),
    "grok":      ModelIdentity("x-ai", "grok"),
    "llama":     ModelIdentity("meta-llama", "llama"),
    "qwen":      ModelIdentity("qwen", "qwen"),
    "minimax":   ModelIdentity("minimax", "minimax"),
    "nemotron":  ModelIdentity("nvidia", "nemotron"),
    "kimi":      ModelIdentity("moonshotai", "kimi"),
    "glm":       ModelIdentity("z-ai", "glm"),
    "step":      ModelIdentity("stepfun", "step"),
    "mimo":      ModelIdentity("xiaomi", "mimo"),
    "trinity":   ModelIdentity("arcee-ai", "trinity")}


# --- Direct aliases — exact model+provider+base_url for endpoints outside the
# models.dev catalog (Ollama Cloud, local servers). Checked BEFORE catalog
# resolution; loaded from config.yaml ``model_aliases:`` / ``model.aliases``.

class DirectAlias(NamedTuple):
    """Exact model mapping that bypasses catalog resolution.

    ``api_key`` / ``key_env`` carry the alias endpoint's OWN credential. Without them the switch
    would keep the *default* provider's key, which 401s against the alias host and sends that
    provider's secret to an unrelated third party. Both default so positional
    ``DirectAlias(model, provider, base_url)`` keeps working. See #83612.
    """
    model: str
    provider: str
    base_url: str
    api_key: str = ""
    key_env: str = ""
    from_plugin: bool = False  # a provider plugin's answer, not a config row or built-in
    key_blank: bool = False  # the row declares an ``api_key: ${VAR}`` whose variable is unset or blank


# Built-in direct aliases (extended via config.yaml model_aliases:)
_BUILTIN_DIRECT_ALIASES: dict[str, DirectAlias] = {}


def _clean(value: Any) -> str:
    """``str(value or "").strip()`` — the config-field normaliser used throughout this module."""
    return str(value or "").strip()

# Merged dict (builtins + user config); populated by _load_direct_aliases()
DIRECT_ALIASES: dict[str, DirectAlias] = {}


def _load_direct_aliases(cfg: Optional[dict] = None) -> tuple[dict[str, DirectAlias], bool]:
    """Load direct aliases from config.yaml (or from the caller's *cfg* snapshot, e.g.
    another profile's effective config for the kanban flagship gate, t_9e7ba884).

    ``model_aliases:`` entries are dicts (``model``, ``provider``, ``base_url``, optional
    ``api_key`` — literal or ``"${VAR}"`` — / ``key_env``); with neither credential field the key
    is resolved from the alias HOST, never from the previously active provider. ``model.aliases``
    never overrides ``model_aliases``; its string entries (``ds-flash: deepseek/deepseek-v4-flash``)
    take the provider from the ``provider/`` prefix, else the current provider.

    Returns ``(merged, ok)`` where *merged* always contains at least the built-in direct aliases. ``ok`` is ``False``
    when reading the user config raised — *merged* then holds builtins only, and the caller must retain its
    last-known-good user aliases rather than pruning to builtins. See #83612."""
    merged, blank = dict(_BUILTIN_DIRECT_ALIASES), frozenset()
    try:
        if cfg is None:
            from hermes_cli.config import load_config
            cfg = load_config()
        blank = blank_key_aliases(cfg, merged)
        model_section = cfg.get("model", {})
        current_provider = model_section.get("provider", "") if isinstance(model_section, dict) else ""
        for key, (section, value) in user_alias_table(cfg, merged).items():
            if section == "model_aliases":
                merged[key] = DirectAlias(  # a row with neither provider nor endpoint only renames the model
                    model=value.get("model", ""), base_url=value.get("base_url", ""), api_key=_clean(value.get("api_key", "")),
                    provider=value.get("provider") or (not value.get("base_url") and current_provider) or "custom",
                    key_env=_clean(value.get("key_env", "")), key_blank=key in blank)
            elif isinstance(value, dict):
                merged[key] = DirectAlias(
                    model=_clean(value.get("model")), provider=_clean(value.get("provider")) or current_provider or "custom",
                    base_url=_clean(value.get("base_url", "")), api_key=_clean(value.get("api_key", "")),
                    key_env=_clean(value.get("key_env", "")), key_blank=key in blank)
            else:
                val = value.strip()
                provider, model = val.split("/", 1) if "/" in val else (current_provider, val)
                merged[key] = DirectAlias(model=model.strip(), provider=provider.strip() or current_provider, base_url="")
    except Exception:
        # Config read failed — signal degraded so the caller keeps last-known-good user
        # aliases instead of pruning to builtins.
        return merged, False
    return merged, True


# Copy of what the loader last produced. Callers and tests seed DIRECT_ALIASES both by rebinding
# and by editing in place, so only comparing against what we wrote tells our own contents from
# someone else's.
_DIRECT_ALIAS_LOADED: Optional[dict] = None
# Latched on a degraded config read so the retain-last-known-good warning fires once per
# healthy->degraded transition, not on every call while a mid-write YAML persists.
_DIRECT_ALIASES_DEGRADED = False


def _ensure_direct_aliases() -> None:
    """Refresh DIRECT_ALIASES from config on every call (hot reload).

    ``load_config()`` is mtime-cached (``_LOAD_CONFIG_CACHE``, keyed on the ACTIVE profile's
    config path + ``(mtime_ns, size)``), so on an unchanged config this is a ``stat()`` plus a
    small merge over ~10 entries — no YAML re-parse — and a profile switch re-resolves naturally.
    Dropping the old load-once guard lets a ``model.aliases`` / ``model_aliases`` edit take
    effect on the next ``/model`` switch with no gateway restart.

    Mutates the existing DIRECT_ALIASES dict IN PLACE (never rebinds — keeps
    ``from hermes_cli.model_switch import DIRECT_ALIASES`` references valid) and never
    ``.clear()``s it, so a concurrent reader never observes an empty dict. Contents that are not
    what the loader last wrote were seeded or edited by a caller and are not ours to discard.
    On a degraded config read it retains the current (last-known-good) dict rather than pruning
    user aliases back to builtins, warning once per degraded->healthy transition.
    """
    global _DIRECT_ALIASES_DEGRADED, _DIRECT_ALIAS_LOADED
    if DIRECT_ALIASES and DIRECT_ALIASES != _DIRECT_ALIAS_LOADED:
        return
    loaded = _load_direct_aliases()
    fresh, ok = loaded if isinstance(loaded, tuple) else (loaded, True)
    if not ok and DIRECT_ALIASES:
        if not _DIRECT_ALIASES_DEGRADED:
            logger.warning(
                "model alias refresh: config read failed; retaining %d "
                "last-known-good alias(es) (aliases stay stale until config "
                "loads cleanly)", len(DIRECT_ALIASES),
            )
            _DIRECT_ALIASES_DEGRADED = True
        return
    _DIRECT_ALIASES_DEGRADED = False  # healthy read: re-arm the warning
    # Snapshot keys first (materialized list) so pruning can't raise "dict changed size during
    # iteration"; prune removed entries, then overlay the fresh set — never emptying the dict.
    for key in [k for k in DIRECT_ALIASES if k not in fresh]:
        DIRECT_ALIASES.pop(key, None)
    DIRECT_ALIASES.update(fresh)
    _DIRECT_ALIAS_LOADED = dict(fresh)


def direct_alias_for(name: str, cfg: Optional[dict] = None, *, of: Collection[str] = ()) -> Optional[DirectAlias]:
    """What *name* means to the bound profile: its config row (read from *cfg* when given) or a built-in, else a
    provider plugin's answer (``providers.register_model_alias_hook``); *of* accepts only those providers' answers."""
    from providers import resolve_model_alias
    if cfg is None:
        _ensure_direct_aliases()
    row = (DIRECT_ALIASES if cfg is None else _load_direct_aliases(cfg)[0]).get(_clean(name).lower())
    if row is None and (answer := resolve_model_alias(name, of)):
        row = DirectAlias(model=answer[1], provider=answer[0], base_url="", from_plugin=True)
    return row


def startup_alias_for(raw: str, cfg: Optional[dict] = None, custom_ids: Optional[set[str]] = None) -> Optional[DirectAlias]:
    """What ``-m raw`` runs: *raw* itself as an alias, else a plugin's alias typed behind ONE provider qualifier
    (``openai-codex/seat-b7``) and answered by that provider. Startup, stored pins and the flagship check all ask here."""
    from hermes_cli.models import normalize_provider as canonical, parse_model_input
    if (hit := direct_alias_for(raw, cfg)) is not None:
        return hit
    provider, name = parse_model_input(raw, "", custom_ids=custom_ids)
    if not provider:
        provider, name = (part.strip() for part in (*re.split("[:/]", raw, maxsplit=1), "")[:2])
    hit = direct_alias_for(name, cfg, of={provider.lower(), canonical(provider)}) if provider and name else None
    return hit if hit and hit.from_plugin else None  # a config row behind a qualifier: the callers' rule, as before


def direct_alias_api_key(alias: DirectAlias) -> str:
    """Resolve a direct alias's own credential, or "" when it has none.

    Precedence: ``api_key: "${VAR}"`` (env indirection) > literal ``api_key`` > ``key_env``.
    Env reads go through the per-profile secret scope: a raw ``os.environ`` read hands this
    profile whatever key the process env holds — another profile's, under the multiplexed gateway."""
    raw = (alias.api_key or "").strip()
    if raw.startswith("${") and raw.endswith("}"):
        return _scoped_key_env(raw[2:-1].strip())
    if raw:
        return raw
    return _scoped_key_env((alias.key_env or "").strip())


def direct_alias_runtime_request(alias: DirectAlias) -> tuple[str, Optional[str]]:
    """``(requested_provider, explicit_api_key)`` for resolving *alias*.

    Single owner of the invariant that a URL-bearing direct alias resolves its credential for
    the alias HOST, never for its provider label: a label like ``anthropic`` on an unrelated URL
    would otherwise reach that provider's explicit-runtime branch and put the live vendor token
    on the foreign wire. Bare ``custom`` is host-gated, so an authoritative URL still resolves
    its vendor key and a foreign one resolves none. An alias with no base_url keeps its label —
    there is no foreign host, and the label is the only routing information.

    See #28660.
    """
    return ("custom" if alias.base_url else (alias.provider or "custom")), direct_alias_api_key(alias) or None


# Hosts where plaintext HTTP is not a downgrade — no network hop to intercept.
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0"})


def _may_reuse_session_credential(session_base_url: str, alias_base_url: str) -> bool:
    """Whether the session's key may follow a switch to *alias_base_url*.

    Same hostname is NOT sufficient: ``http://h`` and ``https://h:8443`` are different trust
    boundaries, and an alias that drops the scheme would put a live bearer secret on the wire in
    the clear. Require an identical (scheme, host, port) and refuse plaintext outside loopback."""
    session = base_url_origin(session_base_url)
    alias = base_url_origin(alias_base_url)
    if not session[1] or session != alias:
        return False
    scheme, hostname, _ = alias
    return scheme == "https" or hostname in _LOOPBACK_HOSTS


def _is_own_server(provider: str, config: Optional[dict]) -> bool:
    """Whether *provider* is the user's own server: a local provider, or an endpoint *config* (None: the bound
    profile's) declares, under every name the runtime routes to it (``Local MLX`` is also ``local-mlx``)."""
    from hermes_cli.models_validate import _is_self_hosted_provider
    from hermes_cli.runtime_provider_custom import _get_named_custom_provider
    return _is_self_hosted_provider(provider) or _get_named_custom_provider(
        provider, config, resolve_credentials=False) is not None


def _maybe_local_tag(model: str, provider: str, config: Optional[dict]) -> bool:
    """Whether *model* is shaped like an Ollama tag (``solar:10.7b``) and *provider* is the user's own server."""
    return model.count(":") == 1 and "/" not in model and _is_own_server(provider, config)


def _saved_publisher_id(model: str, provider: str, config: dict) -> bool:
    """Whether *model*, saved with the user's own server *provider*, is that server's ``publisher/model`` id
    (``google/gemma-3-12b``) although ``providers:`` has its first word too. ``box/model`` saved with ``box`` is not."""
    from hermes_cli.runtime_provider_custom import _get_named_custom_provider
    prefix = model.partition("/")[0].strip()
    if prefix.lower() == provider.strip().lower() or not _is_own_server(provider, config):
        return False
    named = _get_named_custom_provider(prefix, config, resolve_credentials=False)
    return named is None or named != _get_named_custom_provider(provider, config, resolve_credentials=False)


class StartupModelRoute(NamedTuple):
    """Model/provider pair resolved before an agent is constructed."""
    model: str
    provider: str = ""
    base_url: str = ""
    api_key: str = ""


def resolve_startup_model_route(
    raw_model: str, *, explicit_provider: str = "", current_provider: str = "",
    user_providers: Optional[dict] = None,
    custom_providers: Optional[list] = None, alias_config: Optional[dict] = None,
    explicit_api_key: Optional[str] = None, explicit_base_url: Optional[str] = None,
    saved: bool = False) -> Optional[StartupModelRoute]:
    """Resolve aliases, ``provider:model`` and configured ``provider/model`` input at startup.

    ``HermesCLI`` is constructed before the interactive ``/model`` pipeline runs; resolving here keeps startup from
    attaching the configured default provider to an explicitly requested model. ``provider/model`` strings are consumed
    only for providers present in user config. When ``current_provider`` is a routing aggregator and the raw string is an
    aggregator-native slug (``anthropic/claude-opus-4.6`` on OpenRouter) the input stays on the aggregator — a
    ``providers:`` block for the same vendor must not steal the route. ``alias_config`` is a caller's config snapshot to
    read aliases from instead of the global cache. ``explicit_api_key`` / ``explicit_base_url`` are the launch's own.
    ``saved``: *raw_model* is ``model.default``, not typed, so a tag or ``publisher/model`` saved with the user's own server stays its id.
    An empty ``provider`` in the answer keeps the configured one. Raises :class:`AliasKeyBlank` for an unset own key."""
    raw = _clean(raw_model)
    if not raw:
        return None

    custom_ids = custom_provider_ids(user_providers, custom_providers)
    direct = startup_alias_for(raw, alias_config, custom_ids)
    if direct is not None:
        alias_provider, alias_key = startup_alias_request(raw, direct, alias_config)  # for the alias HOST (#28660)
        if direct.base_url and (explicit_api_key or (
                explicit_base_url and not same_base_url_origin(explicit_base_url, direct.base_url))):
            alias_key = None  # the launch has its own key, or goes to another host
        elif direct.base_url and direct.key_blank:
            raise AliasKeyBlank(raw.lower())
        if explicit_provider:  # over the alias's own label; the alias's key goes only with its own URL
            alias_provider, alias_key = typed_alias_route(
                direct, explicit_provider, alias_key, alias_config, bool(explicit_api_key or explicit_base_url))
        return StartupModelRoute(direct.model, alias_provider, direct.base_url, alias_key or "")

    if explicit_provider:
        return None
    # ``custom:<name>:<model>`` / ``<provider>:<model>``, as ``/model`` accepts it. Undecoded, the default provider
    # gets the whole prompt under the unsplit name, then 404s (#73943). The ids come from the caller's config.
    from hermes_cli.models import normalize_provider as catalog_id, parse_model_input
    qualified_provider, qualified_model = parse_model_input(raw, "", custom_ids=custom_ids)
    # The first colon in custom:box/model belongs to the configured provider,
    # not the bare custom:model fallback. Keep aggregator slugs opaque.
    if qualified_provider == "custom":
        prefix, _, model = raw.partition("/")
        if prefix.strip().lower() in custom_ids and model.strip():
            return None if is_aggregator(current_provider) else StartupModelRoute(model=model.strip(), provider=prefix.strip().lower())
    config = {"providers": user_providers, "custom_providers": custom_providers}
    if saved and qualified_provider.partition(":")[0] != "custom" and _maybe_local_tag(raw, current_provider, config):
        return None
    if qualified_provider:
        return StartupModelRoute(model=qualified_model, provider=qualified_provider)
    if "/" not in raw:
        return None
    prefix, model = (part.strip() for part in raw.split("/", 1))
    if not prefix or not model or (saved and _saved_publisher_id(raw, current_provider, config)):
        return None

    if current_provider:
        try:
            from hermes_cli.providers import is_routing_aggregator, normalize_provider as _norm_prov
            if is_routing_aggregator(_norm_prov(current_provider)):
                from hermes_cli.models import _find_openrouter_slug
                if _find_openrouter_slug(raw):
                    return None
        except Exception:
            pass

    configured = {str(name).strip().lower() for name in (user_providers or {}) if str(name).strip()}
    configured.update(
        f"custom:{entry.get('name', '').strip().lower()}"
        for entry in (custom_providers or [])
        if isinstance(entry, dict) and _clean(entry.get("name")))
    canonical = catalog_id(prefix)
    provider = next((p for p in (prefix, canonical) if p.lower() in configured), None)
    return None if provider is None or is_aggregator(canonical) else StartupModelRoute(model=model, provider=provider)


_AGGREGATOR_VENDOR_NAMESPACES = {
    # Common OpenRouter / aggregator vendor namespaces.  When the current provider is an aggregator, ``vendor:model``
    # is legacy shorthand for ``vendor/model`` and must not be stolen by inline provider parsing.
    "anthropic",
    "cohere",
    "deepseek",
    "google",
    "meta-llama",
    "mistral",
    "mistralai",
    "moonshotai",
    "nousresearch",
    "nvidia",
    "openai",
    "perplexity",
    "qwen",
    "x-ai",
    "z-ai",
    "zai-org",
}


def _user_provider_lists_model(raw_model: str, current_provider: str, user_providers: dict | None) -> bool:
    """Return True if current user-provider config explicitly lists ``raw_model``.

    Private endpoints often expose vendor-qualified model ids such as
    ``moonshotai/Kimi-K2.6-ACED``. Those are model ids on the current private
    provider, not inline provider switches.
    """
    if not user_providers or not current_provider:
        return False
    cfg = user_providers.get(current_provider)
    if not isinstance(cfg, dict):
        return False
    cfg_models = cfg.get("models", {})
    if isinstance(cfg_models, dict):
        return raw_model in cfg_models
    if isinstance(cfg_models, list):
        if raw_model in cfg_models:
            return True
        return any(
            isinstance(entry, dict) and entry.get("name") == raw_model
            for entry in cfg_models
        )
    return False


def _parse_inline_provider_model(
    raw_input: str,
    current_provider: str,
    user_providers: dict | None = None,
    custom_providers: list | None = None,
) -> Optional[tuple[str, str]]:
    """Parse ``provider:model`` or ``provider/model`` when unambiguous.

    Colon is the strongest signal because OpenRouter-style variant tags appear
    only after a slash (``vendor/model:free``), so ``provider:model`` can be
    treated as a provider switch when the left-hand side is an exact provider
    id. On aggregators, common vendor namespaces keep legacy ``vendor:model``
    behavior. Slash is ambiguous with aggregator ``vendor/model`` slugs, so
    slash shorthand is accepted only when the current provider is not an
    aggregator.
    """
    raw = (raw_input or "").strip()
    # INV-PROV (C7): reject any raw input carrying a URL scheme — an inline
    # base_url must never enter the switch here (see parse_model_flags docstring).
    if not raw or "://" in raw:
        return None
    if _user_provider_lists_model(raw, current_provider, user_providers):
        return None

    from hermes_cli.model_ref import parse_ref

    # A failed colon candidate can still be part of a provider id (custom:box/model).
    for separator in (":", "/"):
        left, _, right = raw.partition(separator)
        left, right = left.strip(), right.strip()
        if not left or not right or "/" in left:
            continue
        if is_aggregator(current_provider) and (
            separator == "/" or left.lower() in _AGGREGATOR_VENDOR_NAMESPACES
        ):
            return None
        pdef = resolve_provider_full(left, user_providers, custom_providers)
        if pdef is None or not _inline_provider_matches_exact_id(left, pdef.id):
            continue

        # Use the shared lane boundary but preserve case and window suffixes.
        text = left.lower() + "/" + right
        try:
            lane = parse_ref(text, provider=left).lane
        except ValueError:
            # Exact providers also accept opaque non-slot ids such as /models/Qwen.
            return pdef.id, right
        if lane:
            return pdef.id, text[len(lane) + 1:]

    return None

def resolve_startup_model_arg(
    raw_model: Optional[str],
    current_provider: str,
    user_providers: dict | None = None,
    custom_providers: list | None = None,
    *,
    provider_named: bool = False,
) -> tuple[Optional[str], Optional[str]]:
    """Resolve a non-interactive ``-m/--model`` value the way ``/model`` would.

    ``hermes chat -m <x>`` used to hand the raw string straight to the current
    provider. That silently broke the two shorthands users reach for most:

    * config aliases (``-m grok`` / ``-m fable`` from ``model.aliases``) — the
      provider received the literal word ``grok``, 400'd, and the fallback
      chain quietly switched to a different provider *and model* (measured
      2026-09-18: ``-m grok`` on claude-apr → ``claude-apx-1/claude-opus-5``).
    * inline provider qualification (``-m xai-oauth/grok-4.6`` /
      ``-m xai-oauth:grok-4.6``) — the whole thing was sent as a model id to
      the current provider, same silent fallback.

    Returns ``(provider, model)``. ``provider`` is ``None`` when the input
    carries no provider information (plain model id, or ``moa:`` which the
    caller handles first). Never raises: any resolution failure returns the
    input unchanged so the existing provider-side validation still runs.
    Only DIRECT aliases (exact mappings: config rows, plugin answers) are honored here —
    the catalog-search alias ladder needs network/credentials and belongs to
    the interactive ``/model`` path.

    ``provider_named``: ``current_provider`` was given beside the model (``--provider``, a stored
    pin), it is not the configured default. When it is the user's own server, a tag (``solar:10.7b``)
    is that server's model id, unless its first word names an own server too (``lmstudio:qwen3``).
    """
    if not isinstance(raw_model, str):
        return None, raw_model
    raw = raw_model.strip()
    if not raw or raw.lower().startswith("moa:") or "://" in raw:
        return None, raw_model
    # A bare token may itself be a provider name (``-m claude-apx-7``); the refresh
    # callback decides whether it is one, so pass it as the candidate.
    _typed = re.split(r"[:/]", raw, maxsplit=1)
    provider_seam.refresh("typed", _typed[0] if len(_typed) > 1 else raw)
    try:
        # None lets parse_model_input consult the bound profile for stored routes.
        custom_ids = None if user_providers is None and custom_providers is None else custom_provider_ids(
            user_providers, custom_providers)
        direct = startup_alias_for(raw, custom_ids=custom_ids)
        if direct is not None and direct.from_plugin:
            return direct.provider, direct.model
        inline = _parse_inline_provider_model(
            raw, current_provider or "", user_providers, custom_providers
        )
        if inline is not None and provider_named:
            config = None if user_providers is None and custom_providers is None else {
                "providers": user_providers, "custom_providers": custom_providers}
            if _maybe_local_tag(raw, current_provider, config) and not _is_own_server(raw.partition(":")[0], config):
                inline = None
        if inline is not None:
            provider, model = inline
            # A VENDOR namespace (`anthropic/…`, `openai/…`, `deepseek/…`) is a model-id prefix, not a provider switch
            # — the target provider strips it in _normalize_model_for_provider. Hijacking it here would route `-m
            # anthropic/claude-opus-4.6` away from the configured provider instead of stripping to `claude-opus-4.6`
            # (regressed the foreign-provider-prefix incident guard).
            head = raw.split("/", 1)[0].split(":", 1)[0].strip().lower()
            if is_known_vendor_namespace(head):
                return None, raw_model
            da = DIRECT_ALIASES.get(model.strip().lower())  # it may itself be a direct alias (``xai:grok``)
            if da is not None and da.provider == provider:
                model = da.model
            return provider, model
        if direct is not None:
            return (direct.provider or None), direct.model
    except Exception:  # pragma: no cover - resolution must never block startup
        logger.debug("startup -m alias resolution failed for %r", raw, exc_info=True)
    return None, raw_model


def resolve_model_pair_for_storage(
    model: Optional[str],
    provider: Optional[str] = None,
) -> tuple[Optional[str], Optional[str]]:
    """Resolve a ``(model, provider)`` pair at WRITE time for a PERSISTED record.

    Thin policy wrapper over :func:`resolve_startup_model_arg` — the single
    resolver — for the non-interactive entry points that *store* a model
    string for something else to run later (kanban card overrides, cron job
    pins). Without it those records keep a raw ``model.aliases`` key such as
    ``grok``, which the dispatched worker hands to its configured provider;
    the provider 400s and the fallback chain silently serves a different
    provider AND model behind a one-line banner (measured 2026-09-18).

    Resolving at write time — rather than at spawn/fire time — also pins the
    record: retargeting ``model.aliases.grok`` later cannot silently change
    what an already-stored card or job runs.

    Precedence mirrors ``/model`` and the CLI ``-m`` path: an EXPLICIT
    ``provider`` wins over a provider implied by the model string, and it is
    also what aggregator detection is evaluated against (so ``vendor/model``
    stays a model id on an aggregator). Returns ``(model, provider)``
    unchanged on anything it cannot resolve; never raises.
    """
    if not isinstance(model, str) or not model.strip():
        return model, provider
    explicit_provider = (provider or "").strip() or None
    resolved_provider, resolved_model = resolve_startup_model_arg(
        model, explicit_provider or "", provider_named=bool(explicit_provider)
    )
    if explicit_provider:
        # `--model X --provider Y`: the explicit flag wins, like /model.
        return resolved_model, explicit_provider
    return resolved_model, (resolved_provider or None)

def _configured_but_unlisted_message(
    model: str, provider: str, provider_label: str = ""
) -> str | None:
    """Message for a user-configured model the live listing omitted, or None.

    A proxy fronting a subscription (CLIProxyAPI ``cpa`` et al.) drops a model
    from ``/v1/models`` while every account behind it is quota-exhausted. The
    generic "not found ... Similar models: ..." then reads as a typo when the
    id is real (2026-09-29: ``/model k3`` -> ``kimi-k3`` during a kimi 5-hour
    cap). A ``model.aliases`` / ``model_aliases`` entry naming this exact
    provider+model is the user's own evidence the id exists, so say so.
    """
    _ensure_direct_aliases()
    want_model = (model or "").strip().lower()
    want_provider = (provider or "").strip().lower()
    names = sorted(
        name
        for name, alias in DIRECT_ALIASES.items()
        if (alias.model or "").strip().lower() == want_model
        and (alias.provider or "").strip().lower() == want_provider
    )
    if not names:
        return None
    label = provider_label or provider
    return (
        f"Model `{model}` is configured (alias `{names[0]}`) but {label} is "
        f"not listing it right now. The model name is valid; the provider "
        f"cannot serve it at the moment, most often because the subscription "
        f"quota is exhausted. Wait for the quota window to reset, or pick "
        f"another model."
    )

# --- Result dataclasses

@dataclass
class ModelSwitchResult:
    """Result of a model switch attempt."""
    success: bool
    new_model: str = ""
    target_provider: str = ""
    provider_changed: bool = False
    api_key: str = ""
    base_url: str = ""
    api_mode: str = ""
    request_overrides: Optional[dict] = None
    error_message: str = ""
    warning_message: str = ""
    provider_label: str = ""
    resolved_via_alias: str = ""
    capabilities: Optional[ModelCapabilities] = None
    runtime_capabilities: Optional[dict[str, bool]] = None
    model_info: Optional[ModelInfo] = None
    is_global: bool = False
    # The resolved direct alias's own ``base_url`` (and the credential decided for it) replaced the
    # provider's route. ``resolved_via_alias`` alone is also set by a built-in shortcut, an endpointless
    # entry or a process provider's declared id, which name a model like a plain pick.
    alias_endpoint_applied: bool = False


@dataclass(frozen=True)
class ModelFlagParseResult:
    """Parsed flags for a /model command."""
    model_input: str
    explicit_provider: str = ""
    reasoning_effort: str = ""
    is_global: bool = False
    force_refresh: bool = False
    is_session: bool = False
    is_once: bool = False
    exact: bool = False


# --- Flag parsing

_BOOL_FLAGS = {"--global": "is_global", "--session": "is_session", "--refresh": "force_refresh", "--once": "is_once",
               "--exact": "exact"}
_VALUE_FLAGS = {"--provider": "explicit_provider", "--reasoning": "reasoning_effort"}


def parse_model_flags_detailed(raw_args: str) -> ModelFlagParseResult:
    """Parse /model flags: ``--provider X``, ``--reasoning <level>``, ``--global``, ``--session``,
    ``--refresh``, ``--once``, ``--exact`` (store the literal id, never its slot: t_efde9d1a).

    ``--once`` is parsed here but interpreted by each caller (each frontend has its own
    live-session restore hook). ``is_global`` / ``is_session`` are raw flag presences; the
    effective persistence decision belongs to :func:`resolve_persist_behavior`. ``reasoning_effort``
    is the raw level word (validated by :func:`hermes_constants.parse_reasoning_effort` at apply
    time) so a model pick and its effort travel as ONE request on every surface.

    INV-PROV (SPEC 2026-07-07 reasoning-model-switch-visibility, C7): this parser accepts NO
    inline credential material (no --api-key / --base-url). That is load-bearing for
    session-model-override PERSISTENCE (P3b): because /model can't supply inline creds,
    config-resolvability is a faithful proxy for credential provenance, so a persisted override
    can be safely re-resolved from provider config on restart. Guarded by
    tests/gateway/test_model_override_persistence.py::test_model_command_has_no_inline_credential_flag.
    """
    # Telegram/iOS auto-convert ``--`` to an em/en dash: normalize a single Unicode dash before
    # a flag keyword.
    raw_args = re.sub(r'[\u2012\u2013\u2014\u2015](provider|reasoning|global|session|refresh|once|exact)', r'--\1', raw_args)

    # Hand-rolled: model IDs may contain colons/slashes and the historical parser did not
    # require shell quoting.
    flags: dict[str, bool] = dict.fromkeys(_BOOL_FLAGS.values(), False)
    values: dict[str, str] = dict.fromkeys(_VALUE_FLAGS.values(), "")
    filtered: list[str] = []
    tokens = iter(raw_args.split())
    for tok in tokens:
        if tok in _BOOL_FLAGS:
            flags[_BOOL_FLAGS[tok]] = True
        elif tok in _VALUE_FLAGS and (value := next(tokens, None)) is not None:
            values[_VALUE_FLAGS[tok]] = value
        else:
            filtered.append(tok)  # a trailing bare ``--provider`` stays part of the model text
    # Discord's native /model renders its option as ``name:<value>``; pasting that text into any
    # other surface (Telegram, Slack, CLI, TUI) used to make ``name:claude-bpx-5/x`` the model id
    # under the CURRENT provider. Strip a leading option label here, once, for every surface.
    if filtered:
        _opt = re.match(r"(?i)^(?:name|model)[:=](.*)$", filtered[0])
        if _opt is not None:
            if _opt.group(1):
                filtered[0] = _opt.group(1)
            else:  # "name: <value>" — label token on its own
                filtered.pop(0)
    return ModelFlagParseResult(model_input=" ".join(filtered).strip(), **values, **flags)


def resolve_persist_behavior(
    is_global: bool, is_session: bool, is_once: bool = False, explicit_provider: str = "") -> bool:
    """Decide whether a ``/model`` switch should persist to ``config.yaml``.

    Order: ``--once`` / ``--session`` -> False; ``--global`` -> True; no default configured yet
    (neither ``model.default`` nor ``model.provider`` — a fresh install's first pick) -> True, so
    the pick does not evaporate into whatever ``*_API_KEY`` is lying around on the next launch;
    ``model.persist_switch_by_default`` -> True (the user's explicit opt-in to persistence);
    ``--provider`` without a persist flag -> False (exploratory). A flat-string ``model`` IS a configured
    default; an unreadable config -> False.

    1. ``--once`` explicitly opts out → ``False`` (next turn only). 2. ``--session`` explicitly opts out →
    ``False`` (this session only). 3. 4. Applies to every surface (CLI, gateway, Desktop picker) so no
    client has to hardcode ``--global``. 5. ``model.persist_switch_by_default: true`` also covers provider picks (a pick between two providers sharing one ``base_url`` is tenant selection on the same backend, not exploration;
    session-scoping it silently serves the next chat with the other twin's key). 6. Without that opt-in, provider switches stay exploratory — the user is trying a different backend for this conversation, not reconfiguring the default. The key defaults to ``False`` (a plain ``/model <name>`` affects only the current session); users who want the old persist-by-default behavior can set it to ``true``; a one-off ``--global`` always persists, and ``--session`` / ``--once`` always opt out. See #86414.
    """
    if is_once or is_session:
        return False
    if is_global:
        return True
    try:
        from hermes_cli.config import load_config
        model_cfg = load_config().get("model")
    except Exception:
        return False
    if isinstance(model_cfg, dict):
        if not (model_cfg.get("default") or model_cfg.get("provider")):
            return True
        if bool(model_cfg.get("persist_switch_by_default", False)):
            return True
        if explicit_provider:
            return False
        return False
    return not model_cfg


# --- Single-owner /model request parsing + effective-model resolution. Surfaces
# (cli.py, gateway/slash_commands.py, tui_gateway/server.py, api_server.py)
# map error codes to their own copy but never re-derive the semantics.

# Error codes emitted by parse_model_switch_args().
MODEL_SWITCH_ERR_ONCE_WITH_GLOBAL = "once_with_global"
MODEL_SWITCH_ERR_ONCE_REQUIRES_TARGET = "once_requires_target"
MODEL_SWITCH_ERR_BAD_REASONING = "bad_reasoning"
MODEL_SWITCH_ERR_RESET_WITH_FLAGS = "reset_with_flags"

# Canonical (surface-neutral) error copy. Surfaces prepend their own decoration ("  ✗ " in the
# CLI, "❌ " in the gateway) but MUST NOT change the core sentence — it is shared user-visible copy.
MODEL_SWITCH_ERROR_TEXT = {
    MODEL_SWITCH_ERR_ONCE_WITH_GLOBAL: "/model --once cannot be combined with --global",
    MODEL_SWITCH_ERR_ONCE_REQUIRES_TARGET: "/model --once requires a model or provider.",
    MODEL_SWITCH_ERR_BAD_REASONING: "/model --reasoning takes none, minimal, low, medium, high, xhigh, max, ultra or persistent.",
    MODEL_SWITCH_ERR_RESET_WITH_FLAGS: (
        "/model reset takes no flags — it clears this session's model override so the "
        "configured default applies again.")}

# ``/model reset`` clears the session's /model override instead of switching to a model named
# "reset". Deliberately NOT aliased to "default": MoA's default preset is literally named
# "default", so ``/model default`` keeps resolving through exact_moa_preset_name(). A model whose
# bare id is "reset" stays reachable by its qualified slug (``vendor/reset``, ``vendor:reset``).
MODEL_SWITCH_RESET_TOKEN = "reset"


@dataclass(frozen=True)
class ModelSwitchRequest:
    """A fully parsed /model command request.

    ``scope`` is the *requested* persistence scope from the flags alone: ``"once"`` |
    ``"session"`` | ``"global"`` | ``"default"`` (the effective decision then belongs to
    :func:`resolve_persist_behavior`). ``errors`` carries ``MODEL_SWITCH_ERR_*`` codes rendered
    via :data:`MODEL_SWITCH_ERROR_TEXT`. ``model_input`` keeps it a drop-in for
    :class:`ModelFlagParseResult` consumers."""
    raw: str
    target: str
    explicit_provider: str = ""
    reasoning_effort: str = ""
    is_global: bool = False
    is_session: bool = False
    is_once: bool = False
    force_refresh: bool = False
    exact: bool = False
    scope: str = "default"
    errors: tuple = ()

    @property
    def model_input(self) -> str:
        return self.target

    def error_messages(self) -> list:
        """Canonical (undercorated) error strings for this request."""
        return [MODEL_SWITCH_ERROR_TEXT[code] for code in self.errors]

    @property
    def is_reset(self) -> bool:
        """``/model reset`` with no flags: clear the session override, keep the conversation."""
        return self.target.strip().lower() == MODEL_SWITCH_RESET_TOKEN and not self.errors


def parse_model_switch_args(raw: str) -> ModelSwitchRequest:
    """The ONE parser for every /model surface: tokenization plus flag-conflict validation.

    ``--once`` + ``--global`` -> ``MODEL_SWITCH_ERR_ONCE_WITH_GLOBAL``; ``--once`` with neither
    a model nor ``--provider`` -> ``MODEL_SWITCH_ERR_ONCE_REQUIRES_TARGET``; an unknown
    ``--reasoning`` level -> ``MODEL_SWITCH_ERR_BAD_REASONING``; ``reset`` with any flag ->
    ``MODEL_SWITCH_ERR_RESET_WITH_FLAGS`` (see :attr:`ModelSwitchRequest.is_reset`). Targets pass through
    untouched (bare names, ``vendor/model``, ``vendor:model``) for :func:`switch_model`."""
    raw = str(raw or "")
    parsed = parse_model_flags_detailed(raw)

    errors: list = []
    if parsed.is_once and parsed.is_global:
        errors.append(MODEL_SWITCH_ERR_ONCE_WITH_GLOBAL)
    if parsed.is_once and not parsed.model_input and not parsed.explicit_provider:
        errors.append(MODEL_SWITCH_ERR_ONCE_REQUIRES_TARGET)
    if parsed.reasoning_effort:
        from hermes_constants import parse_reasoning_effort
        if parse_reasoning_effort(parsed.reasoning_effort) is None:
            errors.append(MODEL_SWITCH_ERR_BAD_REASONING)
    if parsed.model_input.strip().lower() == MODEL_SWITCH_RESET_TOKEN and (
            parsed.explicit_provider or parsed.reasoning_effort or parsed.is_global
            or parsed.is_session or parsed.is_once):
        errors.append(MODEL_SWITCH_ERR_RESET_WITH_FLAGS)
    # First matching flag wins: once > session > global > default.
    scope = next((name for name, on in (("once", parsed.is_once), ("session", parsed.is_session),
                                        ("global", parsed.is_global)) if on), "default")
    return ModelSwitchRequest(
        raw=raw, target=parsed.model_input, scope=scope, errors=tuple(errors),
        **{f: getattr(parsed, f)
           for f in ("explicit_provider", "reasoning_effort", "is_global", "is_session", "is_once", "force_refresh",
                     "exact")})


def _effective_model_candidate(value: Any) -> str:
    """Extract a model-name candidate from a str / dict / attr-object."""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        return _clean(value.get("model"))
    model_attr = getattr(value, "model", None)
    return _clean(model_attr) if model_attr is not None else ""


def resolve_effective_model(
    session_overrides: Any = None, channel_config: Any = None, global_config: Any = "") -> str:
    """Resolve the effective model: session override > channel > global.

    Single owner of the precedence rule gateway/run.py and api_server.py each used to encode.
    Each argument may be a model string, a dict with a ``"model"`` key, or an object with a
    ``.model`` attribute; empty entries fall through to the next tier."""
    for tier in (session_overrides, channel_config, global_config):
        candidate = _effective_model_candidate(tier)
        if candidate:
            return candidate
    return ""


# --- Alias resolution

def _model_sort_key(model_id: str, prefix: str) -> tuple:
    """Sort key preferring higher versions after the family prefix, then ranked suffix tokens.

    With prefix ``"mimo"``: ``mimo-v2.5-pro`` -> (-2.5, 0, 'pro'), ``mimo-v2.5`` -> (-2.5, 1, ''),
    ``mimo-v2-omni`` -> (-2.0, 1, 'omni')."""
    # Strip the prefix (and optional "/" separator for aggregator slugs)
    rest = model_id[len(prefix):].removeprefix("/").lstrip("-").strip()
    nums, suffix_buf = split_version_suffix(rest)
    suffix = suffix_buf.lower().strip("-_.").strip()

    # YYYYMMDD date stamps (claude-opus-4-20250514) are snapshot markers, not version components,
    # and would dwarf real point versions; keep them as a trailing tiebreaker so bare IDs sort
    # before their dated snapshots and newer snapshots before older. The 19_000_101 threshold
    # reclassifies only 8-digit stamps (mistral-large-2411, gpt-4-0613 keep sorting as versions).
    version_key = tuple(-n for n in nums if n < 19_000_101)  # negate: higher sorts first
    date_stamp = max((n for n in nums if n >= 19_000_101), default=0.0)
    date_key = (0.0, 0.0) if date_stamp == 0.0 else (1.0, -date_stamp)

    # Suffix quality: pro/max/plus/turbo (0) > no suffix / omni / flash / mini (1). "sol" is the
    # flagship tier of the GPT-5.6 series (sol > terra > luna); without it `/model gpt` would
    # tiebreak alphabetically onto luna, the cheapest. GPT-6 put "astra" above "sol": both rank 0 and
    # the alphabetical tiebreak lands on astra, so `/model gpt` still resolves to the flagship.
    suffix_rank = 0 if suffix in ("pro", "max", "plus", "turbo", "sol", "astra") else 1
    return version_key + (suffix_rank, suffix) + date_key


class AmbiguousAliasError(Exception):
    """Alias family-matches multiple catalog models; caller must disambiguate.

    Raised by :func:`resolve_alias` instead of silently picking one via version-sort heuristics.
    ``candidates`` is sorted best-guess-first (see :func:`_model_sort_key`) for display only."""
    def __init__(self, alias: str, provider: str, candidates: list[str]):
        self.alias = alias
        self.provider = provider
        self.candidates = candidates
        super().__init__(f"alias {alias!r} matches {len(candidates)} models on {provider}")


def _ambiguous_alias_message(err: AmbiguousAliasError) -> str:
    """User-facing disambiguation list for an ambiguous alias."""
    shown = err.candidates[:10]
    lines = "\n".join(f"  {i}. {m}" for i, m in enumerate(shown, 1))
    hidden = len(err.candidates) - len(shown)
    more = f"\n  … and {hidden} more" if hidden > 0 else ""
    return (
        f"'{err.alias}' matches {len(err.candidates)} models on "
        f"{err.provider} — not switching automatically:\n{lines}{more}\n"
        f"Pick one with /model <exact-model-name>.")


def _provider_identity(name: str, user_providers: Optional[dict] = None,
                       custom_providers: Optional[list] = None) -> str:
    """Id a provider name routes to, e.g. ``custom:<name>`` for a legacy ``custom_providers``
    entry, so an alias naming it by its bare name compares equal to the resolved provider."""
    pdef = resolve_provider_full(name, user_providers, custom_providers) if name else None
    return pdef.id if pdef is not None else normalize_provider(name or "")


def resolve_alias(raw_input: str, current_provider: str, user_providers: Optional[dict] = None,
                  custom_providers: Optional[list] = None) -> Optional[tuple[str, str, str]]:
    """Resolve a short alias against the current provider's catalog.

    Direct aliases (and reverse lookup by exact model id) win; then :data:`MODEL_ALIASES` is
    matched against the provider's models.dev catalog by ``vendor/family`` prefix (``family``
    for non-aggregators). Returns ``(provider, resolved_model_id, alias_name)`` or None; raises
    :class:`AmbiguousAliasError` when several catalog models match."""
    key = raw_input.strip().lower()

    if (direct := direct_alias_for(key)) is not None:
        return (direct.provider, direct.model, key)

    # Reverse lookup so full names ("kimi-k2.5") route through direct aliases instead of
    # falling through to the catalog/OpenRouter. Several aliases may expose one model id on
    # different providers: prefer the one served by current_provider, since insertion order is
    # not a routing decision and the wrong alias hands back another provider's base_url.
    reverse_fallback: Optional[tuple[str, str, str]] = None
    current_id = _provider_identity(current_provider, user_providers, custom_providers)
    for alias_name, da in DIRECT_ALIASES.items():
        if da.model.lower() != key:
            continue
        if _provider_identity(da.provider, user_providers, custom_providers) == current_id:
            return (da.provider, da.model, alias_name)
        if reverse_fallback is None:
            reverse_fallback = (da.provider, da.model, alias_name)
    if reverse_fallback is not None:
        return reverse_fallback

    process_catalog, process_aliases = _external_process_catalog(current_provider)
    if process_catalog:
        # Process providers own their model IDs and aliases (models.dev knows nothing about
        # them); a typed id or family alias that they declare must not leave the provider.
        declared = _external_process_match(process_catalog, process_aliases, key, provider=current_provider)
        if declared is not None:
            return (current_provider, declared, key)

    identity = MODEL_ALIASES.get(key)
    if identity is None:
        return None

    vendor, family = identity

    if process_catalog:
        declared = _external_process_match(process_catalog, process_aliases, family, provider=current_provider)
        return (current_provider, declared, key) if declared else None

    # models.dev catalog merged with static _PROVIDER_MODELS entries it may be missing.
    catalog = list_provider_models(current_provider)
    try:
        from hermes_cli.models import static_catalog
        seen = {m.lower() for m in catalog}
        catalog.extend(m for m in static_catalog(current_provider) if m.lower() not in seen)
    except Exception:
        pass

    prefix = f"{vendor}/{family}" if is_aggregator(current_provider) else family
    matches = [mid for mid in catalog if mid.lower().startswith(prefix.lower())]
    if not matches:
        return None

    # Version-sort for display, but NEVER silently pick among multiple candidates: the
    # heuristics have repeatedly guessed wrong (dated snapshots outranking point releases,
    # suffix tiebreaks landing on the cheapest tier).
    matches.sort(key=lambda m: _model_sort_key(m, prefix))
    if len(matches) > 1:
        raise AmbiguousAliasError(key, current_provider, matches)
    return (current_provider, matches[0], key)


def _external_process_catalog(provider: str) -> tuple[list[str], dict[str, str]]:
    """``(declared model ids, own aliases)`` of an ``external_process`` profile, else empty."""
    from providers import get_provider_profile
    profile = get_provider_profile(provider)
    if profile is None or profile.auth_type != "external_process":
        return [], {}
    return list(profile.fallback_models), {k.lower(): v for k, v in profile.model_aliases.items()}


def _external_process_match(catalog: list[str], aliases: dict[str, str], typed: str, *, provider: str) -> str | None:
    """Provider alias, exact id, else the single declared id that extends it (``claude-opus-5``
    -> ``claude-opus-5[1m]``); several candidates raise so nothing is picked silently."""
    wanted = typed.strip().lower()
    if wanted in aliases:
        return aliases[wanted]
    exact = next((m for m in catalog if m.lower() == wanted), None)
    if exact is not None:
        return exact
    matches = [m for m in catalog if m.lower().startswith(wanted)]
    if len(matches) > 1:
        raise AmbiguousAliasError(wanted, provider, matches)
    return matches[0] if matches else None


def get_authenticated_provider_slugs(
    current_provider: str = "", user_providers: dict | None = None, custom_providers: list | None = None
) -> list[str]:
    """Slugs of providers that have credentials (models.dev in-memory cache + disk catalog cache;
    stale catalogs warm in the background, never in this call)."""
    try:
        return [p["slug"] for p in list_authenticated_providers(
            current_provider=current_provider, user_providers=user_providers,
            custom_providers=custom_providers, max_models=0, non_blocking_catalogs=True)]
    except Exception:
        return []


def _resolve_alias_fallback(
    raw_input: str, authenticated_providers: list[str] = (), user_providers: Optional[dict] = None,
    custom_providers: Optional[list] = None) -> Optional[tuple[str, str, str]]:
    """Resolve an alias on the user's authenticated providers (``("openrouter", "nous")`` when none given).

    AmbiguousAliasError propagates: the alias exists on this provider, the user just has to
    choose — trying the next provider would silently switch them somewhere they didn't ask for."""
    results = (resolve_alias(raw_input, p, user_providers, custom_providers)
               for p in authenticated_providers or ("openrouter", "nous"))
    return next((r for r in results if r is not None), None)


def effective_context_pin(
    config_context_length: int | None, model: str, provider: str, base_url: str = "",
    configured_model: str | None = None, configured_provider: str | None = None,
    configured_base_url: str | None = None) -> int | None:
    """The ``model.context_length`` pin that still applies to ``model`` on this route, or None when the
    route changed from the configured one (the pin belongs to that model). Fail-closed: None on error."""
    if config_context_length is None or not (configured_model or configured_provider or configured_base_url):
        return config_context_length
    try:
        from hermes_cli.route_identity import should_clear_context_pin
        clear = should_clear_context_pin(
            configured_model, model, configured_base_url, base_url, configured_provider, provider)
    except Exception:  # any route-identity failure drops the pin, as resolve_display_context_length always did
        logger.debug("context pin route check failed for %s", model, exc_info=True)
        return None
    return None if clear else config_context_length


def resolve_display_context_length(
    model: str, provider: str, base_url: str = "", api_key: str = "",
    model_info: Optional[ModelInfo] = None, custom_providers: list | None = None,
    config_context_length: int | None = None, configured_model: str | None = None,
    configured_provider: str | None = None,
    configured_base_url: str | None = None) -> Optional[int]:
    """Context length to show in /model output.

    models.dev reports per-vendor context but provider-enforced limits can be lower (Codex OAuth
    caps gpt-5.5 at 272k), so ``agent.model_metadata.get_model_context_length`` is authoritative
    (it also honors ``custom_providers[].models.<id>.context_length``); ``model_info.context_window``
    is the fallback. A ``config_context_length`` pin is dropped when the route changed.

    When ``custom_providers`` is provided, per-model ``context_length`` overrides from
    ``custom_providers[].models.<id>.context_length`` are honored — this closes #15779 where ``/model``
    switch ignored user-set overrides.
    """
    config_context_length = effective_context_pin(
        config_context_length, model, provider, base_url, configured_model, configured_provider, configured_base_url)
    try:
        from agent.model_metadata import get_model_context_length
        ctx = get_model_context_length(
            model, base_url=base_url or "", api_key=api_key or "", provider=provider or None,
            custom_providers=custom_providers, config_context_length=config_context_length)
        if ctx:
            return int(ctx)
    except Exception:
        pass
    if model_info is not None and model_info.context_window:
        return int(model_info.context_window)
    return None


async def resolve_display_context_length_async(model: str, provider: str, **kwargs) -> Optional[int]:
    """Thread-offloaded :func:`resolve_display_context_length` (same keyword arguments) — the sync
    version runs blocking provider probes that async gateway handlers must not run on the loop."""
    import asyncio
    return await asyncio.to_thread(resolve_display_context_length, model, provider, **kwargs)


# --- Configured-provider detection for typed model names

def _configured_provider_matches(
    model_name: str, user_providers: Optional[dict], custom_providers: Optional[list]
) -> dict[str, str]:
    """``{provider_slug: canonical_model_id}`` for every configured provider whose declared models
    (``models``, ``model``, ``default_model`` — exact, case-insensitive, never fuzzy) contain
    ``model_name``, so a typed name routes to the provider that declares it instead of being
    soft-accepted by the current provider (openai-codex) as an unknown hidden model.

    Used by :func:`switch_model` to route a *typed* model name to the provider that actually declares it in
    user/custom provider config, instead of leaving it on the current provider. See #45006.
    """
    if not model_name or not model_name.strip():
        return {}
    target = model_name.strip().lower()

    candidates: list[tuple[str, dict]] = []
    if isinstance(user_providers, dict):
        candidates += [(slug, cfg) for slug, cfg in user_providers.items()
                       if isinstance(slug, str) and isinstance(cfg, dict)]
    # Callers (gateway, TUI, CLI) pass both ``providers:`` and the compat ``custom_providers`` view,
    # which re-lists every ``providers.<slug>`` row as ``custom:<name>``; a hand-migrated config may
    # also keep the same endpoint in both sections. Either is one provider, not two (#112788) — but
    # the duplicate is folded at the MATCH level, not dropped as a candidate: a model only the legacy
    # row declares still routes to the shared endpoint instead of falling through to the current
    # provider.
    rows = {slug: _configured_provider_identity(slug, cfg) for slug, cfg in candidates}
    entries = [(f"custom:{e['name']}", e) for e in _custom_entries(custom_providers)
               if isinstance(e.get("name"), str) and e["name"].strip()]

    matches: dict[str, str] = {}
    for slug, cfg in candidates + entries:
        hit = next((mid for key in ("models", "model", "default_model")
                    for mid in _declared_model_ids(cfg.get(key)) if mid.lower() == target), None)
        if hit:
            owner = _duplicates_configured_row(slug, cfg, rows) if slug not in rows else None
            matches.setdefault(owner or slug, hit)  # first declaration wins
    return matches


def _configured_provider_identity(slug: str, cfg: dict) -> tuple[str, str, str, str]:
    """``(name, endpoint, credential, api_mode)`` of one configured provider, read through the same
    normalizer that builds the compat view, so a ``providers.<slug>`` row, its ``custom:<name>``
    projection and a legacy duplicate of the same endpoint reduce to one tuple. Any difference in
    endpoint, credential identity or wire protocol keeps two rows distinct."""
    from hermes_cli.config_providers import _canonical_api_mode, _normalize_custom_provider_entry
    # ``provider_key`` is the compat view's stamp, not a config key: drop it so the normalizer does
    # not warn about it as unknown.
    entry = _normalize_custom_provider_entry({k: v for k, v in cfg.items() if k != "provider_key"},
                                             provider_key="" if slug.startswith("custom:") else slug) or cfg
    name = (_clean(entry.get("name")).lower() or slug.removeprefix("custom:").lower()).replace(" ", "-")
    base_url = _clean(entry.get("base_url") or entry.get("url") or entry.get("api")).rstrip("/").lower()
    api_key, key_env = _clean(entry.get("api_key")), _clean(entry.get("key_env") or entry.get("api_key_env"))
    if api_key.startswith("${") and api_key.endswith("}"):
        api_key, key_env = "", api_key[2:-1].strip()
    credential = (f"key:{api_key}" if api_key else f"env:{key_env}" if key_env
                  else f"cmd:{_clean(entry.get('key_cmd'))}" if _clean(entry.get("key_cmd")) else "")
    api_mode = _clean(entry.get("api_mode") or entry.get("transport"))
    return name, base_url, credential, _canonical_api_mode(api_mode).lower() if api_mode else ""


def _duplicates_configured_row(
        slug: str, entry: dict, rows: dict[str, tuple[str, str, str, str]]) -> Optional[str]:
    """Slug of the ``providers.<slug>`` row a ``custom_providers`` entry is a second view of, else
    None: the row's compat projection (``provider_key`` names the slug AND it points at the same
    endpoint with the same credential — on the raw-list fallback a hand-written provider_key aimed
    at another endpoint or another key stays a candidate) or a legacy duplicate with the same
    provider identity."""
    identity = _configured_provider_identity(slug, entry)
    provider_key = _clean(entry.get("provider_key")).lower()
    return next((row_slug for row_slug, row in rows.items()
                 if identity == row or (provider_key == row_slug.lower() and identity[1:3] == row[1:3])), None)


def _current_provider_match(st: _Switch, cfg_matches: dict[str, str]) -> Optional[str]:
    """The slug in *cfg_matches* the session already runs on: an exact hit, or — for a session on
    the compat projection slug (``custom:relay``) of ``providers.relay`` — that row's slug, so a
    same-provider switch keeps the caller's slug instead of flipping it (#112788)."""
    if st.current_provider in cfg_matches:
        return st.current_provider
    current = _clean(st.current_provider).lower()
    providers = st.user_providers if isinstance(st.user_providers, dict) else {}
    return next((slug for slug in cfg_matches if isinstance(providers.get(slug), dict)
                 and current in custom_provider_aliases(str(providers[slug].get("name") or ""), slug)), None)


def _resolve_named_custom_model_id(model_name: str, target_provider: str, custom_providers: Optional[list]) -> str:
    """Map a picker-prefixed custom model selection (``prefix/model``) to its configured ID."""
    provider = _clean(target_provider).lower()
    if not provider.startswith("custom:") or "/" not in model_name:
        return model_name

    prefix, candidate = (part.strip() for part in model_name.split("/", 1))
    if not prefix or not candidate:
        return model_name
    for entry in _custom_entries(custom_providers):
        entry_slugs = _entry_aliases(entry)
        if provider in entry_slugs and f"custom:{prefix.lower()}" in entry_slugs:
            for model_id in _declared_model_ids(entry.get("models")):
                if model_id.lower() == candidate.lower():
                    return model_id
    return model_name


def _custom_entries(custom_providers: Any) -> list[dict]:
    """The dict-shaped entries of a ``custom_providers:`` list (anything else is ignored)."""
    return [e for e in custom_providers if isinstance(e, dict)] if isinstance(custom_providers, list) else []


def _entry_aliases(entry: dict) -> frozenset[str]:
    return custom_provider_aliases(str(entry.get("name") or ""), str(entry.get("provider_key") or ""))


# --- Core model-switching pipeline

def _entry_configured_key(cfg: dict, read_env) -> str:
    """Inline ``api_key`` (a ``${VAR}`` template resolves via *read_env*), else
    ``key_env``/``api_key_env`` via *read_env*."""
    key = _clean(cfg.get("api_key", ""))
    if key.startswith("${") and key.endswith("}"):
        key = read_env(key[2:-1])
    if not key:
        key_env = _clean(cfg.get("key_env") or cfg.get("api_key_env"))
        key = read_env(key_env) if key_env else ""
    return key


def _ollama_configured_base() -> tuple[dict, str]:
    from hermes_cli.models import _get_provider_config_dict
    cfg = _get_provider_config_dict("ollama")
    return cfg, _clean(cfg.get("base_url") or cfg.get("api") or cfg.get("url"))


def _unknown_provider_message(explicit_provider: str) -> str:
    from hermes_cli.left_core_migration import provider_install_hint
    if moved := provider_install_hint(explicit_provider):
        return f"Unknown provider '{explicit_provider}'. {moved}"
    msg = (
        f"Unknown provider '{explicit_provider}'. Check 'hermes model' for available "
        f"providers, or define it in config.yaml under 'providers:'.")
    try:  # Surface common config issues that cause provider resolution failures
        from hermes_cli.config import validate_config_structure
        issues = validate_config_structure()
        if issues:
            msg += "\n\nRun 'hermes doctor' — config issues detected:" + "".join(f"\n  • {ci.message}" for ci in issues[:3])
    except Exception:
        pass
    return msg


def _aggregator_alias_error(
    explicit_provider: str, target_provider: str, current_provider: str, user_providers, custom_providers,
) -> str:
    """Guard against silent aggregator hops: a vendor alias like bare "openai" resolves to an
    aggregator ("openrouter"); if that aggregator has no credentials, refuse instead of switching
    the user onto an unauthed endpoint (HTTP 401) and point at the real direct provider."""
    from hermes_cli.models import _AGGREGATOR_PROVIDERS
    from hermes_cli.providers import ALIASES
    explicit_norm = explicit_provider.strip().lower()
    alias_target = ALIASES.get(explicit_norm)
    if not (
        alias_target and alias_target == target_provider and target_provider != explicit_norm
        and target_provider in _AGGREGATOR_PROVIDERS):
        return ""
    authed = get_authenticated_provider_slugs(
        current_provider=current_provider, user_providers=user_providers, custom_providers=custom_providers)
    if target_provider in authed:
        return ""
    suggestions = [s for s in authed if s.startswith(explicit_norm) and s != explicit_norm]
    hint = f" Did you mean: {', '.join(suggestions)}?" if suggestions else ""
    return (
        f"Provider '{explicit_norm}' is an alias that routes "
        f"through {get_label(target_provider)}, which "
        f"has no credentials configured.{hint}")


def _aggregator_catalog_match(new_model: str, catalog: list) -> str | None:
    """Exact (case-insensitive) match on full id, then on the bare part after ``vendor/``."""
    wanted = new_model.lower()
    return next((mid for mid in catalog if mid.lower() == wanted), None) or next(
        (mid for mid in catalog if "/" in mid and mid.split("/", 1)[1].lower() == wanted), None)


def _config_declares_model(
    new_model: str, target_provider: str, base_url: str, user_providers, custom_providers) -> bool:
    """A model declared in the user's ``providers:``/``custom_providers:`` config is accepted even
    when the remote /v1/models does not list it (cloud/aliased models). Custom entries match by
    slug alias or by base_url."""
    if user_providers:
        from hermes_cli.config import is_provider_enabled
        cfg = user_providers.get(target_provider)
        if cfg is not None and is_provider_enabled(cfg) and new_model in _declared_model_ids(cfg.get("models", {})):
            return True
    for entry in _custom_entries(custom_providers):
        if (target_provider.lower() in _entry_aliases(entry) or entry.get("base_url", "") == base_url) and (
            new_model == entry.get("model", "") or new_model in _declared_model_ids(entry.get("models", {}))
        ):
            return True
    return False


def _apply_direct_alias_endpoint(st: _Switch, da: DirectAlias) -> None:
    """Route a direct alias to its own base_url and decide its credential (mutates ``st``).

    Credentials were resolved against the DEFAULT provider; carrying that key onto the alias endpoint both 401s and
    ships the default provider's secret to an unrelated host. The alias's own endpoint decides: its declared key;
    else the session key only for the SAME ORIGIN; else a fresh resolution against the alias base_url (env-key fallbacks
    are host-gated: OLLAMA_API_KEY resolves for ollama.com, OPENROUTER_API_KEY never reaches an unrelated host)."""
    from hermes_cli.models_local import _same_ollama_native_root
    from hermes_cli.runtime_provider import resolve_runtime_provider
    alias_key = direct_alias_api_key(da)
    same_host = _may_reuse_session_credential(st.base_url, da.base_url)
    if alias_key:
        st.base_url, st.api_key = da.base_url, alias_key
    elif st.api_key and st.api_key != "no-key-required" and same_host:
        # Same origin: the key is host-appropriate and re-resolving would only repeat the work.
        st.base_url = da.base_url
    else:
        try:
            req, explicit = direct_alias_runtime_request(da)
            alias_runtime = resolve_runtime_provider(
                requested=req, explicit_api_key=explicit, explicit_base_url=da.base_url, target_model=st.new_model)
        except LoopbackLaneRefused:
            raise
        except Exception:
            alias_runtime = {}
        st.base_url = alias_runtime.get("base_url", "") or da.base_url
        # The resolver reports "no key found" as the `no-key-required` placeholder; normalise so
        # a same-host credential still outranks it.
        resolved_key = alias_runtime.get("api_key", "")
        if resolved_key == "no-key-required":
            resolved_key = ""
        st.api_key = resolved_key or (st.api_key if same_host else "") or "no-key-required"

    # providers.ollama refinement: pick up the configured key only for the configured native
    # root; drop key and provider-level headers for any other origin. Skipped when the alias
    # declared its own credential (explicit api_key/key_env outranks a provider-level config key).
    if not alias_key and st.target_provider.strip().lower() == "ollama":
        ollama_cfg, ollama_cfg_base = _ollama_configured_base()
        if ollama_cfg_base and _same_ollama_native_root(st.base_url, ollama_cfg_base):
            configured_key = _entry_configured_key(ollama_cfg, _scoped_key_env)
            if configured_key:
                st.api_key = configured_key
        else:
            # Different origin, or no configured root to safely associate the headers with.
            st.validation_headers, st.suppress_ollama_headers, st.api_key = {}, True, "no-key-required"
    st.api_key = st.api_key or "no-key-required"
    st.api_mode = ""  # clear so determine_api_mode re-detects from URL


def _moa_default_preset() -> str:
    try:
        from hermes_cli.config import load_config
        from hermes_cli.moa_config import normalize_moa_config
        return normalize_moa_config(load_config().get("moa") or {})["default_preset"]
    except Exception:
        return "default"


@dataclass
class _Switch:
    """Mutable state threaded through the ``switch_model`` steps.

    The routing steps settle ``target_provider`` / ``new_model`` / ``resolved_alias`` (and may
    promote a config-routed ``providers.<slug>`` to ``explicit_provider`` so the credential step
    resolves its block); the credential step fills ``api_key`` / ``base_url`` / ``api_mode`` /
    ``validation_headers``."""
    raw_input: str
    current_provider: str
    current_model: str
    current_base_url: str
    current_api_key: str
    is_global: bool
    explicit_provider: str
    user_providers: Optional[dict]
    custom_providers: Optional[list]
    new_model: str = ""
    target_provider: str = ""
    resolved_alias: str = ""
    alias_endpoint_applied: bool = False
    provider_label: str = ""
    api_key: str = ""
    base_url: str = ""
    api_mode: str = ""
    validation_headers: dict = field(default_factory=dict)
    suppress_ollama_headers: bool = False
    validation: dict = field(default_factory=dict)
    # ``probe_catalog=False``: re-resolution of an already-accepted route — no network step
    # (live ``GET /v1/models`` probe, models.dev fetches). See ``switch_model``.
    probe_catalog: bool = True
    # ``X/model`` off an aggregator where X is neither a provider nor a vendor namespace: X is
    # most likely a mistyped/unconfigured provider. Remembered so the switch is refused after
    # validation (``_refuse_unknown_slash_prefix``) instead of persisting ``<current>/X/model``.
    unknown_slash_prefix: str = ""
    typed_colon_id: str = ""  # step c's input (``qwen:7b``), restored when the server lists only that
    probe_id: str = ""  # ``new_model`` as validated: a slot's current id
    # A typed name that got a ``provider_seam.NO_ANSWER``, and which: see ``_refuse_unanswered_name``.
    unanswered_name: str = ""
    no_answer: str = ""

    def fail(self, message: str, **fields) -> ModelSwitchResult:
        return ModelSwitchResult(success=False, is_global=self.is_global, error_message=message, **fields)

    def fail_on_target(self, message: str) -> ModelSwitchResult:
        """Failure carrying the already-settled ``target_provider`` / ``provider_label``."""
        return self.fail(message, target_provider=self.target_provider, provider_label=self.provider_label)

    @property
    def provider_changed(self) -> bool:
        return self.target_provider != self.current_provider

    def resolve_runtime(self, **kwargs) -> None:
        """Fill api_key / base_url / api_mode / validation_headers from ``resolve_runtime_provider``
        for ``new_model``; headers keep their current value when the resolver returns none."""
        from hermes_cli.runtime_provider import resolve_runtime_provider
        rt = resolve_runtime_provider(target_model=self.new_model, **kwargs)
        self.api_key, self.base_url = rt.get("api_key", ""), rt.get("base_url", "")
        self.api_mode = rt.get("api_mode", "")
        self.validation_headers = rt.get("extra_headers") or self.validation_headers


def _route_explicit_provider(st: _Switch) -> Optional[ModelSwitchResult]:
    """PATH A (``--provider`` given): resolve the provider, auto-detect a model from a local
    endpoint when none was typed, then resolve the alias on the TARGET provider."""
    pdef = resolve_provider_full(st.explicit_provider, st.user_providers, st.custom_providers)
    if pdef is None and st.explicit_provider.strip().lower() == "custom":
        pdef = bare_custom_provider_def(st.current_base_url)
    if pdef is None:
        return st.fail(_unknown_provider_message(st.explicit_provider))

    # pdef.id is an overlay's models.dev key (github-copilot); save the provider's own id (#157658).
    st.target_provider, st.provider_label = overlay_profile_id(pdef.id), pdef.name  # label re-derived later
    if st.target_provider == "moa" and not st.new_model:
        st.new_model = _moa_default_preset()

    agg_err = _aggregator_alias_error(
        st.explicit_provider, st.target_provider, st.current_provider, st.user_providers, st.custom_providers)
    if agg_err:
        return st.fail_on_target(agg_err)

    if not st.new_model:
        if not pdef.base_url:
            return st.fail_on_target(
                f"Provider '{pdef.name}' has no base URL configured. "
                f"Specify a model: /model <model-name> --provider {st.explicit_provider}")
        from hermes_cli.runtime_provider import _auto_detect_local_model
        require_loopback_lane(pdef.base_url, st.target_provider)
        st.new_model = _auto_detect_local_model(pdef.base_url)
        if not st.new_model:
            return st.fail_on_target(
                f"No model detected on {pdef.name} ({pdef.base_url}). "
                f"Specify the model explicitly: /model <model-name> --provider {st.explicit_provider}")

    try:
        da = direct_alias_for(st.new_model, of={st.target_provider.lower()})  # this provider's own answer first
        alias_result = (da.provider, da.model, st.new_model.strip().lower()) if da else resolve_alias(
            st.new_model, st.target_provider, st.user_providers, st.custom_providers)
    except AmbiguousAliasError as err:
        return st.fail(_ambiguous_alias_message(err), target_provider=st.target_provider)
    if alias_result is not None:
        alias_provider, st.new_model, alias_name = alias_result
        # Adopt the alias (its url/key) only if it is the named provider's, else it borrows this identity.
        if (_provider_identity(alias_provider, st.user_providers, st.custom_providers)
                == _provider_identity(st.target_provider, st.user_providers, st.custom_providers)):
            st.resolved_alias = alias_name
            if (da := DIRECT_ALIASES.get(alias_name)) and normalize_provider(da.provider) == "custom" and (
                    normalize_route_base_url(da.base_url) not in ("", normalize_route_base_url(pdef.base_url))):
                st.target_provider = "custom"  # bare `custom` -> model.base_url's entry; elsewhere is its own route
    return None


def _route_alias_fallback(st: _Switch, key: str) -> Optional[ModelSwitchResult]:
    """Step b: the alias exists but not on the current provider -> try the user's authenticated providers."""
    authed = get_authenticated_provider_slugs(
        current_provider=st.current_provider, user_providers=st.user_providers, custom_providers=st.custom_providers,
    )
    try:
        fallback_result = _resolve_alias_fallback(st.raw_input, authed, st.user_providers, st.custom_providers)
    except AmbiguousAliasError as err:
        return st.fail(_ambiguous_alias_message(err))
    if fallback_result is None:
        identity = MODEL_ALIASES[key]
        return st.fail(
            f"Alias '{key}' maps to {identity.vendor}/{identity.family} "
            f"but no matching model was found in any provider catalog. "
            f"Try specifying the full model name.")
    st.target_provider, st.new_model, st.resolved_alias = fallback_result
    logger.debug(
        "Alias '%s' resolved via fallback to %s on %s", st.resolved_alias, st.new_model, st.target_provider)
    return None


def _convert_vendor_colon_slug(st: _Switch) -> None:
    """Step c: ``vendor:model`` -> ``vendor/model``. Only without a slash: with one, the colon is
    a variant tag (:free, :extended, :fast) that must be preserved.

    On an aggregator every ``left:right`` is a slug. Elsewhere the colon is converted only when
    ``left`` names a provider Hermes knows, so ``/model alibaba:qwen3.6-plus`` routes like
    ``alibaba/qwen3.6-plus`` (#9748) while Ollama-style tags (``qwen3.5:4b``) stay intact."""
    raw_input = st.raw_input
    colon_pos = raw_input.find(":")
    cur_norm = str(st.current_provider).strip().lower()
    if colon_pos <= 0 or "/" in raw_input or cur_norm.startswith("custom") or cur_norm == "ollama":
        return
    left, right = raw_input[:colon_pos].strip().lower(), raw_input[colon_pos + 1:].strip()
    if not left or not right or not (is_aggregator(st.current_provider) or _names_known_provider(left, st)):
        return
    st.new_model, st.typed_colon_id = f"{left}/{right}", raw_input.strip()
    logger.debug("Converted vendor:model '%s' to slug '%s'", raw_input, st.new_model)


def _names_known_provider(name: str, st: _Switch) -> bool:
    """Whether ``name`` is a built-in provider id/alias or a provider the user configured."""
    from hermes_cli.providers import get_provider
    if resolve_provider_full(name, st.user_providers, st.custom_providers) is not None:
        return True
    try:
        return get_provider(name, allow_network=False) is not None
    except Exception:
        return False


def _route_configured_provider(st: _Switch) -> Optional[ModelSwitchResult] | bool:
    """Step d.5: a model declared in user/custom provider config routes there BEFORE
    detect_provider_for_model() guesses from static catalogs and before a soft-accepting current
    provider (openai-codex) can swallow it as an unknown hidden model. Returns a failure result,
    ``True`` when routed, else ``False``."""
    cfg_matches = _configured_provider_matches(st.new_model, st.user_providers, st.custom_providers)
    if not cfg_matches:
        return False
    current_slug = _current_provider_match(st, cfg_matches)
    if current_slug is not None:
        st.new_model = cfg_matches[current_slug]
        return True
    match_slugs = sorted(cfg_matches)
    if len(match_slugs) > 1:
        return st.fail(
            f"'{st.new_model}' is declared by multiple configured "
            f"providers ({', '.join(match_slugs)}). Re-run with "
            f"--provider <slug> to choose which one to use.")
    st.target_provider = match_slugs[0]
    st.new_model = cfg_matches[st.target_provider]
    logger.debug("Configured-provider detection routed '%s' to %s", st.new_model, st.target_provider)
    # A built-in-named entry with its own base_url is the user's endpoint (custom:<key>, #151775);
    # a tuning-only one (no base_url) keeps the built-in. One predicate decides both.
    if isinstance(st.user_providers, dict) and st.target_provider in st.user_providers:
        from hermes_cli.runtime_provider_custom import persisted_provider_id
        persisted = persisted_provider_id(st.target_provider, st.user_providers)
        if persisted != st.target_provider:
            st.target_provider = persisted
        else:
            st.explicit_provider = st.target_provider
    return True


def _route_from_model_input(st: _Switch) -> Optional[ModelSwitchResult]:
    """PATH B (no ``--provider``): MoA preset / alias on the current provider (a) -> alias
    fallback (b) or ``vendor:model`` conversion (c) -> aggregator catalog search (d) ->
    configured-provider match (d.5) -> detect_provider_for_model() as last resort (e)."""
    from hermes_cli.models import detect_provider_for_model
    raw_input, current_provider = st.raw_input, st.current_provider
    try:
        from hermes_cli.config import load_config
        from hermes_cli.moa_config import exact_moa_preset_name, normalize_moa_config
        moa_match = exact_moa_preset_name(normalize_moa_config(load_config().get("moa") or {}), raw_input)
    except Exception:
        moa_match = None  # MoA config unreadable: fall through to plain alias resolution
    if moa_match:
        st.target_provider, st.new_model, st.resolved_alias = "moa", moa_match, ""
    else:
        try:
            alias_result = resolve_alias(raw_input, current_provider, st.user_providers, st.custom_providers)
        except AmbiguousAliasError as err:
            return st.fail(_ambiguous_alias_message(err))
        if alias_result is not None:
            st.target_provider, st.new_model, st.resolved_alias = alias_result
            logger.debug("Alias '%s' resolved to %s on %s", st.resolved_alias, st.new_model, st.target_provider)
        elif raw_input.strip().lower() in MODEL_ALIASES:
            fail = _route_alias_fallback(st, raw_input.strip().lower())
            if fail is not None:
                return fail
        else:
            _convert_vendor_colon_slug(st)

    # Step d: if the CURRENT provider's live catalog resolved the model, step e must not
    # second-guess and switch providers — flat-namespace resellers (opencode-go/zen) return bare
    # ids that coincidentally match native providers' static catalogs.
    resolved_in_current_catalog = False
    if is_aggregator(st.target_provider) and not st.resolved_alias:
        catalog = list_provider_models(st.target_provider)
        if catalog:
            matched = _aggregator_catalog_match(st.new_model, catalog)
            if matched is not None:
                st.new_model, resolved_in_current_catalog = matched, True

    # Steps d.5 / e only apply while the request is still unrouted on the current provider.
    if st.resolved_alias or resolved_in_current_catalog or st.target_provider != current_provider:
        return None
    if current_provider == "nous":
        # The welcome host serves nous/welcome only; a model outside it needs an account or a key.
        # Never hop to another provider on the user's behalf here (there is no key to hop to).
        from hermes_cli.anon_auth import GUEST_MODEL, route_is_welcome_host
        if route_is_welcome_host(st.current_base_url) and st.new_model != GUEST_MODEL:
            return st.fail(
                f"{st.new_model} needs a Nous account or an API key. "
                "Use /login to sign in, or /model to pick another provider.")
    config_routed = _route_configured_provider(st)  # d.5 — deliberately NOT gated on ``not is_custom``
    if isinstance(config_routed, ModelSwitchResult):
        return config_routed
    is_custom = (
        current_provider in {"custom", "local"} or current_provider.startswith("custom:")
        or base_url_hostname(st.current_base_url or "") in ("localhost", "127.0.0.1"))
    if not config_routed and not is_custom:  # e
        detected = detect_provider_for_model(st.new_model, current_provider)
        if detected:
            st.target_provider, st.new_model = detected
    return None


def _switch_provider_label(st: _Switch) -> str:
    label = get_label(st.target_provider, allow_network=st.probe_catalog)
    if st.target_provider == "custom" and st.current_base_url:
        label = "Custom endpoint"
    if st.target_provider.startswith("custom:"):
        custom_pdef = resolve_provider_full(st.target_provider, st.user_providers, st.custom_providers)
        if custom_pdef is not None:
            label = custom_pdef.name
    return label


def _creds_for_switched_provider(st: _Switch) -> Optional[ModelSwitchResult]:
    """Credentials when the provider changed or ``--provider`` was given.

    ``providers.<name>`` blocks carry their own base_url + transport + key reference;
    resolve_runtime_provider() resolves by provider NAME and would re-resolve a block named
    "openai" from scratch (or hop to an aggregator), so use the pdef's endpoint directly."""
    user_pdef = None
    explicit_norm = st.explicit_provider.strip().lower()
    if st.explicit_provider and st.user_providers:
        from hermes_cli.providers import resolve_user_provider
        user_pdef = (resolve_user_provider(explicit_norm, st.user_providers)
                     or resolve_user_provider(st.target_provider, st.user_providers))
    if user_pdef is not None and user_pdef.base_url:
        entry_name = explicit_norm if st.user_providers.get(explicit_norm) else st.target_provider
        ucfg = st.user_providers.get(entry_name) or {}
        # Key reads go through the per-profile secret scope (multiplexed gateway).
        ukey = _entry_configured_key(ucfg, _scoped_key_env)
        try:
            st.resolve_runtime(
                requested=st.target_provider, explicit_api_key=ukey or None, explicit_base_url=user_pdef.base_url)
            # A keyless entry whose saved copy is for another origin (an unsaved edit moved it): the key
            # the resolver read from disk belongs to the previous host, so this one is probed keyless.
            moved = not ukey and _saved_entry_on_other_origin(entry_name, user_pdef.base_url)
            st.api_key, st.base_url = "" if moved else st.api_key or ukey, st.base_url or user_pdef.base_url
        except LoopbackLaneRefused:  # never this fallback: it keeps the refused URL and its key for the /models probe
            raise
        except Exception:
            st.api_key, st.base_url, st.api_mode = ukey, user_pdef.base_url, ""
        # The entry's own headers, not the resolver's: it reads the on-disk copy, which an unsaved
        # edit may have moved to a new host (those headers belong to the previous one).
        st.validation_headers = _extra_headers_from_config(ucfg)
    elif st.target_provider == "custom" and st.current_base_url:
        # A bare-custom session switching models stays on its endpoint (#45597). Arriving from
        # ANOTHER provider (the per-turn config sync adopting ``provider: custom``) the configured
        # endpoint wins, or the new model is paired with the old provider's host and key (#73680).
        # With nothing configured the resolver either raises (st.* keep the session values) or
        # lands on OpenRouter's default or the ``OPENROUTER_BASE_URL`` mirror (#74143, #10622) —
        # the session endpoint is kept in all three cases.
        key, url = st.current_api_key, st.current_base_url
        if st.current_provider != "custom":
            try:
                st.resolve_runtime(requested="custom")
            except LoopbackLaneRefused:
                raise
            except Exception:  # health: allow BLE001 -- nothing configured: the session endpoint is kept, as above
                logger.debug("bare custom did not resolve", exc_info=True)
            if st.base_url and not _fell_back_to_openrouter_default(st):
                key, url = st.api_key, st.base_url
        st.api_key, st.base_url = key, url
        st.api_mode = determine_api_mode(st.target_provider, st.base_url, allow_network=st.probe_catalog)
    else:
        # A URL-bearing LOCAL direct alias (ollama, vllm — labels that resolve to `custom`)
        # supplies its endpoint HERE as well as in _apply_direct_alias_endpoint: the resolver
        # refuses such an alias with no endpoint configured anywhere, and this alias does have
        # one. A built-in label (anthropic, openai, …) must NOT get the alias URL: its resolver
        # would pair the vendor key with the foreign host, and _apply_direct_alias_endpoint then
        # sees a same-origin credential and keeps it (#28660).
        from hermes_cli.runtime_provider import _resolves_to_custom
        da = DIRECT_ALIASES.get(st.resolved_alias) if st.resolved_alias else None
        alias_url = da.base_url if da is not None and _resolves_to_custom(st.target_provider) else None
        try:
            st.resolve_runtime(requested=st.target_provider, explicit_base_url=alias_url or None)
        except LoopbackLaneRefused:  # a base URL to change, not a login to add
            raise
        except Exception as e:
            if st.target_provider.strip().lower() in LLAMACPP_ALIASES:
                # A local-runtime alias has no credential to add: the seam's own message ("server
                # isn't running" / "turned off") is the actionable one, the auth hint below is noise.
                return st.fail_on_target(str(e))
            return st.fail_on_target(
                f"{st.provider_label} is not connected: no API key or login was found for it. Add one with "
                f"`hermes auth add {st.target_provider}`, or pick a connected provider in /model.\n"
                f"  Details: {e}")
    return None


def _creds_for_current_provider(st: _Switch) -> None:
    """Credentials when staying on the current provider. Mid-session ``/model <name>`` on a local
    Ollama-compatible endpoint keeps the endpoint in use; re-resolving bare ``custom`` from config
    can fall through to an unrelated default provider."""
    from hermes_cli.models_local import _get_ollama_request_headers, _same_ollama_native_root
    keep_current_ollama_endpoint = False
    ollama_headers: dict[str, str] = {}
    if st.current_provider == "custom" and st.current_base_url:
        try:
            from hermes_cli.models_local import should_use_ollama_native_catalog
            ollama_headers = _get_ollama_request_headers()
            _, configured_ollama_base = _ollama_configured_base()
            # Provider-level Ollama headers only belong to the configured native root; without
            # one there is no safe origin for them.
            if not configured_ollama_base or not _same_ollama_native_root(st.current_base_url, configured_ollama_base):
                ollama_headers = {}
                st.suppress_ollama_headers = True
            keep_current_ollama_endpoint = should_use_ollama_native_catalog(
                st.current_provider, st.current_base_url, headers=ollama_headers)
        except (ImportError, OSError, RuntimeError, TypeError, ValueError):
            keep_current_ollama_endpoint = False
    if keep_current_ollama_endpoint:
        st.api_key = st.current_api_key or "no-key-required"
        st.base_url = st.current_base_url
        st.api_mode = determine_api_mode(st.current_provider, st.base_url, allow_network=st.probe_catalog)
        st.validation_headers = ollama_headers
    else:
        try:
            st.resolve_runtime(requested=st.current_provider)
        except LoopbackLaneRefused:
            raise
        except Exception:
            pass
        # Bare ``custom``/``local`` sessions whose base_url is session-only (not a trusted config
        # ``model.base_url``) re-resolve to the OpenRouter DEFAULT — a host the user never picked
        # (#74143). Keep the session endpoint + key then (also when the resolver came back empty,
        # whatever host the session is on); a config-backed custom URL still wins so key/endpoint
        # rotation is not pinned to a stale session.
        if (
            st.current_provider in {"custom", "local"} and st.current_base_url
            and (not st.base_url or _fell_back_to_openrouter_default(st))
        ):
            st.base_url, st.api_key = st.current_base_url, st.current_api_key
            st.api_mode = determine_api_mode(st.current_provider, st.base_url, allow_network=st.probe_catalog)
        elif not st.api_key or not st.base_url:
            # Nothing re-resolved for the provider the session already runs on (#44490): keep its key on its origin.
            same_origin = not st.base_url or base_url_origin(st.base_url) == base_url_origin(st.current_base_url)
            st.api_key, st.base_url = st.api_key or (st.current_api_key if same_origin else ""), st.base_url or st.current_base_url


def _fell_back_to_openrouter_default(st: _Switch) -> bool:
    """The bare-``custom`` resolver ended on an OpenRouter endpoint that is not a custom endpoint
    the user configured: the built-in default host, or the ``OPENROUTER_BASE_URL`` mirror — the
    credential ladder's last rung (#10622), which ``provider: custom`` reaches only when no
    ``CUSTOM_BASE_URL`` / trusted ``model.base_url`` exists."""
    mirror = _openrouter_mirror_base_url()
    if mirror and st.base_url.rstrip("/") == mirror and not _custom_endpoint_source():
        return True
    return (base_url_host_matches(st.base_url, "openrouter.ai")
            and not base_url_host_matches(st.current_base_url, "openrouter.ai"))


def _custom_endpoint_source() -> str:
    """The endpoint the credential ladder prefers over its OpenRouter rung for bare ``custom``:
    ``CUSTOM_BASE_URL``, else the config's ``model.base_url`` when that config backs bare custom.
    Non-empty means a resolved URL matching the mirror came from a configured custom endpoint (two
    env vars pointed at one proxy), so the mirror guard must not call it a fallback."""
    from agent.secret_scope import get_secret_str
    try:
        env_url = (get_secret_str("CUSTOM_BASE_URL", "") or "").strip()
        if env_url:
            return env_url
        from hermes_cli.runtime_provider import (
            _config_base_url_trustworthy_for_bare_custom, _get_model_config)
        model_cfg = _get_model_config() or {}
        base = model_cfg.get("base_url") if isinstance(model_cfg.get("base_url"), str) else ""
        provider = model_cfg.get("provider") if isinstance(model_cfg.get("provider"), str) else ""
        base = (base or "").strip()
        return base if base and _config_base_url_trustworthy_for_bare_custom(base, provider) else ""
    except Exception:
        return ""


def _openrouter_mirror_base_url() -> str:
    """``OPENROUTER_BASE_URL``, read the way the resolver reads it (env, or the profile's secret
    scope). A guard read, not a credential fetch: a read that fails — unscoped under multiplexing —
    must leave the mirror undetected so its caller keeps the session endpoint, rather than raising
    out of ``switch_model`` where the resolver's own read of the same name is suppressed."""
    from agent.secret_scope import get_secret_str
    try:
        return (get_secret_str("OPENROUTER_BASE_URL", "") or "").strip().rstrip("/")
    except Exception:
        return ""


def _resolve_switch_credentials(st: _Switch) -> Optional[ModelSwitchResult]:
    """COMMON PATH part 1: credentials, direct-alias endpoint, api_mode for the final (provider, base_url)."""
    st.provider_label = _switch_provider_label(st)
    st.api_key, st.base_url = st.current_api_key, st.current_base_url
    if st.provider_changed or st.explicit_provider:
        fail = _creds_for_switched_provider(st)
        if fail is not None:
            return fail
    else:
        _creds_for_current_provider(st)

    # Direct alias override: use the alias's exact base_url if set.
    if st.resolved_alias:
        _ensure_direct_aliases()
        da = DIRECT_ALIASES.get(st.resolved_alias)
        if da is not None and da.base_url:
            if da.key_blank:  # no other key (``key_env``'s, the provider's) stands in, as in a pinned chat
                return st.fail_on_target(str(AliasKeyBlank(st.resolved_alias)))
            _apply_direct_alias_endpoint(st, da)
            st.alias_endpoint_applied = True

    # Fills an empty mode (alias cleared it) and overrides a STALE mode carried from previous session state when the
    # host mandates one wire protocol (e.g. gpt-5.x on api.openai.com would otherwise 400 on tools+reasoning).
    # ``codex_app_server`` is the resolver's ``model.openai_runtime`` opt-in, not a host's to mandate: keep it.
    from hermes_cli.providers import is_actual_route
    mandated_mode = "chat_completions" if is_actual_route(st.target_provider, st.base_url) else host_mandated_api_mode(st.base_url)
    if mandated_mode is not None and st.api_mode != "codex_app_server":
        st.api_mode = mandated_mode
    st.api_mode = st.api_mode or determine_api_mode(st.target_provider, st.base_url, allow_network=st.probe_catalog)
    if st.base_url:  # whichever branch or alias set it, before the validation step sends the key to it
        require_loopback_lane(st.base_url, st.target_provider)
    return None


class _SkipCatalogProbe(Exception):
    """Raised inside the validation block when ``probe_catalog=False``: no live probe."""


def _validate_switch(st: _Switch) -> Optional[ModelSwitchResult]:
    """COMMON PATH part 2: normalize the model name for the target provider, validate it, and
    accept config-declared models the remote catalog lacks."""
    from hermes_cli.models_local import _get_ollama_request_headers
    from hermes_cli.models_validate import verdict_or_typed
    from hermes_cli import models as _models_facade  # validate_requested_model is a patch seam there
    st.new_model = _resolve_named_custom_model_id(st.new_model, st.target_provider, st.custom_providers)
    # A slot (``sol``, e.g. from ``sol: cpa/sol``) is stored as the slot, unnormalized (the
    # normalizer would prefix it, ``gemini`` -> ``google/gemini``), and probed as its current id.
    from hermes_cli.model_registry import slot_resolve
    slot_id, slot = slot_resolve(st.new_model)
    if slot:
        st.probe_id = normalize_model_for_provider(slot_id, st.target_provider)
    else:
        st.new_model = st.probe_id = normalize_model_for_provider(st.new_model, st.target_provider)

    from hermes_cli.chat_catalog import is_known_non_chat_model
    if is_known_non_chat_model(st.probe_id):
        return st.fail(
            f"`{st.new_model}` is a generation model and cannot be used for chat. "
            "Pick a chat model, or use image generation for image models.",
            new_model=st.new_model, target_provider=st.target_provider,
            provider_label=st.provider_label,
        )

    if st.target_provider.strip().lower() == "ollama":
        headers = {} if st.suppress_ollama_headers else (st.validation_headers or _get_ollama_request_headers())
    else:
        headers = st.validation_headers or (
            _extra_headers_from_config(st.user_providers.get(st.target_provider))
            if st.user_providers and st.target_provider in st.user_providers else None)
    # A ``providers.<key>`` endpoint is the user's own: validate it as a custom endpoint (an id its
    # listing lacks is soft-accepted) whether the slug arrived as ``custom:<key>`` or the bare key
    # the picker rows carry — otherwise the bare spelling fell into the built-in live-listing
    # branch and hard-rejected the very model the user selected.
    validate_as = st.target_provider
    if not validate_as.lower().startswith("custom"):
        pdef = resolve_provider_full(validate_as, st.user_providers, st.custom_providers)
        # A settings-only ``providers.<slug>`` block (no endpoint of its own) is not a
        # user-defined endpoint: only a block declaring a base_url takes the custom
        # validation branch (#120020; mirrors ``_lap_lmstudio_row``'s endpoint test).
        if pdef is not None and pdef.source == "user-config" and (pdef.base_url or ""):
            validate_as = f"custom:{validate_as}"
    try:
        if not st.probe_catalog:
            # Re-resolution of an already-accepted route: no live probe.
            raise _SkipCatalogProbe
        validation, as_typed = verdict_or_typed(lambda model_id: _models_facade._validate_requested_model_seam()(
            model_id, validate_as, api_key=st.api_key, base_url=st.base_url,
            api_mode=st.api_mode or None, headers=headers), st.probe_id, "" if st.provider_changed else st.typed_colon_id)
        st.new_model, st.probe_id = as_typed or st.new_model, as_typed or st.probe_id
    except _SkipCatalogProbe:
        validation = {"accepted": True, "persist": True, "recognized": False, "message": None}
    except Exception as e:
        validation = {"accepted": False, "persist": False, "recognized": False,
                      "message": f"Could not validate `{st.new_model}`: {e}"}

    if not validation.get("accepted"):
        if not _config_declares_model(
                st.new_model, st.target_provider, st.base_url, st.user_providers, st.custom_providers):
            msg = validation.get("message", "Invalid model")
            if validation.get("not_listed"):
                msg = _configured_but_unlisted_message(st.new_model, st.target_provider, st.provider_label) or msg
            return st.fail(
                msg, new_model=st.new_model, target_provider=st.target_provider, provider_label=st.provider_label)
        validation = {"accepted": True, "persist": True, "recognized": False, "message": validation.get("message", "")}
    st.validation = validation
    return None


def _refuse_unknown_slash_prefix(st: _Switch) -> Optional[ModelSwitchResult]:
    """COMMON PATH part 2b: refuse ``unknown-provider/model`` rather than persisting a route whose
    model id silently embeds a provider name nothing can resolve. Only when the id survived
    resolution untouched AND the endpoint did not recognise it — a listed/declared slug is a real
    model id and passes."""
    prefix = st.unknown_slash_prefix
    if not prefix or st.target_provider != st.current_provider:
        return None
    if st.new_model.strip().split("/", 1)[0].strip() != prefix:
        return None
    if st.validation.get("recognized") or st.validation.get("corrected_model"):
        return None
    for _cp in (st.custom_providers if isinstance(st.custom_providers, list) else []):
        if not isinstance(_cp, dict):
            continue
        # Only a declaration on the CURRENT provider vouches for the id; another provider's
        # declaration says nothing about this endpoint (C7 k112).
        on_current = (
            st.target_provider.lower() in custom_provider_aliases(
                str(_cp.get("name", "") or ""), str(_cp.get("provider_key") or ""))
            or _cp.get("base_url", "") == st.base_url)
        if on_current and (
                _cp.get("model") == st.new_model or st.new_model in _declared_model_ids(_cp.get("models", {}))):
            return None
    return st.fail_on_target(
        f"Unknown provider '{prefix}' in '{st.new_model}'. No model switch was made. Use "
        f"<provider>/<model> with a configured provider id (see 'hermes model'), or force the "
        f"full id on the current provider with --provider {st.current_provider}.")


def _refuse_unanswered_name(st: _Switch) -> Optional[ModelSwitchResult]:
    """COMMON PATH part 2c (t_ad106364): no plugin answered for the name in time, so its refusal may be missing. Refuse
    a name that became a model id on the current provider unless an alias, a catalog or the config lists that id."""
    if not st.unanswered_name or st.explicit_provider or st.resolved_alias or st.target_provider != st.current_provider:
        return None
    from hermes_cli.models_detect import static_catalog_lists
    name = st.unanswered_name
    # OpenCode ids lose any ``prefix/``: what vouches for the rest says nothing about a prefix nobody knows.
    unknown_prefix_dropped = (
        name != st.raw_input.strip() and not re.match(rf"{re.escape(name)}([:/]|$)", st.probe_id, re.I)
        and not is_known_vendor_namespace(name)
        and resolve_provider_full(name, st.user_providers, st.custom_providers) is None)
    if not unknown_prefix_dropped and (
            st.validation.get("recognized")
            or static_catalog_lists(st.probe_id, st.target_provider)
            or any(_config_declares_model(model, st.target_provider, st.base_url, st.user_providers, st.custom_providers)
                   for model in (st.new_model, st.probe_id))):
        return None
    return st.fail_on_target(
        f"Could not check whether '{name}' is a provider: {st.no_answer}. No model switch was made. "
        f"{provider_seam.NO_ANSWER[st.no_answer]}. If it is a model id, add --provider {st.current_provider}.")


def _opencode_api_mode(provider: str, model: str, api_key: str) -> str:
    # Never the persisted api_mode: one provider serves anthropic_messages (minimax-m2.7) and chat_completions
    # (deepseek-v4-flash) models, and the old mode would strip /v1 from base_url and 404 (#16878).
    from hermes_cli.models import opencode_model_api_mode
    return opencode_model_api_mode(provider, model)


def _nous_api_mode(provider: str, model: str, api_key: str) -> str:
    # Portal serves anthropic/* on /v1/messages and everything else on /chat/completions;
    # re-derive from the FINAL model so alias clears / empty fallbacks cannot leave Claude on the
    # OpenAI wire.
    from hermes_cli.providers import nous_api_mode
    return nous_api_mode(model)


# Per-provider api_mode overrides applied after validation, keyed on the final target provider
# (the key sets are disjoint, so exactly one — or none — fires).
_PROVIDER_API_MODE_OVERRIDES: dict[str, Any] = {
    **dict.fromkeys(("opencode-zen", "opencode-go", "opencode"), _opencode_api_mode),
    **dict.fromkeys(("nous", "nous-portal", "nousresearch"), _nous_api_mode)}


def model_derived_api_mode(provider: str, model: str, api_key: str = "") -> Optional[str]:
    """api_mode re-derived from the FINAL model for providers that serve several wire formats behind one
    endpoint (OpenCode Zen/Go and custom providers extending a family slug, Nous, and any provider profile
    declaring ``api_mode_for_model``); None when the provider's wire is fixed by its endpoint. A persisted
    api_mode from an earlier model of such a provider is never authoritative — resume paths must call this
    instead of honoring the row (#96066)."""
    from hermes_cli.models import opencode_provider_family
    key = str(provider or "").strip().lower()
    override = _PROVIDER_API_MODE_OVERRIDES.get(opencode_provider_family(key) or key)
    if override is None and key:
        from providers import get_provider_profile
        profile = get_provider_profile(key)
        if profile is not None:
            from agent.provider_route_hooks import model_api_mode
            return model_api_mode(profile, model, api_key=api_key or "")
    return override(key, model, api_key) if override is not None else None


def _build_switch_result(st: _Switch) -> ModelSwitchResult:
    """COMMON PATH part 3: final api_mode / base_url shaping, metadata, warnings."""
    from hermes_cli.runtime_provider_custom import persisted_provider_id
    st.target_provider = persisted_provider_id(st.target_provider, st.user_providers)
    derived = model_derived_api_mode(st.target_provider, st.new_model, st.api_key)
    if derived is not None:
        st.api_mode = derived
    if not st.api_mode:
        st.api_mode = determine_api_mode(
            st.target_provider, st.base_url, model=st.new_model, allow_network=st.probe_catalog)

    # OpenCode base URLs end with /v1 for OpenAI-compatible models but the Anthropic SDK prepends
    # its own /v1/messages: strip for anthropic_messages, re-append for
    # chat_completions/codex_responses (mirrors resolve_runtime_provider).
    from hermes_cli.models import normalize_opencode_base_url, opencode_provider_family
    if opencode_provider_family(st.target_provider) is not None and isinstance(st.base_url, str):
        st.base_url = normalize_opencode_base_url(st.target_provider, st.api_mode, st.base_url)

    capabilities = get_model_capabilities(st.target_provider, st.new_model, allow_network=st.probe_catalog)
    from agent.native_compaction import resolve_native_compaction_capabilities
    runtime_capabilities = resolve_native_compaction_capabilities(
        model=st.new_model, base_url=st.base_url, provider=st.target_provider,
        is_codex_backend=st.target_provider.strip().lower() == "openai-codex")
    model_info = get_model_info(st.target_provider, st.new_model, allow_network=st.probe_catalog)

    warnings = [w for w in (st.validation.get("message"), _check_hermes_model_warning(st.new_model)) if w]

    # Carry the switched provider's request_overrides (custom_providers ``extra_body`` such as
    # chat_template_kwargs) so the gateway applies them like the default-provider path does.
    request_overrides = None
    try:
        from hermes_cli.runtime_provider import _get_named_custom_provider, _custom_provider_request_overrides
        cp_for_ro = _get_named_custom_provider(st.target_provider)
        request_overrides = _custom_provider_request_overrides(cp_for_ro) or None if cp_for_ro else None
    except Exception:
        request_overrides = None
    return ModelSwitchResult(
        success=True, new_model=st.new_model, target_provider=st.target_provider,
        provider_changed=st.provider_changed, api_key=st.api_key, base_url=st.base_url, api_mode=st.api_mode,
        request_overrides=dict(request_overrides or {}), warning_message=" | ".join(warnings) if warnings else "",
        provider_label=st.provider_label, resolved_via_alias=st.resolved_alias, capabilities=capabilities,
        runtime_capabilities={
            k: v for k, v in runtime_capabilities.items() if isinstance(k, str) and isinstance(v, bool)},
        model_info=model_info, is_global=st.is_global, alias_endpoint_applied=st.alias_endpoint_applied)


def _listed_local_tag(st: _Switch) -> Optional[_Switch]:
    """The switch that keeps an Ollama-style tag (``solar:10.7b``, ``mistral:7b``) on the user's own server when that
    server lists it, although its first word also names a provider. None: it is ``provider:model``."""
    from hermes_cli.models import fetch_api_models
    if not st.probe_catalog or not _maybe_local_tag(
            st.new_model, st.current_provider,
            {"providers": st.user_providers, "custom_providers": st.custom_providers}):
        return None
    # A short first look (the probe makes up to four tries): a switch away from a server that hangs must not wait long.
    try:
        listed = fetch_api_models(st.current_api_key, st.current_base_url, timeout=1.5) or ()
    except (AttributeError, TypeError):  # a 200 that is not a model list, e.g. ``{"data": null}``
        return None
    if st.new_model not in listed:
        return None
    local = replace(st)
    try:
        if _resolve_switch_credentials(local) is not None or not same_base_url_origin(local.base_url, st.current_base_url):
            return None  # the provider's configured address is another server than the one that lists the tag
        return local if _validate_switch(local) is None else None
    except LoopbackLaneRefused:
        return None


def switch_model(
    raw_input: str, current_provider: str, current_model: str, current_base_url: str = "",
    current_api_key: str = "", is_global: bool = False, explicit_provider: str = "",
    user_providers: dict | None = None, custom_providers: list | None = None, *,
    probe_catalog: bool = True) -> ModelSwitchResult:
    """Core model-switching pipeline shared between CLI and gateway.

    Route (PATH A with ``--provider`` or an inline ``provider:model`` / ``provider/model``
    qualification, else PATH B) -> credentials -> validation -> result; each step returns a
    failure :class:`ModelSwitchResult` to stop the chain, or ``None`` to continue.
    ``user_providers`` / ``custom_providers`` are the config.yaml ``providers:`` dict and
    ``custom_providers:`` list.

    ``probe_catalog=False`` skips every NETWORK step (the live ``GET /v1/models`` validation probe
    and the models.dev fetches) and returns the credential/route resolution only. Callers that
    merely RE-RESOLVE an already-accepted route -- the gateway's persisted-override rehydrate and
    persistability check -- must use it: the probe is a synchronous urllib GET with a 5 s timeout,
    and those callers run on the gateway event loop (2026-09-24: 33 Discord /model "application
    did not respond" + 10 s PHASE=event_loop_blocked at ``open_credentialed_url``)."""
    st = _Switch(
        raw_input=raw_input, current_provider=current_provider, current_model=current_model,
        current_base_url=current_base_url, current_api_key=current_api_key, is_global=is_global,
        explicit_provider=explicit_provider, user_providers=user_providers, custom_providers=custom_providers,
        new_model=raw_input.strip(), target_provider=current_provider, probe_catalog=probe_catalog)

    # Hot registration: publish a newly configured provider before any recognition below consults
    # the registry (requested name only). A bare token (``/model claude-apx-7``) is passed as the
    # candidate itself: the callback only accepts provider-name grammar, so a plain model id is a
    # no-op. Pinned by tests/fork_canaries/test_fork_canary_provider_seam.py.
    _typed = re.split(r"[:/]", st.new_model, maxsplit=1)
    _typed_name = explicit_provider or (_typed[0] if len(_typed) > 1 else (st.new_model or None))
    refusal = provider_seam.refresh("typed", _typed_name)
    if refusal and refusal in provider_seam.NO_ANSWER:
        st.unanswered_name, st.no_answer = _typed_name or "", refusal
    elif refusal:
        # t_f1cd7951: a plugin recognised the typed name as a provider name it will not serve.
        # Refuse here; otherwise a bare token falls through to PATH B as a model id on the
        # current provider and the switch "succeeds" onto the wrong lane.
        return st.fail(
            f"Unknown provider '{_typed_name}': {refusal}. No model switch was made. "
            f"See 'hermes model' for the providers this process serves.")

    # Inline provider qualification (``xai-oauth:grok-4.6`` / ``xai-oauth/grok-4.6`` off an
    # aggregator) routes like ``--provider``: the left-hand side must be an EXACT provider id.
    inline_provider = None
    if not explicit_provider:
        inline_provider = _parse_inline_provider_model(raw_input, current_provider, user_providers, custom_providers)
        if inline_provider is not None:
            if (local := _listed_local_tag(st)) is not None:
                return _build_switch_result(local)
            st.explicit_provider, st.new_model = inline_provider
        else:
            _raw_slug = raw_input.strip()
            _head = _raw_slug.split("/", 1)[0].strip()
            if (
                "/" in _raw_slug and _head and "://" not in _raw_slug
                and not is_aggregator(current_provider)
                and not is_known_vendor_namespace(_head)
                and not _user_provider_lists_model(_raw_slug, current_provider, user_providers)
            ):
                st.unknown_slash_prefix = _head

    route = _route_explicit_provider if st.explicit_provider else _route_from_model_input
    try:
        for step in (route, _resolve_switch_credentials, _validate_switch, _refuse_unknown_slash_prefix,
                     _refuse_unanswered_name):
            fail = step(st)
            if fail is not None:
                return fail
    except LoopbackLaneRefused as exc:
        return st.fail_on_target(str(exc))
    return _build_switch_result(st)


def canonicalise_switch_result(result: ModelSwitchResult, *, exact: bool = False) -> None:
    """Slot aliases P6 (t_efde9d1a): a /model pick of exactly a slot's CURRENT id on a lane that
    serves it stores the slot name (``gpt-6.2-sol`` -> ``sol``), so the next rollout moves the pin
    with no sweep. The confirmation gains one line (``stored as slot sol, currently id
    gpt-6.2-sol``). ``--exact`` keeps the literal. Can read the lane's model list (network on a
    cold cache): call it off the event loop."""
    if not getattr(result, "success", False) or not result.new_model:
        return
    from hermes_cli.model_registry import slot_canonicalise

    stored, note = slot_canonicalise(result.new_model, result.target_provider, exact=exact)
    if note:
        result.new_model = stored
        result.warning_message = " | ".join(w for w in (result.warning_message, note) if w)


def model_selection_config_updates(result: ModelSwitchResult, current_model_cfg: Any, alias_credential: Optional[dict] = None) -> dict[str, Any]:
    """The ONE config.yaml shape a persisted model selection produces, as ``model.<key>`` -> value
    (``None`` = clear). ``current_model_cfg`` is the on-disk ``model:`` block (raw).

    base_url/api_mode are freshly resolved for the target route, so they are always synced —
    ``None`` when the target has none — otherwise the OLD provider's endpoint/wire-protocol lingers
    (#25106). A context pin is dropped only when its route identity changed (fail-closed).
    Non-custom targets resolve credentials from env/auth.json/the pool, so an inline
    ``model.api_key`` is a leftover that would contaminate later custom resolution. For custom
    targets the inline key belongs to ONE endpoint: it survives only a same-route re-pick (same
    provider and base_url) — ``custom:a`` -> ``custom:b`` must not hand endpoint A's secret to B.
    The ``key_env`` / ``api_key_env`` credential POINTER (written by custom-endpoint activation
    and, for REGISTRY providers too, by the Desktop settings UI (#106336); resolved by
    runtime_provider / auxiliary_client / ``auth._model_level_key_env``) clears only when the
    route changed: left behind it routes the NEW provider's requests to the OLD endpoint's env
    var, but a same-provider same-base_url model re-pick keeps it whatever the provider is. The
    dashboard re-adds an explicitly submitted key / the target provider's own pointer after this
    (``model_assignment.apply_main_model_assignment`` / ``_resolve_assignment_credentials``). ``alias_credential``
    (the picked alias's own on-disk key field, ``alias_credential_on_disk``) is applied last, over the clears."""
    from hermes_cli.route_identity import ENDPOINT_CREDENTIAL_KEYS, ENDPOINT_KEY_POINTER_KEYS, should_clear_context_pin
    model_cfg = current_model_cfg if isinstance(current_model_cfg, dict) else {}
    updates: dict[str, Any] = {
        "default": result.new_model, "provider": result.target_provider,
        "base_url": None if is_unrouted_base_url(result.base_url) else result.base_url or None, "api_mode": result.api_mode or None,
    }
    if "context_length" in model_cfg:
        if should_clear_context_pin(
                model_cfg.get("default") or model_cfg.get("model"), result.new_model,
                model_cfg.get("base_url"), result.base_url, model_cfg.get("provider"), result.target_provider):
            updates["context_length"] = None
    target = str(result.target_provider or "").strip().lower()
    route_changed = selection_route_changed(model_cfg, result)
    from hermes_cli.runtime_provider import _resolves_to_custom  # ollama / vllm aliases keep their key pointer too
    alias_target = result.target_provider
    if alias_credential and not (target.startswith("custom") or _resolves_to_custom(target)):
        if named_alias_needs_custom_route(target, result.base_url, alias_credential):
            alias_target = "custom"
        else:
            alias_credential = None
    stale = ["saved_alias", *ENDPOINT_CREDENTIAL_KEYS] if (not target.startswith("custom") or route_changed or alias_credential) else ["saved_alias"]
    stale += list(ENDPOINT_KEY_POINTER_KEYS) if (route_changed or alias_credential) else []
    for key in stale:
        if key in model_cfg:
            updates[key] = None
    if alias_credential:  # its key on a named entry's route would lose to that entry's at relaunch
        updates.update(alias_credential, provider=alias_route_provider(alias_target, None))
    return updates


def selection_route_changed(model_cfg: dict, result: ModelSwitchResult) -> bool:
    """Provider or endpoint differs between a ``model:`` block and the switch target. The one
    route-identity test for endpoint-bound credentials (inline keys, ``key_env``, launch keys)."""
    if str(model_cfg.get("provider") or "").strip().lower() != str(result.target_provider or "").strip().lower():
        return True
    return normalize_route_base_url(model_cfg.get("base_url")) != normalize_route_base_url(result.base_url)


def apply_model_selection(model_cfg: Any, result: ModelSwitchResult, *, mask_cleared: bool = False) -> dict:
    """Apply the canonical shape to an in-memory ``model:`` dict (``None`` = key removed) for
    callers that save a whole config document they are already mutating.

    ``mask_cleared``: a key the switch clears that *model_cfg* holds is set to ``None`` instead of
    removed. For a document saved to Remote Config, where *model_cfg* is the EFFECTIVE block and
    a removal only drops the profile override, so an upper level's old-endpoint ``api_key`` /
    ``key_env`` / ``context_length`` would still apply at the new endpoint (contract §5.4: a
    stored null is "no value"). The same rule :func:`persist_model_selection` applies."""
    return _merge_selection_updates(model_cfg, model_selection_config_updates(result, model_cfg, alias_credential_on_disk(None, result)),
                                    mask_cleared=mask_cleared)


def _merge_selection_updates(model_cfg: Any, updates: dict[str, Any], *, mask_cleared: bool = False) -> dict:
    model_cfg = dict(model_cfg) if isinstance(model_cfg, dict) else {}
    for key, value in updates.items():
        if value is None and not (mask_cleared and key in model_cfg):
            model_cfg.pop(key, None)
        else:
            model_cfg[key] = value
    return model_cfg


def remote_model_selection_guard(before: Any, after: Any) -> None:
    """Remote Config: refuse a whole-document model assignment when any ``model.*`` key it
    changes is locked by an upper level. A bulk save omits a locked key instead of raising, which
    would land the rest of the route (a new endpoint with the old provider, say) half-applied;
    :func:`persist_model_selection` gets the same all-or-nothing refusal from its one keyed write.
    No-op for the file backend."""
    from hermes_cli.config_backend import ConfigLockedError, get_config_backend, supports_file_tooling
    if supports_file_tooling():
        return
    from hermes_constants import get_hermes_home
    before = before if isinstance(before, dict) else {}
    after = after if isinstance(after, dict) else {}
    backend, home = get_config_backend(), get_hermes_home()
    for key in sorted(set(before) | set(after)):
        if before.get(key, _MISSING) != after.get(key, _MISSING):
            level = backend.locked(home, f"model.{key}")
            if level:
                raise ConfigLockedError(f"model.{key}", level)


_MISSING = object()


def persist_model_selection(result: ModelSwitchResult, config_path: Any = None) -> None:
    """Write a successful :func:`switch_model` result to ``config_path`` (default:
    ``HERMES_HOME/config.yaml`` — the context override or ``HERMES_HOME`` at call time).

    Build the complete selection from one raw snapshot, preserving sibling settings and secret
    references, then publish once. Per-key publication can leave a mixed route after a failed
    write or an overlapping selection. ``should_clear_context_pin`` can do cold-start disk I/O
    — async callers run this on a worker thread.

    The replace deletes keys missing from the snapshot, so every route decision (and its disk
    I/O) is made from a pre-read BEFORE the snapshot; read -> merge -> replace is then a pure
    in-memory section. Only when another writer changed ``model:`` in between are the updates
    recomputed against the fresh block. ``_CONFIG_LOCK`` is in-process only: a cross-process
    config lock, once one exists, must wrap the same section."""
    from pathlib import Path
    from hermes_cli.config import _CONFIG_LOCK, atomic_config_replace, get_config_path, read_user_config_raw
    from hermes_cli.config_backend import finish_interactive_config_save, supports_file_tooling
    path = Path(config_path) if config_path else get_config_path()
    planned_from = (raw_cfg := read_user_config_raw(path)).get("model")
    alias_credential = alias_credential_on_disk(raw_cfg, result)
    updates = model_selection_config_updates(result, planned_from, alias_credential)
    if not supports_file_tooling():
        # No config file (Remote Config): one keyed write, so a lock on any key refuses the whole
        # switch instead of a document save silently omitting the locked part. The planned-from
        # block is the EFFECTIVE one, so a key it holds may come from an upper level, where a
        # profile-level unset cannot reach it (contract §5.4): an inherited old-endpoint api_key
        # would stay active at the new endpoint. A key the switch clears and the effective block
        # still holds is therefore masked with null ("no value"); an absent one is just unset.
        from hermes_cli.config_backend import Changes, write_changes
        held = planned_from if isinstance(planned_from, dict) else {}
        masked = _merge_selection_updates(held, updates, mask_cleared=True)
        write_changes(path, Changes(
            set={f"model.{k}": masked[k] for k in updates if k in masked},
            unset=tuple(f"model.{k}" for k in updates if k not in masked)))
        return
    with _CONFIG_LOCK:
        config = read_user_config_raw(path)
        model_cfg = config.get("model")
        if model_cfg != planned_from:
            updates = model_selection_config_updates(result, model_cfg, alias_credential)
        merged = _merge_selection_updates(model_cfg, updates)
        if isinstance(model_cfg, dict):
            # A YAML anchor on ``model:`` reused elsewhere (``vision: *route``) loads as ONE shared
            # dict; edit it in place so every alias carries the new route, as the shared node on
            # disk will. A fresh copy left the alias stale and the round-trip merge wrote it back.
            model_cfg.clear()
            model_cfg.update(merged)
        else:
            config["model"] = merged
        atomic_config_replace(path, config)
    finish_interactive_config_save(path)


def _scoped_key_env(name: str) -> str:
    """Read a provider key env var the way the chat path does, honouring the per-profile scope.

    With a secret scope installed (multiplexed gateway turn, dashboard/kanban workers) the scope's
    verdict is authoritative: a hit is this profile's key, a miss must not borrow another profile's
    value from the process env or the default ``.env``. Multiplexing on with no scope fails closed
    (``UnscopedSecretError`` -> ""). Otherwise resolve through ``get_env_prefer_dotenv`` — the
    chain ``client_lifecycle`` uses for the actual request — so a ``key_env`` that lives only in
    ``$HERMES_HOME/.env`` authenticates the ``/model`` verification probe (#109315) and a rotated
    ``.env`` beats a stale value inherited from the parent shell."""
    if not name:
        return ""
    try:
        from agent.secret_scope import current_secret_scope, get_secret, is_multiplex_active
        if current_secret_scope() is not None or is_multiplex_active():
            return (get_secret(name, "") or "").strip()
        from agent.credential_pool import get_env_prefer_dotenv
        value = (get_env_prefer_dotenv(name) or "").strip()
        if "${" in value:  # a .env template: the value a load publishes, not the literal line
            from hermes_cli.env_loader import resolve_home_dotenv
            from hermes_constants import get_hermes_home
            value = (resolve_home_dotenv(get_hermes_home()).get(name) or os.getenv(name, "")).strip()
        return value
    except Exception:
        return ""


def provider_row_is_excluded(row: dict, excluded: set | frozenset) -> bool:
    """True when ``row`` names a provider in ``excluded`` (normalized lowercase).

    THE single definition of "is this provider row excluded". Both exclusion
    choke points call it — the one at the end of
    :func:`list_authenticated_providers` (covers every emitter section) and the
    one at the end of ``inventory.build_models_payload`` (covers the rows
    injected *after* that call: the virtual ``moa`` row and the unconfigured
    canonical skeletons). Two independently-written predicates would drift, and
    the drift is invisible because each site has its own tests.

    Matched against the row's ``slug``, its ``provider_id`` and its display
    ``name``, plus the bare tail of a ``custom:<name>`` slug, so a single config
    entry hides the endpoint regardless of which key the user spelled it under.
    """
    if not excluded:
        return False
    slug = str(row.get("slug", "")).strip().lower()
    candidates = {
        slug,
        str(row.get("provider_id", "")).strip().lower(),
        str(row.get("name", "")).strip().lower(),
    }
    if slug.startswith("custom:"):
        candidates.add(slug[len("custom:"):])
    candidates.discard("")
    return bool(candidates & set(excluded))

def _apply_picker_preferences(
    rows: list[dict], *, current_provider: str = ""
) -> list[dict]:
    """Apply the user's ``model.picker`` config (hide + order) to the picker rows.

    Two optional, purely-cosmetic config knobs let a user tailor the interactive
    ``/model`` dropdown without touching which providers are *usable* (typed
    ``/model <slug>/...`` and every provider stay reachable regardless):

    ```yaml
    model:
      picker:
        hide:  [openai-api, anthropic]      # slugs to drop from the dropdown
        order: [claude-apr, claude-bpr, ...] # front-anchored display order
    ```

    - ``hide``: drop matching provider rows (by slug, case-insensitive). The
      **currently-active** provider is NEVER hidden — you must always be able to
      see/switch off what you're on. Unknown slugs are ignored.
    - ``order``: rows whose slug appears here are moved to the front in the given
      order; every other row keeps its original relative order after them. Unknown
      slugs in ``order`` are ignored (no empty rows). Rows not listed are NOT
      hidden — ordering and hiding are independent.

    Missing/malformed config is a no-op (returns ``rows`` unchanged); this never
    raises into the picker path.
    """
    try:
        from hermes_cli.config import load_config

        picker_cfg = ((load_config().get("model") or {}).get("picker") or {})
    except Exception:
        return rows
    if not isinstance(picker_cfg, dict):
        return rows

    _cur = str(current_provider or "").strip().lower()

    hide = picker_cfg.get("hide") or []
    if isinstance(hide, (list, tuple)):
        hide_set = {str(s).strip().lower() for s in hide if str(s).strip()}
        if hide_set:
            rows = [
                r for r in rows
                if str(r.get("slug", "")).strip().lower() not in hide_set
                or str(r.get("slug", "")).strip().lower() == _cur  # never hide current
            ]

    order = picker_cfg.get("order") or []
    if isinstance(order, (list, tuple)) and order:
        rank = {
            str(s).strip().lower(): i
            for i, s in enumerate(order)
            if str(s).strip()
        }
        # Stable sort: listed slugs by their rank (front), unlisted keep original
        # order after them. The fallback sentinel is len(order)+1 — strictly
        # greater than any real rank index (which is < len(order)) even when
        # `order` contains blank entries that were filtered out of `rank`.
        rows = sorted(
            rows,
            key=lambda r: rank.get(
                str(r.get("slug", "")).strip().lower(), len(order) + 1
            ),
        )

    return rows
