"""LCM configuration with defaults and env var overrides."""
import contextlib
import contextvars
import copy
import logging
import math
import os
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:
    import yaml
except Exception:  # pragma: no cover - optional fallback for minimal installs
    yaml = None

# libyaml's C loader parses the ~23 KB config.yaml ~10x faster than the
# pure-Python SafeLoader; same safe constructor set. Fall back when PyYAML was
# built without libyaml.
_YAML_SAFE_LOADER = (
    getattr(yaml, "CSafeLoader", None) or getattr(yaml, "SafeLoader", None)
    if yaml is not None
    else None
)


logger = logging.getLogger(__name__)


def _parse_pattern_list(raw: str) -> list[str]:
    return [part.strip() for part in raw.split(",") if part.strip()]


# Default lcm_recall RRF arm weights. Conservative down-weight of the weak FTS
# arm (the LongMemEval harness will tune from here); summary/chunk vector arms
# keep full say. See docs/retrieval-tools.md.
_DEFAULT_RECALL_ARM_WEIGHTS: dict[str, float] = {
    "fts": 0.5,
    "summary": 1.0,
    "chunk": 1.0,
}


def _parse_arm_weights(raw: str, defaults: dict[str, float]) -> dict[str, float]:
    """Leniently parse ``arm=weight`` pairs (e.g. ``fts=0.5,summary=1.0``).

    Unknown arm names, malformed pairs, and non-finite/non-numeric weights are
    skipped; any arm not overridden keeps its default. A wholly unparsable value
    therefore degrades to the defaults rather than erroring the tool.

    A negative weight is invalid -- it would invert RRF rank-monotonicity (a
    rank-1 hit scoring below a rank-2 hit) -- so it is rejected and the arm keeps
    its default with a logged warning. ``0.0`` is legal and cleanly drops the arm.
    """
    weights = dict(defaults)
    for part in raw.split(","):
        part = part.strip()
        if not part or "=" not in part:
            continue
        name, _, value = part.partition("=")
        name = name.strip().lower()
        if name not in defaults:
            continue
        try:
            parsed = float(value.strip())
        except (TypeError, ValueError):
            continue
        if parsed != parsed or parsed in (float("inf"), float("-inf")):
            continue
        if parsed < 0.0:
            logger.warning(
                "LCM_RECALL_ARM_WEIGHTS: negative weight %r for arm %r is "
                "invalid; using default %r",
                parsed,
                name,
                defaults[name],
            )
            continue
        weights[name] = parsed
    return weights


def _parse_int_env(key: str, default: int) -> int:
    raw = os.environ.get(key)
    if raw is None:
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


def _parse_float_env(key: str, default: float) -> float:
    raw = os.environ.get(key)
    if raw is None:
        return default
    try:
        return float(raw)
    except (TypeError, ValueError):
        return default


def _parse_bool_env(key: str, default: bool) -> bool:
    raw = os.environ.get(key)
    if raw is None:
        return default
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    return default


def _parse_str_env(key: str, default):
    return os.environ.get(key, default)


def _parse_int_env_with_source(
    key: str,
    default: int,
    *,
    default_source: str = "default",
) -> tuple[int, str, str | None]:
    raw = os.environ.get(key)
    if raw is None:
        return default, default_source, None
    try:
        return int(raw), f"env:{key}", None
    except (TypeError, ValueError):
        return default, default_source, f"invalid env {key}={raw!r} ignored"


def _parse_float_env_with_source(
    key: str,
    default: float,
    *,
    default_source: str = "default",
) -> tuple[float, str, str | None]:
    raw = os.environ.get(key)
    if raw is None:
        return default, default_source, None
    try:
        return float(raw), f"env:{key}", None
    except (TypeError, ValueError):
        return default, default_source, f"invalid env {key}={raw!r} ignored"


def _config_bool_disabled(value) -> bool:
    if isinstance(value, bool):
        return value is False
    if isinstance(value, (int, float)):
        return value == 0
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"0", "false", "no", "off"}:
            return True
        try:
            return float(normalized) == 0
        except ValueError:
            return False
    return False


def _hermes_config_path() -> Path:
    home = Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")
    return home / "config.yaml"


# Parsed config.yaml, keyed on (path, exact file text). Card t_90850d58:
# LCMConfig.from_env resolves ~12 config-file knobs, each through its own
# helper; when every helper re-parsed the file, one engine load under
# plugins/context_engine/__init__.py::_LOAD_LOCK cost 12 pure-Python parses
# (2.75 s measured, 5-10 s under host load). Every helper now reads through
# _hermes_config_yaml(), which re-reads the (small) file but parses only when
# its text changed -- so a config edit is still seen on the next read, with no
# mtime-granularity staleness. Contract: docs/lcm-init-boot-cost-contract.md.
_CONFIG_YAML_CACHE_LOCK = threading.Lock()
# Serializes the miss path (check -> parse -> store): concurrent misses parse
# once, and a slow parse of older text can never overwrite a newer entry.
_CONFIG_YAML_PARSE_LOCK = threading.Lock()
_config_yaml_cache: tuple[str, str, dict[str, Any]] | None = None


def _reset_config_yaml_cache() -> None:
    global _config_yaml_cache
    with _CONFIG_YAML_CACHE_LOCK:
        _config_yaml_cache = None


# While one engine is built: config path -> what it held at the first look. Emptied and marked done at the end,
# because a thread started meanwhile keeps a copy of the context.
_BUILD_CONFIGS: contextvars.ContextVar[dict[str, dict[str, Any]] | None] = contextvars.ContextVar(
    "lcm_build_configs", default=None)
_BUILD_DONE = "done"


@contextlib.contextmanager
def one_config_read():
    """Every setting of one engine build comes from one look at config.yaml: ~20 reads and copies of it before."""
    held: dict[str, dict[str, Any]] = {}
    token = _BUILD_CONFIGS.set(held)
    try:
        yield
    finally:
        _BUILD_CONFIGS.reset(token)
        held.clear()
        held[_BUILD_DONE] = {}


def _hermes_config_yaml() -> dict[str, Any]:
    """Return the parsed config.yaml; callers only read it."""
    held = _BUILD_CONFIGS.get()
    if held is None or _BUILD_DONE in held:
        return _read_config_yaml()
    path = str(_hermes_config_path())
    if path not in held:
        held[path] = _read_config_yaml()
    return held[path]


def _read_config_yaml() -> dict[str, Any]:
    """Return the parsed config.yaml (a private copy); parse only on change."""
    global _config_yaml_cache
    cfg_path = _hermes_config_path()
    try:
        text = cfg_path.read_text(encoding="utf-8-sig")  # config-reader: ok — vendored hermes-lcm: also runs without hermes_cli
    except Exception:
        return {}
    key_path = str(cfg_path)
    with _CONFIG_YAML_CACHE_LOCK:
        cached = _config_yaml_cache
    if cached is None or cached[0] != key_path or cached[1] != text:
        with _CONFIG_YAML_PARSE_LOCK:
            # Re-read under the lock: text read before it may predate an edit
            # another thread already cached; parsing that would store (and
            # return) the older config over the newer entry.
            try:
                text = cfg_path.read_text(encoding="utf-8-sig")  # config-reader: ok — vendored hermes-lcm: also runs without hermes_cli
            except Exception:
                return {}
            with _CONFIG_YAML_CACHE_LOCK:
                cached = _config_yaml_cache
            if cached is None or cached[0] != key_path or cached[1] != text:
                parsed = _load_hermes_config_yaml(text)
                with _CONFIG_YAML_CACHE_LOCK:
                    _config_yaml_cache = (key_path, text, parsed)
                cached = (key_path, text, parsed)
    # Callers only read today; the copy keeps one caller's mutation from
    # leaking into every later engine load.
    return copy.deepcopy(cached[2])


def _load_hermes_config_yaml(text: str | None = None) -> dict[str, Any]:
    """Parse config.yaml. Uncached -- call _hermes_config_yaml() instead."""
    if text is None:
        try:
            text = _hermes_config_path().read_text(encoding="utf-8-sig")  # config-reader: ok — vendored hermes-lcm: also runs without hermes_cli
        except Exception:
            return {}
    if yaml is not None:
        try:
            loaded = yaml.load(text, Loader=_YAML_SAFE_LOADER) or {}  # config-reader: ok — vendored hermes-lcm: also runs without hermes_cli
            return loaded if isinstance(loaded, dict) else {}
        except Exception:
            return {}

    root: dict[str, Any] = {}
    stack: list[tuple[int, dict[str, Any]]] = [(-1, root)]
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].rstrip()
        if not line.strip() or ":" not in line:
            continue
        indent = len(line) - len(line.lstrip(" \t"))
        key, raw_value = line.strip().split(":", 1)
        while stack and indent <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1] if stack else root
        value = raw_value.strip()
        if not value:
            child: dict[str, Any] = {}
            parent[key] = child
            stack.append((indent, child))
            continue
        value = value.strip("'\"")
        lowered = value.lower()
        if lowered in {"true", "yes", "on"}:
            parsed: Any = True
        elif lowered in {"false", "no", "off"}:
            parsed = False
        else:
            try:
                parsed = float(value) if "." in value else int(value)
            except ValueError:
                parsed = value
        parent[key] = parsed
    return root


_SUPPORTED_LCM_CONFIG_YAML_KEYS = {"context_threshold", "fresh_tail_shrink_over_threshold", "lock_hold_ledger", "replay_identity",
                                   "side_checkpoint", "fts_integrity_check_interval_hours",
                                   "weekly_cleanup", "weekly_cleanup_max_word_mb"}


def _ignored_lcm_config_yaml_keys(cfg: dict[str, Any] | None = None) -> list[str]:
    cfg = cfg if cfg is not None else _hermes_config_yaml()
    lcm_section = cfg.get("lcm") if isinstance(cfg, dict) else None
    if not isinstance(lcm_section, dict):
        return []
    return sorted(
        str(key)
        for key in lcm_section
        if str(key) not in _SUPPORTED_LCM_CONFIG_YAML_KEYS
    )


def _hermes_compression_threshold(default: float) -> float:
    """Read lcm.context_threshold or Hermes compression.threshold from config.yaml.

    Priority when no ``LCM_CONTEXT_THRESHOLD`` env var is set:
      1. ``lcm.context_threshold`` (LCM-specific override in config.yaml)
      2. ``compression.threshold`` (Hermes global setting, unless compression disabled)

    Hermes gateways may load ``~/.hermes/config.yaml`` without exporting every
    setting into the process environment. The ``lcm.context_threshold`` key lets
    operators tune LCM compaction independently of the Hermes compression setting.
    Disabled Hermes compression should not leak its threshold into LCM.
    """
    value, _source = _hermes_compression_threshold_with_source(default)
    return value


def _hermes_compression_threshold_with_source(default: float) -> tuple[float, str]:
    cfg = _hermes_config_yaml()
    try:
        lcm_section = cfg.get("lcm") or {}
        if isinstance(lcm_section, dict):
            lcm_val = lcm_section.get("context_threshold")
            if lcm_val is not None:
                return float(lcm_val), "config_yaml:lcm.context_threshold"
        compression = cfg.get("compression") or {}
        if not isinstance(compression, dict):
            return default, "default"
        if _config_bool_disabled(compression.get("enabled")):
            return default, "default"
        comp_val = compression.get("threshold")
        if comp_val is not None:
            return float(comp_val), "config_yaml:compression.threshold"
    except Exception:
        return default, "default"
    return default, "default"


def _hermes_compression_float(key: str, default: float) -> float:
    """Read ``compression.<key>`` (a float) from ~/.hermes/config.yaml.

    Used for the P2 calibration knobs (``skew_floor``, ``calibration_hard_frac``)
    so the LCM engine — a process-global singleton — sources them ONCE from config
    at construction, rather than having each agent_init mutate the shared instance
    (which would let one agent's config silently change another's calibration —
    Greptile PR #111). Returns ``default`` on any read/parse failure or absence.
    """
    # fork-parity: go through this module's own _hermes_config_yaml()
    # helper instead of a second raw yaml.safe_load. It already handles the
    # missing-file, unparseable, and no-yaml-installed cases (LCM is vendored
    # and cannot assume PyYAML), and it keeps this module's config reads on ONE
    # path — which is what upstream's test_config_read_guard is enforcing.
    try:
        cfg = _hermes_config_yaml()
        compression = cfg.get("compression") or {}
        val = compression.get(key)
        if val is None:
            return default
        val = float(val)
        return val if 0.0 < val <= 1.0 else default
    except Exception:
        return default


def _hermes_parallel_chunks(
    enabled: bool, chunk_tokens: int, max_concurrency: int
) -> tuple[bool, int, int]:
    """Read ``compression.parallel_chunks`` from ~/.hermes/config.yaml.

    Absent, malformed, or out-of-range fields keep their defaults, so a bad
    value can never turn the feature on or produce a zero-size chunk.
    """
    try:
        cfg = _hermes_config_yaml()
        section = (cfg.get("compression") or {}).get("parallel_chunks")
    except Exception:
        return enabled, chunk_tokens, max_concurrency
    if not isinstance(section, dict):
        return enabled, chunk_tokens, max_concurrency
    raw_enabled = section.get("enabled")
    if isinstance(raw_enabled, bool):
        enabled = raw_enabled
    for key, current in (("chunk_tokens", chunk_tokens), ("max_concurrency", max_concurrency)):
        raw = section.get(key)
        if isinstance(raw, bool) or raw is None:
            continue
        try:
            value = int(raw)
        except (TypeError, ValueError):
            continue
        if value <= 0:
            continue
        if key == "chunk_tokens":
            chunk_tokens = max(1000, value)
        else:
            max_concurrency = min(16, value)
    return enabled, chunk_tokens, max_concurrency


def _hermes_lcm_value(key: str):
    """Read ``lcm.<key>`` from ~/.hermes/config.yaml; None on absence/failure."""
    # fork-parity: same single-read-path rule as above.
    try:
        cfg = _hermes_config_yaml()
        return (cfg.get("lcm") or {}).get(key)
    except Exception:
        return None


def lock_hold_ledger_enabled() -> bool:
    """``lcm.lock_hold_ledger`` (default on): record holds of the lcm.db write lock of 2 s or more."""
    return not _config_bool_disabled(_hermes_lcm_value("lock_hold_ledger"))


def side_checkpoint_enabled() -> bool:
    """``lcm.side_checkpoint`` (default off): WAL checkpoints of lcm.db on a side thread, not inside a commit."""
    raw = _hermes_lcm_value("side_checkpoint")
    return raw is True or str(raw).strip().lower() in {"1", "true", "yes", "on"}


def weekly_cleanup_enabled() -> bool:
    """``lcm.weekly_cleanup`` (default on): the weekly look for deleted chats that still have rows, and the index pass."""
    return not _config_bool_disabled(_hermes_lcm_value("weekly_cleanup"))


#: A merge step that wrote a word of 39.7 MB (2.3 million rows, 18 bytes each) held the write lock of lcm.db for 485 to 530 ms
#: in 3 runs on a host at load 315; one of 37.8 MB for 112 to 151 ms on a host at load 24.
WEEKLY_CLEANUP_MAX_WORD_MB = 40


def weekly_cleanup_max_word_mb() -> int:
    """``lcm.weekly_cleanup_max_word_mb``: an index whose commonest word takes more is not merged; 0: none is."""
    return _hermes_lcm_int("weekly_cleanup_max_word_mb", WEEKLY_CLEANUP_MAX_WORD_MB)


INTEGRITY_CHECK_INTERVAL_ENV = "LCM_FTS_INTEGRITY_CHECK_INTERVAL_HOURS"
# Off: the check clones a large live lcm.db, and a save after that waited for seconds. ``hermes lcm check-copy`` checks a
# backup's copy instead.
DEFAULT_INTEGRITY_CHECK_INTERVAL_HOURS = -1.0


def integrity_check_interval() -> tuple[float, str]:
    """``(hours between automatic deep checks of the search index, where that came from)``.

    ``lcm.fts_integrity_check_interval_hours``, then the older env var, then never (-1). ``0`` checks at every engine start, a
    negative value never. A source without a finite number is passed over: ``nan`` would stop the checks unnoticed, and
    YAML's ``off`` is ``False``, which as a number would mean a check at every start.
    """
    key = "fts_integrity_check_interval_hours"
    for source, raw in ((f"lcm.{key}", _hermes_lcm_value(key)),
                        (INTEGRITY_CHECK_INTERVAL_ENV, os.environ.get(INTEGRITY_CHECK_INTERVAL_ENV))):
        try:
            hours = math.nan if raw is None or isinstance(raw, bool) else float(raw)
        except (TypeError, ValueError):
            continue
        if math.isfinite(hours):
            return hours, source
    return DEFAULT_INTEGRITY_CHECK_INTERVAL_HOURS, "default"


def integrity_check_off_note() -> list[str]:
    """The ``/lcm status`` line while the automatic deep check is off; nothing otherwise."""
    hours, source = integrity_check_interval()
    return [f"search_index_daily_check: off ({source}={hours:g})"] if hours < 0 else []


def _hermes_lcm_int(key: str, default: int) -> int:
    """Read ``lcm.<key>`` as a non-negative int; ``default`` on any failure."""
    val = _hermes_lcm_value(key)
    if val is None:
        return default
    try:
        parsed = int(val)
        return parsed if parsed >= 0 else default
    except (TypeError, ValueError):
        return default


def grep_agent_window_chars_setting(default: int = 0) -> int:
    """``lcm.grep_agent_window_chars`` (env LCM_GREP_AGENT_WINDOW_CHARS wins); also read by the mem0 history hint
    so its match='any' sentence ships only with the lcm_grep switch on (t_0bfb2615)."""
    return _parse_int_env("LCM_GREP_AGENT_WINDOW_CHARS", _hermes_lcm_int("grep_agent_window_chars", default))


def _lcm_config_bool(env_key: str, cfg_key: str, default: bool) -> bool:
    """Resolve a boolean knob: env override → lcm.<cfg_key> config → default.

    Fail-safe: only explicit falsy values ("0", "false", "no", "off") disable;
    unrecognized/garbage values keep the default (same doctrine as
    LCM_IDENTIFIER_FIDELITY — never silently drop a production behavior on a
    typo).
    """
    falsy = {"0", "false", "no", "off"}
    truthy = {"1", "true", "yes", "on"}

    raw_env = os.environ.get(env_key)
    if raw_env is not None:
        lowered = raw_env.strip().lower()
        if lowered in falsy:
            return False
        if lowered in truthy:
            return True
        return default

    val = _hermes_lcm_value(cfg_key)
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    lowered = str(val).strip().lower()
    if lowered in falsy:
        return False
    if lowered in truthy:
        return True
    return default


def _hermes_auxiliary_compression_timeout_ms(default: int) -> int:
    """Read Hermes auxiliary.compression.timeout when no LCM override is present.

    Hermes uses seconds for the auxiliary compression timeout, while LCM stores
    the summary timeout in milliseconds. Aligning the default keeps LCM summary
    calls from timing out earlier than the host compression route unless
    ``LCM_SUMMARY_TIMEOUT_MS`` is explicitly configured.
    """
    value, _source = _hermes_auxiliary_compression_timeout_ms_with_source(default)
    return value


def _hermes_auxiliary_compression_timeout_ms_with_source(default: int) -> tuple[int, str]:
    cfg = _hermes_config_yaml()
    try:
        auxiliary = cfg.get("auxiliary") or {}
        if not isinstance(auxiliary, dict):
            return default, "default"
        compression = auxiliary.get("compression") or {}
        if not isinstance(compression, dict):
            return default, "default"
        value = compression.get("timeout")
        if value is None:
            return default, "default"
        return int(float(value) * 1000), "config_yaml:auxiliary.compression.timeout"
    except Exception:
        return default, "default"


def _hermes_codex_gpt55_autoraise_with_source(default: bool) -> tuple[bool, str]:
    cfg = _hermes_config_yaml()
    try:
        compression = cfg.get("compression") or {}
        if not isinstance(compression, dict):
            return default, "default"
        for key in ("per_model_builtins", "codex_gpt55_autoraise"):  # second = legacy alias
            value = compression.get(key)
            if value is not None:
                return (not _config_bool_disabled(value)), f"config_yaml:compression.{key}"
        return default, "default"
    except Exception:
        return default, "default"


REPLAY_IDENTITY_MODES = ("content", "shadow", "uid")


_LAUNCH_DATABASE_PATH = "env:LCM_DATABASE_PATH"  # config_sources["database_path"]


def _replay_identity_setting(default: str) -> str:
    """``lcm.replay_identity`` (env LCM_REPLAY_IDENTITY wins); an unknown value means ``content``."""
    value = _parse_str_env("LCM_REPLAY_IDENTITY", _hermes_lcm_value("replay_identity"))
    if value is None:
        return default
    mode = str(value).strip().lower()
    return mode if mode in REPLAY_IDENTITY_MODES else "content"


@dataclass(frozen=True)
class _EnvFieldSpec:
    """One scalar ``LCM_*`` environment override: which config field it sets,
    its environment variable, and the Python type used to parse it."""

    name: str
    env_key: str
    py_type: type


# Single source of truth for the scalar LCM_* env overrides. ``from_env`` applies
# the non-source-tracked entries uniformly, and ``presets`` derives its
# preset-field lookups from the same list so the field/env/type mapping is not
# duplicated. Order mirrors the historical ``from_env`` order for readability.
ENV_FIELD_SPECS: tuple[_EnvFieldSpec, ...] = (
    _EnvFieldSpec("fresh_tail_count", "LCM_FRESH_TAIL_COUNT", int),
    _EnvFieldSpec("fresh_tail_max_tokens", "LCM_FRESH_TAIL_MAX_TOKENS", int),
    _EnvFieldSpec("leaf_chunk_tokens", "LCM_LEAF_CHUNK_TOKENS", int),
    _EnvFieldSpec("context_threshold", "LCM_CONTEXT_THRESHOLD", float),
    _EnvFieldSpec("incremental_max_depth", "LCM_INCREMENTAL_MAX_DEPTH", int),
    _EnvFieldSpec("condensation_fanin", "LCM_CONDENSATION_FANIN", int),
    _EnvFieldSpec("dynamic_leaf_chunk_enabled", "LCM_DYNAMIC_LEAF_CHUNK_ENABLED", bool),
    _EnvFieldSpec("dynamic_leaf_chunk_max", "LCM_DYNAMIC_LEAF_CHUNK_MAX", int),
    _EnvFieldSpec("cache_friendly_condensation_enabled", "LCM_CACHE_FRIENDLY_CONDENSATION_ENABLED", bool),
    _EnvFieldSpec("cache_friendly_min_debt_groups", "LCM_CACHE_FRIENDLY_MIN_DEBT_GROUPS", int),
    _EnvFieldSpec("deferred_maintenance_enabled", "LCM_DEFERRED_MAINTENANCE_ENABLED", bool),
    _EnvFieldSpec("deferred_maintenance_max_passes", "LCM_DEFERRED_MAINTENANCE_MAX_PASSES", int),
    _EnvFieldSpec("critical_budget_pressure_ratio", "LCM_CRITICAL_BUDGET_PRESSURE_RATIO", float),
    _EnvFieldSpec("threshold_full_sweep_enabled", "LCM_THRESHOLD_FULL_SWEEP_ENABLED", bool),
    _EnvFieldSpec("summary_prefix_target_tokens", "LCM_SUMMARY_PREFIX_TARGET_TOKENS", int),
    _EnvFieldSpec("l2_budget_ratio", "LCM_L2_BUDGET_RATIO", float),
    _EnvFieldSpec("l3_truncate_tokens", "LCM_L3_TRUNCATE_TOKENS", int),
    _EnvFieldSpec("max_assembly_tokens", "LCM_MAX_ASSEMBLY_TOKENS", int),
    _EnvFieldSpec("reserve_tokens_floor", "LCM_RESERVE_TOKENS_FLOOR", int),
    _EnvFieldSpec("custom_instructions", "LCM_CUSTOM_INSTRUCTIONS", str),
    _EnvFieldSpec("extraction_enabled", "LCM_EXTRACTION_ENABLED", bool),
    _EnvFieldSpec("extraction_model", "LCM_EXTRACTION_MODEL", str),
    _EnvFieldSpec("extraction_output_path", "LCM_EXTRACTION_OUTPUT_PATH", str),
    _EnvFieldSpec("assertions_enabled", "LCM_ASSERTIONS_ENABLED", bool),
    _EnvFieldSpec("query_views_enabled", "LCM_QUERY_VIEWS_ENABLED", bool),
    _EnvFieldSpec(
        "adaptive_retrieval_enabled", "LCM_ADAPTIVE_RETRIEVAL_ENABLED", bool
    ),
    _EnvFieldSpec(
        "assertion_extraction_enabled", "LCM_ASSERTION_EXTRACTION_ENABLED", bool
    ),
    _EnvFieldSpec("assertion_extraction_model", "LCM_ASSERTION_EXTRACTION_MODEL", str),
    _EnvFieldSpec(
        "assertion_extraction_max_sources_per_pass",
        "LCM_ASSERTION_EXTRACTION_MAX_SOURCES_PER_PASS",
        int,
    ),
    _EnvFieldSpec(
        "assertion_extraction_timeout_seconds",
        "LCM_ASSERTION_EXTRACTION_TIMEOUT_SECONDS",
        float,
    ),
    _EnvFieldSpec("sensitive_patterns_enabled", "LCM_SENSITIVE_PATTERNS_ENABLED", bool),
    _EnvFieldSpec("large_output_externalization_enabled", "LCM_LARGE_OUTPUT_EXTERNALIZATION_ENABLED", bool),
    _EnvFieldSpec("large_output_externalization_threshold_chars", "LCM_LARGE_OUTPUT_EXTERNALIZATION_THRESHOLD_CHARS", int),
    _EnvFieldSpec("large_output_externalization_path", "LCM_LARGE_OUTPUT_EXTERNALIZATION_PATH", str),
    _EnvFieldSpec("large_output_active_replay_stubbing_enabled", "LCM_LARGE_OUTPUT_ACTIVE_REPLAY_STUBBING_ENABLED", bool),
    _EnvFieldSpec("large_output_active_replay_stub_threshold_tokens", "LCM_LARGE_OUTPUT_ACTIVE_REPLAY_STUB_THRESHOLD_TOKENS", int),
    _EnvFieldSpec("large_output_transcript_gc_enabled", "LCM_LARGE_OUTPUT_TRANSCRIPT_GC_ENABLED", bool),
    _EnvFieldSpec("summary_model", "LCM_SUMMARY_MODEL", str),
    _EnvFieldSpec("summary_circuit_breaker_failure_threshold", "LCM_SUMMARY_CIRCUIT_BREAKER_FAILURE_THRESHOLD", int),
    _EnvFieldSpec("summary_circuit_breaker_cooldown_seconds", "LCM_SUMMARY_CIRCUIT_BREAKER_COOLDOWN_SECONDS", int),
    _EnvFieldSpec("summary_spend_max_calls", "LCM_SUMMARY_SPEND_MAX_CALLS", int),
    _EnvFieldSpec("summary_spend_window_seconds", "LCM_SUMMARY_SPEND_WINDOW_SECONDS", float),
    _EnvFieldSpec("summary_spend_backoff_seconds", "LCM_SUMMARY_SPEND_BACKOFF_SECONDS", float),
    _EnvFieldSpec("expansion_model", "LCM_EXPANSION_MODEL", str),
    _EnvFieldSpec("expansion_context_tokens", "LCM_EXPANSION_CONTEXT_TOKENS", int),
    _EnvFieldSpec("summary_timeout_ms", "LCM_SUMMARY_TIMEOUT_MS", int),
    _EnvFieldSpec("expansion_timeout_ms", "LCM_EXPANSION_TIMEOUT_MS", int),
    _EnvFieldSpec("database_path", "LCM_DATABASE_PATH", str),
    _EnvFieldSpec("embeddings_enabled", "LCM_EMBEDDINGS_ENABLED", bool),
    _EnvFieldSpec("rerank_enabled", "LCM_RERANK_ENABLED", bool),
    _EnvFieldSpec("recall_scan_rows", "LCM_RECALL_SCAN_ROWS", int),
    _EnvFieldSpec("recall_scan_max_rows", "LCM_RECALL_SCAN_MAX_ROWS", int),
    _EnvFieldSpec("recall_scan_budget_s", "LCM_RECALL_SCAN_BUDGET_S", float),
    _EnvFieldSpec("recall_reference_strict", "LCM_RECALL_REFERENCE_STRICT", bool),
    _EnvFieldSpec("proactive_recall_enabled", "LCM_PROACTIVE_RECALL_ENABLED", bool),
    _EnvFieldSpec("proactive_recall_min_score", "LCM_PROACTIVE_RECALL_MIN_SCORE", float),
    _EnvFieldSpec("proactive_recall_budget_tokens", "LCM_PROACTIVE_RECALL_BUDGET_TOKENS", int),
    _EnvFieldSpec("proactive_recall_provider", "LCM_PROACTIVE_RECALL_PROVIDER", str),
    _EnvFieldSpec("preanswer_evidence_enabled", "LCM_PREANSWER_EVIDENCE_ENABLED", bool),
    _EnvFieldSpec("preanswer_evidence_mode", "LCM_PREANSWER_EVIDENCE_MODE", str),
    _EnvFieldSpec("selective_compiler_enabled", "LCM_SELECTIVE_COMPILER_ENABLED", bool),
    _EnvFieldSpec("selective_compiler_model", "LCM_SELECTIVE_COMPILER_MODEL", str),
    _EnvFieldSpec("embedding_bounded_scan_rows", "LCM_EMBEDDING_BOUNDED_SCAN_ROWS", int),
    _EnvFieldSpec("embedding_storage_dtype", "LCM_EMBEDDING_STORAGE_DTYPE", str),
    _EnvFieldSpec("embedding_store_dim", "LCM_EMBEDDING_STORE_DIM", int),
    _EnvFieldSpec("embedding_binary_prescreen", "LCM_EMBEDDING_BINARY_PRESCREEN", bool),
    _EnvFieldSpec("knn_prescreen_multiplier", "LCM_KNN_PRESCREEN_MULTIPLIER", int),
    _EnvFieldSpec("embedding_provider", "LCM_EMBEDDING_PROVIDER", str),
    _EnvFieldSpec("embedding_model", "LCM_EMBEDDING_MODEL", str),
    _EnvFieldSpec("embedding_content_policy", "LCM_EMBED_CONTENT_POLICY", str),
    _EnvFieldSpec("ollama_base_url", "LCM_OLLAMA_BASE_URL", str),
    _EnvFieldSpec("embedding_query_timeout_s", "LCM_EMBEDDING_QUERY_TIMEOUT_S", float),
    _EnvFieldSpec("recall_query_timeout_s", "LCM_RECALL_QUERY_TIMEOUT_S", float),
    _EnvFieldSpec("embedding_backfill_timeout_s", "LCM_EMBEDDING_BACKFILL_TIMEOUT_S", float),
    _EnvFieldSpec("embedding_max_batch_items", "LCM_EMBEDDING_MAX_BATCH_ITEMS", int),
    _EnvFieldSpec("embedding_query_spend_max_calls", "LCM_EMBEDDING_QUERY_SPEND_MAX_CALLS", int),
    _EnvFieldSpec("embedding_query_spend_window_seconds", "LCM_EMBEDDING_QUERY_SPEND_WINDOW_SECONDS", float),
    _EnvFieldSpec("embedding_query_spend_backoff_seconds", "LCM_EMBEDDING_QUERY_SPEND_BACKOFF_SECONDS", float),
    _EnvFieldSpec("new_session_retain_depth", "LCM_NEW_SESSION_RETAIN_DEPTH", int),
    _EnvFieldSpec("doctor_clean_apply_enabled", "LCM_DOCTOR_CLEAN_APPLY_ENABLED", bool),
    _EnvFieldSpec("empty_lifecycle_gc_enabled", "LCM_EMPTY_LIFECYCLE_GC_ENABLED", bool),
    _EnvFieldSpec("empty_lifecycle_gc_threshold", "LCM_EMPTY_LIFECYCLE_GC_THRESHOLD", int),
    _EnvFieldSpec("empty_lifecycle_gc_interval_hours", "LCM_EMPTY_LIFECYCLE_GC_INTERVAL_HOURS", float),
    _EnvFieldSpec("temporal_rollups_enabled", "LCM_TEMPORAL_ROLLUPS_ENABLED", bool),
    _EnvFieldSpec("rollup_daily_target_tokens", "LCM_ROLLUP_DAILY_TARGET_TOKENS", int),
    _EnvFieldSpec("rollup_daily_max_tokens", "LCM_ROLLUP_DAILY_MAX_TOKENS", int),
    _EnvFieldSpec("rollup_aggregate_max_tokens", "LCM_ROLLUP_AGGREGATE_MAX_TOKENS", int),
    _EnvFieldSpec("rollup_builds_per_pass", "LCM_ROLLUP_BUILDS_PER_PASS", int),
    _EnvFieldSpec("rollup_maintenance_budget_ms", "LCM_ROLLUP_MAINTENANCE_BUDGET_MS", int),
)

_PARSER_BY_TYPE = {
    int: _parse_int_env,
    float: _parse_float_env,
    bool: _parse_bool_env,
    str: _parse_str_env,
}

# Fields whose env reading needs provenance tracking or a computed default;
# ``from_env`` handles these explicitly, so the uniform loop skips them.
_SOURCE_TRACKED_ENV_FIELDS = frozenset({
    "fresh_tail_count",
    "fresh_tail_max_tokens",
    "leaf_chunk_tokens",
    "context_threshold",
    "summary_spend_max_calls",
    "summary_spend_window_seconds",
    "summary_spend_backoff_seconds",
    "summary_timeout_ms",
})

# Fields exposed as runtime preset overrides (consumed by presets.py).
_PRESET_ENV_FIELDS = frozenset({
    "context_threshold",
    "fresh_tail_count",
    "leaf_chunk_tokens",
    "condensation_fanin",
    "incremental_max_depth",
})


@dataclass
class LCMConfig:
    """All tunables for the LCM engine."""

    # -- Fresh tail: recent messages never compacted ---
    fresh_tail_count: int = 32
    # Token-budgeted fresh tail (compression.target_ratio support).
    # When enabled and a context window is known, the fresh tail is sized
    # dynamically: keep the most recent messages whose estimated tokens fit
    # ``target_ratio × threshold_tokens`` (floored at ``fresh_tail_count``
    # messages, capped at ``fresh_tail_max_tokens``). Disabled or degenerate
    # inputs reproduce the legacy fixed-count tail exactly.
    # Fork subsystem (backs _dynamic_fresh_tail_count/_refresh_fresh_tail_token_budget);
    # supersedes upstream's minimal ``fresh_tail_max_tokens: int = 0`` suffix cap.
    fresh_tail_token_budget_enabled: bool = True
    # 0 = derive from target_ratio × threshold_tokens; >0 = explicit budget.
    fresh_tail_token_budget: int = 0
    # Hard cap on the derived/explicit budget (guards 1M-window models).
    # Fork default 60_000 (NOT upstream's minimal 0): the fork ships a real
    # working cap so the token-budgeted fresh tail is bounded out of the box,
    # asserted by test_lcm_fresh_tail_token_budget::TestConfigPlumbing.
    # An earlier merge took upstream's `= 0` here; restored to the fork value.
    fresh_tail_max_tokens: int = 60_000
    # Fork: when the floored tail ALONE is over threshold_tokens (large tool
    # results), size it by the token budget below the fresh_tail_count floor so
    # compaction can make progress. lcm.fresh_tail_shrink_over_threshold /
    # LCM_FRESH_TAIL_SHRINK_OVER_THRESHOLD=0 switches it off.
    fresh_tail_shrink_over_threshold: bool = True
    # Fleet-standard kept-tail ratio, sourced from compression.target_ratio
    # (config.yaml) exactly like skew_floor — the LCM engine is a process-global
    # singleton, so this is read ONCE at construction (Greptile #111 discipline).
    # NOTE: the fleet key is compression.target_ratio; an ``lcm.target_ratio``
    # key is intentionally NOT read.
    target_ratio: float = 0.20

    # -- Compaction thresholds ---
    # Max source tokens in a leaf chunk before summarization triggers
    leaf_chunk_tokens: int = 20_000
    # Fraction of context window that triggers compaction (0.0–1.0)
    context_threshold: float = 0.35
    # Mirror Hermes Agent's Codex gpt-5.5 route-specific threshold auto-raise
    # when LCM is inheriting the host compression threshold. Explicit LCM
    # threshold overrides remain authoritative. Off unless the host sets
    # compression.per_model_builtins (or legacy codex_gpt55_autoraise) true.
    codex_gpt55_autoraise_enabled: bool = False
    # Max condensation depth (-1 = unlimited, 0 = leaf only)
    incremental_max_depth: int = 3
    # How many same-depth summaries trigger condensation
    condensation_fanin: int = 4
    # When enabled, leaf compaction may use a larger working chunk size based on backlog pressure
    dynamic_leaf_chunk_enabled: bool = False
    # Upper bound for the working dynamic leaf chunk threshold
    dynamic_leaf_chunk_max: int = 40_000
    # When enabled, suppress follow-on condensation after a leaf pass unless
    # debt/pressure says the extra churn is worth it
    cache_friendly_condensation_enabled: bool = False
    # Minimum number of same-depth fanin groups before one follow-on
    # condensation pass is allowed in cache-friendly mode
    cache_friendly_min_debt_groups: int = 2
    # When enabled, turns can persist raw-backlog maintenance debt and use
    # later bounded catch-up passes to reduce it.
    deferred_maintenance_enabled: bool = False
    # Maximum extra leaf passes a debt-triggered later turn may spend on
    # catch-up work.
    deferred_maintenance_max_passes: int = 4
    # Disabled at 0.0. When set, only bypass cache-friendly/deferred polite
    # gates once prompt pressure reaches this fraction of the context window.
    critical_budget_pressure_ratio: float = 0.0
    # Opt into one bounded synchronous sweep after threshold pressure is reached.
    threshold_full_sweep_enabled: bool = False
    # Minimum fraction of ``threshold_tokens`` a session must reach before the
    # engine may request a MAINTENANCE compaction (the "compactable backlog
    # outside the fresh tail" / "ignored-message backlog" arms) on the
    # divergent-replay path.
    #
    # Without this, that path checks leaf-compaction ELIGIBILITY with no token
    # gate at all, while the non-divergent path gates the same check behind
    # ``rough >= threshold_tokens``. The divergent path is entered whenever
    # ingest externalized something (media, base64, a large tool result), so a
    # media-heavy session compacts at any size: measured production fires at
    # 21%, 23% and 32% of threshold within eight minutes of one another, whose
    # yields (27-47% freed) were far worse than pressure-driven compactions
    # (84-86%). Each one still costs a summarizer call and the whole prompt
    # cache.
    #
    # 0.0 disables the floor (previous behavior). Deterministic ingest-cleanup
    # adoption is NOT affected — it returns before this gate, costs no
    # summarizer spend, and must stay available at any size.
    maintenance_min_pressure_ratio: float = 0.0
    # Cache-hit ceiling for the same opportunistic maintenance arms. A session
    # at a high cache-hit rate is in its CHEAPEST state — only the delta since
    # the last turn is uncached. Compacting rewrites the prefix, so the next
    # turn re-reads everything uncached AND pays a summarizer call. Measured
    # 2026-08-08: a fire at 61% of threshold on a 100%-warm cache made the next
    # turn 106x more expensive (~1,221 -> ~129,202 uncached tokens).
    #
    # Only applies BELOW the real threshold; at or above it, overflow beats
    # cache and the compaction always proceeds. Fails OPEN when the provider
    # reports no cache metrics. 0.0 disables the gate (previous behavior).
    maintenance_max_cache_hit_ratio: float = 0.0
    # Target frontier-summary size after a sweep (0 = derive one leaf budget).
    summary_prefix_target_tokens: int = 0

    # -- P2 "compact on the truth" calibration (shared via ContextEngine ABC) ---
    # Lower clamp on the measured real/rough skew (never scale an estimate below
    # this fraction). Sourced from compression.skew_floor.
    skew_floor: float = 0.7
    # Raw-rough window fraction at which compaction fires regardless of skew
    # (dense-paste / 413 ceiling). Sourced from compression.calibration_hard_frac.
    calibration_hard_frac: float = 0.95

    # -- Parallel leaf summary (compression.parallel_chunks) ---
    # Map-reduce a large leaf summary: split at message boundaries that never
    # cut a tool-call/result pair, summarize chunks concurrently, reduce once.
    # Default OFF. Sourced from compression.parallel_chunks in config.yaml.
    parallel_chunks_enabled: bool = False
    parallel_chunk_tokens: int = 120_000
    parallel_max_concurrency: int = 4

    # -- Escalation ---
    # L2 bullet budget as fraction of L1
    l2_budget_ratio: float = 0.50
    # L3 deterministic truncate token limit
    l3_truncate_tokens: int = 512

    # -- Assembly guardrails ---
    # Hard cap for the assembled active context (0 = disabled)
    max_assembly_tokens: int = 0
    # Reserve this many tokens from the model context window before assembly
    # (0 = disabled). Effective cap becomes context_length - reserve_tokens_floor.
    reserve_tokens_floor: int = 0

    # -- Session and message filtering ---
    # Sessions to exclude from LCM storage entirely.
    ignore_session_patterns: list[str] = field(default_factory=list)
    # Sessions that may read carried-over LCM state but never write new data.
    stateless_session_patterns: list[str] = field(default_factory=list)
    # Per-message regex patterns; matching messages are skipped before LCM storage.
    ignore_message_patterns: list[str] = field(default_factory=list)
    # Diagnostics: where each pattern list came from.
    ignore_session_patterns_source: str = "default"
    stateless_session_patterns_source: str = "default"
    ignore_message_patterns_source: str = "default"

    # -- Summary instructions ---
    # Custom instructions injected into all summarization prompts
    custom_instructions: str = ""

    # -- Pre-compaction extraction ---
    # Extract decisions/commitments to files before compaction
    extraction_enabled: bool = False
    # Model for extraction (empty = fall back to summary_model)
    extraction_model: str = ""
    # Directory for daily extraction files (empty = auto: ~/.hermes/lcm-extractions/)
    extraction_output_path: str = ""

    # -- V4 assertion sidecar --
    # Materializes the rebuildable assertion tables in the same profile lcm.db.
    # This does not enable extraction or backfill; it only binds schema/read APIs.
    assertions_enabled: bool = False
    # Materializes demand-shaped query evidence views in the same profile DB.
    # Default off; enabling this store does not invoke a model or retrieval provider.
    query_views_enabled: bool = False
    # Exposes the bounded single-turn retrieval controller. Enabling it also
    # binds the same-database query-view store needed for warm evidence reuse.
    # The controller itself never invokes a model or provider.
    adaptive_retrieval_enabled: bool = False
    # Enables the separate structured exact-row extractor. Default off: merely
    # enabling the assertion store never performs a model/provider call.
    assertion_extraction_enabled: bool = False
    # Empty falls back to extraction_model, then summary_model.
    assertion_extraction_model: str = ""
    # Per pre-compaction batch. Runtime clamps to [1, 8].
    assertion_extraction_max_sources_per_pass: int = 4
    # Per exact source provider call. Runtime clamps to [0.1, 120] seconds.
    assertion_extraction_timeout_seconds: float = 30.0

    # -- Sensitive-pattern handling ---
    # Disabled by default. When enabled, named patterns redact matching secrets
    # before LCM storage, FTS indexing, summarization, or externalization.
    sensitive_patterns_enabled: bool = False
    # Named pattern catalog entries to apply when sensitive handling is enabled.
    sensitive_patterns: list[str] = field(
        default_factory=lambda: ["api_key", "bearer_token", "password_assignment", "private_key"]
    )
    # Diagnostics: where the sensitive pattern list came from.
    sensitive_patterns_source: str = "default"

    # -- Large tool-output externalization ---
    # When enabled, oversized tool results are written to plugin-managed storage
    # and replaced with compact references in pre-compaction serializer input.
    large_output_externalization_enabled: bool = False
    # Character threshold above which tool results are externalized.
    large_output_externalization_threshold_chars: int = 12_000
    # Explicit storage directory for externalized payloads (empty = auto under hermes home).
    large_output_externalization_path: str = ""
    # Replace eligible textual tool results with durable compact refs in
    # provider-visible replay. Current-turn ingest is intercepted immediately;
    # historical assembly separately respects the protected fresh tail. This
    # remains opt-in and requires large-output externalization.
    large_output_active_replay_stubbing_enabled: bool = False
    # Token-aware active-replay threshold. The character threshold above still
    # controls ordinary ingest externalization; this threshold controls when a
    # provider-visible textual tool result is replaced by its durable ref.
    large_output_active_replay_stub_threshold_tokens: int = 25_000
    # When enabled, already-externalized summarized tool-result transcript rows may
    # be rewritten to compact GC placeholders after successful leaf compaction.
    large_output_transcript_gc_enabled: bool = False

    # -- Models ---
    summary_model: str = ""       # empty = use Hermes auxiliary model
    # Optional fallback summary models tried after summary_model/task default.
    summary_fallback_models: list[str] = field(default_factory=list)
    # Consecutive failed summary calls before a route is skipped temporarily.
    summary_circuit_breaker_failure_threshold: int = 2
    # Seconds to skip an open summary route before allowing a retry.
    summary_circuit_breaker_cooldown_seconds: int = 300
    # Sliding-window cap for paid/auxiliary summarizer calls before falling
    # back to deterministic L3 truncation. 0 disables the spend guard.
    summary_spend_max_calls: int = 24
    # Window, in seconds, over which summary spend calls are counted.
    summary_spend_window_seconds: float = 600.0
    # Backoff, in seconds, after the spend window is exhausted.
    summary_spend_backoff_seconds: float = 1800.0
    expansion_model: str = ""     # empty = fall back to summary_model / Hermes auxiliary model
    # Serialized summary/raw/child-source/externalized context budget fed to lcm_expand_query's auxiliary LLM before it returns a bounded answer.
    expansion_context_tokens: int = 32_000

    # -- Timeouts ---
    summary_timeout_ms: int = 60_000
    expansion_timeout_ms: int = 120_000

    # -- Storage ---
    # empty = HERMES_HOME/lcm.db; LCM_DATABASE_PATH may override it, for the launch profile only (database_path_for)
    database_path: str = ""
    # How a replayed row is matched to its stored copy: content (compare text) | shadow (compare text, log where the
    # ids disagree as record_mismatch) | uid (the host's message_uid). Fork-only. lcm.replay_identity /
    # LCM_REPLAY_IDENTITY.
    replay_identity: str = "shadow"
    # Optional per-row AEAD for raw message columns. When enabled, cryptography
    # must be installed and the profile-local key file is created with 0600.
    encryption_enabled: bool = False
    encryption_key_path: str = ""  # empty = HERMES_HOME/lcm-row.key
    # Retention policy reported by status/doctor. Cleanup remains explicit.
    retention_ttl_days: int = 14
    # 20 GiB (t_b81eac3d): the default profile holds ~14.7 GB of live rows after dedup+VACUUM,
    # so 1 GiB read exceeded permanently. Report-only; LCM_RETENTION_MAX_BYTES overrides.
    retention_max_bytes: int = 20 * 1024 * 1024 * 1024

    # -- Embeddings (default-off until a provider/model are configured) ---
    embeddings_enabled: bool = False
    # lcm_recall cross-encoder rerank stage (voyage rerank-2.5-lite over the top
    # fused candidates). Default-off: recall ships value on RRF order alone, and
    # rerank is one extra billable API call the operator opts into.
    rerank_enabled: bool = False
    embedding_bounded_scan_rows: int = 2_000
    # Vector storage dtype for NEWLY-registered embedding profiles: float32
    # (default; a stock install keeps summary vectors byte-identical) or int8
    # (per-vector symmetric quantization + a binary sign-bit prescreen column,
    # unlocking full-corpus two-stage KNN). dtype is part of the profile identity
    # hash, so an int8 identity never mixes with existing float32 vectors.
    embedding_storage_dtype: str = "float32"
    # Optional Matryoshka store dimension for newly-registered profiles (0 =
    # full profile dim). When >0 and < the provider dim, vectors are truncated
    # to this many leading dims and renormalized before storage/quantization.
    # Also a profile-identity component (the stored dim is hashed), so truncated
    # vectors never mix with full-dim ones.
    embedding_store_dim: int = 0
    # Write the sign-bit prescreen for float32 identities too (int8 always writes
    # it). float32-vec + prescreen = the full-corpus two-stage KNN with EXACT
    # float rescore of survivors (highest recall, ~10x less query RAM than a full
    # float32 scan). Default-off keeps stock float32 identities byte-identical and
    # binary-free (legacy bounded path); enable it on a DISTINCT identity so
    # prescreen rows never mix into a legacy float32 identity.
    embedding_binary_prescreen: bool = False
    # Stage-1 prescreen breadth for the two-stage (binary Hamming -> int8/float
    # rescore) KNN: M = knn_prescreen_multiplier x k survivors are rescored.
    # Larger widens the approximate prescreen toward exact recall at more cost.
    knn_prescreen_multiplier: int = 4
    # lcm_recall candidate-scan BATCH SIZE. lcm_recall promises "all
    # conversations, all time", so it must NOT inherit the small
    # recency-truncating grep bound above (that structurally hides the oldest
    # memories). It used to be a hard bound, which made the promise false at
    # scale: at 185k vectors it scored only the 25k most-recent and recall for
    # ageing content went to zero (FINDING-F31 §2). The scan now covers the
    # WHOLE corpus and this value bounds only how many vectors are resident per
    # batch (a running top-k spans the batches), so it trades peak memory, not
    # coverage.
    recall_scan_rows: int = 25_000
    # Hard candidate cap for the lcm_recall scan; 0 = unlimited (the default:
    # cover everything). Set it only for a pathological corpus -- a capped scan
    # reports coverage='bounded' and discloses the scanned/total ratio, exactly
    # as the old recency window did.
    recall_scan_max_rows: int = 0
    # Optional hard latency budget for the lcm_recall scan, in seconds; 0 = no
    # early stop (the default). When set, a scan that overruns it stops between
    # batches and degrades to coverage='bounded' rather than silently paying an
    # unbounded cost. This is the ONLY thing that truncates a default scan.
    recall_scan_budget_s: float = 0.0
    # Per-arm RRF fusion weights for lcm_recall's 3-arm hybrid (fts/summary/chunk).
    # Down-weighting the weak FTS arm keeps naive equal-weight fusion from dragging
    # fused recall below its best (vector) arm — measured −21 R@5 on LongMemEval.
    # Override via LCM_RECALL_ARM_WEIGHTS ("fts=0.5,summary=1.0,chunk=1.0").
    recall_arm_weights: dict[str, float] = field(
        default_factory=lambda: dict(_DEFAULT_RECALL_ARM_WEIGHTS)
    )
    # Reference-strict delivery for detail='answer_ready' (FINDING-F35 §2): a hit
    # that cannot carry a truthful (store_id, char_start, char_end) source span is
    # never delivered as evidence; the next-ranked citable hit takes its slot and
    # the omission count is surfaced in provenance.answer_ready. ON by default --
    # delivering evidence the product cannot cite is a correctness defect, and the
    # consumers that validate references fail CLOSED on an unreferenced card, so a
    # single uncitable hit destroys the whole response. Set False only for a host
    # that renders recall without citations and wants summary hits back; disabled,
    # the answer_ready response is byte-identical to the pre-F35 delivery.
    recall_reference_strict: bool = True
    # -- Proactive memory injection (SPEC F, default-OFF) ---
    # At active-context assembly, embed the newest user message and run the
    # lcm_recall pipeline to surface cross-session memories the model would
    # otherwise have to lcm_recall by hand. Default-off => byte-identical
    # assembly; when disabled the whole path is skipped before any work.
    proactive_recall_enabled: bool = False
    # Relevance floor on the lcm_recall composite score. Two regimes:
    #  - rerank OFF (default): the score is RRF-scale (~0.014-0.05); a single
    #    top-ranked arm hit is ~0.016, so this floor mainly drops ancient or
    #    low-ranked hits. The default keeps fresh top-of-arm hits.
    #  - rerank ON: a cross-encoder relevance in [0,1] dominates the score;
    #    raise this floor (e.g. ~0.3) for a true semantic gate.
    proactive_recall_min_score: float = 0.01
    # Hard token budget for the single injected "relevant memories" block.
    proactive_recall_budget_tokens: int = 500
    # Optional embedding-provider override for the injection query only (e.g.
    # keep a local fastembed provider for the offline injection path even when
    # interactive search uses voyage). Empty => reuse the main provider/model.
    proactive_recall_provider: str = ""
    # Product-owned automatic evidence validation at the official
    # ``pre_llm_call`` seam. Default-off preserves the exact ordinary hook
    # context and performs no retrieval or computation work.
    preanswer_evidence_enabled: bool = False
    # Empty preserves the historical boolean-only behavior: when the master
    # flag is true it resolves to ``legacy_selective``. Explicit values are
    # off | legacy_selective | requirements_v1. The master flag remains the
    # default-off activation boundary.
    preanswer_evidence_mode: str = ""
    # Optional minimal semantic selector for code-derived closed operations.
    # It is independent and default-off; enabling pre-answer evidence alone
    # still performs only the provider-free session-bundle path.
    selective_compiler_enabled: bool = False
    selective_compiler_model: str = ""
    embedding_provider: str = ""
    embedding_model: str = ""
    # Content-aware chunk policy for the raw-history chunk corpus:
    # conversational (default) | heads | full. Unknown values degrade to the
    # default in the chunker's normalize_content_policy.
    embedding_content_policy: str = "conversational"
    ollama_base_url: str = "http://localhost:11434"
    embedding_query_timeout_s: float = 3.0
    # t_35f51cdc / t_0bfb2615 (default 0 = off, the tool schema and results are unchanged): > 0 exposes lcm_grep's
    # match="any" in its schema and gives each cross-session match="any" message hit a `window` of this many
    # characters (the hit and its session neighbours). lcm.grep_agent_window_chars / LCM_GREP_AGENT_WINDOW_CHARS.
    grep_agent_window_chars: int = 0
    # With grep_agent_window_chars > 0: one lcm_grep result is at most this many characters; whole hits are cut
    # from the end and the result says how many. lcm.grep_agent_result_chars / LCM_GREP_AGENT_RESULT_CHARS.
    grep_agent_result_chars: int = 12_000
    # Dedicated deadline for lcm_recall. It fans out three sequential arms (FTS +
    # summary KNN + chunk KNN) plus fusion, hydration, and an optional rerank, so
    # it needs more headroom than lcm_grep's single-arm query deadline above
    # (which stays 3.0s). sprint-opt-2.
    recall_query_timeout_s: float = 8.0
    # Per-provider-operation deadline for bulk document embedding. This is
    # deliberately separate from the latency-sensitive query deadline; the
    # whole backfill invocation is additionally governed by
    # LCM_EMBEDDING_BACKFILL_BUDGET_S (0 = unlimited, checked between batches).
    embedding_backfill_timeout_s: float = 120.0
    # Voyage caps a single embeddings request at 1000 input items; document
    # batches split at this many items in addition to the token budget.
    embedding_max_batch_items: int = 1000
    # Sliding-window spend guard for the latency-sensitive QUERY embedding path
    # (resolve_provider(for_backfill=False)). The historical hardcoded default
    # was 60 calls / 60s window / 60s backoff -- a backfill-economy control that
    # silently gutted retrieval when a tight query loop (e.g. a benchmark firing
    # hundreds of query embeds in a minute) crossed 60 calls and every further
    # call was rejected pre-network with ProviderRateLimited (~9k tokens for 451
    # query embeds is negligible spend, so the low ceiling bought nothing). The
    # default is now generous; max_calls=0 disables the guard entirely. Backfill
    # keeps its own bulk contract (max_calls=0) and is unaffected.
    embedding_query_spend_max_calls: int = 600
    embedding_query_spend_window_seconds: float = 60.0
    embedding_query_spend_backoff_seconds: float = 60.0

    # -- Session carry-over ---
    # Depth retained after /new (-1 = all, 0 = nothing, 2 = keep d2+)
    new_session_retain_depth: int = 2
    # Safety gate: destructive `/lcm doctor clean apply` workflow is disabled by default.
    doctor_clean_apply_enabled: bool = False

    # -- Lifecycle GC ---
    # Enables automatic pruning of lifecycle rows for sessions that never
    # ingested any messages or nodes (gateway restart orphans, ephemeral
    # cron ticks, etc.).  Runs at session-start when the lifecycle table
    # exceeds ``empty_lifecycle_gc_threshold`` rows.
    empty_lifecycle_gc_enabled: bool = True
    # Number of lifecycle rows at which the GC pass fires.  Default 200
    # so fresh installs skip the work until enough churn has occurred.
    empty_lifecycle_gc_threshold: int = 200
    # Age guard for automatic lifecycle GC. Startup GC must not delete
    # recently-bound empty rows because another live engine may not have
    # ingested its first message yet. Set to 0 only in trusted/test
    # environments that intentionally want immediate empty-row pruning.
    empty_lifecycle_gc_max_age_hours: float | None = 24.0
    # Minimum hours between GC passes per process (in-memory throttle). The
    # pass runs from on_session_start on every agent init; <= 0 runs every time.
    empty_lifecycle_gc_interval_hours: float = 6.0

    # -- Temporal rollups ---
    # Disabled by default; the engine's ingest/build hooks are flag-gated.
    temporal_rollups_enabled: bool = False
    rollup_daily_target_tokens: int = 5_000
    rollup_daily_max_tokens: int = 15_000
    rollup_aggregate_max_tokens: int = 20_000
    rollup_builds_per_pass: int = 2
    # Best-effort wall-clock budget checked between builds. A slow summarizer
    # may finish its current build and leave later rollups lagging until a future pass.
    rollup_maintenance_budget_ms: int = 5_000

    # -- Diagnostics ---
    # Field-level provenance for values loaded through from_env(). Manual
    # LCMConfig(...) instances leave this empty and status treats them as manual/default.
    config_sources: dict[str, str] = field(default_factory=dict)
    config_source_warnings: list[str] = field(default_factory=list)
    ignored_config_yaml_lcm_keys: list[str] = field(default_factory=list)

    def database_path_for(self, hermes_home: str) -> str:
        """``database_path`` for an engine of this home; empty means ``<hermes_home>/lcm.db``. LCM_DATABASE_PATH is the
        launch profile's, so an engine of another profile in the same process stays out of that file."""
        if self.config_sources.get("database_path") != _LAUNCH_DATABASE_PATH or not hermes_home:
            return self.database_path
        from hermes_constants import get_routing_process_hermes_home, hermes_home_key

        own = hermes_home_key(hermes_home) == hermes_home_key(get_routing_process_hermes_home())
        return self.database_path if own else ""

    @classmethod
    def from_env(cls) -> "LCMConfig":
        """Build config from environment variables (LCM_ prefix)."""
        c = cls()
        config_sources: dict[str, str] = {}
        config_source_warnings: list[str] = []

        def _record(field: str, source: str, warning: str | None = None) -> None:
            config_sources[field] = source
            if warning:
                config_source_warnings.append(warning)

        # Fork-style short aliases for the module-level env parsers. Upstream
        # dropped the fork's from_env-local _int/_float/_str closures in favor of
        # the ENV_FIELD_SPECS loop, but the fork's preserved manual reads (calibration
        # knobs, encryption/retention) still call them, so bind the aliases here.
        _int = _parse_int_env
        _float = _parse_float_env
        _str = _parse_str_env

        c.ignored_config_yaml_lcm_keys = _ignored_lcm_config_yaml_keys()

        # Source-tracked fields (provenance recording and/or a computed default)
        # stay explicit; the uniform loop below skips them.
        c.fresh_tail_count, source, warning = _parse_int_env_with_source(
            "LCM_FRESH_TAIL_COUNT", c.fresh_tail_count
        )
        _record("fresh_tail_count", source, warning)
        # Fork: token-budgeted fresh-tail subsystem env reads (fork-only helpers
        # _lcm_config_bool / _hermes_lcm_int / _hermes_compression_float). Kept in
        # the fork's style; not source-tracked (fork subsystem predates provenance).
        c.fresh_tail_token_budget_enabled = _lcm_config_bool(
            "LCM_FRESH_TAIL_TOKEN_BUDGET_ENABLED",
            "fresh_tail_token_budget_enabled",
            c.fresh_tail_token_budget_enabled,
        )
        c.fresh_tail_shrink_over_threshold = _lcm_config_bool(
            "LCM_FRESH_TAIL_SHRINK_OVER_THRESHOLD",
            "fresh_tail_shrink_over_threshold",
            c.fresh_tail_shrink_over_threshold,
        )
        c.fresh_tail_token_budget = _int(
            "LCM_FRESH_TAIL_TOKEN_BUDGET",
            _hermes_lcm_int("fresh_tail_token_budget", c.fresh_tail_token_budget),
        )
        c.fresh_tail_max_tokens, source, warning = _parse_int_env_with_source(
            "LCM_FRESH_TAIL_MAX_TOKENS",
            _hermes_lcm_int("fresh_tail_max_tokens", c.fresh_tail_max_tokens),
        )
        c.fresh_tail_max_tokens = max(0, c.fresh_tail_max_tokens)
        _record("fresh_tail_max_tokens", source, warning)
        c.target_ratio = _float(
            "LCM_TARGET_RATIO",
            _hermes_compression_float("target_ratio", c.target_ratio),
        )
        # Same (0, 1] range guard as the config-file path — an out-of-range
        # env override must not defeat the clamp (Greptile PR review).
        if not (0.0 < c.target_ratio <= 1.0):
            c.target_ratio = 0.20
        c.leaf_chunk_tokens, source, warning = _parse_int_env_with_source(
            "LCM_LEAF_CHUNK_TOKENS", c.leaf_chunk_tokens
        )
        _record("leaf_chunk_tokens", source, warning)
        context_default, context_source = _hermes_compression_threshold_with_source(c.context_threshold)
        c.context_threshold, source, warning = _parse_float_env_with_source(
            "LCM_CONTEXT_THRESHOLD",
            context_default,
            default_source=context_source,
        )
        _record("context_threshold", source, warning)
        c.codex_gpt55_autoraise_enabled, source = _hermes_codex_gpt55_autoraise_with_source(
            c.codex_gpt55_autoraise_enabled
        )
        _record("codex_gpt55_autoraise_enabled", source)
        c.summary_spend_max_calls, source, warning = _parse_int_env_with_source(
            "LCM_SUMMARY_SPEND_MAX_CALLS",
            c.summary_spend_max_calls,
        )
        _record("summary_spend_max_calls", source, warning)
        c.summary_spend_window_seconds, source, warning = _parse_float_env_with_source(
            "LCM_SUMMARY_SPEND_WINDOW_SECONDS",
            c.summary_spend_window_seconds,
        )
        _record("summary_spend_window_seconds", source, warning)
        c.summary_spend_backoff_seconds, source, warning = _parse_float_env_with_source(
            "LCM_SUMMARY_SPEND_BACKOFF_SECONDS",
            c.summary_spend_backoff_seconds,
        )
        _record("summary_spend_backoff_seconds", source, warning)
        summary_timeout_default, summary_timeout_source = _hermes_auxiliary_compression_timeout_ms_with_source(
            c.summary_timeout_ms
        )
        # Fork-only calibration knobs (NOT in ENV_FIELD_SPECS): env override ->
        # compression.<key> config-file fallback -> default. The uniform loop
        # cannot replicate the config-file fallback, so keep these explicit.
        c.skew_floor = _float(
            "LCM_SKEW_FLOOR",
            _hermes_compression_float("skew_floor", c.skew_floor),
        )
        c.calibration_hard_frac = _float(
            "LCM_CALIBRATION_HARD_FRAC",
            _hermes_compression_float("calibration_hard_frac", c.calibration_hard_frac),
        )
        c.maintenance_min_pressure_ratio = _float(
            "LCM_MAINTENANCE_MIN_PRESSURE_RATIO",
            _hermes_compression_float(
                "maintenance_min_pressure_ratio", c.maintenance_min_pressure_ratio
            ),
        )
        # Explicit reader, NOT the uniform ENV_FIELD_SPECS loop — that loop has
        # no config-file fallback, so a knob added there reads config.yaml as
        # absent and ships INERT (PR #508 fixed exactly that for the sibling
        # ratio above; do not "simplify" this back into the loop).
        c.maintenance_max_cache_hit_ratio = _float(
            "LCM_MAINTENANCE_MAX_CACHE_HIT_RATIO",
            _hermes_compression_float(
                "maintenance_max_cache_hit_ratio", c.maintenance_max_cache_hit_ratio
            ),
        )
        (
            c.parallel_chunks_enabled,
            c.parallel_chunk_tokens,
            c.parallel_max_concurrency,
        ) = _hermes_parallel_chunks(
            c.parallel_chunks_enabled,
            c.parallel_chunk_tokens,
            c.parallel_max_concurrency,
        )
        # Upstream source-tracked summary_timeout_ms (computed default + provenance).
        c.summary_timeout_ms, source, warning = _parse_int_env_with_source(
            "LCM_SUMMARY_TIMEOUT_MS",
            summary_timeout_default,
            default_source=summary_timeout_source,
        )
        _record("summary_timeout_ms", source, warning)

        # Every other scalar LCM_* override is applied uniformly from the spec.
        for spec in ENV_FIELD_SPECS:
            if spec.name in _SOURCE_TRACKED_ENV_FIELDS:
                continue
            parser = _PARSER_BY_TYPE[spec.py_type]
            setattr(c, spec.name, parser(spec.env_key, getattr(c, spec.name)))

        # Pattern-list overrides carry a source sidecar and stay explicit.
        raw_sensitive_patterns = os.environ.get("LCM_SENSITIVE_PATTERNS")
        if raw_sensitive_patterns is not None:
            c.sensitive_patterns = _parse_pattern_list(raw_sensitive_patterns)
            c.sensitive_patterns_source = "env"
        raw_summary_fallback_models = os.environ.get("LCM_SUMMARY_FALLBACK_MODELS")
        if raw_summary_fallback_models is not None:
            c.summary_fallback_models = _parse_pattern_list(raw_summary_fallback_models)
        # Fork-only fields (NOT in ENV_FIELD_SPECS; tie to storage_security.py).
        # The uniform loop cannot read them, so keep explicit. summary_circuit_breaker_*,
        # expansion_*, summary_timeout_ms, database_path, new_session_retain_depth and
        # doctor_clean_apply_enabled are spec-covered and handled by the loop.
        c.encryption_enabled = _parse_bool_env(
            "LCM_ENCRYPTION_ENABLED",
            c.encryption_enabled,
        )
        c.encryption_key_path = _str("LCM_ENCRYPTION_KEY_PATH", c.encryption_key_path) or ""
        c.retention_ttl_days = _int("LCM_RETENTION_TTL_DAYS", c.retention_ttl_days)
        c.retention_max_bytes = _int("LCM_RETENTION_MAX_BYTES", c.retention_max_bytes)

        raw_max_age = os.environ.get("LCM_EMPTY_LIFECYCLE_GC_MAX_AGE_HOURS")
        if raw_max_age is not None:
            try:
                c.empty_lifecycle_gc_max_age_hours = float(raw_max_age)
            except (TypeError, ValueError):
                pass

        raw_arm_weights = os.environ.get("LCM_RECALL_ARM_WEIGHTS")
        if raw_arm_weights is not None:
            c.recall_arm_weights = _parse_arm_weights(
                raw_arm_weights, _DEFAULT_RECALL_ARM_WEIGHTS
            )

        c.empty_lifecycle_gc_enabled = _parse_bool_env(
            "LCM_EMPTY_LIFECYCLE_GC_ENABLED",
            c.empty_lifecycle_gc_enabled,
        )
        c.empty_lifecycle_gc_threshold = _int(
            "LCM_EMPTY_LIFECYCLE_GC_THRESHOLD",
            c.empty_lifecycle_gc_threshold,
        )
        raw_max_age = os.environ.get("LCM_EMPTY_LIFECYCLE_GC_MAX_AGE_HOURS")
        if raw_max_age is not None:
            try:
                c.empty_lifecycle_gc_max_age_hours = float(raw_max_age)
            except (TypeError, ValueError):
                pass

        raw_ignore = os.environ.get("LCM_IGNORE_SESSION_PATTERNS")
        if raw_ignore is not None:
            c.ignore_session_patterns = _parse_pattern_list(raw_ignore)
            c.ignore_session_patterns_source = "env"

        raw_stateless = os.environ.get("LCM_STATELESS_SESSION_PATTERNS")
        if raw_stateless is not None:
            c.stateless_session_patterns = _parse_pattern_list(raw_stateless)
            c.stateless_session_patterns_source = "env"

        raw_ignore_messages = os.environ.get("LCM_IGNORE_MESSAGE_PATTERNS")
        if raw_ignore_messages is not None:
            c.ignore_message_patterns = _parse_pattern_list(raw_ignore_messages)
            c.ignore_message_patterns_source = "env"

        c.grep_agent_window_chars = grep_agent_window_chars_setting(c.grep_agent_window_chars)
        c.grep_agent_result_chars = _int(
            "LCM_GREP_AGENT_RESULT_CHARS",
            _hermes_lcm_int("grep_agent_result_chars", c.grep_agent_result_chars),
        )

        c.replay_identity = _replay_identity_setting(c.replay_identity)
        if c.database_path:
            _record("database_path", _LAUNCH_DATABASE_PATH)

        c.config_sources = config_sources
        c.config_source_warnings = config_source_warnings
        return c
