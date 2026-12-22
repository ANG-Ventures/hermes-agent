"""Model metadata, context lengths, and token estimation utilities.

Pure utility functions with no AIAgent dependency. Used by ContextCompressor
and run_agent.py for pre-flight context checks.
"""

import contextlib
import hashlib
import ipaddress
import json
import logging
import math
import os
import re
import threading
import time
from pathlib import Path
from typing import AbstractSet, Any, Callable, Dict, List, Mapping, NamedTuple, Optional, Tuple
from urllib.parse import urlparse

import hermes_yaml as yaml

from agent import model_metadata_http

from utils import atomic_json_write, atomic_yaml_write, base_url_host_matches, base_url_hostname

from hermes_constants import OPENROUTER_MODELS_URL, openrouter_variant_base
from tools.async_delegation_store import redact_url  # base_url userinfo never reaches agent.log
from agent.message_metadata import PERSISTENCE_ONLY_MESSAGE_FIELDS, without_persistence_fields

logger = logging.getLogger(__name__)

# Snapshot for callers inspecting this constant; prefix routing queries the registry live.
#
# Built LAZILY on first read: ``providers.list_providers()`` imports every
# model-provider plugin, and plugins routinely import ``hermes_cli.models``
# (which imports this module) at their own import time.  Materialising this
# set during import ran plugin discovery inside a partially-initialised
# import chain, so those plugins raised ``ImportError: cannot import name
# ... from partially initialized module``.
try:
    from providers import list_providers as _list_providers
except Exception:
    def _list_providers():
        return []


class _LazyProviderPrefixes(AbstractSet):
    """Set of provider names+aliases, materialised on first read."""

    __slots__ = ("_resolved",)

    def __init__(self) -> None:
        self._resolved: frozenset[str] | None = None

    def _get(self) -> frozenset[str]:
        if self._resolved is None:
            try:
                from providers import discovery_in_progress
                if discovery_in_progress():
                    # Registry is half-populated (a plugin being imported by
                    # discovery is reading us). Serve what exists, cache
                    # nothing, so the first read after discovery is complete.
                    return frozenset()
            except Exception:
                pass
            try:
                self._resolved = frozenset(
                    value.lower()
                    for profile in _list_providers()
                    for value in (profile.name, *profile.aliases)
                )
            except Exception:
                return frozenset()
        return self._resolved

    def __contains__(self, item) -> bool:
        return item in self._get()

    def __iter__(self):
        return iter(self._get())

    def __len__(self) -> int:
        return len(self._get())

    def __repr__(self) -> str:
        return repr(self._get())


_PROVIDER_PREFIXES: AbstractSet[str] = _LazyProviderPrefixes()
_OLLAMA_TAG_PATTERN = re.compile(r"^(\d+\.?\d*b|latest|stable|q\d|fp?\d|instruct|chat|coder|vision|text)", re.IGNORECASE)
# Tailscale CGNAT (RFC 6598): `ipaddress.is_private` excludes it, yet Ollama
# reached over Tailscale must count as local (timeout auto-bumps).
_TAILSCALE_CGNAT = ipaddress.IPv4Network("100.64.0.0/10")


def _strip_provider_prefix(model: str) -> str:
    """Strip a registry-known provider prefix: ``"local:m"`` -> ``"m"``. Ollama ``model:tag``
    ids are preserved even when the model half is a provider name (``qwen:0.5b``)."""
    if ":" not in model or model.startswith("http"):
        return model
    prefix, suffix = model.split(":", 1)
    try:
        from providers import get_provider_profile
        is_provider = get_provider_profile(prefix.strip().lower()) is not None
    except Exception:
        is_provider = False
    if is_provider and not _OLLAMA_TAG_PATTERN.match(suffix.strip()):
        return suffix
    return model


_model_metadata_cache: Dict[str, Dict[str, Any]] = {}
_model_metadata_cache_time: float = 0
_MODEL_CACHE_TTL = 259200  # 3 days — model pricing/context rarely change; long cache keeps notional cost cheap & resilient to OpenRouter blips
# A failed OpenRouter catalog fetch is not retried for this long (monotonic ts; None = no recent failure).
_MODEL_FETCH_FAILURE_TTL = 60.0
_model_metadata_fetch_failed_at: Optional[float] = None
# In-memory memo keyed by (base_url, api-key fingerprint): per-key gateways return a per-key catalog, and
# in a multiplexed process two profiles may share a URL with different keys. The disk memo stays per URL.
_endpoint_model_metadata_cache: Dict[Tuple[str, str], Dict[str, Dict[str, Any]]] = {}
_endpoint_model_metadata_cache_time: Dict[Tuple[str, str], float] = {}
_ENDPOINT_MODEL_CACHE_TTL = 300
# Server-type verdicts (server_type, monotonic_ts): positive ones live an hour so a
# server swap on the same port is re-detected; None gets the short TTL so a
# transient failure recovers in minutes without re-running the waterfall each turn.
_ENDPOINT_PROBE_TTL_SECONDS = 3600.0
# A failed probe verdict (server_type is None — no known endpoint answered) is cached for a much shorter
# window: the in-memory entry exists only to keep one image-bearing turn from re-running the 5-request
# waterfall on every subsequent turn (#89863 — a keyed remote endpoint answered 401 to each leg and the None
# verdict was never cached, so every turn re-probed). Short TTL keeps a transient failure (server starting
# up, key being fixed) recoverable within minutes instead of pinning "undetected" for an hour.
_ENDPOINT_PROBE_FAILURE_TTL_SECONDS = 300.0
_endpoint_probe_path_cache: Dict[str, tuple] = {}
# Routable-but-dead endpoints (corp LAN off-VPN) blackhole TCP: once ANY probe paid
# a full connect timeout, later probes short-circuit for a while.
_ENDPOINT_BLACKHOLE_TTL_SECONDS = 30.0
_endpoint_blackhole_cache: Dict[str, float] = {}  # host:port -> monotonic ts


def _parse_base_url(base_url: str, scheme: str = "http"):
    """``urlparse`` of the normalized URL (``scheme`` prepended when absent); None when empty."""
    normalized = _normalize_base_url(base_url)
    if not normalized:
        return None
    return urlparse(normalized if "://" in normalized else f"{scheme}://{normalized}")


def _endpoint_host_key(base_url: str) -> Optional[str]:
    """``host:port`` key (None without a host) so every probe path for one server shares an entry."""
    try:
        parsed = _parse_base_url(base_url)
        if parsed is None or not parsed.hostname:
            return None
        return f"{parsed.hostname}:{parsed.port or (443 if parsed.scheme == 'https' else 80)}"
    except Exception:
        return None


def _note_endpoint_blackholed(base_url: str) -> None:
    """Record that a probe to ``base_url`` timed out during TCP connect."""
    key = _endpoint_host_key(base_url)
    if key is not None:
        _endpoint_blackhole_cache[key] = time.monotonic()
        logger.debug("Endpoint %s timed out connecting — skipping further probes for %.0fs", key, _ENDPOINT_BLACKHOLE_TTL_SECONDS)


def _endpoint_blackholed(base_url: str) -> bool:
    """True if a recent probe to ``base_url`` timed out during TCP connect (cache lookup only)."""
    if _ENDPOINT_BLACKHOLE_TTL_SECONDS <= 0:
        return False
    key = _endpoint_host_key(base_url)
    seen = _endpoint_blackhole_cache.get(key) if key is not None else None
    if seen is None:
        return False
    if (time.monotonic() - seen) >= _ENDPOINT_BLACKHOLE_TTL_SECONDS:
        del _endpoint_blackhole_cache[key]
        return False
    return True


def _note_if_connect_timeout(exc: BaseException, base_url: str) -> None:
    """Blackhole ``base_url`` when ``exc`` is a connect-phase timeout."""
    if _is_connect_timeout(exc):
        _note_endpoint_blackholed(base_url)


def _is_connect_timeout(exc: BaseException) -> bool:
    """Read timeouts prove the server accepted a connection, not a blackhole."""
    import httpx

    return isinstance(exc, httpx.ConnectTimeout)


# Disk L2 for local-endpoint probes so back-to-back CLI cold starts skip the waterfall.
# Only SUCCESSFUL probes persist (a down server must not pin a negative verdict).
_LOCAL_PROBE_DISK_TTL_SECONDS = 300.0


def _cache_file(name: str) -> Path:
    from hermes_constants import get_hermes_home
    return get_hermes_home() / "cache" / name


def _load_json_dict(path: Path) -> Dict[str, Any]:
    """JSON object at ``path``, or {} when missing/invalid."""
    try:
        with path.open("r", encoding="utf-8-sig") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _ttl_memo_get(path: Path, key: str, ttl: float, *, ts_key: str, value_key: str) -> Optional[Any]:
    """Fresh (< ``ttl`` seconds) ``value_key`` of the ``key`` entry in a TTL memo file, else None."""
    entry = _load_json_dict(path).get(key)
    if not isinstance(entry, dict):
        return None
    try:
        if (time.time() - float(entry[ts_key])) >= ttl:
            return None
        return entry[value_key]
    except Exception:
        return None


def _ttl_memo_put(path: Path, key: str, value: Any, ttl: float, *, ts_key: str, value_key: str, what: str, ts_first: bool = False) -> None:
    """Write ``key`` into a TTL memo file, dropping expired siblings. Best-effort."""
    try:
        now = time.time()
        data = {k: v for k, v in _load_json_dict(path).items() if isinstance(v, dict) and (now - float(v.get(ts_key, 0))) < ttl}
        data[key] = {ts_key: now, value_key: value} if ts_first else {value_key: value, ts_key: now}
        atomic_json_write(path, data, indent=0, separators=(",", ":"))
    except Exception as e:
        logger.debug("Failed to save %s: %s", what, e)


def _local_probe_disk_cache_path() -> Path:
    return _cache_file("local_endpoint_probes.json")


def _local_probe_disk_get(kind: str, key: str) -> Optional[Any]:
    """Return a fresh cached value for ``kind:key``, else None."""
    return _ttl_memo_get(_local_probe_disk_cache_path(), f"{kind}:{key}", _LOCAL_PROBE_DISK_TTL_SECONDS, ts_key="ts", value_key="value")


def _local_probe_disk_put(kind: str, key: str, value: Any) -> None:
    """Persist a successful probe result. Best-effort; prunes stale entries."""
    _ttl_memo_put(_local_probe_disk_cache_path(), f"{kind}:{key}", value, _LOCAL_PROBE_DISK_TTL_SECONDS, ts_key="ts", value_key="value", what="local probe disk cache")


def _get_model_metadata_cache_path() -> Path:
    """Path to the OpenRouter model metadata disk cache."""
    return _cache_file("openrouter_model_metadata.json")


def _model_metadata_disk_cache_age_seconds() -> Optional[float]:
    """Disk-cache age in seconds, or None if freshness is unknown."""
    try:
        age = time.time() - _get_model_metadata_cache_path().stat().st_mtime
        return age if age >= 0 else None
    except Exception:
        return None


def _load_model_metadata_disk_cache() -> Dict[str, Dict[str, Any]]:
    """Processed OpenRouter metadata cache from disk ({} on any failure)."""
    try:
        with _get_model_metadata_cache_path().open("r", encoding="utf-8-sig") as f:
            data = json.load(f)
        return {str(key): value for key, value in data.items() if isinstance(value, dict)} if isinstance(data, dict) else {}
    except Exception as e:
        logger.debug("Failed to load OpenRouter model metadata disk cache: %s", e)
        return {}


def _save_model_metadata_disk_cache(data: Dict[str, Dict[str, Any]]) -> None:
    try:
        atomic_json_write(_get_model_metadata_cache_path(), data, indent=0, separators=(",", ":"))
    except Exception as e:
        logger.debug("Failed to save OpenRouter model metadata disk cache: %s", e)


def _get_endpoint_metadata_cache_path() -> Path:
    """On-disk memo of remote ``/models`` probes (see ``_endpoint_disk_cache_get``)."""
    return _cache_file("endpoint_model_metadata.json")


def _endpoint_disk_cache_get(normalized: str) -> Optional[Dict[str, Dict[str, Any]]]:
    """Fresh cross-process memo of a remote ``/models`` probe (same TTL as in-memory): one-shot
    runs (``hermes -q``, cron) start cold and Nous bypasses the persistent context cache, so
    without this every launch paid the live probe. Local endpoints are never memoized."""
    models = _ttl_memo_get(_get_endpoint_metadata_cache_path(), normalized, _ENDPOINT_MODEL_CACHE_TTL, ts_key="at", value_key="models")
    return models if isinstance(models, dict) else None


def _endpoint_disk_cache_put(normalized: str, cache: Dict[str, Dict[str, Any]]) -> None:
    """Memoize a successful remote ``/models`` probe; expired siblings are dropped."""
    _ttl_memo_put(
        _get_endpoint_metadata_cache_path(), normalized, cache, _ENDPOINT_MODEL_CACHE_TTL,
        ts_key="at", value_key="models", what="endpoint model metadata disk cache", ts_first=True)


# Descending probe tiers for unknown models; tier[0] is also the default fallback.
CONTEXT_PROBE_TIERS = [256_000, 128_000, 64_000, 32_000, 16_000, 8_000]
DEFAULT_FALLBACK_CONTEXT = CONTEXT_PROBE_TIERS[0]
_FALLBACK_WARNED: set = set()  # the fallback is never cached, so dedupe its warning per (model, base_url)


def _warn_context_length_fallback(model: str, base_url: str) -> None:
    """Warn once per model+endpoint that detection failed and the hard default is used,
    so small-context models (8K, 32K) don't silently get 256K and fail at the API."""
    key = (model, base_url or "")
    if key not in _FALLBACK_WARNED:
        _FALLBACK_WARNED.add(key)
        logger.warning(
            "Could not determine context length for model %r (base_url=%s) — falling back to %s tokens. "
            "Set model.context_length in config.yaml to override.",
            model, base_url or "default", f"{DEFAULT_FALLBACK_CONTEXT:,}",
        )


# Sessions, model switches and cron jobs reject models below this (too little working memory).
MINIMUM_CONTEXT_LENGTH = 64_000

# Chars-per-token divisor for the /context /usage /compress composition
# estimate (compose_request_breakdown). The classic rule of thumb is ~4
# chars/token, but that is tuned for English prose; real Hermes requests are
# dominated by JSON/code-dense tool results which tokenize closer to ~3.5
# chars/token, so a flat /4 systematically UNDER-counts (empirically ~-8% at
# 170k context, ~-15% at 280k on tool-heavy turns). 3.5 tightened the live
# delta-vs-measured band to roughly +-5% across 170k-280k turns. Tunable via
# env HERMES_COMPOSITION_CHARS_PER_TOKEN without a code change; clamped to a
# sane 2.0-8.0 range so a typo can't make the estimate absurd. This only
# affects the displayed composition estimate -- never billing or the provider's
# real prompt_tokens (Measured occupancy). As of the divisor-unification work
# every char-based estimator (display, rough/compression, 413/stale-call) reads
# this same constant, so 3.5 is the single tunable knob across all of them.
def _composition_chars_per_token() -> float:
    raw = os.environ.get("HERMES_COMPOSITION_CHARS_PER_TOKEN", "").strip()
    if raw:
        try:
            val = float(raw)
            if 2.0 <= val <= 8.0:
                return val
        except (TypeError, ValueError):
            pass
    return 3.5


COMPOSITION_CHARS_PER_TOKEN = _composition_chars_per_token()


# Fixed-bucket char->token divisor. The shared 3.5 above is tuned for NON-FIXED
# content (history/tool-results/tool-args) which packs DENSER than 4 chars/token
# (see the under-count note above: /4 under-counts at 170k-280k history-heavy
# turns). The FIXED prefix -- system prompt + tool schemas + skills index -- is
# different content and was MEASURED to pack LOOSER. Pooled live measurement
# (n=60 claude-opus full-tool near-zero-history turns across two turns.db's) put
# the REAL fixed ratio at ~4.38 chars/tok (median 4.45); o200k/gpt-5.x measured
# ~4.09. So /3.5 over-counts the fixed prefix by ~20-25%. 4.5 is the chosen
# divisor (one global number for ALL gateways, by Ace 2026-06-15 -- consistency
# over per-host tuning). Post-deploy LIVE measurement of real fixed density
# (back-out context_used - non-fixed on post-reload full-tool rows) put
# Apollo/default at ~4.36 chars/tok and Aegis at ~4.83 (smaller SOUL + fewer
# tools tokenize denser); o200k/gpt-5.x ~4.09. 4.5 is the first single divisor
# that lands BOTH high-traffic gateways inside the [0.90,1.05] acceptance band:
# Apollo 4.5/4.36 = ~1.03 (3% under, safe), Aegis 4.5/4.83 = ~0.93 (7% over,
# safe). 4.2 left Aegis at ~0.87 (just under band); 4.5 fixes that without
# tipping Apollo into a dangerous under-count. Applied to ALL families by fiat
# (the fixed bytes are identical across models, only tokenizer density varies,
# and it clustered 4.09-4.83); override via
# HERMES_COMPOSITION_CHARS_PER_TOKEN_FIXED if a family proves materially
# different. Same 2.0-8.0 clamp; display-only, never billing. Two divisors on
# purpose: accurate-but-slightly-conservative on the stable fixed prefix, more
# conservative on the volatile non-fixed tail so the context-pressure warning
# fires early rather than late.
def _composition_chars_per_token_fixed() -> float:
    raw = os.environ.get("HERMES_COMPOSITION_CHARS_PER_TOKEN_FIXED", "").strip()
    if raw:
        try:
            val = float(raw)
            if 2.0 <= val <= 8.0:
                return val
        except (TypeError, ValueError):
            pass
    return 4.5


COMPOSITION_CHARS_PER_TOKEN_FIXED = _composition_chars_per_token_fixed()


# Per-message wire-framing overhead, in tokens. Every chat message carries
# structural scaffolding the char-based estimators don't see: role tokens,
# message delimiters, and (for tool turns) tool-call id wrappers. The content
# char-count misses all of it, which is a large part of why the displayed
# Estimated request size runs under the provider's Measured occupancy on
# many-message sessions. A flat per-message constant absorbs most of that gap
# without tokenizing. ~4 tok/message is a conservative empirical fit across
# Anthropic + OpenAI-wire requests. Tunable via env (clamped 0-20; 0 disables).
# Display-only: never affects billing, Measured occupancy, or compression.
def _per_message_framing_tokens() -> int:
    raw = os.environ.get("HERMES_PER_MESSAGE_FRAMING_TOKENS", "").strip()
    if raw:
        try:
            val = int(raw)
            if 0 <= val <= 20:
                return val
        except (TypeError, ValueError):
            pass
    return 4


PER_MESSAGE_FRAMING_TOKENS = _per_message_framing_tokens()

# In-process (model, base_url) -> (result, monotonic_ts) memo for local probes: one
# startup resolves the same model several times (banner, /model, compressor). Never persisted.
_LOCAL_CTX_PROBE_TTL_SECONDS = 30.0
# A failed or empty probe is held this long per key (see _memo_local_probe), then probed again.
_LOCAL_CTX_PROBE_FAILURE_HOLD_SECONDS = 60.0
_LOCAL_CTX_PROBE_CACHE: Dict[tuple, tuple] = {}
# In-process (model, region) -> monotonic_ts memo of a FAILED Bedrock context probe. That probe pads
# prompts of 1.3M/2.2M tokens and attempts up to two converse calls (agent/bedrock_adapter.py
# _BEDROCK_PROBE_TIERS; the second tier is sent only when the first yields no parseable limit, i.e. on
# the failure path), and its failures are deliberately never persisted, so without a negative memo a
# model whose probe keeps failing (un-enabled model, opaque InternalServerException, unparseable length
# error) would re-send them on every resolution. Negative only, in memory only, and bounded — same
# reasoning as _ENDPOINT_PROBE_FAILURE_TTL_SECONDS: a failure is usually transient (expired SSO
# session, offline box), so it must expire rather than stick.
_BEDROCK_PROBE_FAILURE_TTL_SECONDS = 300.0
_BEDROCK_PROBE_FAILURE_CACHE: Dict[tuple, float] = {}
# Anthropic — bare ids only (prefixed ids resolve via OpenRouter/models.dev
# and would collide: "anthropic/claude-sonnet-4" ⊂ "anthropic/claude-sonnet-4.6").
# Generation-5 ids are listed explicitly (fable-5-2, fable-5-1, opus-5-6, opus-5-5, sonnet-5-6, sonnet-5-5, haiku-5-5, mythos-5) so the
# longest-key-first lookup resolves the exact id and never falls to the 200K catch-all.
# An IMMUTABLE ((id, window), ...) tuple, not dict rows: it is the FALLBACK hermes-home's
# scripts/anthropic-limits-render.py --check certifies against config/anthropic-limits.json, and a tuple
# cannot be changed after this line (hermes-home#7860, Prism f-ce7cb29c7df69f55 / f-bbf4d7c761341baa).
ANTHROPIC_CONTEXT_FALLBACK: Tuple[Tuple[str, int], ...] = (
    ("claude-fable-5-2", 1000000),
    ("claude-fable-5-1", 1000000),
    ("claude-fable-5", 1000000),
    ("claude-fable", 1000000),
    ("claude-mythos-5", 1000000),
    ("claude-opus-5-6", 1000000),  # models.dev anthropic limit.context, 2026-12-21
    ("claude-opus-5-5", 1000000),
    ("claude-opus-5", 1000000),
    ("claude-sonnet-5-6", 1000000),  # models.dev anthropic limit.context, 2026-12-21
    ("claude-sonnet-5-5", 1000000),
    ("claude-sonnet-5", 1000000),
    ("claude-haiku-5-5", 1000000),  # 1M; haiku-4-5 stays on the 200K "claude" catch-all
    ("claude-opus-4-8", 1000000),
    ("claude-opus-4.8", 1000000),
    ("claude-opus-4-7", 1000000),
    ("claude-opus-4.7", 1000000),
    ("claude-opus-4-6", 1000000),
    ("claude-sonnet-4-6", 1000000),
    ("claude-opus-4.6", 1000000),
    ("claude-sonnet-4.6", 1000000),
    ("claude", 200000),  # catch-all for older Claude models
)
# Family-pattern fallbacks, used only when provider-aware sources all miss.
# Lookups are longest-key-first substring matches, so dict order is cosmetic
# and a specific key must be STRICTLY longer than its catch-all.
DEFAULT_CONTEXT_LENGTHS = {
    **dict(ANTHROPIC_CONTEXT_FALLBACK),
    # OpenAI — direct-API windows (Codex OAuth caps gpt-5.4+/5.5/5.6 at 272K, resolved by
    # its own branch). 5.4-nano/-mini are 400k, not 1.05M; gpt-5.3-codex-spark is
    # Codex-OAuth-only and listed so "gpt-5" (400k) doesn't win.
    "gpt-6-astra": 1050000,  # also matches -pro (verified live on OpenRouter)
    "gpt-6.1-sol": 1050000,  # -pro too (OpenAI model page + OpenRouter live 2026-09-29)
    # models.dev limit.context 1,050,000 (input 922,000 / output 128,000), read 2026-11-17.
    "gpt-6.2-sol": 1050000, "gpt-6.2-astra": 1050000,
    "gpt-6.3-astra": 1050000,  # models.dev limit.context 1,050,000 (input 922,000 / output 128,000), 2026-12-11
    "gpt-6.1-terra": 1050000,  # -pro too (models.dev limit.context 1,050,000; OpenRouter lists -pro, 2026-11-06)
    "gpt-6-sol": 1050000, "gpt-6-luna": 1050000,  # -pro too (OpenRouter live 2026-09-22)
    "gpt-5.6-luna": 1050000, "gpt-5.6-terra": 1050000, "gpt-5.6-sol": 1050000, "gpt-5.5": 1050000,
    "gpt-5.4-nano": 400000, "gpt-5.4-mini": 400000, "gpt-5.4": 1050000,
    "gpt-5.3-codex-spark": 128000, "gpt-5.1-chat": 128000, "gpt-5": 400000,
    "gpt-4.1": 1047576, "gpt-4": 128000,
    # Google / Gemma ("gemma4" is Ollama-style naming, e.g. gemma4:31b-cloud)
    # Gemini 4 Argon (announced 2026-09-30): "1 million token limit" (and a 1M output limit, not
    # encoded here) per blog.google. Explicit row so it does not inherit the 1,048,576 "gemini"
    # catch-all; the substring match also covers the gemini-bridge ids gemini-4-argon-{low,medium,high}.
    "gemini-4-argon": 1_000_000,
    "gemini": 1048576,
    "gemma-4": 256000, "gemma4": 256000, "gemma-4-31b": 256000, "gemma-3": 131072, "gemma": 8192,
    # DeepSeek — V4 family is 1M; deepseek-chat/-reasoner alias v4-flash modes. ``deepseek-flash``
    # (version-less canonical id, 2026-09 Flash refresh) needs a discrete entry or the
    # longest-key-first scan falls through to the 128K ``deepseek`` catch-all below.
    # https://api-docs.deepseek.com/zh-cn/quick_start/pricing
    "deepseek-v4-pro": 1_000_000, "deepseek-v4.1-flash": 1_000_000, "deepseek-v4-flash": 1_000_000, "deepseek-chat": 1_000_000,
    "deepseek-reasoner": 1_000_000, "deepseek-flash": 1_000_000, "deepseek": 128000,
    # Meta; Muse Spark family (1.1/1.2/1.3, -contributor(-free), meta/ prefixed) is 1M per OpenRouter,
    # models.dev and api.commandcode.ai /models — keep the "muse-spark" prefix (bare "muse" would match
    # muse-image/muse-voice). Thinking Machines inkling (covers inkling-small and :free/:batch variants)
    "llama": 131072, "muse-spark-1.3": 1_048_576, "muse-spark": 1_048_576, "inkling": 1_048_576,
    # Qwen — https://help.aliyun.com/zh/model-studio/developer-reference/ (3.8-max/flash
    # 1M verified on OpenRouter & Nous portal 2026-08; qwen3-max = 256K Coding Plan snapshot)
    "qwen3.8-max": 1_000_000, "qwen3.8-flash": 1_000_000, "qwen3.6-plus": 1048576, "qwen3.7-plus": 1048576,
    "qwen3-coder-plus": 1000000, "qwen3-coder": 262144, "qwen3-max": 262144, "qwen": 131072,
    # MiniMax — M3 is 1M; M2.x is 204,800. https://platform.minimax.io/docs/api-reference/text-chat-openai
    "minimax-m3": 1000000, "minimax": 204800,
    # GLM — Nous + OpenRouter /v1/models (2026-09-09): 5.3 / 5.3-flash 1,310,720 (:batch/:US 1,048,576);
    # 5.3-flashx 1,048,576 (2026-09-20; its own key, else the shorter 5.3-flash entry wins by substring);
    # 5.2 1,048,576; 5 / 5.1 / 4.7 / 4.6 204,800; *-turbo / 4.7-flash 202,752 (the catch-all).
    # The OpenRouter :free variant is capped; the longer key wins.
    "glm-5.3": 1_310_720, "glm-5.3-flash": 1_310_720, "glm-5.3:batch": 1_048_576, "glm-5.3:us": 1_048_576,
    "glm-5.3-flash:batch": 1_048_576, "glm-5.3-flash:us": 1_048_576, "glm-5.3-flashx": 1_048_576,
    "glm-5.2": 1_048_576, "glm-5.2:free": 256_000,
    "glm-5.1": 204_800, "glm-5-turbo": 202752, "glm-5v-turbo": 202752, "glm-5": 204_800,
    "glm-4.7-flash": 202752, "glm-4.7": 204_800, "glm-4.6v": 131072, "glm-4.6": 204_800, "glm": 202752,
    # xAI — /v1/models returns no context_length, so these prevent probe-down on api.x.ai
    # custom providers (docs.x.ai). grok-composer(-2.5-fast, Grok Build CLI) is OAuth-only:
    # 200k usable (the /v1/responses ~262144 input+output budget is a separate limit).
    # grok-build-latest aliases grok-4.5; grok-4-fast / grok-4.20 also match their
    # -(non-)reasoning and -multi-agent variants; "grok" is the catch-all.
    "grok-composer": 200000, "grok-build-latest": 500000, "grok-build": 256000, "grok-code-fast": 256000,
    "grok-2-vision": 8192, "grok-4-fast": 2000000, "grok-4.20": 2000000,
    # grok-4.6/4.7: 500K ground-truthed against the live API (a 600,207-token prompt returns
    # "maximum prompt length is 500000"); without their own keys they fall to the "grok-4"
    # catch-all and silently resolve at 256,000 — a half-size window that compacts 2x too early.
    "grok-4.7": 500000, "grok-4.6": 500000, "grok-4.5": 500000, "grok-4.3": 1000000, "grok-4": 256000,
    "grok-3": 131072, "grok-2": 131072, "grok": 131072,
    # Kimi — K3 is 1 Mi (matches the endpoint-scoped override); older Kimi 256K.
    "kimi-k3": 1_048_576, "kimi": 262144,
    # Upstage Solar — /v1/models returns no context_length. Later generations and new lineups
    # default to 512K (Upstage /v1/solar/models max_model_len, 2026-09).
    "solar-open2": 262144, "solar-pro3": 131072, "solar-pro2": 65536, "solar-mini": 32768, "solar-": 524288,
    # Tencent Hunyuan (262144 = 256 × 1024, aligned with OpenRouter live metadata)
    "hy4-preview": 1_048_576, "hy3-preview": 262144, "hy3": 262144,
    # "Ox Alpha" stealth model (OpenCode Zen / OpenRouter slugs); "Union Alpha" stealth model
    # (OpenRouter ``stealth/union-alpha``, 262144 per /api/v1/models); NVIDIA Nemotron (128K
    # except 3.5 Lightning); Poolside Laguna 2.1 (:free / -free slugs); Arcee; OpenRouter.
    "x-preview-f": 1_048_576, "ox-alpha": 1_048_576, "union-alpha": 262144,
    "nemotron-3.5-lightning": 1_000_000, "nemotron": 131072,
    "laguna-s-2.1": 262144, "laguna-xs-2.1": 262144, "trinity": 262144, "elephant": 262144,
    # Hugging Face Inference Providers — model IDs use org/name format
    "Qwen/Qwen3.5-397B-A17B": 131072, "Qwen/Qwen3.5-35B-A3B": 131072, "deepseek-ai/DeepSeek-V3.2": 65536,
    "moonshotai/Kimi-K2.5": 262144, "moonshotai/Kimi-K2.6": 262144, "moonshotai/Kimi-K2-Thinking": 262144,
    "MiniMaxAI/MiniMax-M2.5": 204800, "XiaomiMiMo/MiMo-V2-Flash": 262144,
    "mimo-v2.6-pro-ultraspeed": 1048576, "mimo-v2.6-pro": 1048576, "mimo-v2.6-flash": 1048576,
    "mimo-v2-pro": 1048576, "mimo-v2.5-pro": 1048576, "mimo-v2.5": 1048576, "mimo-v2-omni": 262144, "mimo-v2-flash": 262144,
    "zai-org/GLM-5": 202752,
}
# xAI Grok models that ACCEPT `reasoning.effort` (verified live against
# /v1/responses). Unlisted Grok models still reason natively but 400 on the
# parameter, so callers must send no `reasoning` key rather than a default `medium`.
# grok-4.5/4.6 accept low/medium/high (default high) but REJECT "none", unlike grok-4.3.
_GROK_EFFORT_CAPABLE_PREFIXES = ("grok-3-mini", "grok-4.20-multi-agent", "grok-4.3", "grok-4.5", "grok-4.6")


def grok_supports_reasoning_effort(model: str) -> bool:
    """Allowlist check (aggregator prefixes like ``x-ai/`` stripped); unknown Grok models get no effort dial."""
    name = (model or "").strip().lower().rsplit("/", 1)[-1]
    return bool(name) and any(name.startswith(prefix) for prefix in _GROK_EFFORT_CAPABLE_PREFIXES)


# OpenAI chat-era families served on api.openai.com that 400 on ANY ``reasoning`` field
# ("Unsupported parameter: 'reasoning.effort' is not supported with this model"): gpt-3.5,
# gpt-4 / gpt-4-turbo / gpt-4o / gpt-4.1 / gpt-4.5 and the chatgpt-* snapshots. A denylist so
# an unknown future OpenAI model keeps its effort dial (fail-open); ``ft:`` fine-tune ids are
# ``ft:<base>:<org>::<id>`` and inherit the base model's contract.
_OPENAI_NON_REASONING_RE = re.compile(r"^(?:ft:)?(?:gpt-3\.5|gpt-4(?![0-9])|chatgpt-)")


def openai_model_rejects_reasoning(model: str) -> bool:
    """True for an OpenAI model id (aggregator ``openai/`` prefix stripped) that rejects the
    Responses ``reasoning`` parameter outright, so callers send no ``reasoning`` key at all."""
    name = (model or "").strip().lower().rsplit("/", 1)[-1]
    return bool(_OPENAI_NON_REASONING_RE.match(name))


def is_grok_46_family(model: str) -> bool:
    """Whether *model* is a Grok 4.6 family identifier."""
    name = (model or "").strip().lower().replace("_", "-").rsplit("/", 1)[-1]
    return name == "grok-4.6" or name.startswith("grok-4.6-")


# Claude models that accept ``speed: "fast"`` (https://platform.claude.com/docs/en/build-with-claude/fast-mode).
# Exact ids, not a family prefix: Opus 4.7 answers the parameter with an error, Opus 4.6 silently
# runs and bills at standard speed, and a future Opus is unsupported until the docs list it.
_ANTHROPIC_FAST_MODE_MODELS = frozenset({"claude-opus-4-8", "claude-opus-5", "claude-opus-5-5"})


def is_anthropic_fast_mode_model(model: Optional[str]) -> bool:
    """Whether *model* accepts Anthropic fast mode. Accepts vendor-prefixed, dotted, variant and
    dated spellings (``anthropic/claude-opus-5.5``, ``claude-opus-4-8-20260601``). Dedicated
    ``...-fast`` ids select fast inference through the model field and are not in the list."""
    name = str(model or "").strip().lower().split(":", 1)[0].rsplit("/", 1)[-1]
    name = re.sub(r"(\d)\.(\d)", r"\1-\2", name)
    return re.sub(r"-\d{8}$", "", name) in _ANTHROPIC_FAST_MODE_MODELS


_CONTEXT_LENGTH_KEYS = (
    "context_length", "context_window", "context_size", "max_context_length", "max_position_embeddings",
    "max_model_len", "max_input_tokens", "max_sequence_length", "max_seq_len", "n_ctx_train", "n_ctx", "ctx_size",
)
_MAX_COMPLETION_KEYS = ("max_completion_tokens", "max_output_tokens", "max_tokens")
_LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1", "0.0.0.0")
# Docker / Podman / Lima DNS names that resolve to the host machine
_CONTAINER_LOCAL_SUFFIXES = (".docker.internal", ".containers.internal", ".lima.internal")


def _normalize_base_url(base_url: str) -> str:
    return (base_url or "").strip().rstrip("/")


def _auth_headers(api_key: object = "") -> Dict[str, str]:
    from agent.command_token_source import materialize_probe_api_key
    token = materialize_probe_api_key(api_key)
    return {"Authorization": f"Bearer {token}"} if token else {}


def _is_custom_endpoint(base_url: str) -> bool:
    normalized = _normalize_base_url(base_url)
    return bool(normalized) and not base_url_host_matches(normalized, "openrouter.ai")


# Host substring -> provider. ".githubcopilot.com" covers api.enterprise./api.business.
# hosts; models.inference.ai.azure.com (GitHub Models free tier, ~8K per-request cap)
# is mapped so a targeted hint fires instead of the custom-endpoint path.
_URL_TO_PROVIDER: Dict[str, str] = {
    "api.openai.com": "openai", "chatgpt.com": "openai", "api.anthropic.com": "anthropic",
    "api.z.ai": "zai", "open.bigmodel.cn": "zai",
    "api.moonshot.ai": "kimi-coding", "api.moonshot.cn": "kimi-coding-cn", "api.kimi.com": "kimi-coding",
    "api.stepfun.ai": "stepfun", "api.stepfun.com": "stepfun", "api.arcee.ai": "arcee", "api.minimax": "minimax",
    "dashscope.aliyuncs.com": "alibaba", "dashscope-intl.aliyuncs.com": "alibaba", "portal.qwen.ai": "qwen-oauth",
    "openrouter.ai": "openrouter", "generativelanguage.googleapis.com": "gemini",
    "inference-api.nousresearch.com": "nous", "api.deepseek.com": "deepseek",
    "api.githubcopilot.com": "copilot", ".githubcopilot.com": "copilot", "models.github.ai": "copilot",
    "models.inference.ai.azure.com": "copilot",
    "api.fireworks.ai": "fireworks", "opencode.ai": "opencode-go", "api.x.ai": "xai",
    "integrate.api.nvidia.com": "nvidia", "api.xiaomimimo.com": "xiaomi", "xiaomimimo.com": "xiaomi",
    "api.gmi-serving.com": "gmi", "api.novita.ai": "novita",
    "tokenhub.tencentmaas.com": "tencent-tokenhub", "api.lkeap.cloud.tencent.com": "tencent-tokenplan",
    "ollama.com": "ollama-cloud",
}

# Auto-extend with provider-profile hostnames not already mapped.
#
# LAZY (first read), for the same reason as _PROVIDER_PREFIXES above: calling
# _list_providers() at import time imports every model-provider plugin while
# this module (and whatever imported it) is still partially initialised.
_url_map_extended = False


def _extend_url_map_from_plugins() -> None:
    global _url_map_extended
    if _url_map_extended:
        return
    try:
        from providers import discovery_in_progress
        if discovery_in_progress():
            # Registry half-populated; serve the current map without latching.
            return
    except Exception:
        pass
    _url_map_extended = True
    try:
        for _pp in _list_providers():
            _host = _pp.get_hostname()
            if _host and not dict.__contains__(_URL_TO_PROVIDER, _host):
                dict.__setitem__(_URL_TO_PROVIDER, _host, _pp.name)
    except Exception:
        pass


class _LazyUrlToProvider(dict):
    """``dict`` whose first read folds in plugin-derived hostnames."""

    __slots__ = ()

    def __iter__(self):
        _extend_url_map_from_plugins()
        return dict.__iter__(self)

    def __len__(self):
        _extend_url_map_from_plugins()
        return dict.__len__(self)

    def __getitem__(self, key):
        _extend_url_map_from_plugins()
        return dict.__getitem__(self, key)

    def __contains__(self, key):
        _extend_url_map_from_plugins()
        return dict.__contains__(self, key)

    def __repr__(self):
        _extend_url_map_from_plugins()
        return dict.__repr__(self)

    def get(self, key, default=None):
        _extend_url_map_from_plugins()
        return dict.get(self, key, default)

    def keys(self):
        _extend_url_map_from_plugins()
        return dict.keys(self)

    def values(self):
        _extend_url_map_from_plugins()
        return dict.values(self)

    def items(self):
        _extend_url_map_from_plugins()
        return dict.items(self)

    def copy(self):
        _extend_url_map_from_plugins()
        return dict(dict.items(self))


_URL_TO_PROVIDER = _LazyUrlToProvider(_URL_TO_PROVIDER)


def _infer_provider_from_url(base_url: str) -> Optional[str]:
    """models.dev provider name for a base URL (custom endpoints need no explicit provider)."""
    parsed = _parse_base_url(base_url, "https")
    if parsed is None:
        return None
    host = parsed.netloc.lower() or parsed.path.lower()
    for url_part, provider in _URL_TO_PROVIDER.items():
        if url_part in host:
            return provider
    return None


def _strip_openrouter_routing_variant(
    model: str, base_url: str = "", provider: str = ""
) -> str:
    """Strip an OpenRouter routing-variant suffix for catalog lookup.

    ``:nitro`` / ``:floor`` / ``:exacto`` / ``:online`` are request-time
    routing modifiers, NOT catalog entries — OpenRouter's ``/models`` lists
    only the base id, and a variant shares the base model's context window.
    Without this, every lookup below misses and the resolver falls through to
    a generic family default (``x-ai/grok-4.6:nitro`` → the 131K ``grok``
    catch-all instead of its real 2M window).

    Only the id used for LOOKUP is rewritten. The suffixed id the caller holds
    stays on the wire, so the routing opt-in is preserved — the same rule
    :func:`hermes_cli.models.validate_requested_model` applies. Sharing the
    base's cache key is intentional: the window is identical, so a variant and
    its base must never disagree.

    Narrow by design: only applied when the request actually routes through
    OpenRouter, so a local ``model:tag`` that happens to end in one of these
    words is untouched.
    """
    if not model:
        return model
    is_openrouter = (provider or "").strip().lower() == "openrouter" or (
        bool(base_url) and _infer_provider_from_url(base_url) == "openrouter"
    )
    if not is_openrouter:
        return model
    base = openrouter_variant_base(model)
    if base is None:
        return model
    logger.debug(
        "Resolving context length for OpenRouter routing variant %r via base id %r",
        model, base,
    )
    return base


def _is_known_provider_base_url(base_url: str) -> bool:
    return _infer_provider_from_url(base_url) is not None


def _lmstudio_server_root(base_url: str) -> str:
    """LM Studio server root for native ``/api/v1`` endpoints."""
    root = _normalize_base_url(base_url)
    for suffix in ("/api/v1", "/api", "/v1"):
        if root.endswith(suffix):
            return root[: -len(suffix)].rstrip("/")
    return root


def _server_root(base_url: str) -> str:
    """Probe root for a local server: IPv4-resolved, ``/v1`` suffix stripped."""
    server_url = _localhost_to_ipv4(base_url.rstrip("/"))
    return server_url[:-3] if server_url.endswith("/v1") else server_url


# Families whose generation digit is part of the name (``solar-mini`` vs ``solar-mini4``): their keys
# match only on an id boundary, after folding aggregator slugs (``solar-pro-3``) into the native form.
_BOUNDARY_MATCHED_KEY_PREFIXES = ("solar-",)
_HYPHENATED_GENERATION_RE = re.compile(
    rf"((?:{'|'.join(map(re.escape, _BOUNDARY_MATCHED_KEY_PREFIXES))})[a-z]+)-(\d{{1,2}})(?=[-:.@]|$)")


def _catalog_key_matches(key: str, model_lower: str) -> bool:
    """Substring match with version separators normalised on both sides, so a relay slug like
    ``z-ai-glm-5-3`` still hits the ``glm-5.3`` entry instead of the ``glm`` catch-all (#97398).
    Boundary-matched families: a key must be followed by ``-:.@`` or the end, and a key ending in
    ``-`` is the family default for bare names (``org/`` allowed) continuing with a lineup letter."""
    if key.startswith(_BOUNDARY_MATCHED_KEY_PREFIXES):
        model_lower = _HYPHENATED_GENERATION_RE.sub(r"\1\2", model_lower)
        if key.endswith("-"):
            return re.match(re.escape(key) + "[a-z]", model_lower.rsplit("/", 1)[-1]) is not None
        return re.search(re.escape(key) + r"(?:[-:.@]|$)", model_lower) is not None
    return key in model_lower or _normalize_model_version(key) in _normalize_model_version(model_lower)


# Anthropic rows of DEFAULT_CONTEXT_LENGTHS (seeded from ANTHROPIC_CONTEXT_FALLBACK) follow the fleet catalog <fleet root>/config/anthropic-limits.json
# (models[*].context_window + aliases; agent/anthropic_limits.py). The literal rows are the FALLBACK when the
# catalog is unreadable; hermes-home's `anthropic-limits-render.py --check` keeps the tuple equal to it. The overlay
# is applied in place on the first lookup and again whenever the catalog's mtime changes.
_ANTHROPIC_LITERAL_ROWS: Dict[str, int] = dict(ANTHROPIC_CONTEXT_FALLBACK)
_anthropic_rows_lock = threading.Lock()
_anthropic_rows_applied: Dict[str, Any] = {"catalog": None}


def _sync_anthropic_context_rows() -> None:
    """Overlay the catalog's Anthropic windows onto DEFAULT_CONTEXT_LENGTHS; restore the literals without one."""
    try:
        from agent import anthropic_limits
        cat = anthropic_limits.load_catalog()
    except Exception:
        return
    if cat is _anthropic_rows_applied["catalog"]:
        return
    with _anthropic_rows_lock:
        if cat is _anthropic_rows_applied["catalog"]:
            return
        try:
            rows = (anthropic_limits.context_rows(cat) if cat is not None else None) or {}
        except Exception:
            rows = {}
        for k in [k for k in DEFAULT_CONTEXT_LENGTHS
                  if k.startswith("claude") and k not in _ANTHROPIC_LITERAL_ROWS and k not in rows]:
            del DEFAULT_CONTEXT_LENGTHS[k]
        DEFAULT_CONTEXT_LENGTHS.update({**_ANTHROPIC_LITERAL_ROWS, **rows})
        _anthropic_rows_applied["catalog"] = cat


def _longest_key_match(table: Dict[str, int], model_lower: str) -> Optional[Tuple[str, int]]:
    """First ``(key, value)`` whose key is a substring of ``model_lower``, longest key first so
    specific entries (``gpt-5.4-mini``) beat their family catch-all (``gpt-5``); ties keep table order."""
    if table is DEFAULT_CONTEXT_LENGTHS:
        _sync_anthropic_context_rows()
    for key, value in sorted(table.items(), key=lambda x: len(x[0]), reverse=True):
        if _catalog_key_matches(key, model_lower):
            return key, value
    return None


def _ollama_show_context(data: Dict[str, Any], *, gguf_first: bool, minimum: Optional[int] = None) -> Optional[int]:
    """Context length from an Ollama ``/api/show`` payload. ``parameters.num_ctx`` is the RUNTIME
    window (Modelfile override), ``model_info.*.context_length`` the GGUF training max. Local users
    control num_ctx (prefer it); hosted operators may cap it arbitrarily (``gguf_first``)."""
    def _num_ctx():
        for line in data.get("parameters", "").split("\n"):
            parts = line.strip().split()
            if "num_ctx" in line and len(parts) >= 2:
                try:
                    yield int(parts[-1])
                except ValueError:
                    continue
    def _gguf():
        for key, value in data.get("model_info", {}).items():
            if "context_length" in key and isinstance(value, (int, float)):
                yield int(value)
    for reader in ((_gguf, _num_ctx) if gguf_first else (_num_ctx, _gguf)):
        for ctx in reader():
            if minimum is None or ctx >= minimum:
                return ctx
    return None


# (host, canonical paths, model ids, context) — see _endpoint_scoped_context_length.
_ENDPOINT_SCOPED_CONTEXT = (
    ("api.kimi.com", {"/coding", "/coding/v1"}, {"k3", "kimi-k3", "kimi-k3-cot"}, 1_048_576),
    # Membership id (kimi-oauth); /coding/v1/models reports 262,144.
    ("api.kimi.com", {"/coding", "/coding/v1"}, {"k3-256k"}, 262_144),
    ("integrate.api.nvidia.com", {"/v1"}, {"deepseek-ai/deepseek-v4-pro"}, 262_144),
)


def _endpoint_scoped_context_length(model: str, base_url: str) -> Optional[int]:
    """Context confirmed for one provider endpoint only (see _ENDPOINT_SCOPED_CONTEXT): Kimi Coding
    serves K3 at 1 Mi only on the canonical ``api.kimi.com/coding`` host (legacy Moonshot keys do
    not); NVIDIA NIM serves deepseek-v4-pro at 262,144 while DeepSeek's native endpoint is 1M."""
    try:
        parsed = urlparse(_normalize_base_url(base_url))
        port = parsed.port
    except ValueError:
        return None
    # Only canonical https://host[:443]/path with no credentials/query/fragment.
    if parsed.scheme.lower() != "https" or port not in (None, 443) or parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment:
        return None
    host, path, model_key = (parsed.hostname or "").lower(), parsed.path.rstrip("/"), model.strip().lower()
    return next((ctx for scoped_host, paths, models, ctx in _ENDPOINT_SCOPED_CONTEXT if host == scoped_host and path in paths and model_key in models), None)


def _skip_persistent_context_cache(base_url: str, provider: str) -> bool:
    """Providers whose disk context cache must not short-circuit probing: LM Studio (loaded
    context is transient), Codex OAuth (entitlement-specific window; a persisted fallback would suppress revalidation)."""
    return (provider or "").strip().lower() in {"lmstudio", "openai-codex"}


def _is_codex_route(provider: str, base_url: str, custom_providers: list | None) -> bool:
    """True when the request travels the Codex Responses wire regardless of host: the native
    ``openai-codex`` provider (also behind a ``HERMES_CODEX_BASE_URL`` / ``model.base_url`` proxy)
    or a custom entry declaring ``api_mode: codex_responses``. The transport, not the hostname,
    decides which window the model actually gets (#116191)."""
    if (provider or "").strip().lower() == "openai-codex":
        return True
    if not base_url:
        return False
    with contextlib.suppress(Exception):  # config unreadable → not a known Codex route
        from hermes_cli.config import get_custom_provider_api_mode
        return get_custom_provider_api_mode(base_url, custom_providers) == "codex_responses"
    return False


def _save_unless_skipped(model: str, base_url: str, ctx: int, provider: str) -> None:
    """Persist ``ctx`` unless the provider opts out of the disk cache."""
    if not _skip_persistent_context_cache(base_url, provider):
        save_context_length(model, base_url, ctx)


def _maybe_cache_local_context_length(model: str, base_url: str, length: int) -> None:
    """Persist a probed local window only at/above MINIMUM_CONTEXT_LENGTH: sub-minimum windows are
    still returned so agent_init can reject them, but must not be blessed into the disk cache."""
    if length >= MINIMUM_CONTEXT_LENGTH:
        save_context_length(model, base_url, length)


def _probe_local_context_length(model: str, base_url: str, api_key: str, provider: str) -> Optional[int]:
    """Live local probe; persists a positive result unless the provider opts out of the disk cache."""
    local_ctx = _query_local_context_length(model, base_url, api_key=api_key)
    if not (local_ctx and local_ctx > 0):
        return None
    if not _skip_persistent_context_cache(base_url, provider):
        _maybe_cache_local_context_length(model, base_url, local_ctx)
    return local_ctx


def _reconcile_local_cached_context_length(model: str, base_url: str, cached: int, api_key: str = "") -> int:
    """*cached* unless a live local probe reports a different limit (operators restart
    vLLM/Ollama with a new --max-model-len / num_ctx under the same id). A failed
    probe keeps the disk entry; sub-minimum live windows invalidate but are not persisted."""
    live_ctx = _query_local_context_length(model, base_url, api_key=api_key)
    if not (live_ctx and live_ctx > 0 and live_ctx != cached):
        return cached
    if live_ctx < MINIMUM_CONTEXT_LENGTH:
        logger.info("Live local probe for %s@%s reports %s (< minimum %s); invalidating stale cache — agent init should reject", model, redact_url(base_url), f"{live_ctx:,}", f"{MINIMUM_CONTEXT_LENGTH:,}")
    else:
        logger.info("Reconciling stale local cache entry %s@%s: %s -> %s (live probe)", model, redact_url(base_url), f"{cached:,}", f"{live_ctx:,}")
    _invalidate_cached_context_length(model, base_url)
    if live_ctx >= MINIMUM_CONTEXT_LENGTH:
        _maybe_cache_local_context_length(model, base_url, live_ctx)
    return live_ctx


def is_local_endpoint(base_url: str) -> bool:
    """True for loopback, container-internal DNS, unqualified hosts, RFC-1918,
    link-local and Tailscale CGNAT (so a trusted Ollama box over Tailscale gets
    the same timeout auto-bumps as localhost)."""
    try:
        parsed = _parse_base_url(base_url)
        host = parsed.hostname or "" if parsed is not None else None
    except Exception:
        return False
    if host is None:
        return False
    # Unqualified hostnames (no dots) are local by definition — Docker Compose service names, /etc/hosts
    # entries, mDNS — as is `*.local` (RFC 6762 mDNS, LAN-only). IPv6 literals have no dots either, so
    # they are excluded here and classified by scope below (a global address is not local).
    if host in _LOCAL_HOSTS or host.endswith(_CONTAINER_LOCAL_SUFFIXES) or host.endswith(".local") or (host and "." not in host and ":" not in host):
        return True
    try:
        addr = ipaddress.ip_address(host)
        if addr.is_private or addr.is_loopback or addr.is_link_local or (isinstance(addr, ipaddress.IPv4Address) and addr in _TAILSCALE_CGNAT):
            return True
    except ValueError:
        pass
    # Dotted quad that ipaddress rejected but still looks like a private range
    # (e.g. 172.26.x.x for WSL) or Tailscale CGNAT (100.64.x.x–100.127.x.x).
    parts = host.split(".")
    if len(parts) != 4:
        return False
    try:
        first, second = int(parts[0]), int(parts[1])
    except ValueError:
        return False
    return first == 10 or (first == 172 and 16 <= second <= 31) or (first == 192 and second == 168) or (first == 100 and 64 <= second <= 127)


def _localhost_to_ipv4(url: str) -> str:
    """``localhost`` HOST -> ``127.0.0.1`` (Windows dual-stack resolves ::1 first and pays a ~2s IPv6
    connect timeout on IPv4-only servers). Scheme-anchored so ``?upstream=http://localhost`` is untouched."""
    if not url or not isinstance(url, str):
        return url  # non-string values (test doubles, lazy config) pass through
    return re.sub(r"^(https?://)localhost(?=[:/]|$)", r"\g<1>127.0.0.1", url, count=1)


def _is_lmstudio_models_payload(response: Any) -> bool:
    """Return True only if an `/api/v1/models` 200 is genuinely LM Studio.

    LM Studio's native listing is `{"data": [{...lm-studio fields...}]}` (its
    REST API nests under `data`, but each entry carries LM Studio-native fields
    the OpenAI envelope never has: `loaded_instances`, `max_context_length`,
    `arch`, a publisher-qualified `key`, or a `type` like "llm"/"embeddings"
    paired with a `state`). A generic OpenAI-compatible server (e.g. a loopback
    Claude/Anthropic proxy that answers `/api/v1/models` for model-name
    validation) returns `{"object":"list","data":[{"id","object":"model",...}]}`
    with NONE of those fields. Distinguishing on the entry SHAPE — not a bare
    200 — stops the misdetection that routed such proxies into the LM Studio
    metadata parser and collapsed their context_length to a probe-tier default.

    Fails closed: any parse error or unrecognized shape returns False (the
    caller then continues its detection waterfall / OpenAI-compat path).
    """
    # Strong LM Studio-native markers: a single one is decisive. `state`/`type`
    # are individually too generic (common in arbitrary JSON), so they only
    # count TOGETHER (an entry that carries both a `type` and a `state`), never
    # on their own — this avoids classifying a bespoke proxy whose entries
    # happen to carry a lone `type`/`state` as LM Studio.
    _LMSTUDIO_STRONG_MARKERS = (
        "loaded_instances",
        "max_context_length",
        "arch",
        "publisher",
        "key",  # publisher-qualified id, e.g. "qwen/qwen3-4b"
    )
    try:
        data = response.json()
    except Exception:
        return False
    if not isinstance(data, dict):
        return False
    # An explicit OpenAI list envelope is a strong NEGATIVE signal — LM Studio's
    # native payload does not stamp object="list". This rejects every standard
    # OpenAI-compatible server (vLLM, Ollama's OpenAI-compat layer, our Claude
    # proxy, …) regardless of what entry fields it carries.
    if data.get("object") == "list":
        return False
    # LM Studio's native listing keys entries under `data`; some builds use
    # `models`. Prefer a `models`-keyed list as itself a positive signal (the
    # OpenAI envelope never uses that key), then fall back to `data`.
    lmstudio_keyed = isinstance(data.get("models"), list)
    entries = data.get("models") if lmstudio_keyed else data.get("data")
    if not isinstance(entries, list):
        return False
    if not entries:
        # An idle LM Studio (started, no model loaded) returns an empty list.
        # Accept it ONLY on the LM Studio-native `models` key — an empty
        # `{"data": []}` is too ambiguous (an idle OpenAI server looks identical
        # once the `object:"list"` envelope is absent), so fail closed there.
        return lmstudio_keyed
    first = entries[0]
    if not isinstance(first, dict):
        return False
    if any(marker in first for marker in _LMSTUDIO_STRONG_MARKERS):
        return True
    # `type` + `state` together (neither alone) is an acceptable weaker signal.
    return "type" in first and "state" in first


def detect_local_server_type(base_url: str, api_key: str = "") -> Optional[str]:
    """Probe known endpoints: "ollama", "lm-studio", "vllm", "llamacpp", or None (TTL-cached)."""
    import httpx
    # IPv4-resolve BEFORE deriving server/LM Studio URLs and the cache lookup, so localhost and 127.0.0.1 share a cache entry.
    normalized = _localhost_to_ipv4(_normalize_base_url(base_url))
    # A hosted provider (api.openai.com, api.anthropic.com, ...) never runs Ollama/LM Studio/llama.cpp/vLLM:
    # skip the waterfall so egress logs do not fill with 404s for /api/tags, /v1/props, /version (#61421).
    # Local addresses are never in that table, and ollama.com is the one hosted host that does speak
    # Ollama's /api/tags, so it keeps the probe.
    if _infer_provider_from_url(normalized) not in (None, "ollama-cloud"):
        return None
    server_url = _server_root(normalized)
    lmstudio_url = _lmstudio_server_root(normalized)
    cached = _endpoint_probe_path_cache.get(server_url)
    if cached is not None and (time.monotonic() - cached[1]) < (_ENDPOINT_PROBE_TTL_SECONDS if cached[0] is not None else _ENDPOINT_PROBE_FAILURE_TTL_SECONDS):
        return cached[0]
    # Blackholed host: skip the waterfall. Deliberately NOT written to the
    # hour-long verdict cache, which would pin "undetected" after it comes back.
    if _endpoint_blackholed(server_url):
        return None
    disk_hit = _local_probe_disk_get("server_type", server_url)
    if isinstance(disk_hit, str):
        _endpoint_probe_path_cache[server_url] = (disk_hit, time.monotonic())
        return disk_hit
    # Most specific first: (name, paths tried until one answers 200, body check). LM Studio answers /api/tags
    # with {"error": ...} and 200, so Ollama's body must carry "models"; older llama.cpp builds have no /v1 prefix.
    # A bare 200 on /api/v1/models is NOT LM Studio: a loopback OpenAI-compatible proxy that answers
    # it with the standard {"object":"list","data":[...]} envelope would otherwise be routed into the
    # LM Studio metadata parser and collapse to a probe-tier default (_is_lmstudio_models_payload).
    waterfall = (
        ("lm-studio", (f"{lmstudio_url}/api/v1/models",), _is_lmstudio_models_payload),
        ("ollama", (f"{server_url}/api/tags",), lambda r: "models" in r.json()),
        ("llamacpp", (f"{server_url}/v1/props", f"{server_url}/props"), lambda r: "default_generation_settings" in r.text),
        ("vllm", (f"{server_url}/version",), lambda r: "version" in r.json()),
    )
    result: Optional[str] = None
    try:
        with httpx.Client(timeout=2.0, headers=_auth_headers(api_key), verify=model_metadata_http.resolve_verify(base_url)) as client:
            for name, urls, check in waterfall:
                try:
                    for url in urls:
                        r = client.get(url)
                        if r.status_code == 200:
                            break
                    if r.status_code == 200 and check(r):
                        result = name
                        break
                except Exception as exc:
                    # A connect timeout condemns the host: skip the remaining legs.
                    if _is_connect_timeout(exc):
                        _note_endpoint_blackholed(server_url)
                        raise
    except Exception:
        pass
    # Negative verdict in memory only (never on disk — failures are often transient).
    _endpoint_probe_path_cache[server_url] = (result, time.monotonic())
    if result is not None:
        _local_probe_disk_put("server_type", server_url, result)
    return result


# Cache the negative verdict in memory only (never on disk — a failure is often transient: server starting,
# key being fixed) so the very next turn does not re-run the whole waterfall against an endpoint that just
# answered nothing (#89863).
def _iter_nested_dicts(value: Any):
    if isinstance(value, dict):
        yield value
        for nested in value.values():
            yield from _iter_nested_dicts(nested)
    elif isinstance(value, list):
        for item in value:
            yield from _iter_nested_dicts(item)


def _coerce_reasonable_int(value: Any, minimum: int = 1024, maximum: int = 10_000_000) -> Optional[int]:
    if isinstance(value, bool):
        return None
    try:
        result = int(value.strip().replace(",", "") if isinstance(value, str) else value)
    except (TypeError, ValueError):
        return None
    return result if minimum <= result <= maximum else None


def _extract_first_int(payload: Dict[str, Any], keys: tuple[str, ...]) -> Optional[int]:
    keyset = {key.lower() for key in keys}
    for mapping in _iter_nested_dicts(payload):
        for key, value in mapping.items():
            if str(key).lower() in keyset:
                coerced = _coerce_reasonable_int(value)
                if coerced is not None:
                    return coerced
    return None


def _extract_flat_context_length(payload: Dict[str, Any]) -> Optional[int]:
    """Top-level-only context WINDOW read (no nested walk, so an unrelated nested section can't leak
    a same-named key). ``max_tokens`` is NOT a window key: on OpenAI-compatible passthroughs it is the max OUTPUT."""
    return next((c for c in map(_coerce_reasonable_int, (payload.get(k) for k in _CONTEXT_LENGTH_KEYS)) if c is not None), None)


def _context_length_from_model_payload(payload: Dict[str, Any]) -> Optional[int]:
    """Context window from a ``/v1/models`` object: window keys first, ``max_tokens`` last (Anthropic
    payloads carry ``max_input_tokens`` = 1M window AND ``max_tokens`` = 128k OUTPUT cap)."""
    if not isinstance(payload, dict):
        return None
    ctx = _extract_flat_context_length(payload)
    if ctx is not None:
        return ctx
    raw = payload.get("max_tokens")
    return int(raw) if isinstance(raw, (int, float)) and int(raw) > 0 else None


# Generic ``/models`` pricing: an explicit ``unit`` beside the rates wins; without one, a token rate
# at or above $0.001/token ($1,000/MTok — no real model charges that) can only be a per-million quote.
_PRICING_UNIT_DIVISORS = {
    "per_token": 1, "per_1k_tokens": 1_000, "per_thousand_tokens": 1_000,
    "per_1m_tokens": 1_000_000, "per_million_tokens": 1_000_000,
}
_PER_MILLION_QUOTE_MIN = 0.001
_TOKEN_RATE_FIELDS = ("prompt", "completion", "cache_read", "cache_write")


def _normalize_token_rates(pricing: Dict[str, Any], unit: Any) -> Dict[str, Any]:
    """Rescale the generic path's token rates to per-token strings (the contract usage_pricing
    multiplies by 1e6), the way the Novita/DeepInfra branches already do for their known units."""
    rates: Dict[str, float] = {}
    for key in _TOKEN_RATE_FIELDS:
        try:
            rates[key] = float(pricing[key])
        except (KeyError, TypeError, ValueError):
            continue
    divisor = _PRICING_UNIT_DIVISORS.get(str(unit or "").strip().lower())
    if divisor is None:
        divisor = 1_000_000 if any(v >= _PER_MILLION_QUOTE_MIN for v in rates.values()) else 1
    if divisor != 1:
        pricing.update({key: str(value / divisor) for key, value in rates.items()})
    return pricing


def _extract_pricing(payload: Dict[str, Any]) -> Dict[str, Any]:
    def _per_token(source: Dict[str, Any], fields: Dict[str, str], scale) -> Dict[str, Any]:
        # Provider $/MTok (or Novita's 1/10_000-$ per M) -> per-token strings, the same path usage_pricing uses for OpenRouter.
        return {target: str(scale(float(source[key]))) for target, key in fields.items() if source.get(key) is not None}
    novita_fields = {"prompt": "input_token_price_per_m", "completion": "output_token_price_per_m"}
    if any(payload.get(k) is not None for k in novita_fields.values()):
        return _per_token(payload, novita_fields, lambda v: v / 10_000 / 1_000_000)
    # DeepInfra ships pricing under ``metadata.pricing`` in $/MTok.
    metadata = payload.get("metadata")
    deepinfra_pricing = metadata.get("pricing") if isinstance(metadata, dict) else None
    deepinfra_fields = {"prompt": "input_tokens", "completion": "output_tokens", "cache_read": "cache_read_tokens"}
    if isinstance(deepinfra_pricing, dict) and any(k in deepinfra_pricing for k in deepinfra_fields.values()):
        return _per_token(deepinfra_pricing, deepinfra_fields, lambda v: v / 1_000_000)
    alias_map = {
        "prompt": ("prompt", "input", "input_cost_per_token", "prompt_token_cost"),
        "completion": ("completion", "output", "output_cost_per_token", "completion_token_cost"),
        "request": ("request", "request_cost"),
        "cache_read": ("cache_read", "cached_prompt", "input_cache_read", "cache_read_cost_per_token"),
        "cache_write": ("cache_write", "cache_creation", "input_cache_write", "cache_write_cost_per_token"),
    }
    for mapping in _iter_nested_dicts(payload):
        normalized = {str(key).lower(): value for key, value in mapping.items()}
        pricing: Dict[str, Any] = {}
        for target, aliases in alias_map.items():
            for alias in aliases:
                if alias in normalized and normalized[alias] not in {None, ""}:
                    pricing[target] = normalized[alias]
                    break
        if pricing:
            return _normalize_token_rates(pricing, normalized.get("unit"))
    return {}


def _add_model_aliases(cache: Dict[str, Dict[str, Any]], model_id: str, entry: Dict[str, Any]) -> None:
    cache[model_id] = entry
    if "/" in model_id:
        cache.setdefault(model_id.split("/", 1)[1], entry)


def _model_metadata_offline_fallback() -> Dict[str, Dict[str, Any]]:
    """The memory cache, else the disk cache of any age (marked stale), else ``{}``."""
    global _model_metadata_cache, _model_metadata_cache_time
    if _model_metadata_cache:
        return _model_metadata_cache
    disk_cache = _load_model_metadata_disk_cache()
    if disk_cache:
        _model_metadata_cache = disk_cache
        disk_age = _model_metadata_disk_cache_age_seconds()
        stale_by = min(disk_age, _MODEL_CACHE_TTL) if disk_age is not None else _MODEL_CACHE_TTL - 1
        _model_metadata_cache_time = time.time() - stale_by
        return _model_metadata_cache
    return {}


def fetch_model_metadata(force_refresh: bool = False) -> Dict[str, Dict[str, Any]]:
    """Fetch model metadata from OpenRouter (cached for _MODEL_CACHE_TTL seconds).

    A failed fetch is remembered for _MODEL_FETCH_FAILURE_TTL seconds: until then a non-forced call returns the
    offline fallback at once instead of waiting out the (5, 10) s timeout again against a stalled upstream.
    """
    global _model_metadata_cache, _model_metadata_cache_time, _model_metadata_fetch_failed_at
    if not force_refresh:
        if _model_metadata_cache and (time.time() - _model_metadata_cache_time) < _MODEL_CACHE_TTL:
            return _model_metadata_cache
        disk_age = _model_metadata_disk_cache_age_seconds()
        if disk_age is not None and disk_age < _MODEL_CACHE_TTL:
            disk_cache = _load_model_metadata_disk_cache()
            if disk_cache:
                _model_metadata_cache = disk_cache
                _model_metadata_cache_time = time.time() - disk_age
                return _model_metadata_cache
        failed_at = _model_metadata_fetch_failed_at
        if failed_at is not None and (time.monotonic() - failed_at) < _MODEL_FETCH_FAILURE_TTL:
            return _model_metadata_offline_fallback()
    try:
        # (connect, read) tuple: a flat timeout lets urllib3 block per retry stage through proxies that 403 CONNECT.
        # See #46620.
        response = model_metadata_http.get(OPENROUTER_MODELS_URL, timeout=(5, 10), verify=model_metadata_http.resolve_verify())
        response.raise_for_status()
        cache = {}
        for model in response.json().get("data", []):
            model_id = model.get("id", "")
            entry = {
                "context_length": model.get("context_length", 128000),
                "max_completion_tokens": model.get("top_provider", {}).get("max_completion_tokens", 4096),
                "name": model.get("name", model_id), "pricing": model.get("pricing", {}),
            }
            canonical = model.get("canonical_slug", "")
            for alias in ((model_id, canonical) if canonical and canonical != model_id else (model_id,)):
                _add_model_aliases(cache, alias, entry)
        _model_metadata_cache = cache
        _model_metadata_cache_time = time.time()
        _model_metadata_fetch_failed_at = None
        _save_model_metadata_disk_cache(cache)
        logger.debug("Fetched metadata for %s models from OpenRouter", len(cache))
        return cache
    except Exception as e:
        _model_metadata_fetch_failed_at = time.monotonic()
        logger.warning("Failed to fetch model metadata from OpenRouter (not retried for %.0fs): %s",
                       _MODEL_FETCH_FAILURE_TTL, e)
        return _model_metadata_offline_fallback()


def _endpoint_model_entry(model: Dict[str, Any], model_id: str, context_length: Optional[int]) -> Dict[str, Any]:
    """Cache entry for one ``/models`` item; optional keys are set only when known."""
    optional = (("context_length", context_length), ("max_completion_tokens", _extract_first_int(model, _MAX_COMPLETION_KEYS)), ("pricing", _extract_pricing(model) or None))
    return {"name": model.get("name", model_id), **{k: v for k, v in optional if v is not None}}


def _lmstudio_loaded_context(model: Dict[str, Any]) -> Optional[int]:
    """Context of the first loaded LM Studio instance (the runtime value), else None."""
    for inst in model.get("loaded_instances", []) or []:
        cfg = inst.get("config", {}) if isinstance(inst, dict) else None
        ctx = cfg.get("context_length") if isinstance(cfg, dict) else None
        if isinstance(ctx, int) and ctx > 0:
            return ctx
    return None


def _lmstudio_native_models(normalized: str, headers: Dict[str, str]) -> Dict[str, Dict[str, Any]]:
    """LM Studio ``/api/v1/models`` → cache; context comes from the first loaded instance."""
    response = model_metadata_http.get(_lmstudio_server_root(normalized).rstrip("/") + "/api/v1/models", headers=headers, timeout=(5, 10), verify=model_metadata_http.resolve_verify(normalized))
    response.raise_for_status()
    cache: Dict[str, Dict[str, Any]] = {}
    for model in response.json().get("models", []):
        model_id = (model.get("key") or model.get("id")) if isinstance(model, dict) else None
        if not model_id:
            continue
        entry = _endpoint_model_entry(model, model_id, _lmstudio_loaded_context(model))
        _add_model_aliases(cache, model_id, entry)
        alt_id = model.get("id")
        if isinstance(alt_id, str) and alt_id and alt_id != model_id:
            _add_model_aliases(cache, alt_id, entry)
    return cache


def _apply_llamacpp_props(cache: Dict[str, Dict[str, Any]], request_candidate: str, headers: Dict[str, str], verify) -> None:
    """Overwrite ``context_length`` with llama.cpp's allocated ``n_ctx`` from /props (``/v1/props``, then
    ``/props`` for older builds). In router mode the bare endpoint 400s, so each LOADED child is read
    via ``/props?model=``; unloaded children are skipped — probing could autoload them."""
    base = request_candidate.rstrip("/").replace("/v1", "")
    def _props(params=None):
        resp = model_metadata_http.get(base + "/v1/props", params=params, headers=headers, timeout=5, verify=verify)
        if resp.is_error:
            resp = model_metadata_http.get(base + "/props", params=params, headers=headers, timeout=5, verify=verify)
        return resp
    def _n_ctx(props: Dict[str, Any]) -> Any:
        return (props.get("default_generation_settings") or {}).get("n_ctx")
    props_resp = _props()
    if not props_resp.is_error:
        props = props_resp.json()
        n_ctx, model_alias = _n_ctx(props), props.get("model_alias", "")
        if n_ctx and model_alias and model_alias in cache:
            cache[model_alias]["context_length"] = n_ctx
        return
    native = model_metadata_http.get(base + "/models", headers=headers, timeout=5, verify=verify)
    if native.is_error:
        return
    for child in (native.json() or {}).get("data", [])[:16]:
        child_id = child.get("id") if isinstance(child, dict) else None
        if not child_id or child_id not in cache or (child.get("status") or {}).get("value") not in ("loaded", "ready"):
            continue
        pr = _props({"model": child_id})
        child_ctx = _n_ctx(pr.json()) if not pr.is_error else None
        if child_ctx:
            cache[child_id]["context_length"] = child_ctx


def _endpoint_memo_key(normalized: str, api_key: object) -> Tuple[str, str]:
    from agent.credential_persistence import fingerprint_secret_value
    # Callable (minted) keys are not fingerprinted here: doing so would mint on every cache hit.
    return normalized, (fingerprint_secret_value(api_key) or "") if isinstance(api_key, str) else ""


def _remember_endpoint_models(memo_key: Tuple[str, str], cache: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    _endpoint_model_metadata_cache[memo_key] = cache
    _endpoint_model_metadata_cache_time[memo_key] = time.time()
    return cache


def _parse_models_payload(payload: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    cache: Dict[str, Dict[str, Any]] = {}
    for model in payload.get("data", []):
        model_id = model.get("id") if isinstance(model, dict) else None
        if model_id:
            _add_model_aliases(cache, model_id, _endpoint_model_entry(model, model_id, _extract_first_int(model, _CONTEXT_LENGTH_KEYS)))
    return cache


def fetch_endpoint_model_metadata(base_url: str, api_key: str = "", force_refresh: bool = False) -> Dict[str, Dict[str, Any]]:
    """Model metadata from an OpenAI-compatible ``/models`` endpoint (cached per base URL)."""
    normalized = _normalize_base_url(base_url)
    if not normalized or base_url_host_matches(normalized, "openrouter.ai"):
        return {}
    local = is_local_endpoint(normalized)
    memo_key = _endpoint_memo_key(normalized, api_key)
    if not force_refresh:
        cached = _endpoint_model_metadata_cache.get(memo_key)
        if cached is not None and (time.time() - _endpoint_model_metadata_cache_time.get(memo_key, 0)) < _ENDPOINT_MODEL_CACHE_TTL:
            return cached
        memo = _endpoint_disk_cache_get(normalized) if not local else None
        if memo is not None:
            return _remember_endpoint_models(memo_key, memo)
    # Blackholed: return empty WITHOUT caching so it is retried once the entry expires.
    if _endpoint_blackholed(normalized):
        return {}
    alternate = normalized[:-3].rstrip("/") if normalized.endswith("/v1") else normalized + "/v1"
    candidates = [normalized] + ([alternate] if alternate != normalized else [])
    headers = _auth_headers(api_key)
    verify = model_metadata_http.resolve_verify(normalized)
    last_error: Optional[Exception] = None
    if local:
        try:
            if detect_local_server_type(normalized, api_key=api_key) == "lm-studio":
                return _remember_endpoint_models(memo_key, _lmstudio_native_models(normalized, headers))
        except Exception as exc:
            last_error = exc
            _note_if_connect_timeout(exc, normalized)
    for candidate in candidates:
        # A connect timeout condemns the host, not the path.
        if _endpoint_blackholed(normalized):
            break
        # Cache keys stay unrewritten; only the outbound target is IPv4-resolved.
        request_candidate = _localhost_to_ipv4(candidate)
        url = request_candidate.rstrip("/") + "/models"
        try:
            with model_metadata_http.stream(url, headers=headers, timeout=(5, 10), verify=verify) as response:
                if response.status_code in (401, 403):
                    logger.debug("Model metadata probe received HTTP %s from %s; stopping candidate probing", response.status_code, url)
                    break
                response.raise_for_status()
                response.read()
                payload = response.json()
            cache = _parse_models_payload(payload)
            if any(m.get("owned_by") == "llamacpp" for m in payload.get("data", []) if isinstance(m, dict)):
                with contextlib.suppress(Exception):
                    _apply_llamacpp_props(cache, request_candidate, headers, verify)
            if cache and not local:
                _endpoint_disk_cache_put(normalized, cache)
            return _remember_endpoint_models(memo_key, cache)
        except Exception as exc:
            last_error = exc
            _note_if_connect_timeout(exc, normalized)
    if last_error:
        logger.debug("Failed to fetch model metadata from %s/models: %s", normalized, last_error)
    return _remember_endpoint_models(memo_key, {})


def _resolve_endpoint_context_length(model: str, base_url: str, api_key: str = "") -> Optional[int]:
    """Resolve context length from an endpoint's live ``/models`` metadata."""
    endpoint_metadata = fetch_endpoint_model_metadata(base_url, api_key=api_key)
    matched = endpoint_metadata.get(model)
    if not matched and len(endpoint_metadata) == 1:
        matched = next(iter(endpoint_metadata.values()))
    elif not matched and model:  # substring match; "" would match EVERY key and poison the window
        matched = next((entry for key, entry in endpoint_metadata.items() if model in key or key in model), None)
    context_length = matched.get("context_length") if matched else None
    return context_length if isinstance(context_length, int) else None


def _get_context_cache_path() -> Path:
    """Path to the persistent context length cache file."""
    from hermes_constants import get_hermes_home
    return get_hermes_home() / "context_length_cache.yaml"


def _load_context_cache_document() -> dict:
    """Read scalar lengths and their provenance from the same atomic document."""
    path = _get_context_cache_path()
    if not path.exists():
        return {}
    try:
        with open(path, encoding="utf-8-sig") as f:
            data = yaml.safe_load(f)
            if not isinstance(data, dict):
                return {}
            for section in ("context_lengths", "bedrock_confirmed_v1"):
                if not isinstance(data.get(section), dict):
                    data[section] = {}
            return data
        return data.get("context_lengths") or {}
    except Exception as e:
        logger.debug("Failed to load context length cache: %s", e)
        return {}


def _load_context_cache() -> Dict[str, int]:
    """Load scalar lengths, preserving the legacy reader contract."""
    return _load_context_cache_document().get("context_lengths") or {}


def _write_context_cache(cache: Dict[str, int], bedrock_confirmed: dict | None = None) -> None:
    """Atomic write (a truncating write killed mid-dump leaves a partial file that
    _load_context_cache() swallows as {}, wiping EVERY cached length). Raises on failure."""
    document = {"context_lengths": cache}
    if bedrock_confirmed:
        document["bedrock_confirmed_v1"] = bedrock_confirmed
    atomic_yaml_write(_get_context_cache_path(), document)


def _context_cache_key(model: str, base_url: str) -> str:
    """Canonical ``model@base_url`` key; trailing slashes stripped so ``/v1`` and ``/v1/`` share one entry."""
    return f"{model}@{(base_url or '').rstrip('/')}"


def save_context_length(model: str, base_url: str, length: int, *, source: str = "") -> None:
    """Persist a discovered context length under ``model@base_url`` (same model, different providers, different limits)."""
    # 0/negative is always a bug and would make get_model_context_length() return 0 (`0 is not None`).
    if length <= 0:
        logger.warning("Refusing to cache non-positive context length %s -> %s tokens", f"{model}@{base_url}", length)
        return
    key = _context_cache_key(model, base_url)
    document = _load_context_cache_document()
    cache = document.get("context_lengths") or {}
    confirmed = document.get("bedrock_confirmed_v1") or {}
    confirmed = confirmed if isinstance(confirmed, dict) else {}
    old_confirmed = confirmed.copy()
    # Generic writes revoke provenance even for the same number. The marker
    # binds to the value, so an older writer cannot leave mismatched evidence.
    for alias in (key, f"{model}@{base_url}", f"{key}/"):
        confirmed.pop(alias, None)
    if source == "bedrock-confirmed-v1":
        confirmed[key] = length
    if cache.get(key) == length and confirmed == old_confirmed:
        return  # already stored
    cache[key] = length
    try:
        _write_context_cache(cache, confirmed)
        logger.info("Cached context length %s -> %s tokens", key, f"{length:,}")
    except Exception as e:
        logger.debug("Failed to save context length cache: %s", e)


def save_provider_context_length(model: str, base_url: str, length: int, provider: str = "") -> None:
    """Persist a provider-confirmed window, distinguishing it from legacy Bedrock fallbacks."""
    if _is_bedrock_context(base_url, provider):
        save_context_length(model, base_url or "bedrock://", length, source="bedrock-confirmed-v1")
    else:
        save_context_length(model, base_url, length)


def get_cached_context_length(model: str, base_url: str, *, bedrock_confirmed: bool = False) -> Optional[int]:
    """Look up a previously discovered context length for model+provider."""
    key = _context_cache_key(model, base_url)
    document = _load_context_cache_document()
    cache = document.get("context_lengths") or {}
    if not isinstance(cache, dict):
        return None
    # Legacy rows may carry a trailing slash, so probe the canonical key, the literal form and the slashed canonical form.
    matched_key = next((k for k in (key, f"{model}@{base_url}", f"{key}/") if cache.get(k) is not None), None)
    length = cache.get(matched_key)
    if type(length) is not int:
        return None
    if bedrock_confirmed:
        confirmed = document.get("bedrock_confirmed_v1")
        marker = confirmed.get(matched_key) if isinstance(confirmed, dict) else None
        if type(marker) is not int or marker != length:
            return None
    return length


def _invalidate_cached_context_length(model: str, base_url: str) -> None:
    """Drop a stale entry and its probe cooldown using the persisted cache URL.

    Bedrock callers without a runtime endpoint must pass ``bedrock://``, as
    the resolver does; a blank URL addresses the distinct generic cache key.
    """
    key = _context_cache_key(model, base_url)
    document = _load_context_cache_document()
    cache = document.get("context_lengths") or {}
    confirmed = document.get("bedrock_confirmed_v1") or {}
    confirmed = confirmed if isinstance(confirmed, dict) else {}
    # Also drop the in-memory TTL probe entries, or the next resolution inside the TTL window reuses the stale value.
    bare, stripped = _strip_provider_prefix(model), (base_url or "").rstrip("/")
    _LOCAL_CTX_PROBE_CACHE.pop((bare, stripped), None)
    _LOCAL_CTX_PROBE_CACHE.pop(("ollama_show", bare, stripped), None)
    # Same for a memoised Bedrock probe failure (keyed by region, which the caller does not know):
    # the entry being dropped is the reason to ask the probe again, not to wait out its TTL.
    from hermes_constants import hermes_home_key
    for memo_key in list(_BEDROCK_PROBE_FAILURE_CACHE):  # snapshot: another thread may be memoising
        if memo_key[:2] == (hermes_home_key(), stripped) and memo_key[2] in (model, bare):
            _BEDROCK_PROBE_FAILURE_CACHE.pop(memo_key, None)
    # Every key shape get_cached_context_length consults.
    stale_keys = {key, f"{model}@{base_url}", f"{key}/"}
    if not any(k in cache or k in confirmed for k in stale_keys):
        return
    for k in stale_keys:
        cache.pop(k, None)
        confirmed.pop(k, None)
    try:
        _write_context_cache(cache, confirmed)
    except Exception as e:
        logger.debug("Failed to invalidate context length cache entry %s: %s", key, e)


def get_next_probe_tier(current_length: int) -> Optional[int]:
    """Next lower probe tier, or None if already at minimum."""
    return next((tier for tier in CONTEXT_PROBE_TIERS if tier < current_length), None)


def parse_context_limit_from_error(error_msg: str) -> Optional[int]:
    """Context limit quoted in a provider error ("maximum context length is 32768 tokens"), if any.

    A message about only an OUTPUT cap ("... model output limit of 16384") never says "context";
    bail out so the generic "limit ... of N" pattern can't cache the output cap as the window."""
    error_lower = error_msg.lower()
    if ("output limit" in error_lower or "output tokens" in error_lower or "output token" in error_lower) and "context" not in error_lower:
        return None
    patterns = (
        r'max_model_len\s*(?:is\s*)?[:=(]?\s*(\d{4,})',  # vLLM: "max_model_len 32768", "=32768", ": 32768", "(32768)", "is 32768"
        r'maximum model length\s*(?:is\s*)?[:=(]?\s*(\d{4,})',  # vLLM alt: "maximum model length 131072", "... is 131072"
        r'(?:max(?:imum)?|limit)\s*(?:context\s*)?(?:length|size|window)?\s*(?:is|of|:)?\s*(\d{4,})',
        r'context\s*(?:length|size|window)\s*(?:is|of|:)?\s*(\d{4,})',
        r'(\d{4,})\s*(?:token)?\s*(?:context|limit)',
        r'>\s*(\d{4,})\s*(?:max|limit|token)',  # "250000 tokens > 200000 maximum"
        r'(\d{4,})\s*(?:max(?:imum)?)\b',  # "200000 maximum"
        # Gemini: "input token count is 32825 but model only supports up to
        # 32768" — anchor on the phrase so the input count isn't captured.
        r'supports?\s+(?:only\s+)?up\s+to\s+(\d{4,})',
    )
    for match in filter(None, (re.search(pattern, error_lower) for pattern in patterns)):
        limit = int(match.group(1))
        if 1024 <= limit <= 10_000_000:  # sanity: must be a plausible window
            return limit
    return None


def get_context_length_from_provider_error(error_msg: str, current_context_length: int) -> Optional[int]:
    """Provider-reported limit LOWER than the current window, else None. Overflow recovery must
    not invent a window: when the provider only says the input is too long, callers keep the
    configured length and compress rather than stepping down guessed probe tiers."""
    parsed_limit = parse_context_limit_from_error(error_msg)
    return parsed_limit if parsed_limit is not None and parsed_limit < current_context_length else None


# OpenAI's original overflow wording, copied by vLLM / llama-cpp-python: "(36865 in the messages,
# 65536 in the completion)"; legacy completions: "(771 in your prompt; 4000 for the completion)".
# The first figure is the prompt the server MEASURED, the second the requested max_tokens.
_COMPLETION_SPLIT_RE = re.compile(
    r'\((\d+)\s+(?:tokens\s+)?in (?:the messages|your prompt|the prompt)\s*[;,]\s*'
    r'(\d+)\s+(?:tokens\s+)?(?:in|for) the completion\)'
)


def _completion_split_budget(error_lower: str) -> Optional[int]:
    """window - measured prompt from the OpenAI-style parenthetical split, or None when the wording
    is absent or the prompt alone fills the window (a genuine input overflow -> compress)."""
    split = _COMPLETION_SPLIT_RE.search(error_lower)
    ctx = re.search(r'maximum context length is (\d+)', error_lower)
    if not split or not ctx:
        return None
    available = int(ctx.group(1)) - int(split.group(1))
    return available if available >= 1 else None


def parse_available_output_tokens_from_error(error_msg: str) -> Optional[int]:
    """Available OUTPUT tokens from a "max_tokens too large" error, or None. Distinct from "prompt
    too long" (-> compress): here input + requested_output > window, so the fix is a smaller
    max_tokens for this call and context_length must NOT be touched."""
    error_lower = error_msg.lower()
    if not _any_phrase_group(error_lower, _PARSEABLE_OUTPUT_CAP_SIGNALS):
        return None
    # Direct cap figures, most specific first: "exceeds model's maximum output tokens (65536)", "Range of
    # max_tokens should be [1, 65536]" (upper bound is the cap), Anthropic "max_tokens: 100000 > 64000, which
    # is the maximum allowed number of output tokens" (the ceiling is the right-hand side), Anthropic
    # "= available_tokens: 10000", last "= N".
    for pattern in (
        r'exceeds model(?:\'s)? maximum output tokens\s*\(?\s*(\d+)\s*\)?',
        r'max_tokens\s*:\s*\d+\s*>\s*(\d+)\s*,?\s*which is the maximum allowed number of output tokens',
        r'range of max_tokens should be\s*\[\s*\d+\s*,\s*(\d+)\s*\]',
        r'available_tokens[:\s]+(\d+)',
        r'available\s+tokens[:\s]+(\d+)',
        # Switchyard: "max_tokens cannot exceed the configured model output limit of 16384".
        r'output limit (?:of|is)\s*(\d+)',
        # Azure OpenAI: "max_tokens is too large: 65536. This model supports at most 32768 completion tokens."
        r'supports at most\s+(\d+)\s*(?:completion\s+)?tokens',
        # Scaleway: "max_completion_tokens is limited to 16384 for glm-5.2".
        r'(?:max_tokens|max_completion_tokens) is limited to\s*(\d+)',
        r'=\s*(\d+)\s*$',
    ):
        match = re.search(pattern, error_lower)
        if match and int(match.group(1)) >= 1:
            return int(match.group(1))
    # OpenRouter/Nous: "maximum context length is N … (A of text input, B of tool input, C in the output)" -> ctx - A - B.
    _m_ctx = re.search(r'maximum context length is (\d+)', error_lower)
    _m_parts = re.search(r'\((\d+)\s+of text input,\s*(\d+)\s+of tool input,\s*(\d+)\s+in the output\)', error_lower)
    if _m_ctx and _m_parts:
        _available = int(_m_ctx.group(1)) - int(_m_parts.group(1)) - int(_m_parts.group(2))
        if _available >= 1:
            return _available
    _split_available = _completion_split_budget(error_lower)
    if _split_available is not None:
        return _split_available
    # LM Studio / llama.cpp: window in tokens, prompt in CHARACTERS; ~3 chars/token over-reserves the input.
    _m_ctx_tok = re.search(r'maximum context length is (\d+)\s*token', error_lower)
    _m_chars = re.search(r'prompt contains (\d+)\s*character', error_lower)
    if _m_ctx_tok and _m_chars:
        _available = int(_m_ctx_tok.group(1)) - (int(_m_chars.group(1)) + 2) // 3
        if _available >= 1:
            return _available
    # SGLang: "maximum context length of 131072 tokens. You requested a total of 132528 tokens: 66992 tokens
    # from the input messages and 65536 tokens for the completion" -> window - input (None when the input
    # alone overflows -> compress).
    _m_sglang = _sglang_window_and_input(error_lower)
    if _m_sglang and _m_sglang[0] - _m_sglang[1] >= 1:
        return _m_sglang[0] - _m_sglang[1]
    # vLLM: window and prompt both in TOKENS; available = window - input (None when the input alone
    # overflows -> compress). When max_tokens is the BINDING constraint vLLM reports "at least N input
    # tokens" with N == window + 1 - requested_output, so window - N == requested_output - 1 and each
    # retry walks the cap down by the safety margin without ever fitting: halve the cap instead.
    _m_vllm_input = re.search(r'prompt contains (?:at least )?(\d+)\s*input tokens', error_lower)
    if _m_ctx_tok and _m_vllm_input:
        _available = int(_m_ctx_tok.group(1)) - int(_m_vllm_input.group(1))
        _m_requested_out = re.search(r'requested (\d+)\s*output tokens', error_lower)
        if 'at least' in error_lower and _m_requested_out:
            _requested_out = int(_m_requested_out.group(1))
            if _available >= _requested_out - 1:
                # The budget is derived from the constraint, not measured.
                return max(1, _requested_out // 2)
        if _available >= 1:
            return _available
    return None


# Each entry is a phrase group; the group matches when ALL phrases are present.
# DashScope, Anthropic (available_tokens / "maximum allowed number of output tokens"), OpenRouter/Nous,
# LM Studio/llama.cpp, generic "should be <= N", OpenAI-compat relays.
_OUTPUT_CAP_SIGNALS = (
    ("range of max_tokens should be",), ("available_tokens",), ("available tokens",),
    ("in the output", "maximum context length"), ("requested", "output tokens"),
    ("should be",), ("less than or equal",), ("must be",), ("exceeds model", "maximum output tokens"),
    ("output limit",), ("maximum allowed number of output tokens",),
    ("max_tokens is too large", "supports at most"), ("tokens from the input messages", "tokens for the completion"),
    ("limited to",),  # Scaleway: "max_completion_tokens is limited to 16384 for <model>" (#67453)
)
_INPUT_OVERFLOW_SIGNALS = (
    "prompt is too long", "prompt too long", "input is too long", "input token",
    "prompt length", "prompt contains", "reduce the length",
)
# Narrower than _OUTPUT_CAP_SIGNALS: only phrasings we can extract a number from.
# "requested N output tokens" means the OUTPUT cap is the problem (the input fits) —
# reduce max_tokens, don't compress. DashScope's bounded range upper bound IS the
# real max-output cap ("Range of max_tokens should be [1, 65536]").
_PARSEABLE_OUTPUT_CAP_SIGNALS = (
    ("max_tokens", "available_tokens"), ("max_tokens", "available tokens"),
    ("in the output", "maximum context length"),
    ("maximum context length", "requested", "output tokens"),
    ("maximum context length", "in the completion"), ("maximum context length", "for the completion"),
    ("range of max_tokens should be",), ("exceeds model", "maximum output tokens"),
    ("output limit",), ("max_tokens", "maximum allowed number of output tokens"),
    ("max_tokens is too large", "supports at most"), ("tokens from the input messages", "tokens for the completion"),
    ("limited to",),
)


def _sglang_window_and_input(error_lower: str) -> Optional[Tuple[int, int]]:
    """``(window, input_tokens)`` from SGLang's wording, else None; both figures are explicit there."""
    _m_ctx = re.search(r'maximum context length of (\d+)\s*token', error_lower)
    _m_in = re.search(r'(\d+)\s*tokens from the input messages', error_lower)
    return (int(_m_ctx.group(1)), int(_m_in.group(1))) if _m_ctx and _m_in else None


def _any_phrase_group(text: str, groups: tuple) -> bool:
    return any(all(p in text for p in group) for group in groups)


def is_output_cap_error(error_msg: str) -> bool:
    """Yes/no sibling of :func:`parse_available_output_tokens_from_error` for unparseable wordings. An
    output-cap 400 misclassified as context overflow death-loops the compressor (same max_tokens, same
    rejection). Signal: talks about max_tokens as a cap/range/limit and NOT about an oversized input."""
    error_lower = error_msg.lower()
    # The OpenAI-style split names neither max_tokens nor "output tokens" and ends with "reduce the
    # length", so it fails both gates below; the measured prompt decides instead (#90607).
    if _completion_split_budget(error_lower) is not None:
        return True
    # An error that ALSO describes an oversized INPUT is a genuine overflow — compression can fix it.
    # SGLang states both figures: input >= window is that same genuine overflow.
    _m_sglang = _sglang_window_and_input(error_lower)
    return (
        any(p in error_lower for p in ("max_tokens", "max_output_tokens", "max_completion_tokens", "tokens for the completion"))
        and _any_phrase_group(error_lower, _OUTPUT_CAP_SIGNALS)
        and not any(p in error_lower for p in _INPUT_OVERFLOW_SIGNALS)
        and not (_m_sglang and _m_sglang[1] >= _m_sglang[0])
    )


def _model_id_matches(candidate_id: str, lookup_model: str) -> bool:
    """Exact match, or ``publisher/slug`` (LM Studio native ids) whose slug equals the configured name."""
    return candidate_id == lookup_model or ("/" in candidate_id and candidate_id.rsplit("/", 1)[1] == lookup_model)


def _ollama_show(server_url: str, api_key: str, bare_model: str, timeout: float = 3.0, *, note_blackhole: bool = False) -> Optional[Dict[str, Any]]:
    """Ollama ``/api/show`` JSON for ``bare_model``, or None on any failure (``note_blackhole``: connect timeouts condemn the host)."""
    import httpx
    try:
        with httpx.Client(timeout=timeout, headers=_auth_headers(api_key), verify=model_metadata_http.resolve_verify(server_url)) as client:
            resp = client.post(f"{server_url}/api/show", json={"name": bare_model})
            return resp.json() if resp.status_code == 200 else None
    except Exception as exc:
        if note_blackhole:
            _note_if_connect_timeout(exc, server_url)
        return None


def _is_ollama_server(base_url: str, api_key: str) -> bool:
    try:
        # Forward the API key: a remote API-keyed endpoint answers the probe waterfall with 401s without it,
        # and an unauthorized probe can never produce a positive verdict (#89863).
        return detect_local_server_type(base_url, api_key=api_key) == "ollama"
    except Exception:
        return False


def query_ollama_num_ctx(model: str, base_url: str, api_key: str = "") -> Optional[int]:
    """Ollama ``/api/show`` context (Modelfile num_ctx, else GGUF max); the value to send as ``num_ctx``."""
    bare_model, server_url = _strip_provider_prefix(model), _server_root(base_url)
    if not _is_ollama_server(base_url, api_key):
        return None
    _disk_key = f"{server_url}|{bare_model}"
    disk_hit = _local_probe_disk_get("ollama_num_ctx", _disk_key)
    if isinstance(disk_hit, int) and disk_hit > 0:
        return disk_hit
    data = _ollama_show(server_url, api_key, bare_model)
    ctx = _ollama_show_context(data, gguf_first=False) if data is not None else None
    if ctx is not None:
        _local_probe_disk_put("ollama_num_ctx", _disk_key, ctx)
    return ctx


def query_ollama_supports_vision(model: str, base_url: str, api_key: str = "") -> Optional[bool]:
    """True/False when Ollama ``/api/show`` reports vision support (``capabilities`` on 0.6.0+, else
    ``model_info.*.vision.block_count``); None when unreachable, not Ollama, or model unknown."""
    bare_model = _strip_provider_prefix(model)
    if not bare_model or not base_url or not _is_ollama_server(base_url, api_key):
        return None
    data = _ollama_show(_server_root(base_url), api_key, bare_model)
    if data is None:
        return None
    caps = data.get("capabilities")
    if isinstance(caps, list) and caps:
        return any(str(cap).lower() == "vision" for cap in caps)
    model_info = data.get("model_info")
    if isinstance(model_info, dict) and any("vision.block_count" in str(key).lower() for key in model_info):
        return True
    return None


def _memo_local_probe(cache_key: tuple, probe: Callable[[], Optional[int]]) -> Optional[int]:
    """Short-TTL memo of a local probe (see _LOCAL_CTX_PROBE_CACHE). A result is reused for
    _LOCAL_CTX_PROBE_TTL_SECONDS; a failed or empty one for _LOCAL_CTX_PROBE_FAILURE_HOLD_SECONDS.

    Failures used to be left out of the memo so a server that comes up after a startup race is found.
    But a probe can fail by waiting out its whole 3 s timeout (the Claude relay's /v1/models answers in
    2-3 s), and unmemoized that wait was paid again on every agent build, turn preflight and fallback.
    Holding the failure for a fixed minute bounds that to one wait per key per minute, and a server
    that comes up later is still found once the hold ends."""
    now = time.monotonic()
    cached = _LOCAL_CTX_PROBE_CACHE.get(cache_key)
    if cached is not None:
        hold = _LOCAL_CTX_PROBE_TTL_SECONDS if cached[0] else _LOCAL_CTX_PROBE_FAILURE_HOLD_SECONDS
        if (now - cached[1]) < hold:
            return cached[0]
    result = probe()
    _LOCAL_CTX_PROBE_CACHE[cache_key] = (result, now)
    return result


def _query_ollama_api_show(model: str, base_url: str, api_key: str = "") -> Optional[int]:
    """Provider-agnostic Ollama ``/api/show`` probe (any hostname; non-Ollama servers 404 fast).
    GGUF-first (hosted users can't set num_ctx) — the reverse of query_ollama_num_ctx(), hence the namespaced memo key."""
    return _memo_local_probe(("ollama_show", _strip_provider_prefix(model), base_url.rstrip("/")), lambda: _query_ollama_api_show_uncached(model, base_url, api_key=api_key))


def _query_ollama_api_show_uncached(model: str, base_url: str, api_key: str = "") -> Optional[int]:
    """Uncached body of ``_query_ollama_api_show`` — one POST to ``/api/show``."""
    server_url = _server_root(base_url)
    if _endpoint_blackholed(server_url):
        return None
    data = _ollama_show(server_url, api_key, model, timeout=5.0, note_blackhole=True)
    # Hosted Ollama: the GGUF max is authoritative (the operator may have capped num_ctx arbitrarily).
    return _ollama_show_context(data, gguf_first=True, minimum=1024) if data is not None else None


def _model_name_suggests_kimi(model: str) -> bool:
    """Kimi family (``kimi-*``, ``moonshotai/*``) — guard against stale 32K underreports."""
    lower = model.lower()
    return lower.startswith("kimi") or "moonshot" in lower


def _model_name_suggests_minimax_m3(model: str) -> bool:
    """MiniMax M3 on any surface — models.dev underreport guard and agent_runtime_helpers cache-control gating."""
    return "minimax-m3" in model.lower()


# Catalog keys added AFTER the model was reachable via a shorter catch-all (or the
# 256K fallback): older builds persisted that smaller value and the step-1 cache hit
# would pin it forever. Only list keys whose catalog value is STRICTLY ABOVE every
# shorter matching key and the 256K fallback — the threshold is inferred from them.
_PRE_CATALOG_STALE_KEYS = frozenset({
    "minimax-m3",  # 1M; "minimax" catch-all persisted 204,800
    "muse-spark-1.3", "muse-spark",  # 1M; pre-entry builds fell through to the 256K fallback
    "grok-4.3", "grok-4.6", "grok-4.7",  # 1M / 500K / 500K; "grok-4" catch-all persisted 256,000
    "grok-4-fast", "grok-4.20",  # 2M; fell through to the 256K fallback
    "qwen3.6-plus",  # 1M; "qwen" catch-all persisted 131,072
    # V4 / V4.1 Flash: 1M. Pre-entry builds matched the family catch-all and persisted 128K.
    "deepseek-flash", "deepseek-v4.1-flash", "deepseek-v4-flash", "deepseek-v4-pro",
    "deepseek-chat", "deepseek-reasoner",
})


def _stale_pre_catalog_cache_entry(model: str, cached: int) -> bool:
    """True when a persisted window is a pre-catalog leftover: the model resolves (longest-key-first) to a
    _PRE_CATALOG_STALE_KEYS key and the cached value is <= the largest shorter matching catch-all (or 256K)."""
    model_lower = model.lower()
    _sync_anthropic_context_rows()
    matches = [(key, value) for key, value in DEFAULT_CONTEXT_LENGTHS.items() if _catalog_key_matches(key, model_lower)]
    if not matches:
        return False
    specific_key, specific_value = max(matches, key=lambda kv: len(kv[0]))
    if specific_key not in _PRE_CATALOG_STALE_KEYS or cached >= specific_value:
        return False
    shorter_values = [v for k, v in matches if len(k) < len(specific_key)]
    return cached <= max(shorter_values, default=DEFAULT_FALLBACK_CONTEXT)


def _model_name_suggests_minimax(model: str) -> bool:
    """MiniMax family (``minimax*``, ``minimaxai/*``) — guard against stale 32K underreports (real: 204.8K)."""
    lower = model.lower()
    return lower.startswith("minimax") or "minimaxai/" in lower


def _model_name_suggests_stale_32k_underreport(model: str) -> bool:
    """Model families known to be wrongly underreported as 32K."""
    return _model_name_suggests_kimi(model) or _model_name_suggests_minimax(model)


def _query_local_context_length(model: str, base_url: str, api_key: str = "") -> Optional[int]:
    """Local-server context probe, short-TTL cached (see _LOCAL_CTX_PROBE_CACHE)."""
    return _memo_local_probe((_strip_provider_prefix(model), base_url.rstrip("/")), lambda: _query_local_context_length_uncached(model, base_url, api_key=api_key))


def _positive_int(value: Any) -> Optional[int]:
    return int(value) if isinstance(value, (int, float)) and value else None


def _lmstudio_context(client, lmstudio_url: str, model: str) -> Optional[int]:
    """LM Studio native /api/v1/models (the OpenAI-compat list omits context);
    loaded-instance config is the runtime value."""
    resp = client.get(f"{lmstudio_url}/api/v1/models")
    if resp.status_code != 200:
        return None
    for m in resp.json().get("models", []):
        if _model_id_matches(m.get("key", ""), model) or _model_id_matches(m.get("id", ""), model):
            return next((ctx for ctx in (_positive_int(inst.get("config", {}).get("context_length")) for inst in m.get("loaded_instances", [])) if ctx is not None), None)
    return None


def _llamacpp_context(client, server_url: str, model: str) -> Optional[int]:
    """llama.cpp /props: the RUNTIME n_ctx, answered by the router even for a not-yet-loaded model
    (while /v1/models has meta=null), so a lazily-loaded model doesn't fall to a family catch-all."""
    import httpx
    for props_path in (f"/props?model={model}", "/props"):
        try:
            resp = client.get(f"{server_url}{props_path}")
        except httpx.HTTPError:
            return None
        if resp.status_code != 200:
            continue
        n_ctx = _positive_int((resp.json().get("default_generation_settings") or {}).get("n_ctx"))
        if n_ctx is not None:
            return n_ctx
    return None


def _openai_models_list_context(client, server_url: str, model: str) -> Optional[int]:
    """/v1/models list: match by id, else the sole model on single-model servers (llama.cpp reports a GGUF path as id)."""
    resp = client.get(f"{server_url}/v1/models")
    if resp.status_code != 200:
        return None
    models_list = resp.json().get("data", [])
    matched = next((m for m in models_list if isinstance(m, dict) and _model_id_matches(m.get("id", ""), model)), None)
    if matched is None and len(models_list) == 1:
        matched = models_list[0]
    if matched is None:
        return None
    # Runtime n_ctx (llama.cpp nests it under meta) beats n_ctx_train, which can exceed what the server allocates.
    sources = [s for s in (matched, matched.get("meta") or {}) if isinstance(s, dict)]
    for reader in (lambda src: _positive_int(src.get("n_ctx")), _context_length_from_model_payload):
        for source in sources:
            ctx = reader(source)
            if ctx is not None:
                return ctx
    return None


def _query_local_context_length_uncached(model: str, base_url: str, api_key: str = "") -> Optional[int]:
    """Query a local server for the model's context length."""
    import httpx
    model = _strip_provider_prefix(model)
    server_url = _server_root(base_url)
    lmstudio_url = _localhost_to_ipv4(_lmstudio_server_root(base_url))
    if _endpoint_blackholed(server_url):
        return None
    try:
        server_type = detect_local_server_type(base_url, api_key=api_key)
    except Exception:
        server_type = None
    def _ollama_ctx(client) -> Optional[int]:
        # Ollama: num_ctx (runtime window) before the GGUF training max, or conversations
        # grow past what Ollama allocated and silently truncate. Matches query_ollama_num_ctx().
        resp = client.post(f"{server_url}/api/show", json={"name": model})
        return _ollama_show_context(resp.json(), gguf_first=False) if resp.status_code == 200 else None
    def _model_detail_ctx(client) -> Optional[int]:
        # LM Studio / vLLM / llama.cpp / Anthropic-compat proxies: /v1/models/{model}.
        # Skipped for unrecognised servers (server_type None, e.g. LiteLLM proxies): they commonly
        # gate this endpoint behind admin auth (#25848) and log an ERROR per probe even though the
        # 401 falls through to the /v1/models list below, which works universally.
        if server_type is None:
            return None
        resp = client.get(f"{server_url}/v1/models/{model}")
        return _context_length_from_model_payload(resp.json()) if resp.status_code == 200 else None
    typed = {
        "ollama": _ollama_ctx,
        "lm-studio": lambda client: _lmstudio_context(client, lmstudio_url, model),
        "llamacpp": lambda client: _llamacpp_context(client, server_url, model),
    }.get(server_type)
    probes = ([typed] if typed else []) + [_model_detail_ctx, lambda client: _openai_models_list_context(client, server_url, model)]
    try:
        with httpx.Client(timeout=3.0, headers=_auth_headers(api_key), verify=model_metadata_http.resolve_verify(base_url)) as client:
            return next((ctx for ctx in (probe(client) for probe in probes) if ctx is not None), None)
    except Exception as exc:
        _note_if_connect_timeout(exc, server_url)
    return None


def _normalize_model_version(model: str) -> str:
    """Dots -> dashes so Nous ids (claude-opus-4-6) compare with OpenRouter's (claude-opus-4.6)."""
    return model.replace(".", "-")


def _query_anthropic_context_length(model: str, base_url: str, api_key: Any) -> Optional[int]:
    """Anthropic /v1/models max_input_tokens; OAuth tokens (sk-ant-oat*) 401 and are skipped.

    ``api_key`` may be a ``key_cmd`` callable token source; the metadata probe never mints — a
    callable is not a Console key, so the lookup is skipped like an OAuth token (#114967).
    """
    if not api_key or not isinstance(api_key, str) or api_key.startswith("sk-ant-oat"):
        return None
    try:
        base = base_url.rstrip("/").removesuffix("/v1")
        headers = {"x-api-key": api_key, "anthropic-version": "2023-06-01"}
        resp = model_metadata_http.get(f"{base}/v1/models?limit=1000", headers=headers, timeout=(5, 10), verify=model_metadata_http.resolve_verify(base_url))
        if resp.status_code != 200:
            return None
        for m in resp.json().get("data", []):
            ctx = m.get("max_input_tokens") if m.get("id") == model else None
            if isinstance(ctx, int) and ctx > 0:
                return ctx
    except Exception as e:
        logger.debug("Anthropic /v1/models query failed: %s", e)
    return None


# Codex OAuth `context_window` values (what Codex enforces — lower than the direct API for the same
# slugs). Fallback when the live probe fails; longest-key-first. gpt-5.3-codex-spark is listed so "gpt-5.3-codex" doesn't win.
_CODEX_OAUTH_CONTEXT_FALLBACK: Dict[str, int] = {
    "gpt-6-astra": 272_000, "gpt-6.1-sol": 272_000, "gpt-6-sol": 272_000, "gpt-6-luna": 272_000,
    # gpt-6.1-terra: the codex-sub catalog advertises context_window=500,000 (2026-11-06, client 0.162.1).
    "gpt-6.1-terra": 500_000,
    # GPT-6.2 (2026-11-17, client_version 0.169.0): sol advertises 500,000, astra 272,000.
    "gpt-6.2-sol": 500_000, "gpt-6.2-astra": 272_000,
    # GPT-6.3 Astra (2026-12-11, listed at client_version >= 0.177.1): context_window 272,000.
    "gpt-6.3-astra": 272_000,
    "gpt-5.1-codex-max": 272_000, "gpt-5.1-codex-mini": 272_000, "gpt-5.3-codex": 272_000,
    "gpt-5.3-codex-spark": 128_000, "gpt-5.2-codex": 272_000, "gpt-5.4-mini": 272_000,
    "gpt-5.6-sol": 272_000, "gpt-5.6-terra": 272_000, "gpt-5.6-luna": 272_000, "gpt-daybreak-blue-latest": 272_000,
    "gpt-5.5": 272_000, "gpt-5.4": 272_000, "gpt-5.2": 272_000, "gpt-5": 272_000,
}
# Codex OAuth advertises 272K for these families but ACCEPTS ~900K+ (verified live; gpt-5.5 and
# gpt-5.4-mini genuinely reject >272K). 900K keeps ≥11K margin. OPT-IN ONLY via explicit ``-900k``
# picker variants (a 900K default burned subscription usage); the suffix is stripped before the wire.
# The bump fires ONLY when the resolved value is exactly the stale 272,000. ``gpt-5.6`` and the gpt-6
# tiers are FAMILY PREFIXES so dated snapshots (``gpt-6-sol-2026-09-22``) inherit the bump (``-pro`` slugs
# aren't routable on Codex); ``gpt-5.4`` is EXACT because gpt-5.4-mini enforces 272K. The gpt-6 tiers
# carry the 5.6 verdict forward: they replace Sol/Terra/Luna on the same Codex route, and the live
# catalog's ``max_context_window`` still caps the bump (#105443) if it publishes a lower ceiling.
_CODEX_OAUTH_VERIFIED_ABOVE_ADVERTISED_PREFIXES: Dict[str, int] = {
    "gpt-5.6": 900_000,   # sol / terra / luna — all three verified live at 900K
}
_CODEX_OAUTH_VERIFIED_ABOVE_ADVERTISED_EXACT: Dict[str, int] = {
    "gpt-5.4": 900_000, "gpt-daybreak-blue-latest": 900_000,
    # GPT-6 Astra advertises 272K on the codex-sub catalog but reports max_context_window=872,000
    # (measured 2026-09-04). GPT-6 Sol/Luna: same shape, measured 2026-09-22 against
    # chatgpt.com/backend-api/codex/models (client_version=0.156.0) — context_window=272,000,
    # max_context_window=872,000 for both. Listed EXACTLY, not under a "gpt-6" family prefix: each
    # gpt-6 slug earns its entry by its own catalog measurement, so an unprobed future gpt-6
    # descendant can never inherit this cap (fork measurement; it supersedes upstream's carried-forward
    # 900K 5.6 verdict, which the catalog ceiling would reject).
    "gpt-6-astra": 872_000, "gpt-6-sol": 872_000, "gpt-6-luna": 872_000,
    # GPT-6.1 Sol: the codex-sub catalog did NOT list the slug at measurement time (no catalog
    # max_context_window). Measured by request bisection against chatgpt.com/backend-api/codex/responses
    # on 2026-09-30: 921,028 input tokens accepted, 921,998 rejected (context_length_exceeded) ->
    # 922,000 hard input ceiling (models.dev: 1,050,000 = 922,000 input + 128,000 output). 900K keeps
    # the >=11K margin rule. EXACT: no prefix, so -pro/-fast/other 6.1 descendants never inherit it.
    "gpt-6.1-sol": 900_000,
    # GPT-6.1 Terra: codex-sub catalog context_window=500,000, max_context_window=872,000 (2026-11-06,
    # client_version 0.162.1, all 3 accounts). Live request on chatgpt.com/backend-api/codex/responses:
    # 832,408 input tokens accepted, needle recalled. EXACT, like the other gpt-6 tiers.
    "gpt-6.1-terra": 872_000,
    # GPT-6.2 Sol / Astra: catalog context_window 500,000 / 272,000, max_context_window 872,000 for both
    # (2026-11-17, client_version 0.169.0). Request bisection on chatgpt.com/backend-api/codex/responses,
    # identical for both ids: 918,028 input tokens accepted, 925,028 rejected (context_length_exceeded),
    # the same ~922,000 ceiling as gpt-6.1-sol. 900K keeps the >=11K margin. EXACT entries. A live catalog
    # that still publishes max_context_window 872,000 caps the bump there (#105443).
    "gpt-6.2-sol": 900_000, "gpt-6.2-astra": 900_000,
    # GPT-6.3 Astra: catalog context_window 272,000, max_context_window 872,000 (2026-12-11). Request
    # bisection on the codex responses endpoint: 918,028 accepted, 925,028 rejected. 900K, EXACT.
    "gpt-6.3-astra": 900_000,
}
_CODEX_OAUTH_STALE_ADVERTISED_CTX = 272_000  # the only advertised value the bump may override
# Slugs whose catalog advertises a NON-272K value that is still below the verified cap. Measured
# 2026-11-06 (client_version 0.162.1): gpt-6.1-terra and gpt-6.1-sol both advertise 500K with
# max_context_window 872K (terra accepted an 832,408-token request). The bump may override exactly that value.
# gpt-6.2-sol also advertises 500K (2026-11-17, client_version 0.169.0); gpt-6.2-astra advertises 272K.
_CODEX_OAUTH_STALE_ADVERTISED_EXACT: Dict[str, int] = {
    "gpt-6.1-terra": 500_000, "gpt-6.1-sol": 500_000, "gpt-6.2-sol": 500_000,
}
CODEX_CONTEXT_VARIANT_SUFFIX = "-900k"  # picker-only opt-in suffix; never sent on the wire
# The ONLY bases eligible for ``-900k``: routable, live-verified. No family prefixing (it would synthesize
# dead ``-pro`` variants); dated snapshots of the routable 5.6 bases are allowed. gpt-daybreak-blue-latest is a verified Sol alias.
# The gpt-6 tiers are EXACT entries (no dated-snapshot matching): each earns its place by its own catalog measurement.
_CODEX_900K_SNAPSHOT_BASES = ("gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna")
_CODEX_900K_ELIGIBLE_BASES = frozenset({
    *_CODEX_900K_SNAPSHOT_BASES, "gpt-5.4", "gpt-daybreak-blue-latest",
    "gpt-6-astra", "gpt-6-sol", "gpt-6-luna",  # measured max_context_window 872,000
    "gpt-6.1-sol",  # measured ceiling 922,000 (2026-09-30 bisection)
    "gpt-6.1-terra",  # catalog max_context_window 872,000; 832,408-token request OK (2026-11-06)
    "gpt-6.2-sol", "gpt-6.2-astra",  # 918,028-token request OK, 925,028 rejected (2026-11-17)
    "gpt-6.3-astra",  # 918,028-token request OK, 925,028 rejected (2026-12-11)
})
_CODEX_900K_SNAPSHOT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _bare_codex_slug(model: Optional[str]) -> str:
    """Lowercased slug without ``vendor/`` (display/auxiliary callers pass ``openai/gpt-5.6-sol-900k``).

    Display/auxiliary callers pass ids like ``openai/gpt-5.6-sol-900k``; the main-agent path normalizes the
    namespace away earlier, but this resolver must accept both shapes (#92797 review).
    """
    return (model or "").strip().lower().rsplit("/", 1)[-1]


def is_codex_900k_base(model: Optional[str]) -> bool:
    """Single source of truth for ``-900k`` eligibility (picker, resolution, /model validation, wire stripping)."""
    slug = _bare_codex_slug(model)
    if not slug or slug.endswith(CODEX_CONTEXT_VARIANT_SUFFIX):
        return False
    # Dated snapshots of the routable tier bases (gpt-5.6-sol-2026-07-09, gpt-6-sol-2026-09-22) also qualify.
    return slug in _CODEX_900K_ELIGIBLE_BASES or any(
        slug.startswith(base + "-") and _CODEX_900K_SNAPSHOT_RE.match(slug[len(base) + 1:]) for base in _CODEX_900K_SNAPSHOT_BASES
    )


def _codex_variant_base(model: Optional[str]) -> Optional[str]:
    """Lowercased eligible base of a VALID ``-900k`` variant, else None (``gpt-5.5-900k`` is an invalid alias)."""
    slug = _bare_codex_slug(model)
    base = slug[: -len(CODEX_CONTEXT_VARIANT_SUFFIX)] if slug.endswith(CODEX_CONTEXT_VARIANT_SUFFIX) else None
    return base if base is not None and is_codex_900k_base(base) else None


#: The registry row's Codex lane key (``lane_context.codex-oauth``, hermes-home ``model-registry.py``). It is the
#: window the Codex backend enforces, so every route that reaches that backend reads it: openai-codex, a
#: ``codex_subscription_backend`` proxy (cpa) and a custom ``codex_responses`` route.
CODEX_LANE_CONTEXT_KEY = "codex-oauth"


class _RowCodexLane(NamedTuple):
    advertised: Optional[int]
    verified: Optional[int]


def _row_codex_lane(model: Optional[str]) -> Optional[_RowCodexLane]:
    """``lane_context.codex-oauth`` of a NON-built-in id's registry row, else None.

    A built-in id never reads a row (:func:`agent.model_identity.model_identity`). The entry is read whole: a
    value that is not a positive integer (or a non-object entry) makes the row carry no Codex window, so every
    answer for the id is main's. A slot name resolves first. A ``-900k`` spelling never reads a row: the row
    gives the canonical id (and its slots) a window, it does not create a ``-900k`` alias.
    """
    slug = _bare_codex_slug(model)
    if not slug or slug.endswith(CODEX_CONTEXT_VARIANT_SUFFIX):
        return None
    try:
        from agent.model_identity import model_identity

        row = model_identity(model).row
        lanes = row.get("lane_context") if row else None
        entry = lanes.get(CODEX_LANE_CONTEXT_KEY) if isinstance(lanes, Mapping) else None
        if not isinstance(entry, Mapping) or not entry:
            return None
        values = {}
        for key in ("advertised", "verified"):
            value = entry.get(key)
            if value is None and key not in entry:
                values[key] = None
            elif isinstance(value, int) and not isinstance(value, bool) and value > 0:
                values[key] = value
            else:
                return None  # malformed: the whole entry is ignored
        if values["advertised"] is None and values["verified"] is None:
            return None
        return _RowCodexLane(**values)
    except Exception:
        logger.debug("registry lane_context read failed for %r", model, exc_info=True)
        return None


def _row_codex_large_window(model: Optional[str]) -> Optional[int]:
    """The row's verified Codex window for a NON-built-in canonical id or slot when it is above the advertised one,
    else None. Used for the bare id under the ``large`` policy only; it makes no ``-900k`` alias."""
    lane = _row_codex_lane(model)
    return lane.verified if lane and lane.verified and lane.verified > (lane.advertised or 0) else None


def is_codex_context_variant(model: Optional[str]) -> bool:
    """Suffix AND eligible base — ``gpt-5.5-900k`` is an invalid alias, not a variant."""
    return _codex_variant_base(model) is not None


def strip_codex_context_variant_suffix(model: Optional[str]) -> str:
    """Wire-safe slug with a VALID ``-900k`` suffix removed (vendor prefix kept); an ineligible alias is
    returned unchanged so it fails honestly at the API instead of running as another model."""
    raw = (model or "").strip()
    return raw[: -len(CODEX_CONTEXT_VARIANT_SUFFIX)] if _codex_variant_base(raw) is not None else raw


def has_codex_context_variant(model_bare: str) -> bool:
    """Picker-side alias of :func:`is_codex_900k_base`."""
    return is_codex_900k_base(model_bare)


# ``model.codex_context_policy`` (config.yaml) — which window an ELIGIBLE
# Codex slug resolves to (Ace 2026-09-30 11:17 PT, "big window by default
# forever"; card t_73689428):
#   large      (default when absent) — a BARE eligible slug (``gpt-6-sol``)
#              resolves to its live-verified large window; the ``-900k``
#              picker suffix is a legacy alias for the SAME window.
#   advertised — upstream's opt-in behaviour: bare slugs keep the advertised
#              272K and only explicit ``-900k`` variants get the verified cap.
# Nothing changes on the wire in either mode (bare slug is sent bare, the
# ``-900k`` alias is stripped). Read from the ACTIVE config.yaml (root, or
# the profile's own config under a profile home) so one agent can be flipped
# back alone:  hermes config set model.codex_context_policy advertised
# The read goes through the merged ``load_config_readonly()`` view, so an
# administrator's managed-scope config.yaml wins over the user file and
# ``${VAR}`` references expand (t_27a85d2c). WHEN AN EDIT TAKES EFFECT: every
# fresh resolve sees it (new sessions, new agents, the /model picker), but an
# agent that is already running keeps the window it resolved at agent init
# (compressor threshold, 85% autoraise, LCM cap) until a new session or a
# restart; a /model switch re-resolves the window for the new route.
# Deliberate: those values are derived together once per agent, so a
# mid-session re-read would leave them disagreeing.
CODEX_CONTEXT_POLICY_LARGE = "large"
CODEX_CONTEXT_POLICY_ADVERTISED = "advertised"
_CODEX_CONTEXT_POLICIES = frozenset(
    {CODEX_CONTEXT_POLICY_LARGE, CODEX_CONTEXT_POLICY_ADVERTISED}
)
CODEX_CONTEXT_POLICY_DEFAULT = CODEX_CONTEXT_POLICY_LARGE


def _codex_context_policy_from_config() -> str:
    """Read ``model.codex_context_policy`` from the active merged config.

    Uses ``load_config_readonly()`` (cached on the user AND managed-scope
    file signatures, no deepcopy), NOT the raw user file: a managed-scope
    value must override the user's, and ``${VAR}`` values must expand, exactly
    as for every other behavioural config read.

    Absent, unreadable, or unrecognised values fall back to the default
    (``large``). A legacy string-shaped ``model:`` key has no sub-keys and
    therefore also resolves to the default.
    """
    try:
        from hermes_cli.config import load_config_readonly

        cfg = load_config_readonly()
    except Exception:
        return CODEX_CONTEXT_POLICY_DEFAULT
    model_cfg = cfg.get("model") if isinstance(cfg, dict) else None
    raw = model_cfg.get("codex_context_policy") if isinstance(model_cfg, dict) else None
    if raw is None:
        return CODEX_CONTEXT_POLICY_DEFAULT
    value = str(raw).strip().lower()
    if value in _CODEX_CONTEXT_POLICIES:
        return value
    logger.warning(
        "Unknown model.codex_context_policy %r (expected 'large' or "
        "'advertised'); using %r",
        raw, CODEX_CONTEXT_POLICY_DEFAULT,
    )
    return CODEX_CONTEXT_POLICY_DEFAULT


def codex_context_policy() -> str:
    """Active ``model.codex_context_policy``: ``"large"`` or ``"advertised"``."""
    return _codex_context_policy_from_config()


def codex_uses_large_window(model: Optional[str]) -> bool:
    """True when *model* resolves to the live-verified large Codex window.

    A VALID ``-900k`` variant always does (legacy alias). A bare ELIGIBLE
    base slug does under the default ``large`` policy. Ineligible slugs
    (``gpt-5.5``, ``gpt-5.4-mini``, ``-pro``) and ineligible aliases
    (``gpt-5.5-900k``) never do. Single predicate for every consumer that
    must agree with the context resolver (compaction autoraise, LCM cap).
    """
    if is_codex_context_variant(model):
        return True
    return (
        codex_context_policy() == CODEX_CONTEXT_POLICY_LARGE
        and (is_codex_900k_base(model) or _row_codex_large_window(model) is not None)
    )


def _verified_codex_ctx_for_slug(model_bare: str) -> Optional[int]:
    """Live-verified cap for a large-window slug, or ``None``.

    Under ``model.codex_context_policy: large`` (default) an eligible BARE
    slug and its VALID ``-900k`` alias both resolve to the verified cap.
    Under ``advertised`` only valid ``-900k`` variants do; base slugs keep
    the advertised 272K. Ineligible slugs and aliases (``gpt-5.5-900k``)
    never resolve here.
    """
    base = _codex_variant_base(model_bare)
    if base is None:
        slug = _bare_codex_slug(model_bare)
        if codex_context_policy() == CODEX_CONTEXT_POLICY_LARGE and is_codex_900k_base(slug):
            base = slug
        elif codex_context_policy() == CODEX_CONTEXT_POLICY_LARGE:
            return _row_codex_large_window(slug)  # a NON-built-in id's registry row; no -900k alias
        else:
            return None
    exact = _CODEX_OAUTH_VERIFIED_ABOVE_ADVERTISED_EXACT.get(base)
    if exact is not None:
        return exact
    return next((ctx for key, ctx in _CODEX_OAUTH_VERIFIED_ABOVE_ADVERTISED_PREFIXES.items() if base == key or base.startswith((key + "-", key + "."))), None)


_codex_oauth_context_cache: Dict[str, Tuple[Dict[str, int], float]] = {}
# ``{slug: max_context_window}`` from the same fetch, keyed by the same token fingerprint. Only the
# opted-in ``-900k`` bump reads it (#105443); a catalog without the field leaves the entry empty.
_codex_oauth_max_context_cache: Dict[str, Dict[str, int]] = {}
_CODEX_OAUTH_CONTEXT_CACHE_TTL = 3600  # 1 hour
_CODEX_OAUTH_CONTEXT_NEGATIVE_TTL = 300  # a probe that found no catalog is retried after 5 minutes; must stay < TTL
# The Codex models endpoint reads ``client_version`` as a Codex CLI compatibility version and
# hides models whose ``minimal_client_version`` is newer. "0.0.0" used to be the ungated sentinel
# returning the whole account catalog, but since the GPT-6 Sol/Luna rollout it returns a FROZEN
# legacy list (astra + the 5.6 trio) while any version at or above the newest
# ``minimal_client_version`` (0.155.0, 1.0.0, 99.0.0 alike, live 2026-09-22) returns everything the
# account is entitled to (#119412). So ask as the newest possible client first and keep "0.0.0" as
# the fallback for the day the backend rejects out-of-sequence versions again (it used to return an
# empty catalog for them; omitting the parameter is HTTP 400).
CODEX_MODELS_CATALOG_ENDPOINT = "https://chatgpt.com/backend-api/codex/models"
CODEX_NEWEST_CLIENT_VERSION = "99.0.0"
CODEX_UNGATED_CLIENT_VERSION = "0.0.0"


def _codex_catalog_urls(base_url: str = "") -> Tuple[str, ...]:
    """Catalog URLs against ``base_url`` when it names a Codex-compatible gateway, else the
    hard-coded endpoint. A custom base's credential belongs to that service — sending it to
    chatgpt.com (or fetching the direct catalog behind a gateway's back) is wrong (#121486)."""
    base = (base_url or "").strip().rstrip("/")
    endpoint = f"{base}/models" if base else CODEX_MODELS_CATALOG_ENDPOINT
    return tuple(
        f"{endpoint}?client_version={v}"
        for v in (CODEX_NEWEST_CLIENT_VERSION, CODEX_UNGATED_CLIENT_VERSION)
    )


CODEX_MODELS_CATALOG_URLS = _codex_catalog_urls()


def _codex_catalog_probe_allowed(access_token: str, base_url: str = "") -> bool:
    """Whether a catalog probe may carry ``access_token`` to ``base_url``'s ``/models``.

    The caller binds ``base_url`` to the credential's own route, so a custom gateway is asked with
    its own key (opaque or JWT). chatgpt.com only accepts ChatGPT OAuth access tokens — JWTs — so a
    non-JWT credential aimed there is a gateway key composed with the wrong host: refuse it
    (defense in depth, mirroring ``_probe_codex_quota_restored``'s gate; #121486).
    """
    if not access_token:
        return False
    base = (base_url or "").strip() or CODEX_MODELS_CATALOG_ENDPOINT
    if not base_url_host_matches(base, "chatgpt.com"):
        return True
    from hermes_cli.auth_constants import _decode_jwt_claims
    return bool(_decode_jwt_claims(access_token))


def fetch_codex_catalog_entries(get: Callable[[str], Any], base_url: str = "") -> Tuple[List[Any], Optional[int]]:
    """``(models, last_status)`` from the first catalog URL that answers HTTP 200 with a non-empty
    ``models`` list; ``get(url)`` is any client returning an object with ``status_code``/``json()``.
    An empty or non-200 answer on the newest-client URL falls through to the ``0.0.0`` sentinel."""
    status: Optional[int] = None
    for url in _codex_catalog_urls(base_url):
        resp = get(url)
        status = resp.status_code
        if status != 200:
            continue
        data = resp.json()
        entries = data.get("models") if isinstance(data, dict) else None
        if isinstance(entries, list) and entries:
            return entries, status
    return [], status


def _extract_chatgpt_account_id(access_token: str) -> Optional[str]:
    """Account header value for the per-account Codex model catalog (single parser in hermes_cli.auth)."""
    from hermes_cli.auth import get_codex_account_id

    return get_codex_account_id(access_token)


def _codex_oauth_token_fingerprint(access_token: str, base_url: str = "") -> str:
    """Non-secret cache key for a Codex OAuth access token (plus the base it was probed against —
    a gateway's catalog can differ from chatgpt.com's for the same forwarded token)."""
    return hashlib.sha256(f"{access_token}\n{(base_url or '').strip().rstrip('/')}".encode("utf-8")).hexdigest()[:16]


def _remember_no_codex_catalog(cache_key: str) -> None:
    """A probe that found no catalog (down, non-200, not Codex-shaped) is remembered briefly: context
    resolution runs on init, /status, aux and @-reference turns, and each miss can block ~30s. The entry is
    stamped as if cached ``TTL - NEGATIVE_TTL`` ago, so the shared freshness check expires it after
    ``_CODEX_OAUTH_CONTEXT_NEGATIVE_TTL``. A fresh catalog a concurrent probe just stored is kept, and the
    max cache is left alone so an observed cap survives."""
    now = time.time()
    current = _codex_oauth_context_cache.get(cache_key)
    if current is not None and current[0] and now - current[1] < _CODEX_OAUTH_CONTEXT_CACHE_TTL:
        return
    _codex_oauth_context_cache[cache_key] = ({}, now - _CODEX_OAUTH_CONTEXT_CACHE_TTL + _CODEX_OAUTH_CONTEXT_NEGATIVE_TTL)


def _fetch_codex_oauth_context_lengths_with_source(access_token: str, base_url: str = "") -> Tuple[Dict[str, int], bool]:
    """Codex catalogue ``{slug: context_window}`` plus whether it came from HTTP. Cached per token
    fingerprint (windows vary by entitlement); ``max_context_window`` lands in
    ``_codex_oauth_max_context_cache`` under the same key. An in-process hit reports False: not a
    fresh provider confirmation, must not drive persistent writes."""
    if not _codex_catalog_probe_allowed(access_token, base_url):
        return {}, False
    now = time.time()
    cache_key = _codex_oauth_token_fingerprint(access_token, base_url)
    cached = _codex_oauth_context_cache.get(cache_key)
    if cached is not None and now - cached[1] < _CODEX_OAUTH_CONTEXT_CACHE_TTL:
        return cached[0], False
    # Without ChatGPT-Account-ID /backend-api/codex/models returns ``{"models":[]}`` (HTTP 200) and
    # the probe silently falls back; residency-enforced workspaces 401 without the residency header.
    from agent.codex_headers import codex_account_headers
    headers = {"Authorization": f"Bearer {access_token}", **codex_account_headers(access_token)}
    try:
        entries, status = fetch_codex_catalog_entries(
            lambda url: model_metadata_http.get(url, headers=headers, timeout=(5, 10), verify=model_metadata_http.resolve_verify()),
            base_url=base_url,
        )
        if status != 200:
            logger.debug("Codex /models probe returned HTTP %s; falling back to hardcoded defaults", status)
            _remember_no_codex_catalog(cache_key)
            return {}, False
    except Exception as exc:
        logger.debug("Codex /models probe failed: %s", exc)
        _remember_no_codex_catalog(cache_key)
        return {}, False
    result: Dict[str, int] = {}
    max_result: Dict[str, int] = {}
    for item in entries:
        slug, ctx, max_ctx = (item.get("slug"), item.get("context_window"), item.get("max_context_window")) if isinstance(item, dict) else (None, None, None)
        if isinstance(slug, str) and isinstance(ctx, int) and ctx > 0:
            result[slug.strip()] = ctx
            if isinstance(max_ctx, int) and max_ctx > 0:
                max_result[slug.strip()] = max_ctx
    if not result:
        _remember_no_codex_catalog(cache_key)
        return {}, False
    # Max first: a reader that sees the fresh context entry must also see its cap.
    _codex_oauth_max_context_cache[cache_key] = max_result
    _codex_oauth_context_cache[cache_key] = (result, now)
    return result, True


def _codex_catalog_key(keys, slug: str) -> Optional[str]:
    """The catalog key for ``slug``: exact, then case-insensitive in case casing drifts."""
    return slug if slug in keys else next((k for k in keys if k.lower() == slug.lower()), None)


def _cached_codex_catalog_max(access_token: str, base_url: str, slug: str) -> Optional[int]:
    """``max_context_window`` the catalog behind ``(access_token, base_url)`` last published for ``slug``."""
    published = _codex_oauth_max_context_cache.get(_codex_oauth_token_fingerprint(access_token, base_url), {})
    return published.get(_codex_catalog_key(published, slug))


def _resolve_codex_oauth_context_length_with_source(model: str, access_token: str = "", base_url: str = "") -> Tuple[Optional[int], str]:
    """``(context_length, source)`` for a Codex OAuth slug. source: "live" (fresh authenticated probe —
    the only one eligible for persistent writes), "memory" (same-token in-process hit), "fallback"
    (static table), or "" when unresolved."""
    model_bare = _strip_provider_prefix(model).strip()
    if not model_bare:
        return None, ""
    def _apply_verified_bump(ctx: int, source: str, catalog_max: Optional[int] = None) -> Tuple[int, str]:
        """Lift an EXACT stale 272K advertisement to the verified cap for eligible slugs per
        ``model.codex_context_policy`` (bare + ``-900k`` under ``large``; ``-900k`` only under
        ``advertised``), never above the catalog's own ``max_context_window`` when it publishes one (#105443)."""
        bumped = _verified_codex_ctx_for_slug(model_bare)
        stale = (_CODEX_OAUTH_STALE_ADVERTISED_CTX,
                 _CODEX_OAUTH_STALE_ADVERTISED_EXACT.get(lookup_bare.lower(), _CODEX_OAUTH_STALE_ADVERTISED_CTX))
        if row_lane is not None and row_lane.advertised:
            stale = (row_lane.advertised,)  # the row's advertised value is the only one it may raise
        if bumped is not None and ctx in stale:
            bumped = min(bumped, catalog_max) if catalog_max else bumped
            if row_lane is not None:  # a registry row never lowers the advertised window
                bumped = max(bumped, ctx)
            logger.debug("Codex OAuth context for %s: advertised %d raised to live-verified %d", model_bare, ctx, bumped)
            return bumped, source
        return ctx, source
    # The Codex catalog only knows the base slug (no -900k, no vendor/).
    # ``-900k`` variants are Hermes picker aliases — the Codex catalog only knows the base slug, so resolve
    # against the stripped id. Also drop any ``vendor/`` namespace (``openai/gpt-5.6-sol-900k``): the
    # main-agent path normalizes it away before reaching here, but display/auxiliary callers pass it through
    # (#92797 review).
    lookup_bare = _bare_codex_slug(strip_codex_context_variant_suffix(model_bare))
    # A NON-built-in id's registry row (lane_context.codex-oauth) is its Codex window: the built-in substring
    # table is not consulted for it. Built-in ids never read a row.
    row_lane = _row_codex_lane(strip_codex_context_variant_suffix(model_bare))
    catalog_max = None
    if access_token:
        live, fresh_probe = _fetch_codex_oauth_context_lengths_with_source(access_token, base_url=base_url)
        # Read after the fetch; a failed refresh past the TTL keeps the cap already observed.
        catalog_max = _cached_codex_catalog_max(access_token, base_url, lookup_bare)
        slug = _codex_catalog_key(live, lookup_bare)
        if slug is not None:
            return _apply_verified_bump(live[slug], "live" if fresh_probe else "memory", catalog_max)
    if row_lane is not None:
        if row_lane.advertised:
            return _apply_verified_bump(row_lane.advertised, "fallback", catalog_max)
        verified = _verified_codex_ctx_for_slug(model_bare)  # a row with only `verified`: large policy
        if verified:
            return (min(verified, catalog_max) if catalog_max else verified), "fallback"
    hit = _longest_key_match(_CODEX_OAUTH_CONTEXT_FALLBACK, lookup_bare.lower())
    return _apply_verified_bump(hit[1], "fallback", catalog_max) if hit else (None, "")


def _resolve_codex_oauth_context_length(
    model: str, access_token: str = "", base_url: str = ""
) -> Optional[int]:
    """Resolve a Codex OAuth model's context length (compatibility wrapper, fork API)."""
    context_length, _source = _resolve_codex_oauth_context_length_with_source(
        model, access_token=access_token, base_url=base_url,
    )
    return context_length


def provider_serves_codex_subscription(provider: Optional[str]) -> bool:
    """True when *provider* serves Codex-family slugs from a Codex subscription.

    ``openai-codex`` always does. Any other provider opts in through its
    profile's ``codex_subscription_backend`` capability flag (e.g. the ``cpa``
    CLIProxyAPI lane, which fronts the SAME ChatGPT/Codex tokens): the backend
    enforces the Codex window, not the API platform's 1.05M (t_c1403b02).
    """
    p = (provider or "").strip().lower()
    if not p:
        return False
    if p == "openai-codex":
        return True
    try:
        from providers import get_provider_profile

        profile = get_provider_profile(p)
    except Exception:
        return False
    return bool(getattr(profile, "codex_subscription_backend", False))


def _resolve_nous_context_length(model: str, base_url: str = "", api_key: str = "") -> Tuple[Optional[int], str]:
    """``(context_length, source)`` for a Nous Portal model: portal /v1/models is authoritative
    ("portal"). Fallback matches OR's prefixed ids against the bare Nous id with dot/dash
    normalisation ("openrouter" — callers must NOT persist it, or a portal blip freezes the wrong value)."""
    if base_url:
        portal_ctx = _resolve_endpoint_context_length(model, base_url, api_key=api_key)
        if portal_ctx is not None:
            return portal_ctx, "portal"
    metadata = fetch_model_metadata()
    def _safe_ctx(or_id: str, entry: dict) -> Optional[int]:
        """Context length minus the known stale 32K underreports (same guard as step 6)."""
        ctx = entry.get("context_length")
        if ctx is not None and ctx <= 32768 and _model_name_suggests_stale_32k_underreport(or_id):
            logger.info("Rejecting OpenRouter metadata context=%s for %r (known 32K underreport, Nous path); falling through to hardcoded defaults", ctx, or_id)
            return None
        return ctx
    model_lower, normalized = model.lower(), _normalize_model_version(model).lower()
    def _pairs(or_id: str):
        bare = or_id.split("/", 1)[1] if "/" in or_id else or_id
        return ((bare.lower(), model_lower), (_normalize_model_version(bare).lower(), normalized))
    def _exact(or_id: str) -> bool:
        return any(candidate == query for candidate, query in _pairs(or_id))
    def _prefix(or_id: str) -> bool:
        return any(candidate.startswith(query) and (len(candidate) == len(query) or candidate[len(query)] in "-:.") for candidate, query in _pairs(or_id))
    # Direct id, then exact bare-id match (with dot/dash normalisation), then prefix match on a
    # separator boundary — separate passes so any exact hit beats every prefix hit.
    for matcher in (lambda or_id: or_id == model, _exact, _prefix):
        for or_id, entry in metadata.items():
            ctx = _safe_ctx(or_id, entry) if matcher(or_id) else None
            if ctx is not None:
                return ctx, "openrouter"
    return None, ""


def _validate_cached_context_length(
    model: str, base_url: str, cached: int, *, api_key: str = "", provider: str = "",
) -> Optional[int]:
    """Step 1 of get_model_context_length: accept, repair, or drop a persisted entry. Returns the
    value to use, or None to fall through to live resolution. Order matters: a value must be
    rejected as bogus before any provider-specific handling."""
    # Drop rules: (predicate, log level, message, shown value). 0/negative is always a bug (`0 is not
    # None` would hand the compressor a zero window); Kimi/MiniMax are underreported as 32K by stale
    # third-party metadata; pre-catalog leftovers persisted a shorter catch-all (see _PRE_CATALOG_STALE_KEYS).
    drop_rules = (
        (cached <= 0, logger.warning, "Dropping non-positive cache entry %s@%s -> %s; re-resolving", cached),
        (cached <= 32768 and _model_name_suggests_stale_32k_underreport(model), logger.info,
         "Dropping stale cached context entry %s@%s -> %s (known 32K underreport); re-resolving via hardcoded defaults", f"{cached:,}"),
        (_stale_pre_catalog_cache_entry(model, cached), logger.info,
         "Dropping stale pre-catalog cache entry %s@%s -> %s; re-resolving via hardcoded defaults", f"{cached:,}"),
    )
    for hit, log, msg, shown in drop_rules:
        if hit:
            log(msg, model, base_url, shown)
            _invalidate_cached_context_length(model, base_url)
            return None
    # Nous Portal: /v1/models is authoritative. Bypass (don't drop) the cache so step
    # 5b reconciles OR-seeded entries without touching disk when the portal is down.
    if _infer_provider_from_url(base_url) == "nous":
        logger.debug("Bypassing persistent cache for %s@%s (Nous portal authoritative)", model, base_url)
        return None

    # For local endpoints, run the probe that respects configured Modelfile context values first.
    # _query_local_context_length prefers num_ctx from Modelfile, while _query_ollama_api_show returns the
    # GGUF training max first which can be larger and would create a false-safe window for compression
    # (#63122). Non-local endpoints preserve the existing GGUF-first behavior.
    # A Claude relay lane (claude-alr, claude-apx-7 ...) listens on loopback but fronts the Anthropic
    # API, whose window for a given id does not change the way a restarted local server's can, so its
    # persisted value is used without the live re-probe (that probe cost up to 3 s per resolution).
    if is_local_endpoint(base_url):
        from agent.relay_lanes import is_relay_backed
        if is_relay_backed(provider):
            return cached
        return _reconcile_local_cached_context_length(model, base_url, cached, api_key=api_key)

    # Aggregator providers use cross-provider models.dev metadata because they front models from
    # multiple upstream vendors (step 7b). Reconcile their persisted rows here too: otherwise a value
    # cached before that lookup existed wins at step 1 forever and the fixed resolver is unreachable.
    # Dedicated provider resolvers and local servers remain authoritative for provider-imposed /
    # runtime-loaded limits and must not be widened.
    normalized_provider = (provider or "").strip().lower()
    if normalized_provider and normalized_provider not in {"bedrock", "custom", "gmi", "moa", "nous"}:
        from agent.models_dev import PROVIDER_TO_MODELS_DEV, lookup_models_dev_context_any_provider

        if normalized_provider not in PROVIDER_TO_MODELS_DEV:
            registry_ctx = lookup_models_dev_context_any_provider(model)
            # Self-heal stale underreports only. A community registry can transiently lag or
            # understate a model; never let that lower a larger value already persisted for this endpoint.
            if registry_ctx and registry_ctx > cached:
                logger.info(
                    "Refreshing stale aggregator cache entry %s@%s: %s -> %s",
                    model, base_url, f"{cached:,}", f"{registry_ctx:,}",
                )
                save_context_length(model, base_url, registry_ctx)
                return registry_ctx
    return cached


def _bedrock_probe_failed_recently(key: tuple) -> bool:
    """Prune expired failures and check this home/endpoint/model/region's cooldown."""
    now = time.monotonic()
    for memo_key, failed_at in list(_BEDROCK_PROBE_FAILURE_CACHE.items()):
        if now - failed_at >= _BEDROCK_PROBE_FAILURE_TTL_SECONDS:
            _BEDROCK_PROBE_FAILURE_CACHE.pop(memo_key, None)
    return key in _BEDROCK_PROBE_FAILURE_CACHE


def _is_bedrock_context(base_url: str, provider: str = "") -> bool:
    return provider == "bedrock" or bool(
        base_url and base_url_hostname(base_url).startswith("bedrock-runtime.")
        and base_url_host_matches(base_url, "amazonaws.com")
    )


def _resolve_bedrock_context_length(model: str, base_url: str) -> Optional[int]:
    """Step 1b: Bedrock static table + one cached live probe (Bedrock exposes no context window via
    metadata APIs); None when boto3 is absent. Only provider-confirmed windows from a probe
    or runtime error are reused. The table answers a call, never the cache. Keys use base_url,
    or synthetic bedrock:// when absent, consistently with provider-error writers."""
    try:
        from agent.bedrock_adapter import get_bedrock_context_length, probe_bedrock_context_length, resolve_bedrock_region
    except ImportError:
        return None  # boto3 not installed — fall through to generic resolution
    cache_key_url = base_url or "bedrock://"
    cached = get_cached_context_length(model, cache_key_url, bedrock_confirmed=True)
    if cached is not None and cached > 0:
        return cached
    # Legacy scalars have no trustworthy source. Ignore them until a successful
    # probe replaces them; deleting here could erase a concurrent confirmed write
    # or reset the failure cooldown repeatedly when the cache is read-only.
    # Region from the base_url host first, then the standard AWS chain. An empty region disables probing (table only).
    _m = re.search(r"bedrock-runtime\.([a-z0-9-]+)\.", base_url) if base_url else None
    region = _m.group(1) if _m else ""
    if not region:
        with contextlib.suppress(Exception):
            region = resolve_bedrock_region()
    from hermes_constants import hermes_home_key
    memo_key = (hermes_home_key(), cache_key_url.rstrip('/'), model, region)
    if region and not _bedrock_probe_failed_recently(memo_key):
        probed = probe_bedrock_context_length(model, region)
        if probed:
            # The probe is the only authoritative source, so it is the only thing worth persisting:
            # a table fallback written here would be served forever (this branch runs before it),
            # and the probe would never be consulted for the model again.
            save_provider_context_length(model, cache_key_url, probed, provider="bedrock")
            _BEDROCK_PROBE_FAILURE_CACHE.pop(memo_key, None)  # success ends the failure window
            return probed
        _BEDROCK_PROBE_FAILURE_CACHE[memo_key] = time.monotonic()
    return get_bedrock_context_length(model, probe=False)  # static table / default: answers this call only


def _resolve_custom_endpoint_context_length(model: str, base_url: str, api_key: str, provider: str) -> int:
    """Steps 2-3 for a truly custom endpoint: /models, local probes, Ollama /api/show, catalog, default."""
    context_length = _resolve_endpoint_context_length(model, base_url, api_key=api_key)
    if context_length is not None:
        return context_length
    # Local endpoints: the num_ctx-aware probe first — _query_ollama_api_show is GGUF-first, which
    # can be larger and create a false-safe compression window.
    local_ctx = _probe_local_context_length(model, base_url, api_key, provider) if is_local_endpoint(base_url) else None
    if local_ctx:
        return local_ctx
    # 2b. Ollama native /api/show (GGUF-first for non-local). Non-Ollama servers 404/405 quickly.
    ctx = _query_ollama_api_show(model, base_url, api_key=api_key)
    if ctx is not None:
        _save_unless_skipped(model, base_url, ctx, provider)
        return ctx
    # 3. Probe-down fallback after endpoint-specific detection failed
    logger.info(
        "Could not detect context length for model %r at %s — defaulting to %s tokens (probe-down). "
        "Set model.context_length in config.yaml to override.",
        model, base_url, f"{DEFAULT_FALLBACK_CONTEXT:,}",
    )
    # 3b. Hardcoded catalog as a last resort: a proxied Anthropic gateway fails the probes above
    # but its model name still matches DEFAULT_CONTEXT_LENGTHS.
    hit = _longest_key_match(DEFAULT_CONTEXT_LENGTHS, model.lower())
    if hit:
        logger.info("Using hardcoded context length %s for model %r (custom endpoint, catalog match on %r)", f"{hit[1]:,}", model, hit[0])
        return hit[1]
    # Same silent-256K bug class as the step-9 fallback — warn here too.
    _warn_context_length_fallback(model, base_url)
    return DEFAULT_FALLBACK_CONTEXT


def _resolve_custom_codex_route_context_length(model: str, base_url: str, api_key: str, provider: str) -> int:
    """Step 2 for a custom ``api_mode: codex_responses`` route — a Codex proxy on a generic URL.
    The Codex OAuth table (with the opted-in ``-900k`` bump) answers first: the proxy's own /models
    and the direct-API catalog both advertise the 1.05M direct window that Codex does not honour.
    The proxy's context_window is never trusted; only an opted-in ``-900k`` variant asks the route's own
    catalog (with the route's own key), and only for its max_context_window cap. Slugs the table does
    not know take the ordinary endpoint probes."""
    ctx, _source = _resolve_codex_oauth_context_length_with_source(model)
    if ctx and api_key and is_codex_context_variant(model):
        # The -900k bump is an account-level assumption; a gateway whose own catalog publishes a
        # Codex-shaped max_context_window caps it, as the native provider's live catalog does.
        _fetch_codex_oauth_context_lengths_with_source(api_key, base_url)
        cap = _cached_codex_catalog_max(api_key, base_url, _bare_codex_slug(strip_codex_context_variant_suffix(model)))
        if cap and cap < ctx:
            logger.info("Route catalog at %s caps %r at max_context_window %s", base_url, model, f"{cap:,}")
            ctx = cap
    if ctx:
        logger.info("Using Codex OAuth context length %s for model %r (codex_responses route at %s)", f"{ctx:,}", model, redact_url(base_url))
        return ctx
    return _resolve_custom_endpoint_context_length(model, base_url, api_key, provider)


def _resolve_moa_context_length(model: str, custom_providers: list | None) -> Optional[int]:
    """Step 0a: MoA virtual provider — ``model`` is a preset name, so every probe would miss. Resolve
    the aggregator's real provider+model (references are advisory). None on any failure."""
    try:
        from hermes_cli.config import get_compatible_custom_providers, load_config
        from hermes_cli.moa_config import resolve_moa_preset
        from hermes_cli.runtime_provider import resolve_runtime_provider
        config = load_config()
        if custom_providers is None:
            custom_providers = get_compatible_custom_providers(config)
        agg = resolve_moa_preset(config.get("moa") or {}, model).get("aggregator") or {}
        agg_provider = str(agg.get("provider") or "").strip()
        agg_model = str(agg.get("model") or "").strip()
        if agg_model and agg_provider and agg_provider.lower() != "moa":
            rt = resolve_runtime_provider(requested=agg_provider, target_model=agg_model)
            return get_model_context_length(
                agg_model, base_url=rt.get("base_url", "") or "", api_key=rt.get("api_key", "") or "",
                provider=rt.get("provider") or agg_provider, custom_providers=custom_providers,
            )
    except Exception:
        logger.debug("MoA aggregator context-length resolution failed", exc_info=True)
    return None


def _config_override_context_length(model: str, base_url: str, provider: str, custom_providers: list | None) -> Optional[int]:
    """Steps 0b-0c: config-only overrides (never touch the network). 0b: EXPLICIT model_overrides
    only — fill-gap _default entries apply inside lookup_models_dev_context once the catalog has
    missed, so a _default can never preempt custom_providers or live probes. 0c: custom_providers."""
    # This is the supported self-unblock path for models with wrong context in models.dev (#84482) and for
    # custom/local models (#8731).
    if provider and model:
        with contextlib.suppress(Exception):  # fall through to other resolution paths
            from agent.models_dev import _override_context_window
            mo_ctx = _override_context_window(provider, model)
            if mo_ctx is not None and mo_ctx > 0:
                return mo_ctx
    # 0c. custom_providers per-model override — check before any probe. This closes the gap where /model
    # switch and display paths used to fall back to 128K despite the user having a per-model context_length
    # set. See #15779.
    # Not gated on custom_providers: callers that never load the route list pass None and the
    # helper self-resolves it from config (#69807).
    if base_url and model:
        with contextlib.suppress(Exception):  # fall through to probing
            from hermes_cli.config import get_custom_provider_context_length
            cp_ctx = get_custom_provider_context_length(model=model, base_url=base_url, custom_providers=custom_providers)
            if cp_ctx:
                return cp_ctx
    return None


def _resolve_provider_aware_context_length(model: str, base_url: str, api_key: str, provider: str, effective_provider: str) -> Optional[int]:
    """Step 5: provider-specific sources, tried in order; None when all miss."""
    # 5a. Copilot live /models — account-specific models (claude-opus-4.6-1m) absent from
    # models.dev, and the provider-enforced limit for the rest.
    if effective_provider in {"copilot", "copilot-acp", "github-copilot"}:
        with contextlib.suppress(Exception):  # fall through to models.dev
            from hermes_cli.models import get_copilot_model_context
            ctx = get_copilot_model_context(model, api_key=api_key)
            if ctx:
                return ctx
    # 5b/5c. Nous portal and Codex OAuth (lower limits than the direct API for the same slug; its
    # own /models is authoritative). Persist ONLY the authoritative source ("portal" / "live"): an
    # OR-fallback or static-table value cached on a blip would be frozen in by step 1 forever.
    sourced = {
        "nous": lambda: _resolve_nous_context_length(model, base_url=base_url or "", api_key=api_key or "") + ("portal",),
        "openai-codex": lambda: _resolve_codex_oauth_context_length_with_source(model, access_token=api_key or "", base_url=base_url or "") + ("live",),
    }.get(effective_provider)
    if sourced is not None:
        ctx, source, persist_on = sourced()
        if ctx:
            if base_url and source == persist_on:
                save_context_length(model, base_url, ctx)
            return ctx
    if effective_provider in {"gmi", "commandcode", "commandcode-anthropic"} and base_url:
        # GMI and CommandCode expose authoritative context_length via /models (e.g. muse-spark 1M) but are
        # not in models.dev, and as known providers they skip step 2's probe — else they fell to 256K.
        ctx = _resolve_endpoint_context_length(model, base_url, api_key=api_key)
        if ctx is not None:
            return ctx
    # 5e. Ollama native /api/show for any base_url that is not a known non-Ollama provider (there
    # the POST always 404s and cost ~300ms on the first turn).
    if base_url:
        inferred = _infer_provider_from_url(base_url)
        ctx = _query_ollama_api_show(model, base_url, api_key=api_key) if inferred is None or "ollama" in inferred else None
        if ctx is not None:
            _save_unless_skipped(model, base_url, ctx, provider)
            return ctx
    # 5f. OpenRouter live /models — authoritative for OR-routed models, so it must win over models.dev
    # and the family catch-all (a brand-new slug would otherwise fall to the generic "claude": 200K).
    if effective_provider == "openrouter":
        or_ctx = (fetch_model_metadata().get(model) or {}).get("context_length")
        # Guard against the known OpenRouter Kimi-family 32k underreport.
        if isinstance(or_ctx, int) and or_ctx > 0 and not (or_ctx == 32768 and _model_name_suggests_kimi(model)):
            return or_ctx
    if effective_provider:
        from agent.models_dev import lookup_models_dev_context
        ctx = lookup_models_dev_context(effective_provider, model)
        if ctx:
            # MiniMax M3: models.dev reports 512K but actual context is 1M — prefer the hardcoded catalog.
            catalog = DEFAULT_CONTEXT_LENGTHS.get("minimax-m3") if _model_name_suggests_minimax_m3(model) else None
            if catalog and ctx < catalog:
                logger.info("Rejecting models.dev context=%s for %r (MiniMax-M3 underreport); using hardcoded default %s", ctx, model, f"{catalog:,}")
                ctx = catalog
            return ctx
    return None


# Providers whose step-5 lookup returns the window the lane enforces, which can be smaller than the
# id's API window (Codex OAuth 922K vs 1.05M; Copilot account caps). A per-id registry row must not
# override it.
_LANE_WINDOW_PROVIDERS = frozenset({"openai-codex", "copilot", "copilot-acp", "github-copilot"})


def get_model_context_length(
    model: str, base_url: str = "", api_key: str = "", config_context_length: int | None = None,
    provider: str = "", custom_providers: list | None = None,
) -> int:
    """Context length for a model. Resolution order: 0 config override / MoA aggregator /
    model_overrides / custom_providers / endpoint-scoped; 1 persistent cache (Nous, LM
    Studio, Codex OAuth bypass it) and Bedrock; 2-3 custom endpoints (/models, local
    probe, Ollama); 4 Anthropic /v1/models (API keys only); 5 provider-aware (Copilot,
    Nous, Codex OAuth, GMI, Ollama, OpenRouter live, models.dev); 6 OpenRouter for
    unknown providers; 7 local server; 8 hardcoded defaults; 9 256K fallback."""
    # 0. Explicit config override — user knows best
    if isinstance(config_context_length, int) and config_context_length > 0:
        return config_context_length
    if (provider or "").strip().lower() == "moa":
        ctx = _resolve_moa_context_length(model, custom_providers)
        if ctx is not None:
            return ctx
    # A slot name (``sol``) has the window of the id it resolves to, not the unknown-model fallback.
    from hermes_cli.model_registry import slot_resolve
    model = slot_resolve(model)[0]
    ctx = _config_override_context_length(model, base_url, provider, custom_providers)
    if ctx is not None:
        return ctx
    # Malformed URLs (unmatched IPv6 bracket) make urllib.parse raise; treat them as unknown so
    # the inference layer reports the configuration error itself.
    if base_url:
        try:
            _ = urlparse(_normalize_base_url(base_url)).port
        except ValueError:
            base_url = ""
    # A blank model id would fuzzy-match an arbitrary catalog entry (`"" in key` is vacuously
    # true) and persist it under a junk "@<base_url>" cache key.
    if not str(model or "").strip():
        logger.info("No model id provided for context length resolution — defaulting to %s tokens.", f"{DEFAULT_FALLBACK_CONTEXT:,}")
        return DEFAULT_FALLBACK_CONTEXT
    model = _strip_provider_prefix(model)  # "local:x" -> "x"; Ollama "model:tag" colons preserved
    # OpenRouter routing variants (":nitro", ":floor", ...) are request-time
    # modifiers, not catalog entries — resolve the window from the BASE id.
    # Deliberately placed AFTER the explicit config overrides above (0b/0c) so
    # a user who pinned the fully-suffixed id keeps winning, and BEFORE every
    # cache/catalog lookup below so the base's real window is found instead of
    # a generic family default. Mirrors the validation path's base/suffix split
    # in hermes_cli.models.validate_requested_model.
    model = _strip_openrouter_routing_variant(model, base_url=base_url, provider=provider)
    # 0d. Codex-subscription proxy lanes (a provider profile with ``codex_subscription_backend``,
    # e.g. cpa -> CLIProxyAPI). Codex-family slugs there hit the SAME Codex backend as openai-codex,
    # which enforces the Codex window (gpt-6.1-sol: 922K input) — not the API-platform 1.05M the
    # endpoint probe / catalog / persistent cache would report. Resolve through the openai-codex
    # tables (policy knob, verified caps, ``-900k`` alias). Runs before the persistent cache so a
    # stale API value already persisted for the proxy URL cannot win. No access token is passed:
    # the proxy bearer is not a ChatGPT OAuth token and must never be sent to chatgpt.com.
    # Non-Codex ids (kimi-*, grok-*) miss the table and fall through unchanged (t_c1403b02).
    if (provider or "").strip().lower() != "openai-codex" and provider_serves_codex_subscription(provider):
        codex_ctx, _codex_source = _resolve_codex_oauth_context_length_with_source(model)
        if codex_ctx:
            return codex_ctx
    # Endpoint-scoped metadata goes AHEAD of the persistent cache so a value learned on a
    # multiplexed provider's other endpoint cannot override it.
    endpoint_context = _endpoint_scoped_context_length(model, base_url)
    if endpoint_context is not None:
        return endpoint_context
    # A profile that qualifies its own bound (external processes have no /models probe) wins
    # over the generic caches below; explicit user/endpoint overrides above still take precedence.
    from providers import get_provider_profile
    profile = get_provider_profile(provider)
    context = profile.get_model_context_length(model) if profile else None
    if type(context) is int and context > 0:
        return context
    is_bedrock_context = _is_bedrock_context(base_url, provider)
    # A Codex Responses route is keyed on its transport, not its host: behind a proxy
    # (HERMES_CODEX_BASE_URL, model.base_url, custom api_mode: codex_responses) the URL looks
    # generic while the window is still the Codex OAuth one (#116191).
    codex_route = _is_codex_route(provider, base_url, custom_providers)
    # Slot aliases P7 (t_efde9d1a): the registry row's window (config/model-meta.json) wins over the
    # caches, probes and built-in tables below. It is one row per id (the API window), so it runs
    # AFTER the lane windows above (Codex-subscription proxy, endpoint-scoped, profile bound), and a
    # lane that enforces its own window in step 5 (Codex OAuth, Copilot) reads it only when that
    # lane lookup misses, just before the hardcoded table (Prism dbbdd3313f7f).
    from hermes_cli.model_registry import registry_context_length
    lane_window = codex_route or (provider or "").strip().lower() in _LANE_WINDOW_PROVIDERS
    ctx = None if lane_window else registry_context_length(model)
    if ctx is not None:
        return ctx
    # 1. Persistent cache (LM Studio / Codex routes excluded — see _skip_persistent_context_cache).
    cached = get_cached_context_length(model, base_url) if base_url and not is_bedrock_context and not codex_route and not _skip_persistent_context_cache(base_url, provider) else None
    validated = _validate_cached_context_length(model, base_url, cached, api_key=api_key, provider=provider) if cached is not None else None
    if validated is not None:
        return validated
    # 1b. AWS Bedrock. Must run BEFORE the custom-endpoint step: bedrock-runtime.* is not in
    # _URL_TO_PROVIDER and would fail the /models probe into the default.
    ctx = _resolve_bedrock_context_length(model, base_url) if is_bedrock_context else None
    if ctx is not None:
        return ctx
    if provider == "novita" or (base_url and base_url_host_matches(base_url, "api.novita.ai")):
        ctx = _resolve_endpoint_context_length(model, base_url or "https://api.novita.ai/openai/v1", api_key=api_key)
        if ctx is not None:
            if base_url:
                save_context_length(model, base_url, ctx)
            return ctx
    # 2. Live /models for truly custom endpoints. Known providers skip this: their /models may
    # report a provider-imposed limit (Copilot: 128k) rather than the window. The native
    # openai-codex provider skips it too even on a proxy URL — step 5 runs its live catalog probe.
    if _is_custom_endpoint(base_url) and not _is_known_provider_base_url(base_url) and (provider or "").strip().lower() != "openai-codex":
        resolve = _resolve_custom_codex_route_context_length if codex_route else _resolve_custom_endpoint_context_length
        return resolve(model, base_url, api_key, provider)
    # 4. Anthropic /v1/models API (only for regular API keys, not OAuth)
    if provider == "anthropic" or (base_url and base_url_hostname(base_url) == "api.anthropic.com"):
        ctx = _query_anthropic_context_length(model, base_url or "https://api.anthropic.com", api_key)
        if ctx:
            return ctx
    # 5. Provider-aware lookups — before the generic OR cache, since the same model has
    # different limits per provider. Generic providers are inferred from the URL.
    effective_provider = provider
    if base_url and (not effective_provider or effective_provider in {"openrouter", "custom"}):
        effective_provider = _infer_provider_from_url(base_url) or effective_provider
    ctx = _resolve_provider_aware_context_length(model, base_url, api_key, provider, effective_provider)
    if ctx is not None:
        return ctx
    # 6. OpenRouter metadata, provider-unaware fallback — only when the provider is unknown (OR
    # data is community-maintained); 32K underreport guard.
    if not effective_provider:
        metadata = fetch_model_metadata()
        if model in metadata:
            or_ctx = metadata[model].get("context_length", DEFAULT_FALLBACK_CONTEXT)
            if or_ctx == 32768 and _model_name_suggests_stale_32k_underreport(model):
                logger.info("Rejecting OpenRouter metadata context=%s for %r (known 32K underreport); falling through to hardcoded defaults", or_ctx, model)
            else:
                return or_ctx
    # 7. Local server before hardcoded defaults — ``Hermes-3-Llama-3.1-70B`` matches ``llama``
    # (131072) even when vLLM runs at a lower ``--max-model-len``.
    local_ctx = _probe_local_context_length(model, base_url, api_key, provider) if base_url and is_local_endpoint(base_url) else None
    if local_ctx:
        return local_ctx
    # 7b. Aggregator cross-provider models.dev lookup. An aggregator provider (yunwu, and any relay
    # that fronts models from many upstream vendors behind one API key) can serve gpt-*, gemini-*,
    # deepseek-*, qwen-*, kimi-*, claude-* etc. Such a provider has NO one-to-one PROVIDER_TO_MODELS_DEV
    # mapping, so step 5's per-provider lookup always misses and every model would fall through to the
    # hardcoded family catalog below (whack-a-mole: each new slug needs a manual entry). When the
    # provider is named but is NOT a mapped models.dev provider, scan the WHOLE models.dev registry by
    # model id so ANY vendor's model resolves to its real window. Gated on the unmapped-but-named case
    # so a mapped provider that legitimately missed does NOT get a cross-provider guess.
    from agent.models_dev import PROVIDER_TO_MODELS_DEV, lookup_models_dev_context_any_provider
    if effective_provider and effective_provider not in PROVIDER_TO_MODELS_DEV:
        agg_ctx = lookup_models_dev_context_any_provider(model)
        if agg_ctx:
            # MiniMax M3: models.dev reports 512K but actual context is 1M. Mirror the step-5 guard —
            # otherwise an aggregator route would get the stale 512K here and short-circuit before
            # the step-8 catalog ("minimax-m3": 1M) could correct it.
            if _model_name_suggests_minimax_m3(model):
                catalog = DEFAULT_CONTEXT_LENGTHS.get("minimax-m3")
                if catalog and agg_ctx < catalog:
                    logger.info(
                        "Rejecting cross-provider models.dev context=%s for %r (MiniMax-M3 underreport); using hardcoded default %s",
                        agg_ctx, model, f"{catalog:,}",
                    )
                    agg_ctx = catalog
            logger.info(
                "Resolved context length %s for %r via cross-provider models.dev lookup (aggregator provider %r not in PROVIDER_TO_MODELS_DEV)",
                f"{agg_ctx:,}", model, effective_provider,
            )
            if base_url and not _skip_persistent_context_cache(base_url, provider):
                save_context_length(model, base_url, agg_ctx)
            return agg_ctx
    ctx = registry_context_length(model) if lane_window else None
    if ctx is not None:
        return ctx
    # 8. Hardcoded defaults: `key in model` only — the reverse would let "claude-sonnet-4" match "claude-sonnet-4-6" and return 1M.
    hit = _longest_key_match(DEFAULT_CONTEXT_LENGTHS, model.lower())
    if hit:
        return hit[1]
    # 9. Default fallback — warn (deduped) so small-context models don't silently get 256K.
    _warn_context_length_fallback(model, base_url)
    return DEFAULT_FALLBACK_CONTEXT


async def get_model_context_length_async(model: str, base_url: str = "", api_key: str = "", config_context_length: int | None = None, provider: str = "", custom_providers: list | None = None) -> int:
    """get_model_context_length on a worker thread (its blocking HTTP would stall the event loop)."""
    import asyncio
    return await asyncio.to_thread(
        get_model_context_length, model, base_url=base_url, api_key=api_key,
        config_context_length=config_context_length, provider=provider, custom_providers=custom_providers)


# CJK/Hangul/Kana codepoints (~1 token each), counted in one C-level regex pass: Hangul
# Jamo (+Ext-A), CJK radicals/ideographs (+compat), Hangul syllables, fullwidth/halfwidth.
# Rough chars-per-token ratio for ASCII text; the single source for every "N tokens ≈ N*4 chars"
# budget conversion (context files, tool-output budgets, whisper prompt cap, compressor metadata).
CHARS_PER_TOKEN = 4

_CJK_DENSE_RE = re.compile("[\u1100-\u11ff\u2e80-\u9fff\ua960-\ua97f\uac00-\ud7af\uf900-\ufaff\uff00-\uffef]")


def _is_cjk_token_dense_char(ch: str) -> bool:
    return _CJK_DENSE_RE.fullmatch(ch) is not None


def _split_dense_sparse(text: str) -> tuple[int, int]:
    """Return (cjk_dense_char_count, sparse_byte_count) for ``text``.

    ASCII text is the overwhelmingly common case and cannot contain any
    token-dense CJK codepoint, so short-circuit it with a single O(1)
    ``str.isascii()`` flag check (no scan).  Otherwise count dense codepoints
    with one C-level ``re.sub`` rather than a per-character Python loop. The
    sparse remainder is measured in UTF-8 BYTES (see ``estimate_tokens_rough``:
    Cyrillic/Greek/Arabic pack ~2 bytes/char, matching real BPE cost where a
    char count under-counted ~2x); for ASCII bytes == chars.
    """
    if not text:
        return 0, 0
    if text.isascii():
        return 0, len(text)
    stripped = _CJK_DENSE_RE.sub("", text)
    dense = len(text) - len(stripped)
    return dense, len(stripped.encode("utf-8", "replace"))


def _ceil_chars_to_tokens(chars: int) -> int:
    """Ceiling-divide a char count into tokens by COMPOSITION_CHARS_PER_TOKEN.

    Single shared char->token rule for the rough message-list estimator
    (estimate_messages_tokens_rough / estimate_request_tokens_rough) AND the
    /context composition breakdown. Default divisor 3.5 (tunable via
    HERMES_COMPOSITION_CHARS_PER_TOKEN); see the COMPOSITION_CHARS_PER_TOKEN
    comment. Ceiling so short texts never round to 0 tokens (which would let
    many small tool results vanish from an estimate and undercount). char/3.5
    estimates HIGHER than char/4, so compression / pre-flight 413 checks fire
    *sooner*, never later -- strictly safer for context-overrun protection.
    """
    if chars <= 0:
        return 0
    return int(math.ceil(chars / COMPOSITION_CHARS_PER_TOKEN))


def _ceil_chars_to_tokens_fixed(chars: int) -> int:
    """Ceiling-divide a char count into tokens by COMPOSITION_CHARS_PER_TOKEN_FIXED.

    Sibling of _ceil_chars_to_tokens, but for the FIXED request prefix (system
    prompt + tool schemas + skills index). That content was measured to pack
    looser than the non-fixed tail (~4.0-4.35 chars/tok vs ~3.5), so it uses its
    own divisor (default 4.5, tunable via HERMES_COMPOSITION_CHARS_PER_TOKEN_FIXED)
    -- see the COMPOSITION_CHARS_PER_TOKEN_FIXED comment. Same ceiling/min-0
    behavior. Display-only; never billing.
    """
    if chars <= 0:
        return 0
    return int(math.ceil(chars / COMPOSITION_CHARS_PER_TOKEN_FIXED))


def estimate_tokens_rough(text: str) -> int:
    """Rough token estimate: CJK/Hangul/Kana codepoints ~1 token each; everything else ceil(UTF-8 bytes/4).
    Ceiling keeps short texts from estimating 0. Runs on every preflight walk, so all-ASCII stays O(1).

    Byte-counting (not chars) is the corrective for non-CJK, non-ASCII text: Cyrillic/Greek/Arabic are 2
    bytes/char so count ~chars/2, matching real BPE cost (~2-3 chars/token) where chars/4 under-counted
    ~2x and let sessions ride the provider ceiling below the compaction threshold. Calibrated vs
    cl100k/o200k/Qwen2.5 (estimate/real): Russian 0.67->1.24, Arabic 0.53->0.96, Hindi 0.34->0.90,
    Greek 0.37->0.68; accented Latin barely moves (French 1.02->1.03). errors="replace": lone surrogates
    (routine in tool output; see message_sanitization) must not turn an estimate into a raise."""
    if not text:
        return 0
    text = str(text)
    if text.isascii():  # flag check on CPython; ASCII cannot contain token-dense CJK
        return (len(text) + 3) // CHARS_PER_TOKEN
    stripped = _CJK_DENSE_RE.sub("", text)
    dense = len(text) - len(stripped)
    return dense + ((len(stripped.encode("utf-8", "replace")) + 3) // CHARS_PER_TOKEN)


def estimate_messages_tokens_rough(messages: List[Dict[str, Any]], *, charge_stale_thinking: bool = True) -> int:
    """Rough token estimate for a message list (pre-flight only). Images cost the per-image price
    learned from provider usage (``agent.image_token_cost``; flat default before calibration)
    rather than their base64 length. ``charge_stale_thinking=False`` mirrors the tail-budget
    walk (``context_compressor._estimate_msg_budget_tokens``): on non-echo routes stale reasoning
    rides the wire only for the NEWEST assistant turn, so excluding it keeps the compaction TRIGGER
    in the same size class as the walk — otherwise reasoning-heavy sessions fire preflight forever."""
    from agent.image_token_cost import current_image_token_cost

    image_cost = current_image_token_cost()
    if not charge_stale_thinking:
        messages = _strip_stale_thinking_for_estimate(messages)
    dense_total = 0
    sparse_total = 0
    image_count = 0
    media_tokens = 0
    for msg in messages:
        dense, sparse, images, media = _estimate_message_parts_cached(msg)
        dense_total += dense
        sparse_total += sparse
        image_count += images
        media_tokens += media
    # CJK/Hangul/Kana counted ~1 token each; the sparse (ASCII/non-CJK) remainder uses the
    # tunable ~3.5 chars/token rule, accumulated ONCE across the whole list so multi-message
    # estimates stay additive (ceil applied to the summed count, not per-message). Images are
    # priced at the learned per-image cost; documents/audio by page/duration (agent/media_tokens).
    return dense_total + _ceil_chars_to_tokens(sparse_total) + image_count * image_cost + media_tokens


def estimate_native_anthropic_messages_tokens_rough(messages: List[Dict[str, Any]]) -> int:
    """Estimate native Anthropic messages with replayed readable thinking charged exactly once."""
    from agent.message_sanitization import native_anthropic_accounting_projection

    projected, replayed_thinking = native_anthropic_accounting_projection(messages)
    return estimate_messages_tokens_rough(projected) + sum(
        estimate_tokens_rough(text) for text in replayed_thinking
    )


def estimate_native_anthropic_request_tokens_rough(
    messages: List[Dict[str, Any]], *, system_prompt: str = "",
    tools: Optional[List[Dict[str, Any]]] = None,
) -> int:
    """Request estimate for native Anthropic; opaque replay bytes never enter text accounting."""
    from agent.message_sanitization import native_anthropic_accounting_projection

    projected, replayed_thinking = native_anthropic_accounting_projection(messages)
    return estimate_request_tokens_rough(
        projected, system_prompt=system_prompt, tools=tools
    ) + sum(estimate_tokens_rough(text) for text in replayed_thinking)


# Thinking-text keys replayed for at most the newest assistant turn on non-echo routes — must stay
# in lockstep with ``context_compressor._NEWEST_TURN_ONLY_BUDGET_KEYS``.
_STALE_THINKING_ESTIMATE_KEYS = ("reasoning", "reasoning_content")


def _strip_stale_thinking_for_estimate(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Copy of ``messages`` with stale thinking keys removed (newest kept). Shallow stripped copies
    share the original value objects, so the per-message memo still hits for the stripped shape."""
    def _is_assistant(m: Any) -> bool:
        return isinstance(m, dict) and m.get("role") == "assistant"
    newest = next((i for i in range(len(messages) - 1, -1, -1) if _is_assistant(messages[i])), -1)
    return [
        {k: v for k, v in m.items() if k not in _STALE_THINKING_ESTIMATE_KEYS}
        if i != newest and _is_assistant(m) and any(m.get(k) for k in _STALE_THINKING_ESTIMATE_KEYS) else m
        for i, m in enumerate(messages)
    ]


# Per-message token-estimate memo keyed by an exact value fingerprint: strings by ``id()`` AND
# pinned (strong ref in the entry, so the id can't be reused and immutability makes id-equality
# value-equality); numbers/bools/None by value; dicts/lists structurally in key order (``str(shadow)``
# depends on it); any other type aborts the memo. api_messages shallow-copies dicts but shares the strings.
# ``estimate_messages_tokens_rough`` is called on the full history every loop iteration (conversation_loop
# preflight), repeatedly during compaction telemetry, and inside an O(n^2) shrink loop in moa_loop. The
# per-message helpers are pure functions of the message's value, so a memo keyed on a fingerprint that
# uniquely determines the value is exactly equivalent. Fingerprint design (soundness argument): While the
# entry lives, that id cannot be reused by another object, so id-equality implies object-equality — strings
# are immutable, so value-equality too (no #50372-style aliasing). Equal fingerprints therefore imply
# deep-equal messages built from identical immutable leaves ⇒ identical ``str(shadow)`` bytes ⇒ identical
# estimate. Because the api_messages build shallow-copies history dicts each iteration, the copies share the
# same content strings — so unchanged history messages hit the memo even though the outer dicts are fresh
# objects every turn.
#
# Parity note (fork): the fork's estimator is a CJK dense / sparse SPLIT whose sparse remainder
# must be summed across the whole list before ONE ceil() is applied (otherwise per-message
# rounding inflates multi-message totals), so the memo caches the parts tuple — same soundness
# argument, same cache key, but the additive contract survives. Image COUNT (not cost) is
# cached so a recalibrated per-image price re-prices cached rows without invalidating them.
_MSG_TOKENS_CACHE: Dict[Any, Tuple[list, Tuple[int, int, int, int]]] = {}  # pins, (dense, sparse, image count, media tokens)
_MSG_TOKENS_CACHE_MAX = 4096


def _msg_fingerprint(value: Any, pins: list) -> Any:
    if value is None or value is True or value is False:
        return value
    t = type(value)
    if t is str:
        pins.append(value)
        return ("s", id(value))
    if t is int or t is float:
        return ("n", t.__name__, value)
    if t is dict:
        return ("d", tuple((_msg_fingerprint(k, pins), _msg_fingerprint(v, pins)) for k, v in value.items()))
    if t is list or t is tuple:
        return ("l" if t is list else "t", tuple(_msg_fingerprint(v, pins) for v in value))
    raise ValueError("unfingerprintable message value")


def _estimate_message_parts_cached(msg: Any) -> Tuple[int, int, int, int]:
    """Memoized ``(dense_tokens, sparse_chars, image_count, media_tokens)`` for one message.

    The caller sums the parts across the list and prices them once: sparse chars through the
    shared divisor, images through the learned per-image cost (so a recalibrated price re-prices
    cached rows without invalidating them), documents/audio at their header-derived cost.
    """
    def _compute() -> Tuple[int, int, int, int]:
        dense, sparse = _estimate_message_dense_sparse(msg)
        return dense, sparse, _count_image_tokens(msg, 1), _count_media_tokens(msg)
    try:
        pins: list = []
        # Persistence-only fields (identity, timestamps, display metadata) never reach the estimate: keep them
        # out of the key so stamping them neither costs a walk nor misses the memo.
        key = _msg_fingerprint(
            without_persistence_fields(msg) if type(msg) is dict else msg, pins)
        hash(key)
    except Exception:
        return _compute()
    cached = _MSG_TOKENS_CACHE.get(key)
    if cached is not None:
        return cached[1]
    parts = _compute()
    _MSG_TOKENS_CACHE[key] = (pins, parts)
    while len(_MSG_TOKENS_CACHE) > _MSG_TOKENS_CACHE_MAX:
        try:
            _MSG_TOKENS_CACHE.pop(next(iter(_MSG_TOKENS_CACHE)))
        except (StopIteration, KeyError, RuntimeError):
            break
    return parts


def _estimate_message_tokens_cached(msg: Any, image_cost: int) -> int:
    """Single-message scalar estimate (text + images x ``image_cost`` + documents/audio).

    Per-message rounding: the list estimator sums the memoized parts itself so one ceil()
    covers the whole list; this wrapper exists for single-message callers.
    """
    dense, sparse, images, media = _estimate_message_parts_cached(msg)
    return dense + _ceil_chars_to_tokens(sparse) + images * image_cost + media


def _count_parts(parts: Any, types: set) -> int:
    return sum(1 for part in parts if isinstance(part, dict) and part.get("type") in types) if isinstance(parts, list) else 0


# Media parts arrive as base64 but are billed by dimension/page/duration, never
# by transport size, so their payload length carries no pricing signal. Counting
# the base64 as characters overestimated a real 1710x1518 screenshot by ~145x and
# drove spurious compaction (2026-08-07). Rates + the cheap header parsers that
# recover page count / duration live in agent/media_tokens.py, imported by BOTH
# this estimator and the LCM engine's so the two cannot drift.
from agent.media_tokens import (  # noqa: E402
    IMAGE_PART_TYPES as _IMAGE_PART_TYPES,
    MEDIA_PART_TYPES as _MEDIA_PART_TYPES,
    media_part_token_cost as _media_part_token_cost,
)


def _count_media_tokens(msg: Dict[str, Any]) -> int:
    """Token cost of every NON-image media part in a message (documents, audio).

    Each part is priced individually by ``media_part_token_cost`` — documents by
    PAGE and audio by DURATION, recovered from a cheap header parse — rather than
    by a flat per-category constant. A flat document cost under-counted a 40-page
    PDF ~40x, and under-counting is the dangerous direction: compaction then
    fires too LATE and the turn can hit a real provider 400. Images are counted by
    ``_count_image_tokens`` (priced at the learned per-image cost by the caller).
    """
    if not isinstance(msg, dict):
        return 0

    def _tally(parts: Any) -> int:
        if not isinstance(parts, list):
            return 0
        return sum(
            _media_part_token_cost(part)
            for part in parts
            if isinstance(part, dict) and part.get("type") in _MEDIA_PART_TYPES and part.get("type") not in _IMAGE_PART_TYPES
        )

    content = msg.get("content")
    total = _tally(content) + _tally(msg.get("_anthropic_content_blocks")) + _tally(msg.get("output"))
    # Multimodal tool results that haven't been converted yet.
    if isinstance(content, dict) and content.get("_multimodal"):
        total += _tally(content.get("content"))
    return total


def _count_image_tokens(msg: Dict[str, Any], cost_per_image: int) -> int:
    """Count image-like content parts in a message; return their token cost."""
    if not isinstance(msg, dict):
        return 0
    content = msg.get("content")
    count = _count_parts(content, _IMAGE_PART_TYPES)
    count += _count_parts(msg.get("_anthropic_content_blocks"), {"image"})
    # Multimodal tool results that haven't been converted yet.
    if isinstance(content, dict) and content.get("_multimodal"):
        count += _count_parts(content.get("content"), {"image", "image_url"})
    # Responses ``function_call_output`` items carry converted tool-result
    # parts under ``output`` (the converter moves chat ``content`` there).
    count += _count_parts(msg.get("output"), _IMAGE_PART_TYPES)
    return count * cost_per_image


def strip_opaque_replay_items(items: Any) -> Any:
    """``codex_reasoning_items`` with ``encrypted_content`` blanked for local token estimation.
    The ciphertext is priced by the provider's own count, never by its bytes (a compaction
    checkpoint alone can be 5M chars, #100611); only real usage prices it."""
    if not isinstance(items, list):
        return items
    return [
        {k: ("" if k == "encrypted_content" else v) for k, v in item.items()} if isinstance(item, dict) else item
        for item in items
    ]


def _wire_message_shadow(msg: Dict[str, Any]) -> Dict[str, Any]:
    """Shadow of a message holding only what the provider actually receives.
    * ``api_content`` SUBSTITUTES ``content`` (mirrors ``turn_context.substitute_api_content`` exactly):
      only a non-empty STRING sidecar on a user/assistant row displaces content; substituting any
      other shape would UNDERcount — the dangerous direction.
    * Base64 images become a placeholder; ``_count_image_tokens`` charges them flat.
    * ``reasoning`` never ships as-is (request builds pop it after optionally promoting it into
      ``reasoning_content``); counting both inflated estimates up to +53%.
    * Opaque provider blobs (``encrypted_content`` on codex reasoning / compaction items) are
      ciphertext the provider prices by its OWN token count, never by bytes; a native compaction
      checkpoint alone can be 5M chars (#100611). They contribute 0 here: only real usage ever
      prices them, and the usage anchor carries that price forward."""
    sidecar = msg.get("api_content")
    sidecar_wins = isinstance(sidecar, str) and bool(sidecar) and msg.get("role") in ("user", "assistant")
    _rc = msg.get("reasoning_content")
    drop_reasoning_dup = isinstance(_rc, str) and bool(_rc.strip())
    shadow: Dict[str, Any] = {}
    # Every media part priced flat by ``_count_image_tokens`` / ``_count_media_tokens`` (images,
    # documents, audio) is stripped here, or its base64 is billed twice: once flat, once as
    # characters. Keep this stripped set and those functions' tallied sets identical.
    def _strip_media(parts: list) -> list:
        return [
            {"type": part.get("type"), ("image" if part.get("type") in _IMAGE_PART_TYPES else "media"): "[stripped]"}
            if isinstance(part, dict) and part.get("type") in _MEDIA_PART_TYPES
            else part
            for part in parts
        ]

    for k, v in msg.items():
        if k in ("_anthropic_content_blocks", "reasoning_details", "_src_idx") or k in PERSISTENCE_ONLY_MESSAGE_FIELDS or (k == "reasoning" and drop_reasoning_dup):
            continue
        if k == "api_content":
            if sidecar_wins:
                shadow["content"] = v
        elif k == "content" and sidecar_wins:
            continue
        elif k == "content" and isinstance(v, list):
            shadow[k] = _strip_media(v)
        elif k == "content" and isinstance(v, dict) and v.get("_multimodal"):
            shadow[k] = v.get("text_summary", "")
        elif k == "output" and isinstance(v, list):
            # Responses ``function_call_output`` output parts: strip the media
            # payload like the ``content`` branch above so encoded bytes are
            # priced by the flat per-part model, never as text.
            shadow[k] = _strip_media(v)
        elif k == "codex_reasoning_items":
            shadow[k] = strip_opaque_replay_items(v)
        elif k == "encrypted_content":  # a Responses reasoning/compaction item passed as a row
            shadow[k] = ""
        else:
            shadow[k] = v
    return shadow


def _estimate_message_chars(msg: Dict[str, Any]) -> int:
    """Char count for the composition breakdown, excluding stripped media payloads.

    Media parts are counted via ``_count_image_tokens`` / ``_count_media_tokens`` instead;
    including their raw base64 here would massively overestimate token usage.
    """
    if not isinstance(msg, dict):
        return len(str(msg))
    return len(str(_wire_message_shadow(msg)))


def _estimate_message_dense_sparse(msg: Dict[str, Any]) -> tuple[int, int]:
    """(cjk_dense, sparse) split for a message with media payloads stripped.

    Every media part counted at a flat cost by ``_count_image_tokens`` /
    ``_count_media_tokens`` must be stripped here, or its base64 is billed
    twice: once flat, once as characters. Keep the stripped set and those
    functions' tallied sets identical.
    """
    if not isinstance(msg, dict):
        return _split_dense_sparse(str(msg))
    return _split_dense_sparse(str(_wire_message_shadow(msg)))


def _estimate_message_tokens_without_images(msg: Dict[str, Any]) -> int:
    """Token estimate for a message shadow with image payloads stripped.

    Parity note: upstream's per-message scalar estimator (CHARS_PER_TOKEN). The fork's
    own estimator is the dense/sparse SPLIT above (whose sparse remainder is summed across
    the whole list before a single ceil), so nothing in fork code calls this; it is kept as
    upstream's reference implementation for the optimized-vs-naive parity tests.
    """
    return estimate_tokens_rough(str(_wire_message_shadow(msg) if isinstance(msg, dict) else msg))


def estimate_request_tokens_rough(
    messages: List[Dict[str, Any]], *, system_prompt: str = "", tools: Optional[List[Dict[str, Any]]] = None, charge_stale_thinking: bool = True,
) -> int:
    """Rough token estimate for a full request: system prompt + messages + tool schemas (50+ tools
    add 20-30K on their own). ``charge_stale_thinking`` is forwarded — pass False when the route
    provably strips stale thinking (``message_sanitization.stale_thinking_reaches_wire``)."""
    # The system prompt is FIXED-prefix content: it packs looser than the conversation tail, so it
    # uses the fixed divisor (see COMPOSITION_CHARS_PER_TOKEN_FIXED).
    total = _ceil_chars_to_tokens_fixed(len(system_prompt)) if system_prompt else 0
    if messages:
        # Positional call: test seams and plugin engines monkeypatch estimate_messages_tokens_rough with (messages)-only signatures.
        total += estimate_messages_tokens_rough(messages) if charge_stale_thinking else estimate_messages_tokens_rough(messages, charge_stale_thinking=False)
    if tools:
        total += _estimate_tools_tokens_rough(tools)
    return total


def compose_request_breakdown(
    messages: List[Dict[str, Any]],
    *,
    system_prompt: str = "",
    skills_prompt: str = "",
    tools: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, int]:
    """Decompose an outgoing request into fixed vs non-fixed token buckets.

    Single source of truth for "what did this request actually contain" --
    measured at the call site over the EXACT payload being sent (final
    api_messages + effective_system + agent.tools), so the buckets describe
    reality, not a re-derived proxy over the stored transcript.

    Buckets (char/N estimates with a TWO-TIER divisor N):
      Fixed (stable cacheable prefix) use COMPOSITION_CHARS_PER_TOKEN_FIXED
        (default 4.0; env HERMES_COMPOSITION_CHARS_PER_TOKEN_FIXED) -- this
        content was measured to pack ~4.0-4.35 chars/tok:
        sys_tokens, tool_schema_tokens
        - sys_tokens splits into identity_tokens + skills_tokens, where
          skills_tokens is the skill-index catalog embedded in the system
          prompt (passed separately as skills_prompt; it is a substring of
          system_prompt, so identity_tokens = sys_tokens - skills_tokens).
      Non-fixed (grows with the conversation) use COMPOSITION_CHARS_PER_TOKEN
        (default 3.5; env HERMES_COMPOSITION_CHARS_PER_TOKEN) -- this content
        packs denser (~3.5 chars/tok), and a slight over-estimate here is
        intentional (context-pressure warning fires early):
        history_tokens, tool_result_tokens, tool_arg_tokens, framing_tokens
        - framing_tokens is a flat per-message wire-overhead estimate
          (PER_MESSAGE_FRAMING_TOKENS * message_count): role tokens, message
          delimiters, tool-call id wrappers that the char walk never sees.
          It scales with message count, so it lives in non-fixed.

    Image parts count at the flat per-image cost (matching
    estimate_messages_tokens_rough). The system message inside messages is
    skipped (accounted via system_prompt) to avoid double-counting the prefix.

    total == fixed + nonfixed exactly (no scaling). Distinct from the
    provider's prompt_tokens (true tokenizer count); surfaces show both.
    """
    IMG_COST = 1500
    sys_chars = len(system_prompt or "")
    skills_chars = len(skills_prompt or "")
    # The skills catalog is a substring of the system prompt; never let it
    # exceed the whole prompt (defensive against a stale/mismatched stash).
    skills_chars = min(skills_chars, sys_chars)
    # Count the skills listed in the index. Each skill is rendered as a
    # bullet line "    - {name}[: {desc}]" under its category header, or
    # "  - {name}[: {desc}]" when the header only repeated the name and was
    # dropped. Category headers are "  {category}:" with no "- ", so either
    # bullet prefix identifies a skill entry.
    skills_count = 0
    if skills_prompt:
        for _line in skills_prompt.splitlines():
            if _line.startswith(("    - ", "  - ")):
                skills_count += 1
    tool_schema_chars = len(str(tools)) if tools else 0
    history_chars = 0
    tool_result_chars = 0
    tool_arg_chars = 0
    image_tokens = 0
    tool_result_count = 0
    history_message_count = 0
    for msg in messages or []:
        if not isinstance(msg, dict):
            history_chars += len(str(msg))
            history_message_count += 1
            continue
        role = msg.get("role")
        if role == "system":
            continue
        image_tokens += _count_image_tokens(msg, IMG_COST) + _count_media_tokens(msg)
        if role == "tool":
            tool_result_count += 1
            tool_result_chars += _estimate_message_chars(msg)
        else:
            history_message_count += 1
            # History = visible text content only. tool_calls JSON is counted
            # separately in tool_arg_chars below; counting the whole message
            # dict here would double-count the args (it serializes tool_calls).
            tcs = msg.get("tool_calls")
            if tcs:
                stripped = {k: v for k, v in msg.items() if k != "tool_calls"}
                history_chars += _estimate_message_chars(stripped)
                try:
                    tool_arg_chars += len(
                        tcs if isinstance(tcs, str) else json.dumps(tcs)
                    )
                except Exception:
                    tool_arg_chars += len(str(tcs))
            else:
                history_chars += _estimate_message_chars(msg)

    def _t(chars: int) -> int:
        # NON-FIXED char->token rule (COMPOSITION_CHARS_PER_TOKEN, default 3.5),
        # ceiling so short tool results never round to 0 and vanish. Used for the
        # volatile buckets (history/tool-results/tool-args) which pack denser.
        return _ceil_chars_to_tokens(chars)

    def _t_fixed(chars: int) -> int:
        # FIXED char->token rule (COMPOSITION_CHARS_PER_TOKEN_FIXED, default 4.0).
        # The stable request prefix (system prompt + tool schemas + skills index)
        # was measured to pack looser (~4.0-4.35 chars/tok) than the non-fixed
        # tail; using /4.0 here removes the ~17-24% over-count /3.5 caused on it.
        return _ceil_chars_to_tokens_fixed(chars)

    sys_tokens = _t_fixed(sys_chars)
    # Split the fixed system prompt into the skill-index catalog vs everything
    # else (identity/rules/guidance). skills_tokens is derived from the same
    # FIXED char->token rule; identity is the remainder so the two always sum to
    # sys_tokens exactly (no double-count, invariant preserved).
    skills_tokens = _t_fixed(skills_chars)
    skills_tokens = min(skills_tokens, sys_tokens)
    identity_tokens = sys_tokens - skills_tokens
    tool_schema_tokens = _t_fixed(tool_schema_chars)
    # Per-message wire framing: flat constant * message count. Counts every
    # message on the wire (including the system message) since each carries
    # role/delimiter overhead. Scales with the conversation -> non-fixed.
    framing_tokens = PER_MESSAGE_FRAMING_TOKENS * len(messages or [])
    history_tokens = _t(history_chars) + image_tokens
    tool_result_tokens = _t(tool_result_chars)
    tool_arg_tokens = _t(tool_arg_chars)
    fixed_tokens = sys_tokens + tool_schema_tokens
    nonfixed_tokens = (
        history_tokens + tool_result_tokens + tool_arg_tokens + framing_tokens
    )

    return {
        "sys_tokens": sys_tokens,
        "identity_tokens": identity_tokens,
        "skills_tokens": skills_tokens,
        "skills_count": skills_count,
        "tool_schema_tokens": tool_schema_tokens,
        "history_tokens": history_tokens,
        "history_message_count": history_message_count,
        "tool_result_tokens": tool_result_tokens,
        "tool_arg_tokens": tool_arg_tokens,
        "tool_result_count": tool_result_count,
        "framing_tokens": framing_tokens,
        "fixed_tokens": fixed_tokens,
        "nonfixed_tokens": nonfixed_tokens,
        "total_tokens": fixed_tokens + nonfixed_tokens,
    }


# Keyed by ``id(tools)``; bounded, oldest-first eviction. Repeated ``str(tools)`` on
# large schemas stalls GUI event loops under GIL pressure.
_TOOLS_TOKENS_CACHE: dict[int, Tuple[int, str, str, int]] = {}
_TOOLS_TOKENS_CACHE_MAX = 256


def _tool_name_for_cache(tool: Any) -> str:
    if not isinstance(tool, dict):
        return ""
    fn = tool.get("function")
    name = fn.get("name") if isinstance(fn, dict) else None
    name = name if isinstance(name, str) else tool.get("name")
    return name if isinstance(name, str) else ""


def _estimate_tools_tokens_rough(tools: List[Dict[str, Any]]) -> int:
    if not tools:
        return 0
    key = id(tools)
    signature = (len(tools), _tool_name_for_cache(tools[0]), _tool_name_for_cache(tools[-1]))
    cached = _TOOLS_TOKENS_CACHE.get(key)
    if cached is not None and cached[:3] == signature:
        return cached[3]
    # Sum the major schema fields (descriptions + parameters dominate).
    total_chars = 0
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        fn = tool.get("function")
        src = fn if isinstance(fn, dict) else tool
        params = src.get("parameters") or {}
        total_chars += sum(len(v) for v in (src.get("name") or "", src.get("description") or "") if isinstance(v, str))
        try:  # JSON is closer to wire size than repr()
            total_chars += len(json.dumps(params, ensure_ascii=False, separators=(",", ":")))
        except Exception:
            total_chars += len(str(params))
    # Tool schemas are FIXED-prefix content (see COMPOSITION_CHARS_PER_TOKEN_FIXED).
    tokens = _ceil_chars_to_tokens_fixed(total_chars)
    if len(_TOOLS_TOKENS_CACHE) >= _TOOLS_TOKENS_CACHE_MAX:
        _TOOLS_TOKENS_CACHE.pop(next(iter(_TOOLS_TOKENS_CACHE)), None)
    _TOOLS_TOKENS_CACHE[key] = (*signature, tokens)
    return tokens
