"""Load stored rows and reconcile singleton, environment and custom provider sources."""

from __future__ import annotations

import logging
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import fields, replace
from datetime import datetime
from typing import Any, Callable, Optional

import hermes_cli.auth as auth_mod
from agent.credential_persistence import (
    fingerprint_secret_value,
    is_borrowed_credential_source,
    sanitize_borrowed_credential_payload,
)
from agent.credential_pool.entries import (
    _CLEAR_STATUS,
    _EXTRA_KEYS,
    _NOUS_EXTRA_STATE_KEYS,
    AUTH_TYPE_API_KEY,
    AUTH_TYPE_OAUTH,
    CUSTOM_POOL_PREFIX,
    STRATEGY_ROUND_ROBIN,
    PooledCredential,
    _is_manual_source,
    _kimi_state_expires_at_ms,
    _next_priority,
    _normalize_pool_auth_type,
    label_from_token,
)
from agent.credential_pool.pool import (
    _TOKENS_SINGLETON_PROVIDERS,
    CredentialPool,
    _profile_owns_pool_provider,
)
from agent.credential_pool.providers import (
    _get_custom_provider_config,
    _iter_custom_providers,
    _load_config_safe,
    _norm_url,
    _normalize_custom_pool_name,
    custom_provider_pool_key_candidates,
    get_pool_strategy,
)
from agent.credential_pool_selection import seen_in_store
from agent.credential_pool_timestamps import _parse_absolute_timestamp
from agent.credential_sources import adopt_claude_code_login_enabled
from hermes_cli.auth import (
    PROVIDER_REGISTRY,
    _load_auth_store,
    _load_provider_state_with_source,
    read_credential_pool,
    resolve_provider_base_url,
)
from hermes_cli.auth_oauth_grants import (
    owned_profile_reads_root_state,
    uses_single_use_refresh_grants,
)
from hermes_cli.config import get_env_value_prefer_dotenv
from hermes_cli.shared_reads import live_reads, reads_are_shared
from hermes_constants import OPENROUTER_BASE_URL

logger = logging.getLogger("agent.credential_pool")


def _is_source_suppressed_fn() -> Callable[[str, str], bool]:
    """``hermes_cli.auth.is_source_suppressed`` (late-bound), or an always-False stub."""
    try:
        from hermes_cli.auth import is_source_suppressed
        return is_source_suppressed
    except ImportError:
        return lambda _p, _s: False


# --- Seeding --------------------------------------------------------------


# Which payload keys carry token material for a singleton-seeded provider, and
# which timestamp decides whether that material is fresh.
#
# ``_seed_from_singletons`` re-reads the singleton on every ``load_pool()`` and
# hands it to ``_upsert_entry``.  A *different* pair is not automatically a
# *newer* pair: another process can leave an older, already-consumed pair
# behind, or a write-back can lose a race.  Adopting it would replay a consumed
# single-use refresh token (``refresh_token_reused`` 4xx / portal revocation)
# and persist the regression to disk — the same defect the
# ``_sync_*_entry_from_auth_store`` readers guard against, arriving through the
# seeding door.
#
# Keyed by ``(provider, source)``, not by provider: one provider can seed from
# several singletons with different authority.  Anthropic seeds both
# ``hermes_pkce`` (pool-owned: its row persists its own token pair, so the row
# is a legitimate freshness witness) and ``claude_code`` (borrowed: absent from
# ``credential_persistence._PERSISTABLE_PROVIDER_SOURCES``, so
# ``sanitize_borrowed_credential_payload`` strips its tokens before the row
# reaches auth.json).  Gating a borrowed source would refuse the singleton's
# material for a row that holds none of its own, stranding it on a cold start —
# the singleton is its sole authority, so adopting is correct.  ``manual:*``
# rows are independent credentials with their own refresh-token lifecycle and
# are never keys here.
#
# Declared per group, not per source, because one singleton can carry more than
# one clock: Nous stamps its OAuth pair with ``obtained_at`` and its inference
# agent key independently with ``agent_key_obtained_at``, so an older pair must
# not block a legitimately newer key.  Routing/label/metadata keys are
# deliberately absent — they are not token material and keep updating.
#
# A source added here inherits the gate at the choke point; no new call-site
# comparison is needed.  It must ALSO have a producer that stamps its timestamp
# key on every write, or the gate is inert: both sides parse to ``None`` and the
# payload is returned untouched.  ``anthropic``/``hermes_pkce`` needed
# ``_write_hermes_oauth_credentials`` to start stamping ``lastRefresh`` before
# it could be declared here at all.
_SINGLETON_FRESHNESS_GROUPS: dict[tuple[str, str], tuple[tuple[str, frozenset], ...]] = {
    ("openai-codex", "device_code"): (
        ("last_refresh", frozenset({"access_token", "refresh_token", "last_refresh"})),
    ),
    ("xai-oauth", "device_code"): (
        ("last_refresh", frozenset({"access_token", "refresh_token", "last_refresh"})),
    ),
    ("nous", "device_code"): (
        ("obtained_at", frozenset({
            "access_token", "refresh_token", "expires_at",
            "obtained_at", "expires_in",
        })),
        ("agent_key_obtained_at", frozenset({
            "agent_key", "agent_key_expires_at", "agent_key_id",
            "agent_key_expires_in", "agent_key_reused", "agent_key_obtained_at",
        })),
    ),
    ("anthropic", "hermes_pkce"): (
        ("last_refresh", frozenset({
            "access_token", "refresh_token", "expires_at_ms", "last_refresh",
        })),
    ),
}


def _drop_stale_singleton_token_material(
    existing: PooledCredential,
    provider: str,
    source: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Strip token material that is older than what the entry already holds.

    Freshness is compared as instants via ``_parse_absolute_timestamp`` (not ISO
    string order), per group.  Missing or unparseable timestamps on either side
    keep the pre-existing adopt behavior for that group, so rotation recovery
    from an untimestamped store still works — which is also the migration
    window: singletons already on disk carry no stamp until a refresh rewrites
    them.

    Returns ``payload`` unchanged (same object) when nothing is stale, so the
    common path costs one dict lookup.
    """
    groups = _SINGLETON_FRESHNESS_GROUPS.get((provider, source))
    if not groups:
        return payload

    stale_keys: set[str] = set()
    pair_stale = False
    for stamp_key, gated_keys in groups:
        entry_at = _parse_absolute_timestamp(getattr(existing, stamp_key, None))
        store_at = _parse_absolute_timestamp(payload.get(stamp_key))
        if entry_at is None or store_at is None or store_at >= entry_at:
            continue
        stale_keys |= gated_keys
        if "access_token" in gated_keys:
            pair_stale = True

    # ``_set_nous_agent_key_from_invoke_jwt`` mirrors the access token onto
    # ``agent_key``, which is what ``runtime_api_key`` actually serves.  If the
    # incoming key IS the refused access token, refuse it with the pair —
    # otherwise the stale pair launders itself in through ``agent_key``.
    incoming_key = payload.get("agent_key")
    if pair_stale and incoming_key and incoming_key == payload.get("access_token"):
        for stamp_key, gated_keys in groups:
            if "agent_key" in gated_keys:
                stale_keys |= gated_keys

    if not stale_keys:
        return payload
    logger.debug(
        "Pool entry %s: refusing stale singleton token material from auth.json (%s)",
        existing.id,
        ", ".join(sorted(stale_keys)),
    )
    return {k: v for k, v in payload.items() if k not in stale_keys}


def _upsert_entry(entries: list[PooledCredential], provider: str, source: str, payload: dict[str, Any]) -> bool:
    matching_indices = [idx for idx, entry in enumerate(entries) if entry.source == source]
    existing_idx = matching_indices[0] if matching_indices else None
    duplicate_indices = set(matching_indices[1:])
    if duplicate_indices:
        entries[:] = [entry for idx, entry in enumerate(entries) if idx not in duplicate_indices]

    if existing_idx is None:
        payload.setdefault("id", uuid.uuid4().hex[:6])
        payload.setdefault("priority", _next_priority(entries))
        payload.setdefault("label", payload.get("label") or source)
        entries.append(PooledCredential.from_dict(provider, payload))
        return True

    existing = entries[existing_idx]
    # Choke point for singleton freshness: an older auth.json pair must not
    # displace (or persist over) the fresher one this entry already holds.
    # Done before ``token_changed`` so a refused pair can't look like a
    # rotation and clear the entry's exhaustion state.
    payload = _drop_stale_singleton_token_material(existing, provider, source, payload)
    field_updates: dict[str, Any] = {}
    extra_updates: dict[str, Any] = {}
    _field_names = {f.name for f in fields(existing)}
    incoming_token = payload.get("access_token")
    token_changed = incoming_token is not None and incoming_token != existing.access_token
    if token_changed and not existing.access_token:
        # Borrowed sources (claude_code, env-backed rows) are written to
        # auth.json without their secret, so a reloaded entry carries only a
        # ``secret_fingerprint``. Comparing against the empty string reported
        # a rotation on EVERY load and cleared the DEAD/exhausted state the
        # previous process had just persisted. Compare fingerprints instead.
        known_fingerprint = existing.extra.get("secret_fingerprint")
        if isinstance(known_fingerprint, str) and known_fingerprint:
            token_changed = fingerprint_secret_value(incoming_token) != known_fingerprint
    for key, value in payload.items():
        if key in {"id", "priority"} or value is None or (key == "label" and existing.label):
            continue
        if key in _field_names:
            if getattr(existing, key) != value:
                field_updates[key] = value
        elif key in _EXTRA_KEYS and existing.extra.get(key) != value:
            extra_updates[key] = value
    # A rotated token makes the old exhaustion/error state stale, model benches too (a re-login may be a new plan, #127917).
    if token_changed and (existing.last_status is not None or existing.model_cooldowns):
        field_updates.update(_CLEAR_STATUS, model_cooldowns=None, model_cooldown_kinds=None)
    if field_updates or extra_updates:
        if extra_updates:
            field_updates["extra"] = {**existing.extra, **extra_updates}
        updated = replace(existing, **field_updates)
        entries[existing_idx] = updated
        # Runtime-only borrowed secret updates refresh the in-memory entry
        # without forcing auth.json churn when the disk-safe payload is
        # unchanged (e.g. env keys with the same fingerprint).
        return bool(duplicate_indices) or existing.to_dict() != updated.to_dict()
    return bool(duplicate_indices)


_ANTHROPIC_SOURCE_RANK = {
    "env:ANTHROPIC_TOKEN": 0,
    "env:CLAUDE_CODE_OAUTH_TOKEN": 1,
    "hermes_pkce": 2,
    "claude_code": 3,
    "env:ANTHROPIC_API_KEY": 4,
}


def _order_declared_env_rows(provider: str, entries: list[PooledCredential]) -> bool:
    """Put the rows of a provider's declared key variables in the declared order, in the places they hold.

    ``ProviderConfig.api_key_env_vars`` is in priority order, but a row is seeded when its variable is first
    seen: a home that held only a later variable keeps that row ahead of the provider's first one for good.
    Round robin owns the order itself, so its pools are left alone.
    """
    pconfig = PROVIDER_REGISTRY.get(provider)
    if not pconfig or pconfig.auth_type != AUTH_TYPE_API_KEY or get_pool_strategy(provider) == STRATEGY_ROUND_ROBIN:
        return False
    rank = {f"env:{env_var}": idx for idx, env_var in enumerate(pconfig.api_key_env_vars)}
    rows = sorted((entry for entry in entries if entry.source in rank), key=lambda entry: entry.priority)
    id_to_idx = {entry.id: idx for idx, entry in enumerate(entries)}
    changed = False
    for held, entry in zip([row.priority for row in rows], sorted(rows, key=lambda row: rank[row.source])):
        if entry.priority != held:
            entries[id_to_idx[entry.id]] = replace(entry, priority=held)
            changed = True
    return changed


def _normalize_pool_priorities(provider: str, entries: list[PooledCredential]) -> bool:
    if provider != "anthropic":
        return _order_declared_env_rows(provider, entries)
    manual_entries = sorted(
        (entry for entry in entries if _is_manual_source(entry.source)),
        key=lambda entry: entry.priority,
    )
    seeded_entries = sorted(
        (entry for entry in entries if not _is_manual_source(entry.source)),
        key=lambda entry: (
            _ANTHROPIC_SOURCE_RANK.get(entry.source, len(_ANTHROPIC_SOURCE_RANK)),
            entry.priority,
            entry.label,
        ),
    )
    id_to_idx = {entry.id: idx for idx, entry in enumerate(entries)}
    changed = False
    for new_priority, entry in enumerate([*manual_entries, *seeded_entries]):
        if entry.priority != new_priority:
            entries[id_to_idx[entry.id]] = replace(entry, priority=new_priority)
            changed = True
    return changed


def _retain_sources_not_in(entries: list[PooledCredential], drop: set[str]) -> bool:
    """Remove entries whose source is in *drop*; True if anything was removed."""
    retained = [entry for entry in entries if entry.source not in drop]
    if len(retained) == len(entries):
        return False
    entries[:] = retained
    return True


class _Seeder:
    """Accumulates ``_upsert_entry`` results for one ``load_pool`` seeding pass."""

    def __init__(self, provider: str, entries: list[PooledCredential]):
        self.provider = provider
        self.entries = entries
        self.changed = False
        self.active_sources: set[str] = set()
        self.is_suppressed = _is_source_suppressed_fn()

    def upsert(self, source: str, payload: dict[str, Any]) -> bool:
        """Upsert unless suppressed (``hermes auth remove`` must stay stable across loads)."""
        if self.is_suppressed(self.provider, source):
            return False
        self.active_sources.add(source)
        ingested = _upsert_entry(self.entries, self.provider, source, {"source": source, **payload})
        self.changed |= ingested
        return ingested

    @property
    def result(self) -> tuple[bool, set[str]]:
        return self.changed, self.active_sources


def _seed_anthropic_singletons(seed: _Seeder) -> None:
    # Only auto-discover external credentials (Claude Code, Hermes PKCE) when
    # the user explicitly configured anthropic; otherwise auxiliary fallback
    # chains would read ~/.claude/.credentials.json without consent (PR #4210).
    try:
        from hermes_cli.auth import is_provider_explicitly_configured
        if not is_provider_explicitly_configured("anthropic"):
            return
    except ImportError:
        pass

    # API-key vs OAuth is a user-visible choice at `hermes setup`. The API-key
    # signal is ANTHROPIC_API_KEY set AND no OAuth env vars (the save_* helpers
    # zero the other side). Then we MUST NOT seed autodiscovered OAuth tokens:
    # rotation on a 401/429 would silently flip the session onto OAuth, which
    # forces the Claude Code identity injection, `mcp_` tool-name rewrite and
    # claude-cli User-Agent the user explicitly opted out of. Prefer
    # ~/.hermes/.env over os.environ, as `_seed_from_env` does.
    anthropic_oauth_env = get_env_prefer_dotenv("ANTHROPIC_TOKEN") or get_env_prefer_dotenv("CLAUDE_CODE_OAUTH_TOKEN")
    if get_env_prefer_dotenv("ANTHROPIC_API_KEY") and not anthropic_oauth_env:
        # Prune stale autodiscovered OAuth entries from a previous OAuth
        # session so a transient 401 cannot revive them.
        seed.changed |= _retain_sources_not_in(seed.entries, {"hermes_pkce", "claude_code"})
        return

    from agent.anthropic_credentials import (
        HERMES_OAUTH_LAST_REFRESH_KEY,
        read_claude_code_credentials,
        read_hermes_oauth_credentials,
    )

    sources = [("hermes_pkce", read_hermes_oauth_credentials())]
    if adopt_claude_code_login_enabled():
        sources.append(("claude_code", read_claude_code_credentials()))
    else:
        # Singleton-seeded rows are otherwise never pruned; the opt-out must also drop the row an
        # earlier (adopting) process persisted, or it keeps rotating a login Hermes no longer reads.
        seed.changed |= _retain_sources_not_in(seed.entries, {"claude_code"})
    for source_name, creds in sources:
        if creds and creds.get("accessToken"):
            seed.upsert(source_name, {
                "auth_type": AUTH_TYPE_OAUTH,
                "access_token": creds.get("accessToken", ""),
                "refresh_token": creds.get("refreshToken"),
                "expires_at_ms": creds.get("expiresAt"),
                # Carry the singleton's refresh instant into the entry under the
                # pool's snake_case name, so the freshness gate has the same
                # clock on both sides. Absent on singletons written before the
                # producer started stamping (and always absent for claude_code,
                # whose writer is the Claude Code CLI); the gate stays
                # adopt-by-default for those.
                "last_refresh": creds.get(HERMES_OAUTH_LAST_REFRESH_KEY),
                "label": label_from_token(creds.get("accessToken", ""), source_name),
            })


def _seed_nous_singleton(seed: _Seeder, auth_store: dict[str, Any]) -> None:
    state, source_path = _load_provider_state_with_source(auth_store, "nous")
    if owned_profile_reads_root_state(auth_store, "nous", source_path):
        # e.g. an agent_key-only row surviving a fork strip/heal
        return
    from hermes_cli.anon_auth import (
        guest_without_free_tier,  # kept for connectors only: no inference rows
    )
    has_runtime_material = not guest_without_free_tier(state) and bool(isinstance(state, dict) and (
        str(state.get("access_token") or "").strip() or str(state.get("agent_key") or "").strip()))
    if state and not has_runtime_material:
        seed.changed |= _retain_sources_not_in(seed.entries, {"device_code", "manual:device_code"})
    if not (state and has_runtime_material):
        return
    # Prefer a user-supplied label embedded in the singleton state (``hermes
    # auth add nous --label <name>``) over the token-derived fingerprint.
    custom_label = str(state.get("label") or "").strip()
    seed.upsert("device_code", {
        "auth_type": AUTH_TYPE_OAUTH,
        "access_token": state.get("access_token", ""),
        "refresh_token": state.get("refresh_token"),
        "expires_at": state.get("expires_at"),
        "token_type": state.get("token_type"),
        "scope": state.get("scope"),
        "client_id": state.get("client_id"),
        "portal_base_url": state.get("portal_base_url"),
        "inference_base_url": state.get("inference_base_url"),
        "agent_key": state.get("agent_key"),
        "agent_key_expires_at": state.get("agent_key_expires_at"),
        # Refresh timestamps let freshness-sensitive consumers (self-heal
        # hooks, pruning by age) tell just-refreshed credentials from stale
        # ones (#15099).
        **{key: state.get(key) for key in _NOUS_EXTRA_STATE_KEYS},
        "tls": state.get("tls") if isinstance(state.get("tls"), dict) else None,
        "label": custom_label or label_from_token(state.get("access_token", ""), "device_code"),
    })


def _seed_profile_singleton(seed: _Seeder) -> None:
    """Rows a provider profile seeds itself (``seed_pool_credentials``): ambient/env tokens it
    validates or exchanges. The profile gates its own work on suppression and explicit config."""
    from providers import get_provider_profile
    profile = get_provider_profile(seed.provider)
    if profile is None or not _profile_seeds_pool(seed.provider):
        return
    from hermes_cli.auth import (
        is_provider_explicitly_configured,
        suppressed_credential_sources,
    )
    rows = profile.seed_pool_credentials(  # values, not callbacks: a hosted profile gets plain JSON
        suppressed_sources=suppressed_credential_sources(seed.provider),
        explicitly_configured=is_provider_explicitly_configured(seed.provider))
    pconfig = PROVIDER_REGISTRY.get(seed.provider)
    for row in rows or ():
        seed.upsert(row["source"], {
            "auth_type": AUTH_TYPE_API_KEY,
            "access_token": row["access_token"],
            "base_url": row.get("base_url") or (pconfig.inference_base_url if pconfig else ""),
            "label": row.get("label") or row["source"],
        })


def _profile_seeds_pool(provider: str) -> bool:
    """Whether the provider's profile owns pool seeding (the generic env loop must not overwrite it)."""
    from providers import get_provider_profile
    from providers.base import ProviderProfile
    profile = get_provider_profile(provider)
    return profile is not None and type(profile).seed_pool_credentials is not ProviderProfile.seed_pool_credentials


def _seed_qwen_singleton(seed: _Seeder) -> None:
    # Qwen OAuth tokens live in ~/.qwen/oauth_creds.json (written by older Qwen
    # CLI versions). refresh_if_expiring=False avoids network calls during pool loading.
    try:
        from hermes_cli.auth import resolve_qwen_runtime_credentials
        creds = resolve_qwen_runtime_credentials(refresh_if_expiring=False)
        token = creds.get("api_key", "")
        if token:
            source_name = creds.get("source", "qwen-cli")
            seed.upsert(source_name, {
                "auth_type": AUTH_TYPE_OAUTH,
                "access_token": token,
                "expires_at_ms": creds.get("expires_at_ms"),
                "base_url": creds.get("base_url", ""),
                "label": creds.get("auth_file", source_name),
            })
    except Exception as exc:
        logger.debug("Qwen OAuth token seed failed: %s", exc)


def _seed_minimax_singleton(seed: _Seeder) -> None:
    # Read the raw auth.json state rather than resolve_minimax_oauth_runtime_credentials,
    # which always refreshes on expiry (surprise network calls during discovery).
    try:
        from hermes_cli.auth import get_provider_auth_state
        state = get_provider_auth_state("minimax-oauth")
        if not (state and state.get("access_token")):
            return
        expires_at_ms = None
        try:
            raw = state.get("expires_at", "")
            if raw:
                expires_at_ms = int(datetime.fromisoformat(raw).timestamp() * 1000)
        except Exception:
            expires_at_ms = None
        seed.upsert("oauth", {
            "auth_type": AUTH_TYPE_OAUTH,
            "access_token": state["access_token"],
            "refresh_token": state.get("refresh_token"),
            "expires_at_ms": expires_at_ms,
            "base_url": str(state.get("inference_base_url", "") or "").rstrip("/"),
            "label": state.get("label", "") or label_from_token(state.get("access_token", ""), "oauth"),
        })
    except Exception as exc:
        logger.debug("MiniMax OAuth token seed failed: %s", exc)


def _seed_kimi_singleton(seed: _Seeder) -> None:
    # Kimi Code membership tokens live in auth.json providers.kimi-oauth
    # (single authority; the refresh token rotates). Re-seed from it on
    # every load so a rotation written by the keeper or another process
    # is adopted, never shadowed by a stale pool copy. No network here.
    try:
        from hermes_cli.auth import get_provider_auth_state
        state = get_provider_auth_state("kimi-oauth")
        if not (state and state.get("access_token") and state.get("refresh_token")):
            return
        seed.upsert("oauth", {
            "auth_type": AUTH_TYPE_OAUTH,
            "access_token": state["access_token"],
            "refresh_token": state.get("refresh_token"),
            "expires_at_ms": _kimi_state_expires_at_ms(state),
            "last_refresh": state.get("last_refresh"),
            "base_url": str(state.get("inference_base_url") or "").rstrip("/"),
            "label": state.get("label") or "kimi-oauth",
        })
    except Exception as exc:
        logger.debug("Kimi OAuth token seed failed: %s", exc)


def _seed_tokens_singleton(seed: _Seeder, auth_store: dict[str, Any]) -> None:
    """Codex / xAI: surface the auth.json ``providers.<id>.tokens`` singleton as ``device_code``.

    Hermes owns its own Codex auth state and does NOT auto-import
    ~/.codex/auth.json: refresh tokens are single-use, so sharing them with
    Codex CLI / VS Code causes refresh_token_reused races. Adoption is an
    explicit one-time prompt via `hermes auth openai-codex`.
    """
    state, source_path = _load_provider_state_with_source(auth_store, seed.provider)
    if owned_profile_reads_root_state(auth_store, seed.provider, source_path):
        return
    tokens = state.get("tokens") if isinstance(state, dict) else None
    if not (isinstance(tokens, dict) and tokens.get("access_token")):
        return
    if seed.provider == "openai-codex":
        base_url = auth_mod.DEFAULT_CODEX_BASE_URL
        custom_label = str(state.get("label") or "").strip()
    else:
        base_url = auth_mod.DEFAULT_XAI_OAUTH_BASE_URL
        custom_label = ""
    seed.upsert("device_code", {
        "auth_type": AUTH_TYPE_OAUTH,
        "access_token": tokens.get("access_token", ""),
        "refresh_token": tokens.get("refresh_token"),
        "base_url": base_url,
        "last_refresh": state.get("last_refresh"),
        "label": custom_label or label_from_token(tokens.get("access_token", ""), "device_code"),
    })


def _seed_from_singletons(provider: str, entries: list[PooledCredential]) -> tuple[bool, set[str]]:
    seed = _Seeder(provider, entries)
    auth_store = _load_auth_store()
    if provider == "anthropic":
        _seed_anthropic_singletons(seed)
    elif provider == "nous":
        _seed_nous_singleton(seed, auth_store)
    elif provider == "qwen-oauth":
        _seed_qwen_singleton(seed)
    elif provider == "minimax-oauth":
        _seed_minimax_singleton(seed)
    elif provider == "kimi-oauth":
        _seed_kimi_singleton(seed)
    elif provider in _TOKENS_SINGLETON_PROVIDERS:
        # `hermes auth remove openai-codex` suppresses device_code; without
        # this gate the removal is undone on the next load_pool().
        if provider == "openai-codex" and seed.is_suppressed(provider, "device_code"):
            return seed.result
        _seed_tokens_singleton(seed, auth_store)
    else:
        _seed_profile_singleton(seed)
    return seed.result


def get_env_prefer_dotenv(key: str) -> str:
    """``hermes_cli.config.get_env_value_prefer_dotenv`` as a stripped ``str``."""
    return (get_env_value_prefer_dotenv(key) or "").strip()


# Providers already warned about env-key -> pool ingestion, once per process
# (#81952 expected-behavior #3).
_ENV_INGESTION_WARNED: set[str] = set()


def _warn_env_ingestion_once(provider: str, env_var: str) -> None:
    """WARN once per process per provider when an env credential is ingested into a paid pool.

    Auto-ingesting OPENROUTER_API_KEY is what ARMS silent OpenRouter spend —
    every downstream auto-detect keys off the pool having credentials.
    Ingestion stays allowed (an exported key is arguable intent) but must
    never be silent.
    """
    if provider in _ENV_INGESTION_WARNED:
        return
    _ENV_INGESTION_WARNED.add(provider)
    logger.warning(
        "Ingested %s from environment into the %s credential pool — this "
        "enables %s spend. Remove the key or run "
        "hermes auth remove %s <n> to suppress.",
        env_var,
        provider,
        "OpenRouter" if provider == "openrouter" else provider,
        provider,
    )


def _env_payload(*, env_var: str, token: str, base_url: str) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "auth_type": AUTH_TYPE_API_KEY,
        "access_token": token,
        "base_url": base_url,
        "label": env_var,
    }
    try:
        from hermes_cli.env_loader import get_secret_source
        source_label = get_secret_source(env_var)
    except Exception:
        source_label = None
    secret_source = str(source_label).strip() if source_label else None
    if secret_source:
        payload["secret_source"] = secret_source
    return payload


_ENV_SEED_PROFILE_BASE_URL = frozenset({"kimi-coding", "zai"})


def _env_key_var_candidates(env_vars: list[str], entries: list[PooledCredential]) -> list[str]:
    """*env_vars*, their numbered siblings, and the ``env:VAR`` names already persisted.

    ``VAR_2``, ``VAR_3``, ... are tried for every declared VAR until the first
    one that does not resolve, so a `.env` or secret-manager project can back a
    whole rotation pool with no config: setting ``NVIDIA_API_KEY_2`` is the
    whole opt-in (#76593).

    Env-backed rows are written to auth.json without their secret and
    re-hydrated on every load; a row whose VAR the registry does not
    declare would otherwise stay empty forever and be silently dropped
    from rotation by ``_available_entries``.
    """
    names = list(env_vars)
    for base in env_vars:
        n = 2
        while get_env_prefer_dotenv(f"{base}_{n}"):
            names.append(f"{base}_{n}")
            n += 1
    for entry in entries:
        if entry.source.startswith("env:"):
            env_name = entry.source.split(":", 1)[1].strip()
            if env_name and env_name not in names:
                names.append(env_name)
    return names


def _hydrate_config_entry_env_rows(seed: _Seeder) -> None:
    """Fill the stored ``env:VAR`` rows of a provider that only ``providers.<key>`` in config.yaml defines.

    Such a row outlives the plugin that once registered the provider. Without its key it is never selectable:
    a direct turn uses the entry's ``key_env`` instead, but a fallback walk read the empty row as a spent pool.
    Only the variable the entry itself names is read, and no row is added: with none stored, ``key_env`` serves.
    """
    stored = {entry.source for entry in seed.entries if entry.source.startswith("env:")}
    if not stored:
        return
    for _name, config_entry in _iter_custom_providers():
        if _normalize_custom_pool_name(str(config_entry.get("provider_key") or "")) != seed.provider:
            continue
        # A pool row is picked before the entry's own credential, so a filled one must not hide a key_cmd or api_key.
        if str(config_entry.get("key_cmd") or "").strip() or auth_mod.has_usable_secret(config_entry.get("api_key")):
            return
        env_var = str(config_entry.get("key_env") or config_entry.get("api_key_env") or "").strip()
        if f"env:{env_var}" in stored and (token := get_env_prefer_dotenv(env_var)):
            seed.upsert(f"env:{env_var}", _env_payload(
                env_var=env_var, token=token, base_url=_norm_url(config_entry.get("base_url"))))
        return


def _seed_from_env(provider: str, entries: list[PooledCredential]) -> tuple[bool, set[str]]:
    seed = _Seeder(provider, entries)
    # A profile that seeds its own rows may exchange the raw env token for a runtime one; the
    # generic loop would re-read the same env var and overwrite it with the RAW token.
    if _profile_seeds_pool(provider):
        return seed.result

    if provider == "openrouter":
        for env_var in _env_key_var_candidates(["OPENROUTER_API_KEY"], entries):
            token = get_env_prefer_dotenv(env_var)
            if token and seed.upsert(
                f"env:{env_var}",
                _env_payload(env_var=env_var, token=token, base_url=OPENROUTER_BASE_URL),
            ):
                _warn_env_ingestion_once(provider, env_var)
        return seed.result

    pconfig = PROVIDER_REGISTRY.get(provider)
    if not pconfig:
        _hydrate_config_entry_env_rows(seed)
        return seed.result
    if pconfig.auth_type != AUTH_TYPE_API_KEY:
        return seed.result

    env_url = ""
    if pconfig.base_url_env_var:
        env_url = get_env_prefer_dotenv(pconfig.base_url_env_var).rstrip("/")

    env_vars = list(pconfig.api_key_env_vars)
    if provider == "anthropic":
        env_vars = ["ANTHROPIC_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY"]
    env_vars = _env_key_var_candidates(env_vars, entries)

    for env_var in env_vars:
        token = get_env_prefer_dotenv(env_var)
        if not token:
            continue
        base_url = env_url or pconfig.inference_base_url
        if provider in _ENV_SEED_PROFILE_BASE_URL:
            base_url = resolve_provider_base_url(provider, token, pconfig.inference_base_url, env_url, bundled_only=True)
        seed.upsert(f"env:{env_var}", _env_payload(env_var=env_var, token=token, base_url=base_url))
    return seed.result


def _prune_stale_seeded_entries(
    entries: list[PooledCredential],
    active_sources: set[str],
    *,
    prune_env_sources: bool = True,
) -> bool:
    def _is_prunable(entry: PooledCredential) -> bool:
        # ``env:*`` entries are persisted references re-hydrated on every load.
        # A process that merely lacks the env var must NOT delete the on-disk
        # entry for every other process (#9331); prune only when explicitly
        # requested (an `hermes auth` command that confirmed the source is gone).
        if entry.source.startswith("env:"):
            return prune_env_sources
        # File-backed singletons and Hermes PKCE disappear when their backing file is gone.
        return is_borrowed_credential_source(entry.source, entry.provider) or entry.source == "hermes_pkce"

    retained = [
        entry
        for entry in entries
        if _is_manual_source(entry.source) or entry.source in active_sources or not _is_prunable(entry)
    ]
    if len(retained) == len(entries):
        return False
    entries[:] = retained
    return True


def _seed_custom_pool(pool_key: str, entries: list[PooledCredential]) -> tuple[bool, set[str]]:
    """Seed a custom endpoint pool from config; a placeholder api_key beside key_env/key_cmd is never seeded."""
    seed = _Seeder(pool_key, entries)

    cp_config = _get_custom_provider_config(pool_key)
    if cp_config:
        api_key = str(cp_config.get("api_key") or "").strip()
        name = str(cp_config.get("name") or "").strip()
        if api_key and (auth_mod.has_usable_secret(api_key) or not any(cp_config.get(k) for k in ("key_env", "api_key_env", "key_cmd"))):
            seed.upsert(f"config:{name}", {
                "auth_type": AUTH_TYPE_API_KEY,
                "access_token": api_key,
                "base_url": _norm_url(cp_config.get("base_url")),
                "label": name or f"config:{name}",
            })

    # Seed from model.api_key when model.provider=='custom' and model.base_url matches
    try:
        config = _load_config_safe()
        model_cfg = config.get("model") if config else None
        if isinstance(model_cfg, dict):
            model_provider = str(model_cfg.get("provider") or "").strip().lower()
            model_base_url = _norm_url(model_cfg.get("base_url"))
            model_api_key = next(
                (v.strip() for k in ("api_key", "api") for v in (model_cfg.get(k),) if isinstance(v, str) and v.strip()),
                "",
            )
            if model_provider == "custom" and model_base_url and model_api_key:
                # The pool may be keyed under the durable ``providers.<key>``
                # slug or legacy ``custom:<name>``; accept any candidate, or
                # seeding is skipped when the pool holds the other identity.
                # Check if this model's base_url matches our custom provider. See #100413.
                matched_keys = {
                    str(key).strip().lower() for key in custom_provider_pool_key_candidates(model_base_url)
                }
                if pool_key in matched_keys:
                    seed.upsert("model_config", {
                        "auth_type": AUTH_TYPE_API_KEY,
                        "access_token": model_api_key,
                        "base_url": model_base_url,
                        "label": "model_config",
                    })
    except Exception:
        pass

    return seed.result


def hydrate_pool_rows(provider: str, entries: list[PooledCredential], disk_ids: set[str]) -> tuple[bool, Optional[bool]]:
    """Prepare runtime rows in memory. Only load_pool heals grants or persists the changes."""
    if provider.startswith(CUSTOM_POOL_PREFIX):
        changed, sources = _seed_custom_pool(provider, entries)
        return changed | _prune_stale_seeded_entries(entries, sources), None

    changed, sources = _seed_from_singletons(provider, entries)
    env_changed, env_sources = _seed_from_env(provider, entries)
    changed |= env_changed
    owns_provider = _profile_owns_pool_provider(provider) if uses_single_use_refresh_grants(provider) and disk_ids else None
    # Root rows belong to the root's singleton files, invisible here. Only the
    # owner may prune those rows. Env references survive missing env vars (#9331).
    candidates = entries if owns_provider is not False else [e for e in entries if e.id not in disk_ids]
    changed |= _prune_stale_seeded_entries(candidates, sources | env_sources, prune_env_sources=False)
    if owns_provider is False:
        entries[:] = [e for e in entries if e.id in disk_ids] + candidates
    changed |= _normalize_pool_priorities(provider, entries)
    return changed, owns_provider


_POOLS_OFF: ContextVar[bool] = ContextVar("_POOLS_OFF", default=False)


@contextmanager
def without_pools():
    """Resolve a route from config and environment alone. Loading a pool can rewrite ``auth.json`` and picking from one
    can drop a dead login, so a caller that only asks where a route goes must do neither: here ``load_pool`` raises,
    which every resolver takes as "no pool"."""
    token = _POOLS_OFF.set(True)
    try:
        yield
    finally:
        _POOLS_OFF.reset(token)


def has_stored_login(provider: str) -> bool:
    """Whether the pool of ``provider`` holds a login that is in neither the environment nor the config. Read-only."""
    rows = [r for r in read_credential_pool(provider) if isinstance(r, dict)]
    entries = [PooledCredential.from_dict(provider, row) for row in rows]
    hydrate_pool_rows(provider, entries, {row["id"] for row in rows if row.get("id")})
    return any(not str(e.source).startswith(("env:", "config:", "model_config")) for e in entries)


def load_pool(provider: str) -> CredentialPool:
    if _POOLS_OFF.get():
        raise RuntimeError("credential pools are off here (without_pools)")
    provider = (provider or "").strip().lower()
    if provider == "openai-codex":
        # Codex pools are always loaded at their explicit auth-store owner
        # (agent/codex_owner): one authority per grant, never a singleton alias.
        from agent.codex_owner import load
        return load()
    if uses_single_use_refresh_grants(provider):
        # One-time heal for installs that forked this grant across profiles
        # before the clone-strip / root write-through existed (#100339).
        auth_mod.heal_forked_single_use_oauth_grants(provider)
    raw_entries = read_credential_pool(provider)
    disk_ids = {e.get("id") for e in raw_entries if isinstance(e, dict) and e.get("id")}
    changed = any(
        isinstance(payload, dict) and sanitize_borrowed_credential_payload(payload, provider) != payload
        for payload in raw_entries
    )
    entries = [PooledCredential.from_dict(provider, payload) for payload in raw_entries]
    reordered = _normalize_pool_priorities(provider, list(entries))  # the stored order itself needs fixing
    raw_needs_auth_normalization = any(
        isinstance(payload, dict)
        and _normalize_pool_auth_type(
            provider, payload.get("access_token"), payload.get("auth_type", AUTH_TYPE_API_KEY),
        ) != payload.get("auth_type", AUTH_TYPE_API_KEY)
        for payload in raw_entries
    )
    if raw_needs_auth_normalization:
        # A profile may be reading this provider from the global-root fallback.
        # Keep that fallback read-only: only the owning store may rewrite these
        # rows; loading the default/root profile heals global rows.
        active_pool = _load_auth_store().get("credential_pool")
        active_entries = active_pool.get(provider) if isinstance(active_pool, dict) else None
        changed |= bool(active_entries)

    stored_priority = {entry.id: entry.priority for entry in entries}
    seeded, owns_provider = hydrate_pool_rows(provider, entries, disk_ids)
    changed |= seeded
    if changed and reads_are_shared():
        # Fork: a key this picker listing read earlier looks like a rotation of a newer stored row, and writing that
        # clears the row's cooldown. Only what the files say now is written (t_84b088a6).
        with live_reads():
            return load_pool(provider)
    # A key variable first seen on this load can take a stored row's place (declared order): that order is
    # this load's to write, or the store's old priority for the moved row comes back and ties with the new one.
    reordered |= provider != "anthropic" and any(stored_priority.get(e.id, e.priority) != e.priority for e in entries)

    pool = CredentialPool(provider, entries)
    pool._persisted_token_pairs = auth_mod._token_pairs_by_id(raw_entries)
    pool._store_seen = seen_in_store(raw_entries) if _profile_owns_pool_provider(provider) else None  # rows it owns
    if changed:
        pool._persist_loaded(sorted(disk_ids - {entry.id for entry in entries}), reordered=reordered)
    # Remember the root's borrowed rows so a later ``add_entry`` in this
    # profile leaves them out of the profile's own store (#100339).
    # No disk rows -> nothing borrowed; the ``set()`` default already applies.
    if uses_single_use_refresh_grants(provider) and disk_ids:
        # Reuse the pre-persist ownership answer unless _persist() just rewrote
        # the store (it can give the profile its own rows); nothing else between
        # the two checks touches auth.json.
        if changed:
            owns_provider = _profile_owns_pool_provider(provider)
        if not owns_provider:
            pool._borrowed_root_ids = set(disk_ids)
    return pool
