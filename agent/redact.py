"""Regex-based secret redaction for logs and tool output.

Short tokens (< 18 chars) are fully masked; longer ones keep the first 6 and
last 4 characters for debuggability.
"""

import contextlib
import contextvars
import json
import logging
import math
import os
import re
import shlex
import threading
from urllib.parse import unquote_plus

# Shared with agent/file_safety's read-block list so the two defenses can't
# drift: a blocked file_tools read that falls back to ``cat`` is still caught.
from agent.file_safety import _BLOCKED_PROJECT_ENV_BASENAMES as _ENV_FILE_BASENAMES
from agent.secret_served import redact_served_in_log, redact_served_values, served_max_len  # t_14d686fc: loaded once, never mid-turn
from agent.secret_served import redact_vault_values, vault_max_len  # t_68a28e58: whole-vault exact values
from agent.secret_served import known_needles  # t_a8b33652

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Vault-value redaction registry (profile-scoped, bounded)
# ---------------------------------------------------------------------------
# Exact secret values that transited a server-side vault fill (browser_vault_fill). Generic
# credential-shaped regexes cannot catch an arbitrary user password, so the fill path registers
# the exact bytes and every browser_* tool result (including browser_cdp Runtime.evaluate
# passthrough) is scrubbed against them before it can reach the model. Memory only: never
# persisted or logged. Keyed by profile home so a multiplex gateway never scrubs profile B's
# output with profile A's passwords (which would also confirm to B that the bytes exist), and
# bounded per profile: a fill-heavy session evicts its oldest entries rather than growing forever.
_VAULT_REDACTION_MAX_PER_PROFILE = 64
_VAULT_REDACTION_VALUES: dict = {}  # profile home → ordered {value: None}
_VAULT_REDACTION_LOCK = threading.Lock()


def _vault_scope() -> str:
    from hermes_constants import get_hermes_home
    return str(get_hermes_home())


def _redaction_forms(value: str) -> tuple:
    """The value plus the form a text input normalizes it to (CR/LF stripped): that is what the page or a
    flattened tool result holds, so both must be scrubbed."""
    # Empty forms are dropped: an empty string matches every text (a CR/LF-only value, Prism 5d5afe2c8d8e).
    return tuple(v for v in (value, value.replace("\r", "").replace("\n", "")) if v)


def register_vault_redaction_value(value) -> None:
    """Register an exact vault secret value for model-facing redaction.

    Called by the vault fill path BEFORE the injection happens, so no later browser tool result
    can echo the value back into model context. Also registers the normalized form.
    """
    if not isinstance(value, str) or not value:
        return
    with _VAULT_REDACTION_LOCK:
        _vault_bucket_add_locked(_vault_scope(), _redaction_forms(value))


def _vault_bucket_add_locked(scope: str, values) -> None:
    """Add ``values`` to the profile's bounded vault bucket. Caller holds ``_VAULT_REDACTION_LOCK``."""
    bucket = _VAULT_REDACTION_VALUES.setdefault(scope, {})
    for v in values:
        if v:
            bucket.pop(v, None)  # re-registering refreshes recency
            bucket[v] = None
    while len(bucket) > _VAULT_REDACTION_MAX_PER_PROFILE:
        del bucket[next(iter(bucket))]


def clear_vault_redaction_values() -> None:
    """Drop the current profile's registered values (profile teardown / explicit lock)."""
    with _VAULT_REDACTION_LOCK:
        _VAULT_REDACTION_VALUES.pop(_vault_scope(), None)


# Long-lived configured credentials (mem0 admin key, MCP live-endpoint token) live outside the bounded
# vault bucket: transient fills must never evict them, and nothing re-registers them after init.
# One slot per credential name, so slots never accumulate. A rotated value takes the slot and the
# displaced one moves to the bounded vault bucket: during a rotation both may still be valid, so the old
# value stays redacted until ordinary vault eviction instead of leaking the moment the new one registers.
_CREDENTIAL_REDACTION_VALUES: dict = {}  # profile home → {name: value}


def register_credential_redaction_value(name: str, value) -> None:
    """Register a long-lived configured credential for model-facing redaction (never evicted by vault fills)."""
    if not isinstance(value, str) or not value:
        return
    with _VAULT_REDACTION_LOCK:
        scope = _vault_scope()
        slots = _CREDENTIAL_REDACTION_VALUES.setdefault(scope, {})
        displaced = slots.get(name)
        slots[name] = value
        if displaced and displaced != value:
            _vault_bucket_add_locked(scope, _redaction_forms(displaced))


def redact_registered_vault_values(text: str) -> str:
    """Exact-substring scrub of every vault secret / configured credential registered for the current profile,
    every value served this session, and every never-print op-cache value (t_68a28e58). Valid JSON in stays
    valid JSON out, and a value written with JSON escapes is still found (``_exact_json_guard``)."""
    if not isinstance(text, str) or not text or _JUDGING.get():
        return text
    return _exact_json_guard(text)


# Set only by egress_rules, which decides and never masks: the exact-value masks are off (t_a8b33652) and a match of a
# harmless shape is spared (t_9ab6df44, "harmless shapes" below). Everywhere else every match is masked.
_JUDGING = contextvars.ContextVar("redact_judging", default=False)


def _registered_values(min_fill: int = 0) -> list:
    """The values registered for the current profile; ``min_fill``: leave out shorter vault fills (a CVC)."""
    with _VAULT_REDACTION_LOCK:
        scope = _vault_scope()
        values = {v for v in (_VAULT_REDACTION_VALUES.get(scope) or ()) if len(v) >= min_fill}
        for current in (_CREDENTIAL_REDACTION_VALUES.get(scope) or {}).values():
            values.update(_redaction_forms(current))
    return sorted(values, key=len, reverse=True)  # longest first: a substring never shadows its superstring


def _exact_masker():
    """The exact-value passes as one function, with the registered values read once (a JSON walk calls it
    per string)."""
    values = _registered_values()

    def mask(text: str) -> str:
        for value in values:
            if value in text:
                text = text.replace(value, "«redacted-vault-secret»")
        # Values scripts/op-cached-read served this session (t_14d686fc), then every never-print op-cache value.
        return redact_vault_values(redact_served_values(text))
    return mask


_EXACT_MASK_OUTSIDE_ESCAPE_RE = re.compile(r"(?<!\\)(?:«redacted-vault-secret»|«redacted-served-secret»)")


def _exact_json_guard(text: str, exact=None) -> str:
    """The exact-value masks, JSON-aware. A raw match can start inside an escape (``\\n`` then a value
    that begins with ``n``) and break the document (Prism 7d2d5807b9d5), and a value written with escapes
    (``\\u004f``, ``\\/``) has no raw match at all (Prism 0f5fdd26f188). So when the raw result no longer
    parses, or the input holds a backslash, each decoded string (keys included) is masked and the document
    is written back in its own layout. A value spanning JSON syntax stays masked even when that breaks the
    document (masked beats parseable, Prism 21ae4e934ebc)."""
    exact = exact or _exact_masker()
    out = exact(text)
    body = text.strip()
    if body[:1] not in ("{", "[") or len(body) > _JSON_GUARD_MAX_BYTES:
        return out
    escaped = "\\" in body
    if out == text and not escaped:
        return out
    parse = lambda t: json.loads(t, object_pairs_hook=_json_dup_keys_hook,  # noqa: E731
                                 parse_float=_JsonNumberLiteral, parse_int=_JsonNumberLiteral)
    if out != text and not escaped:
        try:
            parse(out.strip())
            return out
        except (ValueError, RecursionError):
            pass
    try:
        doc = parse(body)
    except (ValueError, RecursionError):
        return out  # not JSON in: nothing to keep valid
    strings: list = []

    def collect(node):
        if isinstance(node, str):
            strings.append(node)
        elif isinstance(node, list):
            for v in node:
                collect(v)
        elif isinstance(node, dict):
            for k, v in node.items():
                strings.append(k)
                collect(v)

    try:
        collect(doc)
    except RecursionError:
        return out
    joined = "\x00".join(strings)
    masked = exact(joined)
    if masked == joined:  # one pass over every decoded string: the common case, nothing to mask
        # Every raw hit started inside an escape (``\\n`` + ``nVALUE``): no value is in the document, so the
        # input stands (Prism 71ccd6da4c8c). A raw match spanning JSON syntax stays masked: masked beats
        # parseable (Prism 21ae4e934ebc).
        if len(_EXACT_MASK_OUTSIDE_ESCAPE_RE.findall(out)) == len(_EXACT_MASK_OUTSIDE_ESCAPE_RE.findall(text)):
            return text
        return out
    parts = masked.split("\x00")
    if len(parts) != len(strings):  # a value held a NUL: mask string by string
        parts = [exact(t) for t in strings]
    it = iter(parts)
    changed = parts != strings

    def walk(node):  # same order as collect
        if isinstance(node, str):
            return next(it)
        if isinstance(node, list):
            return [walk(v) for v in node]
        if isinstance(node, dict):
            items = []
            for k, v in node.items():
                mk = next(it)
                items.append((k, mk, walk(v)))
            # Unmasked keys keep their names; a masked key takes a free ``#N`` name, never another member's
            # (Prism 4845ed485f25, 6a64f06ffbd2).
            kept = {k for k, mk, _ in items if mk == k}
            out_d = {}
            for k, mk, wv in items:
                if mk != k:
                    base, n = mk, 2
                    while mk in out_d or mk in kept:
                        mk, n = f"{base}#{n}", n + 1
                out_d[mk] = wv
            return out_d
        return node

    try:
        red = walk(doc)
        if not changed:
            return out
        rebuilt = _json_dumps_literals(red, ensure_ascii=False, **_json_layout(doc, body))
    except (TypeError, ValueError, RecursionError):
        return out
    # Backstop: a raw match outside the escapes (one spanning JSON syntax) is back in the rebuild, so it is
    # masked there too, on top of the decoded masks: masked beats parseable (Prism adce58a14334). A match
    # that starts inside an escape (``\\n`` + ``nVALUE``) is not a value in the document and does not count.
    again = exact(rebuilt)
    if again != rebuilt and len(_EXACT_MASK_OUTSIDE_ESCAPE_RE.findall(again)) != len(
            _EXACT_MASK_OUTSIDE_ESCAPE_RE.findall(rebuilt)):
        rebuilt = again
    return text[:len(text) - len(text.lstrip())] + rebuilt + text[len(text.rstrip()):]


def registered_redaction_max_len() -> int:
    """Length of the longest vault secret / configured credential form registered for the current profile (0: none).

    LCM masks a region around a cut instead of a whole row and widens the region's margin to this (t_f1a0f66e).
    """
    with _VAULT_REDACTION_LOCK:
        scope = _vault_scope()
        lengths = [len(v) for v in (_VAULT_REDACTION_VALUES.get(scope) or ())]
        lengths += [len(v) for v in (_CREDENTIAL_REDACTION_VALUES.get(scope) or {}).values()]
    return max([*lengths, served_max_len(), vault_max_len()])

# Sensitive query-string param names (case-insensitive): opaque tokens / OAuth
# codes / pre-signed signatures with no vendor prefix.
# Ported from nearai/ironclaw#2529 — catches tokens whose values don't match any known vendor prefix regex
# (e.g. opaque tokens, short OAuth codes).
_SENSITIVE_QUERY_PARAMS = frozenset({
    "access_token", "refresh_token", "id_token", "token", "api_key", "apikey",
    "client_secret", "password", "auth", "jwt", "session", "secret", "key",
    "code", "signature", "x-amz-signature",
    "x-goog-signature", "sig",  # GCS V4 signed URLs, Azure SAS tokens
})

# Snapshot at import time so runtime env mutations (e.g. an LLM-generated
# `export HERMES_REDACT_SECRETS=false`) cannot disable redaction mid-session.
# ON by default; `security.redact_secrets: false` bridges to this env var.
# ON by default — secure default per issue #17691. Users who need raw credential values in tool output (e.g.
# working on the redactor itself) can opt out via `security.redact_secrets: false` in config.yaml (bridged
# to this env var in hermes_cli/main.py, gateway/run.py, and cli.py) or `HERMES_REDACT_SECRETS=false` in
# ~/.hermes/.env. An opt-out warning is logged at gateway and CLI startup so operators see the downgrade —
# see `_log_redaction_status()` in gateway/run.py and cli.py.
_REDACT_ENABLED = os.getenv("HERMES_REDACT_SECRETS", "true").lower() in {"1", "true", "yes", "on"}

# Routed multiplex profiles: the import-time snapshot above is the LAUNCH profile's policy. A profile
# served under a HERMES_HOME override resolves its own ``security.redact_secrets`` (its ``.env``
# value first, like the standalone bridge in hermes_cli/main.py), cached per home so the hot path
# stays a dict lookup. Still not a live ``os.environ`` read, so a shell ``export`` cannot flip it.
_REDACT_ENABLED_BY_HOME: dict = {}
_REDACT_ENABLED_LOCK = threading.Lock()


def _redact_enabled() -> bool:
    """Effective redaction switch for the active profile (launch snapshot when no override)."""
    from hermes_constants import get_hermes_home_override, hermes_home_key
    if get_hermes_home_override() is None:
        return _REDACT_ENABLED
    home_key = hermes_home_key()
    cached = _REDACT_ENABLED_BY_HOME.get(home_key)
    if cached is not None:
        return cached
    enabled = True
    try:
        from agent.secret_scope import current_secret_scope
        scope = current_secret_scope()
        raw = scope.get("HERMES_REDACT_SECRETS") if scope else None
        if raw is None and scope is None:
            # No live scope (the log listener thread formats routed records): read the profile's own .env, as
            # its scope would, or a first call there would cache a config-only answer for the whole process.
            from hermes_cli.config import load_env
            raw = load_env().get("HERMES_REDACT_SECRETS")
        if raw is None:
            from hermes_cli.config import load_config_readonly
            cfg_val = (load_config_readonly().get("security") or {}).get("redact_secrets")
            raw = None if cfg_val is None else str(cfg_val)
        if raw is not None:
            enabled = str(raw).strip().lower() in {"1", "true", "yes", "on"}
    except Exception:
        enabled = True  # unreadable policy: keep the secure default
    with _REDACT_ENABLED_LOCK:
        _REDACT_ENABLED_BY_HOME[home_key] = enabled
    return enabled

# Known API key prefixes -- match the prefix + contiguous token chars.
# Every pattern MUST start with a literal prefix: _PREFIX_SUBSTRINGS (the cheap
# pre-screen gate) is derived from these literals and must stay false-negative-free.
_PREFIX_PATTERNS = [
    # Some provider-issued ``sk-`` keys carry dot-delimited body segments (Alibaba
    # ``sk-sp-…``/``sk-ws-…``). Each unit is one body char optionally preceded by
    # a single dot, so the body ends on its last non-dot char (sentence punctuation
    # is never consumed) and can never span ``..``: the ``sk-pro...EFGH`` display
    # mask is left alone by a second redaction pass instead of collapsing to
    # ``***``. Kept free of nested unbounded repeats so the pattern passes the
    # same structural gate plugins must.
    r"sk-[A-Za-z0-9_-](?:\.?[A-Za-z0-9_-]){9,}",
    r"ghp_[A-Za-z0-9]{10,}",            # GitHub PAT (classic)
    r"github_pat_[A-Za-z0-9_]{10,}",    # GitHub PAT (fine-grained)
    r"gho_[A-Za-z0-9]{10,}",            # GitHub OAuth access token
    r"ghu_[A-Za-z0-9]{10,}",            # GitHub user-to-server token
    r"ghs_[A-Za-z0-9]{10,}",            # GitHub server-to-server token
    r"ghr_[A-Za-z0-9]{10,}",            # GitHub refresh token
    r"xapp-\d+-[A-Za-z0-9-]{10,}",      # Slack app-Level token
    r"xox[baprs]-[A-Za-z0-9-]{10,}",    # Slack bot/app/user tokens
    r"AIza[A-Za-z0-9_-]{30,}",          # Google API keys
    r"pplx-[A-Za-z0-9]{10,}",           # Perplexity
    r"fal_[A-Za-z0-9_-]{10,}",          # Fal.ai
    r"fc-[A-Za-z0-9]{10,}",             # Firecrawl
    r"bb_live_[A-Za-z0-9_-]{10,}",      # BrowserBase
    r"gAAAA[A-Za-z0-9_=-]{20,}",        # Codex encrypted tokens
    r"AKIA[A-Z0-9]{16}",                # AWS Access Key ID
    r"sk_live_[A-Za-z0-9]{10,}",        # Stripe secret key (live)
    r"sk_test_[A-Za-z0-9]{10,}",        # Stripe secret key (test)
    r"rk_live_[A-Za-z0-9]{10,}",        # Stripe restricted key
    r"SG\.[A-Za-z0-9_-]{10,}",          # SendGrid API key
    r"hf_[A-Za-z0-9]{10,}",             # HuggingFace token
    r"r8_[A-Za-z0-9]{10,}",             # Replicate API token
    r"npm_[A-Za-z0-9]{10,}",            # npm access token
    r"pypi-[A-Za-z0-9_-]{10,}",         # PyPI API token
    r"dop_v1_[A-Za-z0-9]{10,}",         # DigitalOcean PAT
    r"doo_v1_[A-Za-z0-9]{10,}",         # DigitalOcean OAuth
    # AgentMail API key: ``am_`` / ``am_org_`` + an opaque alphanumeric body. The body has no ``_``/``-``,
    # which is what separates it from ``am_example_identifier_123`` (#10983); public docs pin only the
    # prefix, so the charset stays broad and the length floor does the discriminating.
    r"am_(?:org_)?[A-Za-z0-9]{20,}",
    r"sk_[A-Za-z0-9_]{10,}",            # ElevenLabs TTS key (sk_ underscore, not sk- dash)
    r"tvly-[A-Za-z0-9]{10,}",           # Tavily search API key
    r"exa_[A-Za-z0-9]{10,}",            # Exa search API key
    r"gsk_[A-Za-z0-9]{10,}",            # Groq Cloud API key
    r"syt_[A-Za-z0-9]{10,}",            # Matrix access token
    r"retaindb_[A-Za-z0-9]{10,}",       # RetainDB API key
    r"hsk-[A-Za-z0-9]{10,}",            # Hindsight API key
    r"mem0_[A-Za-z0-9]{10,}",           # Mem0 Platform API key
    r"brv_[A-Za-z0-9]{10,}",            # ByteRover API key
    r"xai-[A-Za-z0-9]{30,}",            # xAI (Grok) API key
    r"ntn_[A-Za-z0-9]{10,}",            # Notion internal integration token
    r"fw-[A-Za-z0-9]{30,}",             # Fireworks AI API key
    r"fw_[A-Za-z0-9]{30,}",             # Fireworks AI API key
    r"fpk_[A-Za-z0-9]{30,}",            # Fireworks AI project key
    # GitLab token families (each keeps a full literal prefix for the pre-screen).
    # Ported from openclaw/openclaw#112954; follow-up invited in #4541.
    r"glpat-[A-Za-z0-9_\-]{10,}",       # GitLab personal access token
    r"gloas-[A-Za-z0-9_\-]{10,}",       # GitLab OAuth application secret
    r"gldt-[A-Za-z0-9_\-]{10,}",        # GitLab deploy token
    r"glrt-[A-Za-z0-9_.\-]{10,}",       # GitLab runner authentication token (routable tokens are dotted)
    r"glrtr-[A-Za-z0-9_.\-]{10,}",      # GitLab runner registration token (routable)
    r"glcbt-[A-Za-z0-9_\-]{10,}",       # GitLab CI/CD job token
    r"glptt-[A-Za-z0-9_\-]{10,}",       # GitLab pipeline trigger token
    r"glft-[A-Za-z0-9_\-]{10,}",        # GitLab feed token
    r"glimt-[A-Za-z0-9_\-]{10,}",       # GitLab incoming mail token
    r"glagent-[A-Za-z0-9_\-]{10,}",     # GitLab agent (KAS) token
    r"glsoat-[A-Za-z0-9_\-]{10,}",      # GitLab service-account access token
    r"glffct-[A-Za-z0-9_\-]{10,}",      # GitLab feature-flags client token
    r"glwt-[A-Za-z0-9_\-]{10,}",        # GitLab workspace token
    r"GR1348941[A-Za-z0-9_\-]{10,}",    # GitLab legacy runner registration token
    r"pk-lf-[A-Za-z0-9\-]{8,}",         # Langfuse public key (sk-lf- already covered by sk- pattern)
]

# ENV assignment: KEY=value where KEY carries a secret-like name. Uppercase keys
# tolerate spaces around "=" and allow the keyword embedded anywhere
# (``MYTOKEN=…``) — an all-caps key is almost never prose. Bare ``KEY``/``PASS``/
# ``PW`` suffixes are included; _key_has_secret_keyword rejects ``KEYBOARD=``.
# The regex is IGNORECASE so lowercase env names (``openai_key=…``) are caught here too. The secret name
# must sit at a word boundary (``_``-delimited or whole-word) so generic prose words (``password=``,
# ``token=``, ``KEYBOARD=``, ``PASSAGE=``) do not match — those are handled by the config/form/URL paths,
# and a bare ``password=…`` in a form body must not be swallowed greedily by ``\S+``. See #77484.
_SECRET_ENV_NAMES = r"(?:API_?KEY|KEY|TOKEN|SECRET|PASSWORD|PASSWD|PASS|PW|CREDENTIAL|AUTH)"
# Uppercase keys keep the legacy embedded match (``MYTOKEN=…``, ``FOO_SECRET``)
# — an all-caps key is almost never prose.
# Git identity vars (GIT_AUTHOR_*/GIT_COMMITTER_*) contain the substring
# "AUTH" (in "AUTHOR") and so falsely match the secret-name pattern above.
# They are never secrets -- exempt them with a leading word-boundary +
# negative lookahead so commit-authoring commands aren't mangled in output.
_GIT_IDENTITY_ALLOWLIST = r"\b(?!GIT_AUTHOR_NAME=)(?!GIT_AUTHOR_EMAIL=)(?!GIT_COMMITTER_NAME=)(?!GIT_COMMITTER_EMAIL=)"
_ENV_ASSIGN_RE = re.compile(
    rf"{_GIT_IDENTITY_ALLOWLIST}([A-Z0-9_]{{0,50}}{_SECRET_ENV_NAMES}[A-Z0-9_]{{0,50}})\s*=\s*(['\"]?)(\S+)\2",
)
# Lowercase env names: only underscore-boundary forms (``openai_key=…``,
# ``FAL_KEY=…``, ``db_pw=…``) — NOT bare ``password=``/``token=``/``secret=``,
# which appear in prose, URLs, and form bodies (issue #77484).
_ENV_ASSIGN_LOWER_RE = re.compile(
    rf"(?<![a-z0-9_])([a-z0-9_]+(?:_|^)(?:key|pass|pw|token|secret|password|passwd|credential|auth)(?=[^a-z0-9_]|$))\s*=\s*(['\"]?)(\S+)\2",
    re.IGNORECASE,
)

# Lowercase / dotted config-file keys (``spring.datasource.password=x``,
# line-start ``password=x``). Carve-outs vs prose/code/URLs: values stop at
# whitespace AND ``&`` (form bodies go pair-by-pair via _redact_form_body);
# _CFG_DOTTED_RE needs a NAMESPACED key; _CFG_ANCHORED_RE needs line start
# (optionally after ``export``). The ``://`` URL guard lives at the call site.
# The uppercase _ENV_ASSIGN_RE above never matched these, so config-file passwords leaked verbatim (issue
# #16413). These run only in a config-file context, NOT in prose, code, or URLs — three carve-outs preserved
# from the original design (#4367 + the documented web-URL passthrough below): 1. The value is bounded by
# ``[^\s&]`` (stops at whitespace AND ``&``) so form-urlencoded bodies are handled pair-by-pair (by
# _redact_form_body), not greedily swallowed. 2. _CFG_DOTTED_RE only matches when the key is NAMESPACED
# (contains a dot), which is unambiguously a config key — never a prose word. 3. _CFG_ANCHORED_RE matches a
# bare secret-word key only at line start (optionally after ``export``), so conversational ``I have
# password=foo`` mid-sentence is left alone.
_SECRET_CFG_NAMES = r"(?:api[ _.\-]?key|token|secret|passwd|password|credential|auth)"
# Rendered line-number prefix: ``5|line`` (read_file), ``6:line`` (grep -n), ``7-line`` (grep -A/-B/-C
# context lines) and ``     8\tline`` (cat -n / nl: right-aligned number + TAB). Callers put the ONLY
# leading ``[ \t]*`` in front of it — stacking a second whitespace run around an optional gutter made
# the anchored passes quadratic on long indented lines (2s per 5k spaces).
_LINE_NUMBER_GUTTER = r"(?:[0-9]+(?:[|:\-]|\t)[ \t]*)?"
_CFG_VALUE = r"(['\"]?)([^\s&]+?)\2(?=[\s&]|$)"
# Linear pre-gate for the _CFG_*_RE subs: no secret keyword => neither can match.
_CFG_SECRET_WORD_RE = re.compile(_SECRET_CFG_NAMES, re.IGNORECASE)

# Programmatic env lookups (``os.getenv(...)``, ``os.environ[...]``,
# ``os.environ.get(...)``, ``process.env.X``, ``$ENV{X}``) reference variable
# *names*, not secret values. When one appears as the VALUE of a KEY=... match
# it's a code snippet, not a leaked secret — skip redaction (issue #2852).
_ENV_LOOKUP_VALUE_RE = re.compile(
    r"^(?:os\.(?:getenv|environ)|process\.env|\$ENV\{)"
)
# Namespaced (dotted) key: the secret word may sit anywhere in a dotted path.
#
# PERFORMANCE (catastrophic backtracking, fixed): the original form of this
# pattern was
#
#     ((?:[A-Za-z0-9_\-]+\.)+[A-Za-z0-9_.\-]*NAME[A-Za-z0-9_.\-]*|...)=VALUE
#
# and took ~150 s on an 80 KB input made of one long dotted run. Two compounding
# problems, both fixed below without changing what the pattern matches:
#
#   1. NESTED QUANTIFIER. ``(?:[A-Za-z0-9_\-]+\.)+`` is the classic (X+)+ shape:
#      a run like ``aaa.bbb.ccc`` can be split into segments exponentially many
#      ways, and every split is retried when the trailing NAME fails. Because the
#      group is immediately followed by ``[A-Za-z0-9_.\-]*`` (a class that already
#      contains ``.``), the repetition buys nothing — ``X+\.`` followed by the dot-
#      inclusive class accepts exactly the same language. Collapsing it to a single
#      ``[A-Za-z0-9_\-]+\.`` removes the exponential blowup entirely.
#
#   2. QUADRATIC RESTARTS. Even collapsed, ``re`` retries the whole (now merely
#      expensive) match at every offset of a long dotted token, so an N-character
#      run costs O(N^2). The two fixed-width lookbehinds anchor the key to a real
#      boundary: a match may not begin immediately after a key character, nor
#      immediately after ``<key-char>.`` (i.e. mid-dotted-path). Any start offset
#      those reject could only ever have produced a match that a shorter, earlier
#      start already produced — leftmost-match semantics make it redundant — so
#      the accepted match set is unchanged while the scan becomes linear.
#
# Semantics are byte-for-byte preserved: differential fuzzing of old-vs-new over
# 400k randomized config-like strings plus all 335,922 strings of length <= 7 over
# the meaningful alphabet found ZERO differences in match spans or capture groups.
# 80 KB input: ~151 s -> ~0.007 s.
#
# FORK-PARITY NOTE (2026-08-07 parity merge): upstream independently fixed the
# same ReDoS with POSSESSIVE quantifiers (``[A-Za-z0-9_\-]++`` etc., py3.11+).
# Measured head-to-head on this box (py3.11.15, adversarial dotted run that fails
# at the end) the fork form is a better COMPLEXITY CLASS, not just a better
# constant: fork is linear (2x per input doubling), upstream's possessive form is
# quadratic (4x per doubling) because possessive quantifiers block backtracking but
# do nothing about the per-offset RESTART cost the lookbehinds above eliminate.
#   n=  500/1000/2000/4000 chars -> fork 0.00006/0.00012/0.00024/0.00047 s
#                                -> upstream 0.01121/0.04455/0.17458/0.69633 s
# (~1480x at 4 KB). Keeping the fork pattern; do NOT 'simplify' to the possessive
# form on a future sync without re-running that scaling curve.
_CFG_DOTTED_RE = re.compile(
    rf"(?<![A-Za-z0-9_\-])(?<![A-Za-z0-9_\-]\.)"
    rf"([A-Za-z0-9_\-]+\.[A-Za-z0-9_.\-]*{_SECRET_CFG_NAMES}[A-Za-z0-9_.\-]*"
    rf"|[A-Za-z0-9_.\-]*{_SECRET_CFG_NAMES}[A-Za-z0-9_.\-]*\.[A-Za-z0-9_.\-]+)"
    rf"={_CFG_VALUE}",
    re.IGNORECASE,
)
# Line-anchored bare key: ``password=…`` / ``export api_key=…`` at start of line.
# ``{_LINE_NUMBER_GUTTER}``: line-numbered dumps put the key behind a rendered gutter —
# ``read_file`` emits ``5|      ADS_API_TOKEN: …``, ``grep -n`` emits ``6:      ADS_API_TOKEN: …``
# and ``cat -n`` emits ``     7\tADS_API_TOKEN: …``. Anchored at ``^`` without it, none of those
# matched, so the rendered read of a secret-bearing file leaked what the raw text masked.
_CFG_ANCHORED_RE = re.compile(
    rf"(^[ \t]*{_LINE_NUMBER_GUTTER}(?:export[ \t]+)?[A-Za-z0-9_\-]*{_SECRET_CFG_NAMES}[A-Za-z0-9_\-]*)={_CFG_VALUE}",
    re.IGNORECASE | re.MULTILINE,
)

# Unquoted YAML / colon config (``password: secret``): keyword in the KEY
# (anchored to line start) and a single whitespace-free value, so ``note:
# secret meeting`` is left alone. Bare ``auth`` excluded so ``Authorization:``
# (masked by _AUTH_HEADER_RE) / ``author:`` don't match; ``auth_token`` still
# matches via ``token``. Quoted values defer to _JSON_FIELD_RE (lookahead).
# NOTE(perf): possessive where the successor is disjoint; the leading class
# stays backtrackable (see _CFG_DOTTED_RE).
_YAML_CFG_NAMES = r"(?:api[ _.\-]?key|token|secret|passwd|password|credential)"
_YAML_ASSIGN_RE = re.compile(
    rf"(^[ \t]*+{_LINE_NUMBER_GUTTER}[A-Za-z0-9_.\-]*{_YAML_CFG_NAMES}[A-Za-z0-9_.\-]*+)(:[ \t]*+)(?!['\"])([^\s&]++)",
    re.IGNORECASE | re.MULTILINE,
)

# Word-boundary validation for the key patterns above: their classes allow
# arbitrary affixes (``client_secret``, ``s3.secret-key``), which also matched
# prose CONTAINING a keyword (``Secretary:``, ``tokenizer:``). A keyword counts
# only at a word boundary: key edge, next to a non-letter, or a camelCase
# transition (``clientSecret``, ``APIToken``); trailing plural ``s`` is part of
# it. Concatenations match via explicit alternatives (``authtoken``, ``apikey``).
# The side effect: ordinary prose/document words that merely CONTAIN a keyword also matched — ``Secretary:
# J.Smith`` (secret), ``tokenizer: cl100k_base`` (token), ``author=Smith`` (auth) — mangling legitimate
# content on the surfaces that run these passes (browser snapshots, log lines, kanban summaries, CLI-echoed
# command output). Ported from nearai/ironclaw#6129, where the same substring false positive ("Secretary of
# the Treasury" matching the ``secret`` marker) scrubbed legitimate tool results from the replayed
# transcript and sent the model into a re-fetch loop. Common concatenated compounds keep matching via
# explicit alternatives (``authtoken`` ngrok, ``authkey`` tailscale, ``secretkey`` minio, ``apikey``).
# Embedded occurrences inside a larger word (``secretary``, ``tokenizer``, ``authored``, ``credentialing``)
# no longer match. ALL-CAPS keys keep the legacy embedded matching (``MYTOKEN=…``) — an all-caps key is
# almost never prose, the same rationale as _ENV_ASSIGN_RE.
_KEY_KEYWORD_RE = re.compile(
    r"(?:api|auth|access|refresh|session|secret)[ _.\\-]?(?:key|token)"
    r"|token|secret|passwd|password|pass|pw|credential|auth|key",
    re.IGNORECASE,
)

# Key names that are credential-specific even when their values are short or
# human-readable. Bare ``token`` / ``key`` are intentionally absent: they also
# describe model limits, tensor names, and cache keys, so those assignments
# are gated on value shape (_looks_like_opaque_credential).
_STRONG_KEY_KEYWORD_RE = re.compile(
    r"(?:api|auth|access|refresh|session|id|bearer)[ _.\\-]?(?:key|token)"
    r"|key[ _.\\-]?material|secret|passwd|password|pass|pw|credential|auth|bearer",
    re.IGNORECASE,
)
# Password-class keys mask any literal value; for other keys a value that starts like ``$HOME/...``,
# ``/usr/...`` or ``~/...`` references a variable or a path, not a credential, even under a strong key
# (``SSH_AUTH_SOCK=$HOME/.ssh/agent.sock``, ``DOCKER_AUTH_CONFIG=/home/u/.docker``).
_PASSWORD_KEY_RE = re.compile(r"passwd|password|pass|pw", re.IGNORECASE)
# Anchored on both ends: the whole value must be a ``$VAR``/``${VAR}`` reference, a ``~/``
# path, or an absolute path — not merely a string whose FIRST character is one of those.
# A 40-char AWS secret key starts with '/' ~1 in 64 times and argon2/bcrypt digests always
# start with '$'; an unanchored class let those secrets skip every check below.
# Further ``$VAR`` interpolations may appear anywhere in the path (``/run/user/$UID/ssh``,
# ``$XDG_RUNTIME_DIR/agent.$USER.sock``, ``$A:$B`` lists); crypt digests never parse as one
# because their ``$`` fields start with a digit or carry ``=``/``,``.
# A leading ``$(`` is a command substitution (``SSH_AUTH_SOCK=$(gpgconf --list-dirs
# agent-ssh-socket)``): the value token stops at whitespace, so only ``$(gpgconf`` is seen.
_SHELL_VAR_REF = r"\$(?:\{[A-Za-z_]\w*[^}]*\}|[A-Za-z_]\w*)"
_PATH_OR_VAR_VALUE_RE = re.compile(rf"^(?:{_SHELL_VAR_REF}|\$\(|~|/)(?:[\w./:-]|{_SHELL_VAR_REF})*$")
# ``$VAR`` / ``$(cmd`` are unambiguous references. A ``/``- or ``~``-led value is a path only
# while every segment reads like one: a 16+ char segment mixing case and digits with no ``.``
# (``/wJalrXUtnFEMIK7MDENG/bPxRf…``) is a secret that happens to start with a path character,
# whereas ``/home/u/.docker`` / ``~/.ssh/id_rsa`` / ``S.gpg-agent.ssh`` never clear that bar.
_OPAQUE_PATH_SEGMENT_RE = re.compile(r"(?=[^.]*[a-z])(?=[^.]*[A-Z])(?=[^.]*[0-9])[^.]{16,}")


def _is_word_start(s: str, i: int) -> bool:
    """True if position ``i`` in ``s`` begins a word (edge, non-letter before, camelCase/acronym boundary)."""
    if i == 0:
        return True
    prev, cur = s[i - 1], s[i]
    if not prev.isalpha() or (cur.isupper() and prev.islower()):  # clientSecret
        return True
    return cur.isupper() and prev.isupper() and i + 1 < len(s) and s[i + 1].islower()  # APIToken


def _is_word_end(s: str, j: int, *, allow_plural: bool = True) -> bool:
    """True if position ``j`` (exclusive end) in ``s`` ends a word; one trailing ``s`` is absorbed."""
    if j >= len(s):
        return True
    cur = s[j]
    if not cur.isalpha() or (cur.isupper() and s[j - 1].islower()):  # secretKey
        return True
    return allow_plural and cur in "sS" and _is_word_end(s, j + 1, allow_plural=False)


def _has_word_bounded_keyword(key: str, keyword_re: "re.Pattern[str]") -> bool:
    """True if ``keyword_re`` matches ``key`` at a word boundary (see _KEY_KEYWORD_RE)."""
    return any(_is_word_start(key, m.start()) and _is_word_end(key, m.end()) for m in keyword_re.finditer(key))


# Test-summary counters (``test-x.sh: PASS=174 FAIL=0``) share the bare
# ``PASS`` key with MYSQL-style password vars, so _ENV_ASSIGN_RE masked the
# count (``PASS=*** FAIL=0``) and reviewers read it as a hidden result.
# Exempt ONLY this shape: key exactly ``PASS``, unquoted all-digit value, and a
# sibling ``FAIL``/``FAILED``/``FAILURES``/``ERRORS`` numeric counter on the
# SAME line. Everything else keeps masking: a lone ``PASS=1234`` (could be a
# PIN), ``DB_PASS``/``PASSWORD``/``PASSWD``, quoted or non-digit values, and a
# sibling on another line or with a non-numeric value.
# Value: digits plus at most a few CLOSING punctuation chars that \S+ swallows
# when the summary ends a sentence or a JSON string (``PASS=174"}``).
_PASS_COUNTER_VALUE_RE = re.compile(r"\d{1,9}[,;.)\]}\"']{0,4}")
_FAIL_COUNTER_SIBLING_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:FAIL|FAILED|FAILURES|ERRORS?)=\d+(?![A-Za-z0-9_])"
)


def _is_test_pass_counter(m) -> bool:
    name, quote, value = m.group(1), m.group(2), m.group(3)
    if name != "PASS" or quote or not _PASS_COUNTER_VALUE_RE.fullmatch(value):
        return False
    s = m.string
    line_start = s.rfind("\n", 0, m.start()) + 1
    line_end = s.find("\n", m.end())
    if line_end == -1:
        line_end = len(s)
    return bool(
        _FAIL_COUNTER_SIBLING_RE.search(s, line_start, m.start())
        or _FAIL_COUNTER_SIBLING_RE.search(s, m.end(), line_end)
    )


# Fleet env names whose ``PASS`` is a merge/review "pass", not a password. Masking
# ``MERGE_PASS_CARD_EVENT=0`` rewrote the agent's own stored turns and broke prompt-cache replay
# (t_b924fb6d). EXACT names only, each found in fleet text: a word list guessed which qualifiers
# can never name a credential and leaked DB_PASS_STAGE / DB_PASS_CARD. Any other name masks as
# before; a missed counter costs one cache reseed, a leaked password is the thing to avoid.
# Paths: ~/.hermes/scripts/ (hermes-home) unless marked hermes-agent.
_PASS_WORD_ENV_NAMES = frozenset({
    "AE_PASS_REL",                        # fleet-config-lint.py
    "EVENT_PASS_CLOSE",                   # kanban-review-merge-pass.py
    "GH_WEBHOOK_MERGE_PASS_DEBOUNCE",     # gh-webhook-consumer.py
    "GH_WEBHOOK_MERGE_PASS_MAX_LIVE",     # gh-webhook-consumer.py
    "GH_WEBHOOK_MERGE_PASS_PY",           # gh-webhook-consumer.py
    "MERGE_PASS_BOARD_HOLD_FIRST",        # kanban-review-merge-pass.py
    "MERGE_PASS_CARD_EVENT",              # gh-webhook-consumer.py
    "MERGE_PASS_CARD_EVENT_CURSOR",       # lib/card_event_trigger.py
    "MERGE_PASS_CARD_EVENT_DEFERRED",     # lib/card_event_trigger.py
    "MERGE_PASS_CARD_EVENT_TRIGGERS",     # lib/card_event_trigger.py
    "MERGE_PASS_CARD_PARK_S",             # kanban-review-merge-pass.py
    "MERGE_PASS_DEBOUNCE",                # gh-webhook-consumer.py
    "MERGE_PASS_FR_DRIFT_GRACE_S",        # kanban-review-merge-pass.py
    "MERGE_PASS_FR_DRIFT_SWEEP_S",        # kanban-review-merge-pass.py
    "MERGE_PASS_FR_PENDING_RECHECK_S",    # kanban-review-merge-pass.py
    "MERGE_PASS_FR_PENDING_SKIP",         # kanban-review-merge-pass.py
    "MERGE_PASS_GREEN_V2",                # gh-webhook-consumer.py, kanban-review-merge-pass.py
    "MERGE_PASS_LOCK_DIR",                # kanban-review-merge-pass.py
    "MERGE_PASS_LOG",                     # gh-webhook-consumer.py
    "MERGE_PASS_LOST_GREEN_GRACE_S",      # lib/ci_settled.py
    "MERGE_PASS_LOST_GREEN_WINDOW_S",     # lib/ci_settled.py
    "MERGE_PASS_MAX_LIVE",                # gh-webhook-consumer.py, lib/card_event_trigger.py
    "MERGE_PASS_PR_DEBOUNCE_S",           # kanban-review-merge-pass.py
    "MERGE_PASS_PY",                      # gh-webhook-consumer.py
    "MERGE_PASS_SCRIPT",                  # tests/test_merge_pass_remote_tree_hold.py
    "MERGE_PASS_SHAPES",                  # kanban-review-merge-pass.py, live_evidence_gate.py
    "MERGE_PASS_SUMMARY",                 # hermes-agent tests/gateway/test_kanban_notify_suppress_closer_stamp.py
    "MERGE_PASS_SWEEP_FR_REFUSED_SKIP",   # kanban-review-merge-pass.py
    "MERGE_PASS_SWEEP_RECHECK_S",         # kanban-review-merge-pass.py
    "PRISM_PASS_S",                       # replays/l0_a4.py
    "PRISM_PASS_SCORE",                   # lib/land_evaluator.py
    "PRISM_RECORD_PASS_PY",               # lib/prism_record_trigger.py
    "PRISM_RECORD_PASS_SCRIPT",           # lib/prism_record_trigger.py
    "PR_PASS_DEBOUNCE_S",                 # kanban-review-merge-pass.py
    "PR_PASS_STATE",                      # kanban-review-merge-pass.py
    "WIRELOG_NIGHTLY_PASS_BUDGET_S",      # wirelog-fleet-nightly-sync.py
})


def _key_has_secret_keyword(key: str) -> bool:
    """Post-match key validator: ``API_KEY``/``DB_PW`` count, ``KEYBOARD``/``secretary`` do not."""
    return _has_word_bounded_keyword(key, _KEY_KEYWORD_RE)


def _looks_like_opaque_credential(value: str) -> bool:
    """Credential-like shape test for ambiguous ``token``/``key`` values, so short
    technical scalars (``CPU``, ``local``) are not masked merely for their key name."""
    if value == "***" or value.startswith("«redacted:"):
        return True
    if len(value) >= 16 and re.fullmatch(r"[A-Fa-f0-9]+", value):
        return True
    if len(value) >= 20 and re.fullmatch(r"[A-Za-z0-9_./+=-]+", value):
        return True
    if len(value) < 12:
        return False
    return sum(bool(re.search(p, value)) for p in (r"[a-z]", r"[A-Z]", r"[0-9]")) >= 2


def _should_redact_assignment(key: str, value: str, *, check_keyword: bool) -> bool:
    """Shared gate for the ENV / JSON / YAML assignment passes: skip programmatic env
    lookups used as values, optionally require a word-bounded keyword in the key,
    then redact when the key is unambiguously credential-bearing or the value looks opaque."""
    # Programmatic env lookups reference variable *names*, not secret values — masking them corrupts code
    # snippets in prose/log contexts (issue #2852): ``KEY=os.getenv('X')``.
    # Same programmatic-env-lookup exception as _redact_env above (issue #2852): "apiKey": "os.getenv('X')"
    # is a code snippet, not a leaked secret value.
    # Same programmatic-env-lookup exception as _redact_env above (issue #2852): api_key: os.getenv('X') is
    # a code snippet, not a leaked secret value.
    if _ENV_LOOKUP_VALUE_RE.match(value):
        return False
    # An earlier pass already masked this value (``***`` or the ``«redacted:…»`` sentinel). Masking it
    # again only erases what the sentinel deliberately kept — the vendor label (``Digest ***`` →
    # ``***``, ``«redacted:ghp_…»`` → ``«redacted-secret»``). Same guard _redact_python_repr_fields uses.
    if value == "***" or value.startswith("«redacted"):
        return False
    if check_keyword and not _key_has_secret_keyword(key):
        return False
    # A shell rc's ``SSH_AUTH_SOCK=$HOME/.ssh/agent.sock`` is configuration the agent must keep
    # readable; only password-class keys mask a path/variable reference.
    if _PATH_OR_VAR_VALUE_RE.match(value) and not _has_word_bounded_keyword(key, _PASSWORD_KEY_RE):
        # ``$VAR`` is an unambiguous reference. A bare ``/...`` or ``~...`` is not:
        # ``/home/u/.docker`` and ``/8f3kd9sKd0als...`` have the same shape, so every
        # segment has to look like a path (see _OPAQUE_PATH_SEGMENT_RE) before the
        # value is treated as configuration.
        if value[0] == "$" or not any(_OPAQUE_PATH_SEGMENT_RE.fullmatch(seg) for seg in value.split("/")):
            return False
    return (_has_word_bounded_keyword(key, _STRONG_KEY_KEYWORD_RE)
            or _looks_like_opaque_credential(value))


# JSON field patterns: "apiKey": "value", "token": "value", etc.
# Tracker session fields (t_95b396e6): an arr ``IndexerStatus.Cookies`` / indexer ``Settings`` row
# carries ``{"uid", "pass"}`` (IPTorrents), ``mam_id``/``mamId`` (MyAnonamouse), ``passkey`` and
# ``cf_clearance``; ``cookie(s)`` holds a whole ``uid=..; pass=..`` header. ``pass`` is already a
# strong key in _STRONG_KEY_KEYWORD_RE, so it masks whole like ``password``.
_JSON_KEY_NAMES = r"(?:api_?[Kk]ey|token|secret|password|access_token|refresh_token|auth_token|bearer|secret_value|raw_secret|secret_input|key_material|passkey|torrent_pass|cookies?|mam_?id|cf_clearance|pass)"
_JSON_FIELD_RE = re.compile(rf'("{_JSON_KEY_NAMES}")\s*:\s*"([^"]+)"', re.IGNORECASE)

# Python ``repr`` uses single-quoted mapping fields, so opaque credentials in
# tracebacks and pytest failure introspection bypass the double-quoted JSON rule
# above: ``{'BRAVE_API_KEY': 'opaque-value'}``. Capture identifier-shaped keys
# here, then apply the canonical high-confidence key policy in the callback.
_PYTHON_REPR_SECRET_KEYS = frozenset({
    "access_token",
    "refresh_token",
    "id_token",
    "auth_token",
    "token",
    "api_key",
    "apikey",
    "client_secret",
    "secret",
    "password",
    "passwd",
    "private_key",
    "credential",
    "credentials",
    "authorization",
    "bearer",
    "secret_value",
    "raw_secret",
    "secret_input",
    "key_material",
    # Tracker session credentials (t_95b396e6). Exact names only: ``cookie_count`` stays readable.
    "passkey",
    "torrent_pass",
    "cookie",
    "cookies",
    "pass",
    "mam_id",
    "mamid",
    "cf_clearance",
})
_PYTHON_REPR_ENV_SUFFIXES = (
    "_API_KEY",
    "_TOKEN",
    "_SECRET",
    "_PASSWORD",
    "_PASSWD",
    "_CREDENTIAL",
    "_CREDENTIALS",
)
# Casefolded credential suffixes for mixed/camel-case key names
# (``UserPassword``, ``sessionToken``, ``clientApiKey``). Suffix-only so
# ``token_count`` / ``password_policy`` metadata keys never match. Widened per
# OpenHands/software-agent-sdk#4508.
_PYTHON_REPR_CREDENTIAL_SUFFIXES = (
    "apikey",
    "api_key",
    "token",
    "secret",
    "password",
    "passwd",
    "credential",
    "credentials",
)
_PYTHON_REPR_FIELD_RE = re.compile(
    r"'(?P<key>[A-Za-z_][A-Za-z0-9_]*)'(?P<sep>\s*:\s*)"
    r"(?:"
    r"(?P<single_prefix>[bB]?)'(?P<single_value>(?:\\.|[^'\\])+)'"
    r"|(?P<double_prefix>[bB]?)\"(?P<double_value>(?:\\.|[^\"\\])+)\""
    r")"
)

# Terminal/process output normally uses ``code_file=True`` to preserve source.
# Add repr masking only to high-confidence diagnostic lines: pytest assertion
# introspection (``E       ...``) and final Python exception lines.
_PYTEST_DIAGNOSTIC_LINE_RE = re.compile(r"^(?P<prefix>[ \t]*E[ \t]{2,})(?P<body>.*)$")
_PYTHON_EXCEPTION_LINE_RE = re.compile(
    r"^(?P<prefix>(?:[A-Za-z_]\w*\.)*[A-Za-z_]\w*"
    r"(?:Error|Exception|Warning):[ \t]*)(?P<body>.*)$"
)

# Authorization / Proxy-Authorization, any scheme or bare credential; header
# name and scheme word preserved. The credential class excludes quotes: pulling
# a closing quote into the mask turns value corruption into SYNTAX corruption
# (unterminated quote → shell EOF / SyntaxError).
_AUTH_HEADER_RE = re.compile(r"((?:Proxy-)?Authorization:\s*)([A-Za-z][\w.+-]*\s+)?([^\s\"']+)", re.IGNORECASE)

# API-key style headers (single opaque value, no scheme word): non-vendor-prefix
# values would otherwise leak when a curl command is echoed into tool output.
_SECRET_HEADER_NAMES = r"(?:x-api-key|x-goog-api-key|api-key|apikey|x-api-token|x-auth-token|x-access-token)"
_SECRET_HEADER_RE = re.compile(rf"({_SECRET_HEADER_NAMES}\s*:\s*)(\S+)", re.IGNORECASE)

# Telegram bot tokens: [bot]<digits>:<token>, token >= 30 chars. The lookbehind
# anchors the id at the start of its digit run: without it, a long run of digits
# with no ":<token>" after it (a Unity/YAML ``_typelessdata`` blob in a 2 MB PR
# diff, hex/decimal dumps) retried the greedy ``\d{8,}`` from every digit —
# quadratic, one core at 100% for hours while holding the GIL.
_TELEGRAM_RE = re.compile(r"(?<!\d)(bot)?(\d{8,}):([-A-Za-z0-9_]{30,})")

# A BEGIN header with no END after it (tool output truncated mid-block) is still
# a key: redact the header and its key body, i.e. the contiguous lines after it
# that look like key material (optional Proc-Type/DEK-Info/blank lines, then
# lines of base64 chars only, any length; a cut last line may end at a JSON
# string's closing quote). It stops at the first other line, and a header with
# no such line after it (source, regex, docs, grep hits) is left alone. An
# escaped newline (backslash-n inside a JSON string) counts as a line break.
# With an END line the behaviour is unchanged (t_7c575aa0).
_PEM_NL = r"(?:\r?\n|(?:\\r)?\\n)"
_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN[A-Z ]*PRIVATE KEY-----(?:[\s\S]*?-----END[A-Z ]*PRIVATE KEY-----"
    rf"|(?:{_PEM_NL}(?:(?:Proc-Type|DEK-Info):[^\r\n\\]*|[ \t]*)(?={_PEM_NL}|\Z))*"
    rf"(?:{_PEM_NL}[ \t]*[A-Za-z0-9+/=]+[ \t]*(?={_PEM_NL}|\Z|\"))+)"
)

# A known-prefix token whose middle a tool elided (``ghs_123_eyJhbG...aDOQ``,
# ``ghs_..._eyJhbG...aDOQ``, ``ghp_AbCd…WxYz``): the prefix regexes stop at the
# marker and leave the visible fragments behind, so the whole run, through the
# last fragment after any number of markers, is redacted (t_7c575aa0). At least
# one token char must follow a marker, so the ``«redacted:ghp_…»`` sentinel and
# prose like ``ghp_...`` never match. For prefixes other than the GitHub /
# Anthropic ones, a run with fewer than 8 visible chars after the prefix
# (``SGTM...ok``) is left to the other passes.
_ELIDED_MARKER = r"(?:\.{3,}|…)"
_ELIDED_MIN_VISIBLE = 8
_ELIDED_ALWAYS_PREFIXES = ("ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_", "sk-ant-")
_ELIDED_RE_CACHE: dict = {}


def _elided_token_re(prefixes):
    cached = _ELIDED_RE_CACHE.get(prefixes)
    if cached is not None:
        return cached
    alts = "|".join(re.escape(p) for p in sorted(set(prefixes), key=len, reverse=True))
    cached = _ELIDED_RE_CACHE[prefixes] = re.compile(
        rf"(?<![A-Za-z0-9_-])(?P<prefix>{alts})(?P<rest>[A-Za-z0-9_.-]*?{_ELIDED_MARKER}"
        r"[A-Za-z0-9_-]+(?:(?:\.+|…)[A-Za-z0-9_-]+)*)"
    )
    return cached


def _mask_elided(m):
    visible = len(re.sub(r"[.…]", "", m.group("rest")))
    always = m.group(0).startswith(_ELIDED_ALWAYS_PREFIXES)
    if visible < _ELIDED_MIN_VISIBLE and not always:
        return m.group(0)
    return _mask_token_nonreusable(m.group(0))


# Database connection strings: protocol://user:PASSWORD@host. The userinfo and
# password groups forbid whitespace so a match can never span a line break (a
# greedy ``[^@]+`` once ran to a decorator's ``@`` on the next code line).
# Database connection strings: protocol://user:PASSWORD@host Catches postgres, mysql, mongodb, redis, amqp
# URLs and redacts the password. A real DSN password never contains whitespace; without this bound the
# greedy [^@]+ would scan past the end of a code line to the next stray "@" (e.g. a Python decorator),
# swallowing intervening lines and corrupting tool OUTPUT for any source containing a postgresql:// f-string
# template. See issue #33801.
_DB_CONNSTR_RE = re.compile(
    r"((?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis|amqp)://[^:\s]+:)([^@\s]+)(@)",
    re.IGNORECASE,
)

# Bare-token URL credential ``scheme://TOKEN@host`` (``git remote set-url
# https://PASSWORD@github.com/...``): unambiguously a secret, since round-trip
# URLs (OAuth callbacks, magic links) carry tokens in the QUERY STRING, never
# bare userinfo. ``user:pass@`` passes through (class forbids ``:``); DB schemes
# belong to _DB_CONNSTR_RE. 8+ char floor skips short usernames; the class
# forbids ``/`` so an ``@`` in a path/query (``?q=user@example.com``) never counts.
# This is the ``git remote set-url origin https://PASSWORD@github.com/...`` shape from issue #6396 — a
# single opaque credential in the userinfo position with NO ``user:pass`` colon. The colon form
# ``user:pass@`` is deliberately left to pass through (commit "pass web URLs through unchanged", #34029) and
# is NOT matched here — the token class forbids ``:``. DB schemes are handled by _DB_CONNSTR_RE above and
# excluded here. Guards against false positives:
_URL_BARE_TOKEN_RE = re.compile(
    r"((?:https?|wss?|git|ssh|ftp|ftps|sftp)://)"  # scheme
    r"([^\s:@/]{8,})"                               # bare token (no colon/slash/@), 8+ chars
    r"(@[^\s]+)",                                   # @host...
    re.IGNORECASE,
)

# JWTs always start with "eyJ" (base64 "{"); 1-, 2- and 3-part forms.
_JWT_RE = re.compile(r"eyJ[A-Za-z0-9_-]{10,}(?:\.[A-Za-z0-9_=-]{4,}){0,2}")

# E.164 phone numbers, 7-15 digits; the lookahead rejects hex strings / identifiers.
_SIGNAL_PHONE_RE = re.compile(r"(\+[1-9]\d{6,14})(?![A-Za-z0-9])")

# CDP-URL path: web URLs with a query string / with ``user:password@`` userinfo
# (DB protocols are covered by _DB_CONNSTR_RE).
_URL_WITH_QUERY_RE = re.compile(r"(https?|wss?|ftp)://([^\s/?#]+)([^\s?#]*)\?([^\s#]+)(#\S*)?")
_URL_USERINFO_RE = re.compile(r"(https?|wss?|ftp)://([^/\s:@]+):([^/\s@]+)@")

# Strict provider-egress URL redaction: delimiters stay in capture groups so the
# query/fragment layout is preserved byte-for-byte; the key is decoded
# separately for classification. Values stop at ``&``/``;`` (both valid).
_STRICT_URL_PARAM_RE = re.compile(r"([?#&;])([A-Za-z0-9_.~+%\-]+)=([^#&;\s\"'<>]*)")

# Userinfo in absolute and network-path (``//user:pass@host``) references; the
# authority stops at path/query/fragment delimiters. Anchored on the mandatory
# ``//`` — an optional-scheme prefix backtracked O(n²) on long alphanumeric runs
# (~55s per sub() on a 320KB compaction payload).
_STRICT_URL_USERINFO_RE = re.compile(r"(//)([^/\s?#@]+)@")

# Form-urlencoded body: only when the ENTIRE text is a k=v&k=v string.
_FORM_BODY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*=[^&\s]*(?:&[A-Za-z_][A-Za-z0-9_.-]*=[^&\s]*)+$")

# Control / zero-width characters that can split a token body (``sk-abc\x1bdef``,
# ``ghp_abc\n123``) and escape the contiguous prefix regexes.
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f\u200b-\u200f\u2028-\u202f\u2060\ufeff]")

# Union of every _PREFIX_PATTERNS body class: a control-stripped match may only
# span token-body or control chars. ``=`` is excluded so a KEY=value separator
# never lets a match span unrelated text.
_TOKEN_BODY_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-.")


def _compile_prefix_matcher(patterns: list) -> "re.Pattern[str]":
    return re.compile(r"(?<![A-Za-z0-9_-])(" + "|".join(patterns) + r")(?![A-Za-z0-9_-])")


_PREFIX_RE = _compile_prefix_matcher(_PREFIX_PATTERNS)

# Zhipu API keys use an unprefixed ``id.secret`` form. Keep this deliberately
# provider-shaped instead of applying a generic high-entropy dotted-token rule:
# the ID is exactly 32 lowercase hex chars and the credential suffix is a run of
# at least 16 alphanumerics, so content-hash filenames (``<sha>.bundle``,
# ``<md5>.sqlite3``) never match.
_ZHIPU_API_KEY_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])([0-9a-f]{32}\.[A-Za-z0-9]{16,})(?![A-Za-z0-9_.-])"
)


def _mask_control_split_tokens(text: str, mask_fn) -> str:
    """Mask tokens whose body is split by control/zero-width characters.

    Match on a control-stripped copy, then mask the corresponding span in the
    ORIGINAL — only when that span holds solely token-body and control chars, so
    a match can never cross into another line's unrelated text.

    A credential like ``sk-abc\\x1bdef456…`` or ``ghp_abc\\n123def…`` has its token body interrupted, so the
    contiguous _PREFIX_RE cannot match it and the secret leaks verbatim (issue #77484). ``EXA_API_KEY=*** is
    rejected).
    """
    stripped = _CONTROL_CHARS_RE.sub("", text)
    if stripped == text:
        return text
    orig_idx = [i for i, c in enumerate(text) if not _CONTROL_CHARS_RE.match(c)]
    out, matches = list(text), []
    for m in _PREFIX_RE.finditer(stripped):
        start_orig = orig_idx[m.start(1)]
        end_orig = orig_idx[m.end(1) - 1] + 1
        span = text[start_orig:end_orig]
        # Self-matching fragment AND a span crossing a LINE boundary: do NOT join
        # (``ghp_<tok>\nbutton`` would mask ``button``; the prefix pass handles the
        # fragment). Non-newline controls (ESC, ZWSP) never legitimately sit
        # between a token and prose, so there the join proceeds regardless.
        if ("\n" in span or "\r" in span) and _PREFIX_RE.search(span):
            continue
        # Reject spans containing a non-token char (``sk_abc…\nTAVILY_API_KEY=``
        # matched across lines) and matches running into a ``KEY=`` name.
        if (all(c in _TOKEN_BODY_CHARS or _CONTROL_CHARS_RE.match(c) for c in span)
                and (end_orig >= len(text) or text[end_orig] != "=")):
            matches.append((start_orig, end_orig, mask_fn(m.group(1))))
    for start_orig, end_orig, replacement in reversed(matches):
        out[start_orig:end_orig] = list(replacement)
    return "".join(out)


# mask_secret strips EVERY control char (incl. \n/\t, C1, DEL, zero-width) so a
# masked secret never emits multiline or invisible bytes into display output.
_DISPLAY_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f\x80-\x9f\u200b-\u200f\u202a-\u202e\u2060-\u2064]")


def mask_secret(value: str, *, head: int = 4, tail: int = 4, floor: int = 12,
                placeholder: str = "***", empty: str = "") -> str:
    """Mask a secret for display (``hermes config`` / ``status`` / ``dump``):
    ``sk-p...7890``; shorter than ``floor`` (after control-byte stripping) →
    ``placeholder``; falsy → ``empty``."""
    value = _DISPLAY_CONTROL_RE.sub("", value) if value else value
    if not value:
        return empty
    return placeholder if len(value) < floor else f"{value[:head]}...{value[-tail:]}"


def _mask_token(token: str) -> str:
    """Mask a log token — 18-char floor, preserves 6 prefix / 4 suffix; empty → ``***``."""
    if not token:
        return "***"
    return mask_secret(token, head=6, tail=4, floor=18)


def _is_python_repr_secret_key(key: str) -> bool:
    """Return True for exact secret keys or credential-suffixed key names."""
    folded = key.casefold()
    if folded in _PYTHON_REPR_SECRET_KEYS:
        return True
    if key.isupper() and key.endswith(_PYTHON_REPR_ENV_SUFFIXES):
        return True
    # Mixed/camel-case keys ending in a credential word (``UserPassword``,
    # ``sessionToken``, ``clientApiKey``) — the exact-set and uppercase-suffix
    # rules above miss these. Suffix-only matching keeps metadata names like
    # ``TOKEN_COUNT`` / ``PASSWORD_POLICY`` / ``SECRET_NAME`` untouched.
    # Class widened per OpenHands/software-agent-sdk#4508 (their dict-entry
    # redaction was uppercase-only and leaked mixed-case keys).
    return folded.endswith(_PYTHON_REPR_CREDENTIAL_SUFFIXES)


def is_secret_field_name(key: object) -> bool:
    """True when a mapping field named ``key`` holds a credential — the repr-field policy, for callers
    that mask structured config by field instead of by text."""
    return isinstance(key, str) and _is_python_repr_secret_key(key)


def _redact_python_repr_fields(text: str) -> str:
    """Fully mask credential fields in Python mapping ``repr`` output."""
    def _sub(match: re.Match) -> str:
        key = match.group("key")
        if not _is_python_repr_secret_key(key):
            return match.group(0)

        single_value = match.group("single_value")
        if single_value is not None:
            prefix = match.group("single_prefix") or ""
            quote = "'"
            value = single_value
        else:
            prefix = match.group("double_prefix") or ""
            quote = '"'
            value = match.group("double_value")

        # Mapping repr can contain code-shaped fixture values too. Preserve
        # programmatic env lookups just like the ENV/JSON/YAML passes do.
        if _ENV_LOOKUP_VALUE_RE.match(value):
            return match.group(0)
        # An upstream pass (MCP probe header scrub, _mask_token) already masked this
        # value; re-masking would erase the scheme word it deliberately kept
        # (``'Authorization': 'Digest ***'`` → ``'***'``).
        if "***" in value or value.startswith("«redacted:"):
            return match.group(0)
        # Do not retain head/tail characters here: escaped repr atoms can cross
        # a slicing boundary and leave an unescaped quote behind. A full mask is
        # parseable for both str and bytes values and leaks no opaque bytes.
        return f"'{key}'{match.group('sep')}{prefix}{quote}***{quote}"

    return _PYTHON_REPR_FIELD_RE.sub(_sub, text)


def _redact_python_diagnostic_repr_fields(text: str) -> str:
    """Mask repr fields only on pytest/error lines in source-preserving output."""
    lines = text.splitlines(keepends=True)
    for index, line in enumerate(lines):
        ending = ""
        body_line = line
        if line.endswith("\r\n"):
            body_line, ending = line[:-2], "\r\n"
        elif line.endswith("\n") or line.endswith("\r"):
            body_line, ending = line[:-1], line[-1:]

        match = _PYTEST_DIAGNOSTIC_LINE_RE.match(body_line)
        if match is None:
            match = _PYTHON_EXCEPTION_LINE_RE.match(body_line)
        if match is not None:
            lines[index] = (
                match.group("prefix")
                + _redact_python_repr_fields(match.group("body"))
                + ending
            )
    return "".join(lines)


def _redact_query_string(query: str) -> str:
    """Replace values of sensitive ``k=v&k=v`` params with ``***``; others pass through."""
    if not query:
        return query
    return "&".join(
        f"{key}=***" if sep and key.lower() in _SENSITIVE_QUERY_PARAMS else pair
        for pair in query.split("&") for key, sep, _ in (pair.partition("="),)
    )


def _canonical_url_param_name(name: str) -> str:
    """Decode a URL parameter name (up to 3 unquote rounds) for case-insensitive matching."""
    decoded = name
    for _ in range(3):
        next_value = unquote_plus(decoded)
        if next_value == decoded:
            break
        decoded = next_value
    folded = decoded.casefold()
    # Preserve policy names that are canonically hyphenated (for example
    # x-amz-signature) before accepting underscore-normalized aliases.
    return folded if folded in _SENSITIVE_QUERY_PARAMS else folded.replace("-", "_")


def _redact_strict_url_credentials(text: str) -> str:
    """Strict egress-boundary redaction of URL credentials (absolute, relative and
    network references); preserves keys, separators, public params, hosts, paths."""
    text = _STRICT_URL_PARAM_RE.sub(
        lambda m: f"{m.group(1)}{m.group(2)}=***"
        if _canonical_url_param_name(m.group(2)) in _SENSITIVE_QUERY_PARAMS else m.group(0), text)
    return _STRICT_URL_USERINFO_RE.sub(
        lambda m: f"{m.group(1)}{m.group(2).partition(':')[0]}:***@" if ":" in m.group(2) else f"{m.group(1)}***@",
        text)


def redact_cdp_url(value: object) -> str:
    """Mask secrets in a CDP/browser endpoint URL before it is logged.

    Unlike ``redact_sensitive_text`` (which passes web-URL query params and
    ``user:pass@`` through for OAuth callbacks / magic links), CDP discovery
    tokens are pure credentials, so this opts INTO both URL redactors.
    """
    text = redact_sensitive_text("" if value is None else str(value))
    if not text:
        return text
    text = _URL_WITH_QUERY_RE.sub(
        lambda m: f"{m.group(1)}://{m.group(2)}{m.group(3)}?{_redact_query_string(m.group(4))}{m.group(5) or ''}",
        text,
    )
    return _URL_USERINFO_RE.sub(lambda m: f"{m.group(1)}://{m.group(2)}:***@", text)


def _redact_form_body(text: str) -> str:
    """Redact sensitive values when the ENTIRE text is a clean ``k=v&k=v`` body."""
    if not text or "\n" in text or "&" not in text or not _FORM_BODY_RE.match(text.strip()):
        return text
    return _redact_query_string(text.strip())


def _mask_token_nonreusable(token: str) -> str:
    """Redact a prefix-matched credential to a NON-REUSABLE sentinel: no head/tail
    chars (an agent once wrote a truncated-looking mask back into a config file),
    only the vendor prefix label so the credential KIND stays visible.

    * cannot be mistaken for a usable-but-truncated key, so an agent that reads it from a config file and
    writes it back does NOT corrupt the stored credential into a dead 13-char string (issue #35519); and *
    still does not leak the secret material (no head/tail chars).
    """
    label = next((sub for sub in _PREFIX_SUBSTRINGS if token.startswith(sub)), "") if token else ""
    return f"«redacted:{label}…»" if label else "«redacted-secret»"


# Whole-key form of _JSON_FIELD_RE's key alternation, for per-leaf JSON
# redaction (redact_sensitive_json) where the key is already a parsed string.
_JSON_KEY_FULL_RE = re.compile(_JSON_KEY_NAMES, re.IGNORECASE)


def _json_dup_keys_hook(pairs):
    keys = [k for k, _ in pairs]
    if len(set(keys)) != len(keys):
        raise ValueError("duplicate JSON object key")
    return dict(pairs)


class _JsonNumberLiteral:
    """A JSON number literal kept as its source text, so a decode/re-encode cannot change it (Prism 7a75c5ec86a9,
    3aa8b8c8917a, 5863457c6855): ``1e400`` would come back as ``Infinity``, a long decimal would be rounded, ``-0``
    would lose its sign, and an integer over Python's digit limit would fail to decode. The leaf keeps
    structural redaction of its strings either way."""

    __slots__ = ("literal",)

    def __init__(self, literal: str):
        self.literal = literal

    def __eq__(self, other):
        return isinstance(other, _JsonNumberLiteral) and other.literal == self.literal

    def __hash__(self):
        return hash(self.literal)


def _json_dumps_literals(obj, **fmt) -> str:
    """json.dumps that writes each _JsonNumberLiteral back as its source text."""
    literals: list[str] = []
    nonce = os.urandom(8).hex()

    def default(o):
        if isinstance(o, _JsonNumberLiteral):
            literals.append(o.literal)
            return f"{nonce}:{len(literals) - 1}"
        raise TypeError(f"not JSON serializable: {type(o).__name__}")

    out = json.dumps(obj, default=default, **fmt)
    if literals:
        out = re.sub('"' + nonce + r':(\d+)"', lambda m: literals[int(m.group(1))], out)
    return out


def _redact_json_string_leaf(text: str, kwargs: dict):
    """Redact a string leaf that is itself a JSON object/array, structurally (t_66d769d6).

    Returns the leaf unchanged when nothing in it needed masking, the re-encoded leaf (same separators / indent /
    ASCII escaping as the original when one of the common json.dumps forms reproduces it) when something did, and
    None when the leaf is not a JSON container (or has duplicate keys, which a decode/encode would drop): the caller
    then takes the text path. Encoded text hides keys from the text patterns (``\\nghp_...`` reads as the letter
    n before the prefix) and lets an assignment pattern swallow the closing quote and the next fields.
    """
    head = text.lstrip()[:1]
    if head not in ("{", "["):
        return None
    try:
        decoded = json.loads(
            text, object_pairs_hook=_json_dup_keys_hook, parse_float=_JsonNumberLiteral, parse_int=_JsonNumberLiteral
        )
    except (ValueError, RecursionError):
        return None
    redacted = redact_sensitive_json(decoded, json_strings=True, **kwargs)
    if redacted == decoded:
        return text
    ascii_only = text.isascii()
    for fmt in ({}, {"separators": (",", ":")}, {"indent": 2}, {"indent": 4}):
        if _json_dumps_literals(decoded, ensure_ascii=ascii_only, **fmt) == text:
            return _json_dumps_literals(redacted, ensure_ascii=ascii_only, **fmt)
    return _json_dumps_literals(redacted, ensure_ascii=ascii_only)


def redact_sensitive_json(value, *, json_strings: bool = False, **kwargs):
    """Redact a JSON-compatible structure leaf by leaf; return a new structure.

    Use this instead of ``redact_sensitive_text(json.dumps(obj))`` followed by
    ``json.loads``. The text patterns are not JSON-aware: an unquoted value
    group like _ENV_ASSIGN_RE's ``(\\S+)`` swallows the closing ``"`` / ``}``
    of the string it sits in, so ``{"x": "DB_PASSWORD=abc"}`` serializes,
    masks to ``{"x": "DB_PASSWORD=***`` and no longer parses (t_d59ca5db).
    Redacting each string (keys included) on its own can never touch JSON
    syntax. The serialized path's key-based rule (``"password": "..."``,
    _JSON_FIELD_RE) is kept: a string value under such a key is masked
    whole. ``kwargs`` are passed through to redact_sensitive_text.

    ``json_strings=True``: a string leaf that is itself a JSON object/array is decoded, redacted the same way
    (recursively) and re-encoded; only non-JSON strings take the text patterns (t_66d769d6).
    """
    if isinstance(value, str):
        if json_strings:
            nested = _redact_json_string_leaf(value, kwargs)
            if nested is not None:
                return nested
        return redact_sensitive_text(value, **kwargs)
    if isinstance(value, dict):
        key_rule = (
            (kwargs.get("force") or _REDACT_ENABLED)
            and not kwargs.get("code_file")
            and not kwargs.get("file_read")
        )
        out = {}
        for k, v in value.items():
            new_k = redact_sensitive_text(k, **kwargs) if isinstance(k, str) else k
            if new_k in out:
                # Two keys masked to the same text (PASS=a / PASS=b -> PASS=***):
                # suffix instead of silently dropping the earlier value (C3 #1052).
                n = 2
                while f"{new_k}#{n}" in out or f"{new_k}#{n}" in value:
                    n += 1
                new_k = f"{new_k}#{n}"
            if (
                key_rule
                and isinstance(k, str)
                and isinstance(v, str)
                and v
                and _JSON_KEY_FULL_RE.fullmatch(k)
                and not _ENV_LOOKUP_VALUE_RE.match(v)
            ):
                out[new_k] = _mask_token(v)
            else:
                out[new_k] = redact_sensitive_json(v, json_strings=json_strings, **kwargs)
        return out
    if isinstance(value, (list, tuple)):
        return [redact_sensitive_json(v, json_strings=json_strings, **kwargs) for v in value]
    return value


_GIT_IDENTITY_NAMES = ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL")


def _assignment_sub(render, *, check_keyword: bool):
    """re.sub callback: keep the match unless the key/value pair (groups[0], groups[-1]) needs redaction."""
    def _sub(m):
        groups = m.groups()
        if not _should_redact_assignment(groups[0], groups[-1], check_keyword=check_keyword):
            return m.group(0)
        return render(groups)
    return _sub


def _redact_assignments(text: str, *, mask_nonreusable: bool = False) -> str:
    """ENV / config / JSON / YAML assignment passes (skipped for code files). Passes
    that would match ``token=``/``key=`` URL params skip ``://`` text (web-URL query
    params are intentionally passed through, see redact_sensitive_text).

    ``mask_nonreusable`` masks the assignments with the ``«redacted:…»`` sentinel that
    ``file_read=True`` already uses for prefix-matched credentials. Without it an agent
    that read a secret-bearing file would hold a head/tail mask shaped like a real but
    truncated key and could write it back as a dead credential (#35519)."""
    mask = _mask_token_nonreusable if mask_nonreusable else _mask_token
    if "=" in text:
        def _redact_env(m):
            name, quote, value = m.group(1), m.group(2), m.group(3)
            # Git author/committer identity vars (GIT_AUTHOR_*/GIT_COMMITTER_*) contain "AUTH"
            # (in "AUTHOR") and so falsely match the secret-name patterns — including
            # _CFG_ANCHORED_RE (bare "auth" substring). Public commit metadata, never secrets;
            # redacting them corrupts `git filter-branch --env-filter`. Guarded here so ALL
            # three ENV passes share the exemption (fork). `export NAME=...` is exempted too.
            _bare = name.split()[-1] if name else name
            if _bare in _GIT_IDENTITY_NAMES:
                return m.group(0)
            # ``PASS=174 FAIL=0`` test summary, not a password (fork #1025).
            if _is_test_pass_counter(m) or (_JUDGING.get() and (_is_pass_result(m) or _is_no_secret_assignment(m))):
                return m.group(0)
            if _bare in _PASS_WORD_ENV_NAMES:
                return m.group(0)
            if not _should_redact_assignment(name, value, check_keyword=True):
                return m.group(0)
            return f"{name}={quote}{mask(value)}{quote}"
        text = _ENV_ASSIGN_RE.sub(_redact_env, text)
        if "://" not in text:  # lowercase names would match URL params
            # Skip URLs — the query string may contain ``token=``/``key=`` params that are intentionally
            # passed through (see note near the bottom of this function; _redact_strict_url_credentials
            # handles the opt-in case). The uppercase regex above is all-caps-only, so it never matches URL
            # params; the lowercase one would (issue #77484).
            text = _ENV_ASSIGN_LOWER_RE.sub(_redact_env, text)
        # The keyword pre-gate is exact and matters: _CFG_DOTTED_RE backtracks
        # quadratically on long unbroken [A-Za-z0-9_.\-] runs.
        # Lowercase/dotted config keys (issue #16413). Skip URLs entirely — web-URL query params are
        # intentionally passed through (see note near the bottom of this function); _DB_CONNSTR_RE still
        # guards connection-string passwords. Extra gate: every _CFG_*_RE match requires a secret keyword in
        # the key, so a text without any secret keyword cannot match — skipping is exact. This matters
        # because _CFG_DOTTED_RE backtracks quadratically on long unbroken [A-Za-z0-9_.\-] runs (e.g.
        # base64/hex blobs in compaction payloads); the linear keyword scan prevents that pathological path
        # on secret-free text.
        if "://" not in text and _CFG_SECRET_WORD_RE.search(text):
            text = _CFG_DOTTED_RE.sub(_redact_env, text)
            text = _CFG_ANCHORED_RE.sub(_redact_env, text)

    if ":" in text and '"' in text:
        text = _JSON_FIELD_RE.sub(
            _assignment_sub(lambda g: f'{g[0]}: "{mask(g[1])}"', check_keyword=False), text)

    # Python mapping repr fields ({'API_KEY': '…'}): single-quoted, so the JSON rule
    # above never sees them — the traceback / pytest-introspection leak shape.
    if ":" in text and "'" in text:
        text = _redact_python_repr_fields(text)

    # YAML after JSON: quoted values are handled there (_YAML_ASSIGN_RE skips quotes).
    if ":" in text and "://" not in text:
        text = _YAML_ASSIGN_RE.sub(
            _assignment_sub(lambda g: f"{g[0]}{g[1]}{mask(g[2])}", check_keyword=True), text)
    return text


def _redact_url_credentials(text: str, code_file: bool) -> str:
    """DB connection-string passwords and bare-token URL userinfo (``://`` text only)."""
    def _redact_db(m):
        # code_file: a pure ``{...}`` password is an f-string template reference
        # (f"postgresql://{user}:{pass}@{host}"), not a literal credential.
        pw = m.group(2)
        if code_file and pw.startswith("{") and pw.endswith("}"):
            return m.group(0)
        return f"{m.group(1)}***{m.group(3)}"
    text = _DB_CONNSTR_RE.sub(_redact_db, text)
    return _URL_BARE_TOKEN_RE.sub(lambda m: f"{m.group(1)}{_mask_token(m.group(2))}{m.group(3)}", text)


# US SSNs and authenticator (TOTP/HOTP) seeds (t_c71c1d43): accidental disclosure in tool output.
# Dashed SSN anywhere (not part of a longer dash/digit run: order numbers, dates, UUIDs, phones stay);
# nine bare digits only right after an "ssn" / "social security" label.
# The left boundary is checked in _ssn_dashed_hit: a leading lookbehind doubles the scan cost.
_SSN_DASHED_RE = re.compile(r"\d\d\d-\d\d-\d\d\d\d(?![\d-])")
_SSN_LABELED_RE = re.compile(r"((?<![A-Za-z])(?:ssn|social[\s_-]?security)(?![A-Za-z])[^\d\n]{0,20}?)(?<!\d)\d{9}(?!\d)",
                             re.IGNORECASE)
# An escaped quote (`\"SSN\": 1` inside a JSON string) is text, not the end of a key.
_QUOTED_KEY_TAIL_RE = re.compile(r"(?<!\\)[\"']\s*:\s*$")
# The secret inside an otpauth:// URI (and the seed payload of an otpauth-migration:// export).
# One URI at a time: the path and query never cross a quote or bracket (compact JSON lists of URIs);
# a seed written in space-separated groups of four is masked whole.
_OTPAUTH_SECRET_RE = re.compile(
    r"(otpauth(?:-migration)?://[^\s?#\"'<>]*\?(?:[^\s#\"'<>]*?&)?(?:secret|data)=)"
    r"([A-Za-z2-7]{4}(?: [A-Za-z2-7]{4})+=*(?![A-Za-z0-9])|[^&\s#\"'<>]+)",
    re.IGNORECASE)
# A base32 run (16+ chars, contiguous or in space-separated groups of four) only after a seed label.
_OTP_SEED_LABELED_RE = re.compile(
    r"((?i:secret\s*=|(?:setup|secret|authenticator)[\s_-]?(?:key|code)|manual[\s_-]?entry)"
    r"(?:[^A-Za-z0-9\n]{0,12}(?:is[^A-Za-z0-9\n]{1,4})?)(?:\n[ \t]{0,8})?)"
    r"([A-Za-z2-7]{16,}=*|[A-Za-z2-7]{4}(?: [A-Za-z2-7]{4}){3,})(?![A-Za-z0-9])"
)


# Set only for the structural guard's backstop over a rebuild: a labelled-SSN match whose label-to-digits gap holds a
# mask (`"ssn":"*********","id":[9d]`) reaches across an already-masked value into the next field, and is left alone
# (Prism 42f2bb1d2fe4, 136c07439e4c).
_SSN_LABEL_SKIP_MASKED = contextvars.ContextVar("_redact_ssn_label_skip_masked", default=False)


def _ssn_label_crosses_mask(m) -> bool:
    return _SSN_LABEL_SKIP_MASKED.get() and "*" in m.group(1)


def _ssn_otp_enabled() -> bool:
    """``security.redact_ssn_and_otp_seeds`` (default true); read only when a candidate matched."""
    try:
        from hermes_cli.config import load_config_readonly
        value = (load_config_readonly().get("security") or {}).get("redact_ssn_and_otp_seeds")
    except Exception:
        return True
    if value is None or isinstance(value, bool):
        return value is not False
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _ssn_dashed_hit(text: str, start: int) -> bool:
    # Only a digit or a dash extends the number; a letter or underscore (`ssn_123-45-6789.pdf`) does not.
    return start == 0 or not (text[start - 1].isdigit() or text[start - 1] == "-")


def _redact_ssn_and_otp_seeds(text: str) -> str:
    # Substring gates on one lowered copy (~0.1 ms / 200 KB) keep the label regexes off ordinary output.
    low = text.lower()
    ssn_dashed = "-" in text and any(_ssn_dashed_hit(text, m.start()) for m in _SSN_DASHED_RE.finditer(text))
    ssn_labeled = ("ssn" in low or "social" in low) and any(
        not _ssn_label_crosses_mask(m) for m in _SSN_LABELED_RE.finditer(text))
    otp_uri = "otpauth" in low and _OTPAUTH_SECRET_RE.search(text)
    otp_labeled = (("secret" in low or "setup" in low or "authenticator" in low or "manual" in low)
                   and _OTP_SEED_LABELED_RE.search(text))
    if not (ssn_dashed or ssn_labeled or otp_uri or otp_labeled) or not _ssn_otp_enabled():
        return text
    if otp_uri:
        text = _OTPAUTH_SECRET_RE.sub(lambda m: m.group(1) + "***", text)
    if otp_labeled:
        text = _OTP_SEED_LABELED_RE.sub(lambda m: m.group(1) + "***", text)
    if ssn_dashed:
        text = _SSN_DASHED_RE.sub(lambda m: "***-**-****" if _ssn_dashed_hit(m.string, m.start()) else m.group(0), text)
    if ssn_labeled:
        # A JSON/dict value (`"ssn": 123456789`) gets a quoted mask so the document still parses.
        text = _SSN_LABELED_RE.sub(
            lambda m: m.group(0) if _ssn_label_crosses_mask(m)
            else m.group(1) + ('"*********"' if _QUOTED_KEY_TAIL_RE.search(m.group(1)) else "*********"), text)
    return text


def _redact_phone(m):
    phone = m.group(1)
    keep = 2 if len(phone) <= 8 else 4
    return phone[:keep] + "****" + phone[-keep:]


# Structural JSON guard (t_35ac71dd). The text patterns are not JSON-aware: a mask can eat a closing quote or an
# escape, and a labelled SSN on the line after its key is out of the label regex's reach. When the input is a JSON
# document and the pattern result is not, or the input holds an SSN key with a bare nine-digit number, the result is
# rebuilt from the parsed document instead: every string leaf (and key) through the same redactor as plain text,
# already decoded, so no escape handling. Pattern output that parses is returned as is.
_JSON_GUARD_MAX_BYTES = 2 * 1024 * 1024
_SSN_KEY_RE = re.compile(r"(?<![A-Za-z])(?:ssn|social[\s_-]?security)(?![A-Za-z])", re.IGNORECASE)


def _json_key_field_mask(key: str, value: str):
    """The serialized path's ``"password": "..."`` rule (_JSON_FIELD_RE), applied to a decoded field."""
    if value and _JSON_KEY_FULL_RE.fullmatch(key) and not _ENV_LOOKUP_VALUE_RE.match(value):
        return _mask_token(value)
    return None


def _tracker_field_mask(key: str, value: str):
    """redact_terminal_output's tracker-session rule (_TRACKER_FIELD_RE), applied to a decoded field."""
    if (_TRACKER_FIELD_KEY_RE.fullmatch(key) and _looks_like_opaque_credential(value)
            and value != "***" and not value.startswith("«redacted")):
        return "***"
    return None


_SSN_RUN_RE = re.compile(r"(?<!\d)(?:\d{9}|\d{3}-\d{2}-\d{4})(?!\d)")


def _json_has_bare_ssn(value, under: bool = False) -> bool:
    """A nine-digit number, or a string holding a nine-digit / 3-2-4 run, anywhere UNDER an SSN key (lists and
    nested objects, any depth): pretty-printed, those digits are off the key's line and out of the label regex's
    reach (t_f25345a2)."""
    if isinstance(value, dict):
        return any(_json_has_bare_ssn(v, under or bool(_SSN_KEY_RE.search(k))) for k, v in value.items())
    if isinstance(value, list):
        return any(_json_has_bare_ssn(v, under) for v in value)
    if not under:
        return False
    return _is_ssn_number(value) or (isinstance(value, str) and _SSN_RUN_RE.search(value) is not None)


def _is_ssn_number(v) -> bool:
    """A nine-digit number under an SSN key (Prism 3dd9d9f53ba3)."""
    return isinstance(v, _JsonNumberLiteral) and re.fullmatch(r"\d{9}", v.literal) is not None


def _json_walk_redact(value, leaf, field_mask, ssn_on: bool, pair=None, key=None, under_ssn=False):
    """``pair`` (rebuild-from-input only): every scalar is also redacted WITH its nearest enclosing ``key``, so a
    value the patterns mask only because of the key beside it stays masked. ``under_ssn``: inside the value of an
    SSN key, every nine-digit number and every nine-digit / 3-2-4 run in a string is masked, at any depth."""
    if isinstance(value, list):
        return [_json_walk_redact(v, leaf, field_mask, ssn_on, pair, key, under_ssn) for v in value]
    if not isinstance(value, dict):
        if under_ssn:
            if _is_ssn_number(value):
                return "*********"
            if isinstance(value, str):
                value = _SSN_RUN_RE.sub("*********", value)
        if pair is not None and key is not None:
            return pair(key, value)
        return leaf(value) if isinstance(value, str) else value
    out = {}
    for k, v in value.items():
        new_k = leaf(k)
        if new_k in out:  # two keys masked to the same text: suffix rather than drop one (as redact_sensitive_json)
            n = 2
            while f"{new_k}#{n}" in out or f"{new_k}#{n}" in value:
                n += 1
            new_k = f"{new_k}#{n}"
        ssn_key = under_ssn or (ssn_on and _SSN_KEY_RE.search(k) is not None)
        if ssn_key and isinstance(v, str):
            # every nine-digit / 3-2-4 run inside the string, not only a full match (Prism 041192829ba4)
            v = _SSN_RUN_RE.sub("*********", v)
        masked = field_mask(k, v) if field_mask and isinstance(v, str) else None
        if ssn_key and _is_ssn_number(v):
            out[new_k] = "*********"
        elif masked is not None:
            out[new_k] = masked
        else:
            out[new_k] = _json_walk_redact(v, leaf, field_mask, ssn_on, pair, k, ssn_key)
    return out


_JSON_GUARD_OFF = contextvars.ContextVar("_redact_json_guard_off", default=False)


def _pattern_pass(fn, text: str, skip_masked_label: bool = False) -> str:
    """``fn`` (a redact entry point) with the structural guard switched off: the regex passes only.
    ``skip_masked_label``: a labelled-SSN match whose gap holds a mask is left alone."""
    token = _JSON_GUARD_OFF.set(True)
    label_token = _SSN_LABEL_SKIP_MASKED.set(True) if skip_masked_label else None
    try:
        return fn(text)
    finally:
        if label_token is not None:
            _SSN_LABEL_SKIP_MASKED.reset(label_token)
        _JSON_GUARD_OFF.reset(token)


def _json_pair_redactor(leaf, parse):
    """Redact one scalar WITH its key: the pattern pass over the one-member document ``{key: value}`` serialised
    compactly, value taken from the result (and its decoded text through ``leaf`` as well). A result that does not
    parse makes the value ``"***"``, unless the same pass under a neutral key changes the value's text in exactly
    the same way: then the key added nothing and the decoded value goes through ``leaf`` alone."""
    def dump(k, v):
        return _json_dumps_literals({k: v}, ensure_ascii=False, separators=(",", ":"))

    def plain(v):
        return leaf(v) if isinstance(v, str) else v

    def pair(key, value):
        doc = dump(key, value)
        res = _pattern_pass(leaf, doc)
        if res == doc:
            return plain(value)
        try:
            parsed = parse(res)
        except (ValueError, RecursionError):
            head, n_doc = dump(key, 0)[:-2], dump("_", value)
            n_res = _pattern_pass(leaf, n_doc)
            if res.startswith(head) and n_res.startswith('{"_":') and res[len(head):] == n_res[5:]:
                return plain(value)
            return "***"
        if not isinstance(parsed, dict) or len(parsed) != 1:
            return "***"
        return plain(next(iter(parsed.values())))
    return pair


def _json_layout(doc, body: str) -> dict:
    """json.dumps arguments that reproduce the input's layout: an exact match among the common forms, else
    the indent of its first indented line (2 or 4), else one line with or without spaces."""
    for fmt in ({}, {"separators": (",", ":")}, {"indent": 2}, {"indent": 4}):
        try:
            if _json_dumps_literals(doc, ensure_ascii=False, **fmt) == body:
                return fmt
        except (TypeError, ValueError, RecursionError):
            break
    nl = body.find("\n")
    if nl >= 0:
        return {"indent": 4 if body[nl + 1:].startswith("    ") else 2}
    return {} if re.search(r'[,:] ["{\[\d\-tfn]', body) else {"separators": (",", ":")}


def _json_structural_guard(raw, out: str, leaf, field_mask) -> str:
    """Masked beats parseable: the rebuild may never return less masked than the pattern pass (``out``)."""
    if not isinstance(raw, str) or not isinstance(out, str) or _JSON_GUARD_OFF.get():
        return out
    body = raw.strip()
    if body[:1] not in ("{", "[") or len(body) > _JSON_GUARD_MAX_BYTES:
        return out
    if out == raw:
        low = raw.lower()
        if "ssn" not in low and "social" not in low:  # unchanged and no SSN label: nothing to check
            return out
    ssn_on = _ssn_otp_enabled()
    parse = lambda t: json.loads(t, object_pairs_hook=_json_dup_keys_hook,  # noqa: E731
                                 parse_float=_JsonNumberLiteral, parse_int=_JsonNumberLiteral)
    # When the pattern output parses, rebuild from IT: text that is already masked cannot be un-masked by the
    # walk (Prism 041192829ba4). Only when it does not parse, start from what the exact-value scrub left of the
    # input, never the raw input: a registered value spanning JSON syntax makes that text unparseable, and then
    # the pattern output stands, parseable or not (Prism 21ae4e934ebc).
    src = out
    pair = None
    try:
        body = out.strip()
        doc = parse(body)
        if not (ssn_on and _json_has_bare_ssn(doc)):
            return out
    except (ValueError, RecursionError):
        src = raw
        body = redact_registered_vault_values(raw.strip())
        try:
            doc = parse(body)
        except (ValueError, RecursionError):
            return out  # not JSON: no structure to preserve
        # Rebuilding from the input: each scalar is redacted WITH its key, or a value the patterns mask only
        # because of the key beside it would come back in clear text.
        pair = _json_pair_redactor(leaf, parse)
    redacted = _json_walk_redact(doc, leaf, field_mask, ssn_on, pair)
    lead = src[:len(src) - len(src.lstrip())]
    tail = src[len(src.rstrip()):]
    rebuilt = lead + _json_dumps_literals(redacted, ensure_ascii=False, **_json_layout(doc, body)) + tail
    # Backstop: one pattern pass over the rebuild. A change that parses is taken; a change that does not means
    # the rebuild left something the patterns mask, so the pattern output of the input stands (masked beats
    # parseable). On both routes the walk has masked the SSN keys' values; a label match whose gap crosses one of
    # those masks reaches into the next field (``"ssn":"*********","id":[9d]``) and is skipped (Prism 42f2bb1d2fe4,
    # 136c07439e4c). Label matches that cross no mask still run.
    again = _pattern_pass(leaf, rebuilt, skip_masked_label=True)
    if again != rebuilt:
        try:
            parse(again.strip())
            rebuilt = again
        except (ValueError, RecursionError):
            # The pass re-reads masks the rebuild already holds (``SECRET=***"`` swallows the quote and what
            # follows). That breaks the text without hiding anything new; any word of the rebuilt document that
            # the pass removes is something new, and then the pattern output of the input stands.
            if any(t not in again for t in _json_words(redacted, set())):
                return out
    if redact_registered_vault_values(rebuilt) != rebuilt:  # a registered value is back: discard the rebuild
        return out
    if rebuilt != out and _guard_unmasks(raw, out, rebuilt):
        return out
    return rebuilt


# SSN-shaped runs (nine digits not inside a longer digit run; 3-2-4 dashed) and base32 runs of 16+ characters.
_GUARD_SENSITIVE_RUN_RE = re.compile(
    r"(?<!\d)(?:\d{9}|\d{3}-\d{2}-\d{4})(?!\d)|(?<![A-Za-z2-7])[A-Za-z2-7]{16,}(?![A-Za-z2-7])")


def _guard_unmasks(raw: str, out: str, rebuilt: str) -> bool:
    """The guard's last check, true by construction: a run the pattern pass masked (in ``raw``, absent from
    ``out``) that is back in the rebuild means the rebuild is less masked, and the pattern output stands."""
    return any(d not in out and d in rebuilt for d in set(_GUARD_SENSITIVE_RUN_RE.findall(raw)))


_JSON_WORD_RE = re.compile(r"[A-Za-z0-9]{4,}")


def _json_words(value, acc: set) -> set:
    """Every run of four or more letters/digits in the document's keys, strings and numbers."""
    if isinstance(value, dict):
        for k, v in value.items():
            acc.update(_JSON_WORD_RE.findall(k))
            _json_words(v, acc)
    elif isinstance(value, list):
        for v in value:
            _json_words(v, acc)
    elif isinstance(value, str):
        acc.update(_JSON_WORD_RE.findall(value))
    elif isinstance(value, _JsonNumberLiteral):
        acc.update(_JSON_WORD_RE.findall(value.literal))
    return acc


# --- harmless shapes (t_9ab6df44) ---
# A refused text holds its card until the operator releases it by hand, so a shape that recurs on the board and is never a
# credential is a standing chore. While egress_rules judges a text, a match is spared when the WHOLE of it is one of these
# shapes; a match with anything else in it counts as before. No other caller spares anything (:data:`_JUDGING`).
# The punctuation after an unquoted value, which the rules take into it: closing marks, then one sentence mark. In a
# quoted assignment every character is the value's own, so there nothing is spared.
_CLOSERS = r"[`'\"\])}]{0,2}[,;.:]?"
_MASKED_RE = re.compile(rf"\*{{3,}}{_CLOSERS}")
# Words that say "not a real one", and the plain words seen beside them. A value is a placeholder only when EVERY word of
# it is listed and one is a marker, so a word added here must be one that no generated key could spell.
_PLACEHOLDER_MARKERS = frozenset("local test fixture example sample dummy fake synthetic placeholder".split())
_PLACEHOLDER_WORDS = _PLACEHOLDER_MARKERS | frozenset("api dev eval higher key lower only role token value".split())
_PLACEHOLDER_RE = re.compile(rf"([a-z]+(?:[-_][a-z]+)+){_CLOSERS}")
_COUNT_RE = re.compile(rf"\d{{1,3}}(?:/\d{{1,3}})?{_CLOSERS}")
_VERDICT_WORD_RE = re.compile(rf"[A-Za-z]{{1,5}}{_CLOSERS}")
_LOGIN_WORD_RE = re.compile(r"(?<![a-z])(?:user(?:name)?|log[io]n|log in|ssh|root|toor|admin|guest|passwd|password)(?![a-z])",
                            re.IGNORECASE)
_VALUE_ENDS_RE = re.compile(rf"{_CLOSERS}(?:\s|\Z)")
# What is attached to the left of the name an assignment rule matched: ``db.`` of ``db.PASS=1``, ``DB-`` of ``DB-PASS=1``.
_KEY_HEAD_RE = re.compile(r"[^\s`'\"(]*\Z")
_AUTH_SCHEME_RE = re.compile(r"(?:bearer|basic|token|digest)\s+", re.IGNORECASE)
_VENDOR_PREFIX_ONLY_RE = re.compile(r"sk-ant-[a-z]{2,6}\d{2}-")   # the public prefix with no key after it
# What reads as prose after it: no run of 12 key characters, no quoted run of any length, and no word with digits beside
# letters or capitals inside it. A key wrapped, spaced or quoted away from its prefix, in however many pieces, has one.
_KEY_RUN_RE = re.compile(r"[A-Za-z0-9_-]{12}|[`'\"][A-Za-z0-9_-]+[`'\"]")
_PROSE_WORD_RE = re.compile(r"[A-Z]?[a-z]+|[A-Z]{1,5}|\d{1,3}")
_FAKE_VENDOR_KEY_RE = re.compile(rf"sk-ant-(?:{'|'.join(sorted(_PLACEHOLDER_MARKERS))})(\d*)")


def _is_no_credential(value: str) -> bool:
    """An already-masked value or a placeholder (``local-eval-key``), unquoted."""
    m = _PLACEHOLDER_RE.fullmatch(value)
    words = re.split(r"[-_]", m.group(1)) if m else ()
    return _MASKED_RE.fullmatch(value) is not None or (
        m is not None and _PLACEHOLDER_WORDS.issuperset(words) and not _PLACEHOLDER_MARKERS.isdisjoint(words))


def _key_head(m) -> str:
    return _KEY_HEAD_RE.search(m.string, max(0, m.start(1) - 120), m.start(1)).group(0)


def _is_no_secret_assignment(m) -> bool:
    """Never under a password's key, wherever in the key the word stands: people do pick such words, and such
    punctuation, for one."""
    return (not m.group(2) and _is_no_credential(m.group(3))
            and not _PASSWORD_KEY_RE.search(_key_head(m) + m.group(1)))


def _is_pass_result(m) -> bool:
    """A test result, not a password, with no login word near it: a count of at most three digits (a PIN has four) under
    ``PASS`` or ``sim_pass`` as the whole key, the two the board writes counts under (``sim_pass=12``, ``3/3``), or
    ``PASS = slot``, the meaning of a verdict in prose: spaces around the ``=`` and a word of at most five letters."""
    name, quote, value = m.group(1), m.group(2), m.group(3)
    if quote or name not in ("PASS", "sim_pass") or _key_head(m):
        return False
    verdict = re.match(r"PASS\s+=\s", m.group(0)) is not None and _VERDICT_WORD_RE.fullmatch(value) is not None
    return ((verdict or _COUNT_RE.fullmatch(value) is not None)
            and _LOGIN_WORD_RE.search(m.string, max(0, m.start() - 120), m.end() + 120) is None)


def _is_inbox_episode(m) -> bool:
    """``inbox-ack:<12 hex>:<epoch>:<sha256>``, the agent inbox's episode id: ``<digits>:<30+ chars>`` is a bot token's
    shape, but its secret is 35 characters, never 64 hex behind this head."""
    return (not m.group(1) and len(m.group(2)) == 10 and re.fullmatch(r"[0-9a-f]{64}", m.group(3)) is not None
            and re.fullmatch(r"inbox-ack:[0-9a-f]{12}:", m.string[max(0, m.start() - 23):m.start()]) is not None)


def _is_fake_vendor_key(token: str, text: str) -> bool:
    """A placeholder with the vendor's prefix (``sk-`` + ``ant-fixture123456``), or the prefix alone and only prose after it."""
    if _VENDOR_PREFIX_ONLY_RE.fullmatch(token):
        after = [text[m.end():m.end() + 120] for m in re.finditer(re.escape(token), text)]
        return not any(_KEY_RUN_RE.search(a) for a in after) and all(
            _PROSE_WORD_RE.fullmatch(word) for a in after for word in re.findall(r"[A-Za-z0-9]+", a))
    m = _FAKE_VENDOR_KEY_RE.fullmatch(token)
    return m is not None and "1234567890".startswith(m.group(1))


def _vendor_key_sub(mask, text: str):
    """The mask of one vendor-key match in ``text``."""
    return lambda token: token if _JUDGING.get() and _is_fake_vendor_key(token, text) else mask(token)


def _auth_header_sub(m) -> str:
    if _JUDGING.get() and _is_no_credential(m.group(3)) and (not m.group(2) or _AUTH_SCHEME_RE.fullmatch(m.group(2))):
        return m.group(0)
    return m.group(1) + (m.group(2) or "") + _mask_token(m.group(3))


def _bot_token_sub(m) -> str:
    if _JUDGING.get() and _is_inbox_episode(m):
        return m.group(0)
    return f"{m.group(1) or ''}{m.group(2)}:***"


def _bearer_sub(m) -> str:
    # The rule stops at the first character outside its class: spared only when the value ends there too.
    if (_JUDGING.get() and _is_no_credential(m.group(0).split(None, 1)[1])
            and _VALUE_ENDS_RE.match(m.string, m.end())):
        return m.group(0)
    return "Bearer [redacted]"


def redact_sensitive_text(text: str, *, force: bool = False, code_file: bool = False,
                          file_read: bool = False, secret_file: bool = False,
                          redact_url_credentials: bool = False) -> str:
    """Apply all redaction patterns to a block of text.

    Safe on any string. Enabled by default (``security.redact_secrets: false``
    disables); ``force=True`` is for safety boundaries that must never return
    raw secrets regardless.

    ``redact_url_credentials=True``: also redact credential-named query params
    and ``user:pass@`` userinfo — off by default because OAuth-callback /
    magic-link / pre-signed URLs must survive ordinary tool flows unchanged.
    ``code_file=True``: skip the ENV/JSON assignment passes for known source
    code (``MAX_TOKENS=***``, ``"apiKey": "test"`` fixtures). ``file_read=True``
    (implies code_file unless ``secret_file``): prefix-matched credentials become a
    non-reusable sentinel (``«redacted:ghp_…»``) instead of a head/tail mask an agent
    could write back into config.yaml as a dead credential.
    Every regex sits behind a cheap substring gate that its pattern requires,
    so the gates are never false-negative.

    Set code_file=True to also skip the Python-repr mapping pass (``{'API_KEY': '…'}``
    fixtures in source); pytest/exception diagnostic lines get a narrow pass in
    redact_terminal_output instead.

    Set file_read=True for file *content* returned to the agent (read_file / search_files / cat). The old
    mask looked like a real-but-truncated key, so an agent reading it from config.yaml and writing it back
    silently corrupted the stored credential into a dead 13-char value → 401 (issue #35519). The sentinel is
    syntactically invalid as a token, so it can't be mistaken for a usable key or written back as one.

    Set ``secret_file=True`` when the caller has already classified the SOURCE as secret-bearing
    (``_is_secret_file_arg``: command reads on the terminal side, resolved tool paths on the
    file side). It re-enables the ENV/JSON/YAML assignment passes that ``file_read`` would
    otherwise skip, so an opaque prefix-less credential assigned to a credential-shaped key is
    masked instead of passed through in cleartext (issue #110567). With ``file_read=True`` those
    assignments are masked with the non-reusable sentinel, so the #35519 write-back hazard stays
    closed. ``secret_file`` is authoritative: it wins over ``code_file``, so a caller cannot be
    fail-open by setting both. Files that are not secret-bearing (any source file, a project's own
    ``config.yaml``) keep the code_file behaviour: ``MAX_TOKENS: 100`` and ``"apiKey": "test"``
    fixtures are untouched.
    """
    if text is None:
        return None
    text = text if isinstance(text, str) else str(text)
    if not text:
        return text
    raw = text
    # Vault secrets are a hard model-egress boundary: scrubbed regardless of the redact_secrets preference.
    text = redact_registered_vault_values(text)
    if not (force or _redact_enabled()):
        return text
    # ``secret_file`` is authoritative: a caller that classified the source as secret-bearing must not
    # be silently fail-open because another flag (code_file, or file_read implying it) was also set.
    code_file = (code_file or file_read) and not secret_file

    # Control/zero-width chars can split a token body so _PREFIX_RE alone misses it.
    if _has_known_prefix_substring(text):
        _prefix_sub = _vendor_key_sub(_mask_token_nonreusable if file_read else _mask_token, text)
        if "..." in text or "…" in text:  # runs first: on the raw text, never on our own masks
            text = _elided_token_re(_PREFIX_SUBSTRINGS).sub(_mask_elided, text)
        # Control/zero-width chars (\\n, \\r, ESC, U+200B, …) split a token body so _PREFIX_RE cannot match
        # across them — a secret smuggled as ``sk-abc\\x1bdef…`` leaks verbatim (issue #77484). Mask such
        # runs by first matching on a control-stripped copy, then re-masking the corresponding span in the
        # original (the stripped copy and the original are aligned 1:1 for non-control chars).
        text = _mask_control_split_tokens(text, _prefix_sub)
        text = _PREFIX_RE.sub(lambda m: _prefix_sub(m.group(1)), text)

    if "." in text:
        _zhipu_sub = _mask_token_nonreusable if file_read else _mask_token
        text = _ZHIPU_API_KEY_RE.sub(lambda m: _zhipu_sub(m.group(1)), text)

    # Before the assignment pass: it would split a grouped seed (`SECRET=JBSW Y3DP ...`) and leave the tail.
    # File content stays byte-identical to the disk (an edit built from it would write the mask back).
    if not file_read:
        text = _redact_ssn_and_otp_seeds(text)

    if not code_file:
        text = _redact_assignments(text, mask_nonreusable=file_read)

    if "uthorization" in text or "UTHORIZATION" in text:  # cheapest gate over every casing
        text = _AUTH_HEADER_RE.sub(_auth_header_sub, text)

    if ":" in text:
        text = _SECRET_HEADER_RE.sub(lambda m: m.group(1) + _mask_token(m.group(2)), text)
        text = _TELEGRAM_RE.sub(_bot_token_sub, text)

    if "BEGIN" in text and "-----" in text:
        text = _PRIVATE_KEY_RE.sub("[REDACTED PRIVATE KEY]", text)

    # Database connection string passwords. With code_file=True, a password group that is a pure ``{...}``
    # brace expression is an f-string template reference (e.g. f"postgresql://{user}:{pass}@{host}"), not a
    # literal credential — preserve it. Literal passwords are still redacted. The regex forbids whitespace
    # in the password group, so a single-line template's group(2) is exactly the brace expression. See issue
    # #33801.
    if "://" in text:
        text = _redact_url_credentials(text, code_file)

    if "eyJ" in text:
        text = _JWT_RE.sub(lambda m: _mask_token(m.group(0)), text)

    if redact_url_credentials:  # opt-in; known credential shapes in URLs are caught above
        # NOTE: Web-URL redaction (query params + userinfo + HTTP access-log request targets) is
        # intentionally OFF. Many legitimate workflows pass opaque tokens through query strings — magic-link
        # checkouts, OAuth callbacks the agent is meant to follow, pre-signed share URLs — and
        # blanket-redacting param values by name breaks those skills mid-flow. DB connection-string
        # passwords are still caught by _DB_CONNSTR_RE. The ONE userinfo case still redacted is the
        # colon-less bare-token form ``scheme://TOKEN@host`` (#6396, handled by _URL_BARE_TOKEN_RE in the
        # ``://`` block above): a bare credential in userinfo is never a round-trip workflow token (those
        # live in the query string), so masking it can't break a skill. The ``user:pass@`` form is left to
        # pass through per #34029.
        text = _redact_strict_url_credentials(text)

    if "&" in text and "=" in text:
        text = _redact_form_body(text)

    if "+" in text and not _JUDGING.get():   # a phone number is private, not a credential: no reason to refuse a text
        text = _SIGNAL_PHONE_RE.sub(_redact_phone, text)

    if file_read:  # file content keeps its bytes; a re-serialised document would be written back by an edit
        return text
    kwargs = {"force": force, "code_file": code_file, "secret_file": secret_file,
              "redact_url_credentials": redact_url_credentials}
    return _json_structural_guard(
        raw, text, lambda s: redact_sensitive_text(s, **kwargs), None if code_file else _json_key_field_mask)


# Commands whose stdout is an env-var dump: terminal redaction runs the
# ENV-assignment pass (code_file=False) for these so opaque tokens with no vendor
# prefix are masked; everything else uses code_file=True (``MAX_TOKENS=100``).
# Commands whose stdout is an environment-variable dump (KEY=value lines), NOT source code.
# ``MY_SERVICE_TOKEN=abc123randomstring``) are still masked. For all other commands, code_file=True is used
# to avoid mangling legitimate source/config dumps (``MAX_TOKENS=100``, ``"apiKey": "x"`` fixtures,
# ``postgresql://{user}`` f-string templates). See issue #43025.
_ENV_DUMP_COMMANDS = frozenset({"env", "printenv", "set", "export", "declare"})

# Commands that read file contents to stdout, plus the filter readers (``grep``/``awk``/``sed``)
# the model reaches for on config files. A secret-bearing target (``.env`` per AGENTS.md,
# a shell rc/profile, Hermes' own ``config.yaml`` where ``hermes mcp add --env`` writes
# tokens) is a credential dump, so the ENV/YAML assignment pass must run. Arbitrary
# ``config.yaml`` / source files stay on the code_file path (``MAX_TOKENS: 100``).
_FILE_READ_COMMANDS = frozenset({
    "cat", "head", "tail", "type", "bat", "less", "more", "nl",
    "zcat", "tac", "view", "batcat", "grep", "awk", "sed",
})
_SHELL_RC_BASENAMES = frozenset({
    ".bashrc", ".bash_profile", ".bash_login", ".profile",
    ".zshrc", ".zprofile", ".zlogin", ".zshenv",
})
# Filter readers take a PATTERN/program as their first positional; only the operands after
# it are files, so ``grep .bashrc app.py`` must not gate on the pattern.
_PATTERN_FIRST_COMMANDS = frozenset({"grep", "awk", "sed"})
_HERMES_HOME_PREFIXES = ("$HERMES_HOME/", "${HERMES_HOME}/")
# ``$HOME/.hermes/config.yaml`` keeps the ``.hermes`` segment, so stripping the prefix is
# enough to gate it; ``~/`` already survives the ``$``-bearing-path bail-out.
_HOME_PREFIXES = ("$HOME/", "${HOME}/")


def _command_segments(command: str) -> list[str]:
    """Pipeline/sequence segments, split only on unquoted ``| ; &`` so an
    ``awk '{print $1; print $2}'`` program or ``grep 'foo|bar'`` pattern stays one
    segment. Backslash is not an escape (Windows ``C:\\Users\\...``)."""
    segments: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    for ch in command:
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in "'\"":
            quote = ch
            buf.append(ch)
            continue
        if ch in "|;&":
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf = []
            continue
        buf.append(ch)
    seg = "".join(buf).strip()
    if seg:
        segments.append(seg)
    return segments


def _is_under_hermes_home(path: str) -> bool:
    """True when an absolute ``config.yaml`` path sits under the active Hermes home or root.

    The default home's basename is an installation detail — ``.hermes`` on POSIX, ``hermes``
    under ``AppData/Local`` on Windows — and a resolved path never spells ``$HERMES_HOME``,
    so the literal-segment test in ``_is_secret_file_arg`` cannot see a native Windows path.
    Compare against the resolved homes instead. Only reached for a ``config.yaml`` basename,
    so the resolve cost stays off the per-token command scan.
    """
    from agent.file_safety import _hermes_dirs

    try:
        target = os.path.normcase(os.path.realpath(os.path.expanduser(path)))
    except (OSError, ValueError):
        return False
    for home in _hermes_dirs():
        try:
            base = os.path.normcase(os.path.realpath(str(home)))
        except (OSError, ValueError):
            continue
        if target == base or target.startswith(base + os.sep):
            return True
    return False


def _is_secret_file_arg(arg: str) -> bool:
    """``.env``-style or shell rc basename anywhere; ``config.yaml`` only under a
    ``.hermes`` directory, ``$HERMES_HOME``, or the resolved Hermes home (never arbitrary
    YAML). The resolved-home arm is what covers native Windows, where the home directory
    is ``%LOCALAPPDATA%\\hermes`` and carries no ``.hermes`` segment."""
    path = arg.strip("\"'").replace("\\", "/")
    hermes_home = False
    for prefix in _HERMES_HOME_PREFIXES:
        if path.startswith(prefix):
            path = path[len(prefix):]
            hermes_home = True
            break
    for prefix in _HOME_PREFIXES:
        if path.startswith(prefix):
            path = path[len(prefix):]
            break
    if "$" in path:
        return False
    parts = [part.lower() for part in path.split("/") if part]
    if not parts:
        return False
    if parts[-1] in _ENV_FILE_BASENAMES or parts[-1] in _SHELL_RC_BASENAMES:
        return True
    # ``config.yaml`` plus the ``config.yaml.good.<stamp>`` / ``.corrupt.<stamp>`` copies Hermes
    # writes under ``backups/config/`` — same contents, same secrets.
    if parts[-1] != "config.yaml" and not parts[-1].startswith(("config.yaml.good.", "config.yaml.corrupt.")):
        return False
    return hermes_home or ".hermes" in parts[:-1] or _is_under_hermes_home(path)


def _command_reads_secret_file(command: str | None) -> bool:
    """True if ``command`` reads a secret-bearing file (see ``_is_secret_file_arg``) to
    stdout. Defense-in-depth, not a boundary: indirect reads (``sudo cat .env``, ``$(cat
    .env)``, unresolved variable paths) are not detected, matching ``is_env_dump_command``."""
    if not command or not isinstance(command, str):
        return False
    for seg in _command_segments(command):
        tokens = seg.split()  # not shlex: it mangles Windows paths (``C:\Users\...\.env``)
        if not tokens:
            continue
        reader = tokens[0].rsplit("/", 1)[-1].lower()
        if reader not in _FILE_READ_COMMANDS:
            continue
        positional = [arg for arg in tokens[1:] if not arg.startswith("-")]
        if reader in _PATTERN_FIRST_COMMANDS:
            positional = positional[1:]
        if any(_is_secret_file_arg(arg) for arg in positional):
            return True
    return False


def is_env_dump_command(command: str | None) -> bool:
    """True if any pipeline/sequence segment starts with an _ENV_DUMP_COMMANDS
    token. Conservative: unrecognized → False (callers fall back to code_file=True)."""
    if not command or not isinstance(command, str):
        return False
    for seg in _command_segments(command):
        try:
            tokens = shlex.split(seg)
        except ValueError:
            tokens = seg.split()
        if tokens and tokens[0] in _ENV_DUMP_COMMANDS:
            return True
    return False


REDACTION_UNAVAILABLE = "[redaction-unavailable]"
# The opaque branch needs a 20-char floor (the floor the gateway/A2A sweeps always had): without it the
# English word "bearer" turns "the bearer of bad news" into "Bearer [redacted] bad news" on every chat
# reply. The bracket branch folds an already-masked residue ("Bearer [redacted-jwt]") to one marker.
_BEARER_RESIDUE_RE = re.compile(r"\bBearer\s+(?:\[[^\]]+\]|[A-Za-z0-9._~+/-]{20,}=*)", re.IGNORECASE)


def redact_for_egress(text: str) -> str:
    """The one scrub for text leaving the process for a remote reader (chat platforms, A2A peers,
    telemetry). ``redact_sensitive_text(force=True)`` — the only secret-pattern list — plus a bearer
    sweep, because a ``Bearer <opaque>`` value with no vendor prefix carries no shape the prefix
    matcher can key on. Fails CLOSED: if the redactor raises, the raw text is never returned."""
    text = str(text or "")
    try:
        text = redact_sensitive_text(text, force=True)
    except Exception:
        return REDACTION_UNAVAILABLE
    if "earer" in text:
        text = _BEARER_RESIDUE_RE.sub(_bearer_sub, text)
    return text


_HELD_STORES = contextvars.ContextVar("redact_held_stores", default=None)


@contextlib.contextmanager
def one_store_reading():
    """Inside the block :func:`known_secret_classes` judges every text on ONE reading of the secret stores, taken at the
    first text (unreadable then: every text of the block is refused). For one short batch: what enters a store meanwhile
    counts from the next block on. No answer about a text is kept."""
    held = _HELD_STORES.set([])
    try:
        yield
    finally:
        _HELD_STORES.reset(held)


def known_secret_classes(text: str):
    """The classes of the known secret values in ``text`` (names only), () when it holds none, None when the stores
    cannot be read. Every process of this host answers alike (``secret_served.known_needles``), plus ``registered``
    for a credential registered in this one. A pattern match, or a value merely served to a session, is not one."""
    held = _HELD_STORES.get()
    held = [] if held is None else held
    if not held:
        held.append(known_needles())
    store = held[0]
    if store is None:
        return None
    (rx, classes), own, found = store, _registered_values(min_fill=8), set()

    def look(t: str) -> str:
        found.update(classes[m.group(0)] for m in (rx.finditer(t) if rx else ()))
        if any(v in t for v in own):
            found.add("registered")
        return t

    try:
        _exact_json_guard(text, look)   # shows ``look`` the text and, when it is JSON with escapes, its decoded strings
    except Exception:
        return None
    return tuple(sorted(found))


def _drop_vendor_keys(text: str) -> str:
    mask = _vendor_key_sub(_mask_token, text)
    text = _mask_control_split_tokens(_elided_token_re(_PREFIX_SUBSTRINGS).sub(_mask_elided, text), mask)
    return _ZHIPU_API_KEY_RE.sub("", _PREFIX_RE.sub(lambda m: mask(m.group(1)), text))


# The pattern passes of :func:`redact_for_egress` by name, each run on the raw text on its own. Names say the kind of
# rule, never a part of the match (a vendor prefix is one).
_EGRESS_RULES = (
    ("vendor_key", _drop_vendor_keys),
    ("ssn_or_otp_seed", _redact_ssn_and_otp_seeds),
    ("assignment", _redact_assignments),
    ("auth_header", lambda t: _SECRET_HEADER_RE.sub("", _AUTH_HEADER_RE.sub(_auth_header_sub, t))),
    ("bot_token", lambda t: _TELEGRAM_RE.sub(_bot_token_sub, t)),
    ("private_key", lambda t: _PRIVATE_KEY_RE.sub("", t)),
    ("url_credential", lambda t: _redact_url_credentials(t, False)),
    ("jwt", lambda t: _JWT_RE.sub("", t)),
    ("form_body", _redact_form_body),
    ("bearer", lambda t: _BEARER_RESIDUE_RE.sub(_bearer_sub, t)),
)


REDACTOR_FAILED = ("redactor_failed",)


def egress_rules(text: str) -> tuple:
    """Which pattern rules make :func:`redact_for_egress` change ``text``, with the exact-value masks off and the
    harmless shapes and phone numbers spared: () when none does, whatever this process knows or was served. ``other``:
    only the passes together do (the JSON structure pass). :data:`REDACTOR_FAILED`: that cannot be told."""
    judging = _JUDGING.set(True)
    try:
        out = redact_for_egress(text)
        if out == text:
            return ()
        if out == REDACTION_UNAVAILABLE:
            return REDACTOR_FAILED
        return tuple(name for name, rule in _EGRESS_RULES if rule(text) != text) or ("other",)
    except Exception:
        return REDACTOR_FAILED
    finally:
        _JUDGING.reset(judging)


_TRACKER_FIELD_HINT_RE = re.compile(r"passkey|torrent_pass|cookie|mam_?id|cf_clearance|\"pass\"", re.IGNORECASE)
_TRACKER_FIELD_RE = re.compile(
    r'("(?:passkey|torrent_pass|cookies?|mam_?id|cf_clearance|pass)")(\s*:\s*)"((?:\\.|[^"\\\n])+)"', re.IGNORECASE)
_TRACKER_FIELD_KEY_RE = re.compile(r"passkey|torrent_pass|cookies?|mam_?id|cf_clearance|pass", re.IGNORECASE)


def _tracker_field_sub(m: re.Match) -> str:
    value = m.group(3)
    if not _looks_like_opaque_credential(value) or value == "***" or value.startswith("«redacted"):
        return m.group(0)
    return f'{m.group(1)}{m.group(2)}"***"'


# libpq conninfo ``password=`` (t_7a36b3f0): ``cat $PGDATA/postgresql.auto.conf`` prints
# ``primary_conninfo = 'user=r password=X host=h ...'``; the line-start / ENV passes skip a
# mid-line lowercase ``password=``, so the replication password printed verbatim. Masked only on a
# line that also carries another conninfo keyword, so prose ``password=foo`` is left alone. Value
# forms: bare, libpq-quoted ('x'), and that quoting inside a SQL literal (''x'' or \'x\').
_CONNINFO_HINT_RE = re.compile(r"(?<![A-Za-z0-9_])(?:host|hostaddr|user|dbname|port)\s*=\s*\S", re.IGNORECASE)
_CONNINFO_PW_RE = re.compile(
    r"(?<![A-Za-z0-9_])(password\s*=\s*)"
    # escapes are consumed before the closing quote is tested: a libpq \' inside the SQL-doubled
    # form reads \'' (or \\'' with the backslash doubled), and a bare value may hold "\ ". In the
    # backslash-SQL form a libpq escape is \\ + one SQL char (\\\' is a quote), and the value ends
    # at the first other \' even when the next key follows with no space (Prism d4c034283b10).
    # A quoted form counts only when its close is followed by a value boundary (space, quote, end,
    # or the next key=); otherwise the bare form, then the whole token, is masked (Prism 33d2d39f)
    r"((?:''(?:\\(?:'')?|''''|[^'\\])*''|\\'(?:\\\\(?:\\.|''|[^\\'])|\\[^'\\]|[^'\\])*\\'"
    r"|'(?:[^'\\]|\\.)*')(?=[\s']|$|[A-Za-z_]\w*\s*=)|(?:\\.|[^\s'\\])+|\S+)",
    re.IGNORECASE,
)


def _redact_conninfo_passwords(text: str) -> str:
    return "\n".join(
        _CONNINFO_PW_RE.sub(lambda m: m.group(1) + "***", line)
        if "password" in line.lower() and _CONNINFO_HINT_RE.search(line) else line
        for line in text.split("\n")
    )


def redact_terminal_output(output: str, command: str | None = None, *, force: bool = False) -> str:
    """Single redaction policy for ALL terminal-output surfaces: the ENV/YAML-assignment
    pass runs only when ``command`` is an env dump or reads a secret-bearing file (``.env``,
    shell rc, Hermes ``config.yaml``); otherwise code_file=True avoids false positives on
    source/config dumps."""
    if not output:
        return output
    code_file = not (is_env_dump_command(command) or _command_reads_secret_file(command))
    redacted = redact_sensitive_text(output, force=force, code_file=code_file)
    # Source-preserving output skips the JSON assignment pass, but a DB/API dump (``sqlite3 ...
    # select * from IndexerStatus``) prints tracker session JSON verbatim (t_95b396e6). Mask those
    # few field names here, opaque values only, so a source file's ``"pass": "yes"`` survives.
    if code_file and (force or _redact_enabled()) and '"' in redacted and _TRACKER_FIELD_HINT_RE.search(redacted):
        redacted = _TRACKER_FIELD_RE.sub(_tracker_field_sub, redacted)
    # Source-preserving output still gets the Python-repr pass on high-confidence
    # diagnostic lines (pytest ``E   `` introspection, final exception lines): that is
    # where {'BRAVE_API_KEY': '…'} leaks, not in source dumps.
    if code_file and (force or _redact_enabled()) and ":" in redacted and "'" in redacted:
        redacted = _redact_python_diagnostic_repr_fields(redacted)
    if (force or _redact_enabled()) and "password" in redacted.lower():
        redacted = _redact_conninfo_passwords(redacted)
    if not (force or _redact_enabled()):
        return redacted
    return _json_structural_guard(
        output, redacted, lambda s: redact_terminal_output(s, command, force=force),
        _tracker_field_mask if code_file else _json_key_field_mask)


# Request-signing material: Claude Code billing-header integrity values
# (``cch=``, ``cc_prompt_id=``, the ``cc_version`` fingerprint suffix) and
# ``*signature`` / ``*hmac`` values. Not credentials, so
# ``redact_sensitive_text`` leaves them alone and live tool output keeps them
# (relay/debug work needs the real values). At the compaction boundary they
# only cost: a summarizer chunk dense with signing headers trips model
# safeguards (``[cyber]``, t_c2107577) and summaries persist them.
#
# Left boundary: not preceded by a word char OR preceded by a JSON escape
# (``\n``/``\t``/...), whose letter is alphanumeric and would otherwise block
# the match in serialized bodies (serialized-payload-leak-classes §1).
_SIGNING_LEFT = r"(?:(?<![A-Za-z0-9_])|(?<=\\[ntrbf]))"
_SIGNING_PATTERNS: tuple[tuple[re.Pattern, str], ...] = (
    (
        re.compile(_SIGNING_LEFT + r"(cch=)(?:0x)?[0-9a-fA-F]{4,16}(?![0-9A-Za-z])"),
        r"\1***",
    ),
    (
        re.compile(_SIGNING_LEFT + r"(cc_prompt_id=)[0-9a-fA-F][0-9a-fA-F-]{5,}(?![0-9A-Za-z])"),
        r"\1***",
    ),
    (
        re.compile(_SIGNING_LEFT + r"(cc_version=\d+\.\d+\.\d+)\.[0-9a-fA-F]{3}(?![0-9A-Za-z])"),
        r"\1.***",
    ),
    (
        # key (``signature``, ``x-apx-signature``, ``thinking signature``,
        # ``hmac``), optional (escaped) quote, ``:``/``=``, optional (escaped)
        # quote, then an opaque value: pure hex (>=8), or a base64-ish blob
        # (>=32, no ``_``, upper and lower, and either ``+``/``/`` or 3+
        # separate digit runs). Code identifiers and algorithm names
        # (``protocol_v2``, ``HmacSHA256``, ``RequestSignatureV2Payload``,
        # ``inspect.signature``) have at most a digit run or two and are kept.
        re.compile(
            # Anchored at the start of a word run: an unanchored ``[...]*``
            # prefix re-scans every suffix of a long base64 run (O(n^2)).
            r"(?<![A-Za-z0-9_-])(?i:([A-Za-z0-9_-]*(?:signature|hmac)(?:\\?[\"'])?\s*[:=]\s*(?:\\?[\"'])?))"
            r"(?:[0-9a-fA-F]{8,}"
            r"|(?=[0-9+/=a-z-]*[A-Z])(?=[0-9+/=A-Z-]*[a-z])"
            r"(?=[A-Za-z0-9=-]*[+/]|(?:[A-Za-z+/=-]*[0-9]+(?![0-9])){3})[A-Za-z0-9+/=-]{32,})"
            r"(?![A-Za-z0-9+/=_(.-])"
        ),
        r"\1***",
    ),
)


# Every pattern above needs one of these (case-insensitive) substrings.
_SIGNING_NEEDLES = ("cch=", "cc_prompt_id=", "cc_version=", "signature", "hmac")


def redact_signing_material(text: str) -> str:
    """Mask request-signing / integrity VALUES, keeping the key and narrative.

    Scoped to summarizer input and persisted summaries (the compaction
    boundary), not live tool output. Plain digests (``sha256:...``, git SHAs)
    are deliberately kept: they are identifiers a summary must carry.
    """
    if not text or not isinstance(text, str):
        return text
    lowered = text.lower()
    if not any(needle in lowered for needle in _SIGNING_NEEDLES):
        return text
    for pattern, replacement in _SIGNING_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


# Substrings used to gate ``_PREFIX_RE`` execution. If none of these appear in
# the input string, the prefix regex cannot match anything, so we skip it.
# False positives are fine (they just run the regex, which then matches
# nothing) — the bound is "no false negatives" and that holds because every
# pattern in ``_PREFIX_PATTERNS`` has at least one of these as a literal
# substring of its leading characters.
#
# Derived automatically from ``_PREFIX_PATTERNS`` at module load time so a
# future PR that adds a new prefix to the regex list can't silently break
# the screen.
# --- Prefix pre-screen: derived from _PREFIX_PATTERNS so a new prefix can't
# silently break the gate (every match contains its pattern's literal prefix).

def _extract_literal_prefix(pattern: str) -> str:
    """Leading literal chars of a regex (up to the first metacharacter)."""
    meta = "[(\\.?*+|{^$"
    for i, ch in enumerate(pattern):
        if ch in meta:
            return pattern[:i]
    return pattern


def _skip_char_class(pattern: str, i: int) -> int:
    """Given ``pattern[i] == "["``, return the index just past the closing ``]``."""
    i += 2 if pattern[i + 1:i + 2] == "]" else 1  # a leading "]" is literal
    while i < len(pattern) and pattern[i] != "]":
        i += 2 if pattern[i] == "\\" else 1
    return i


def _unbounded_quantifier_follows(pattern: str, j: int) -> bool:
    """True if an open-ended quantifier (``*``, ``+``, ``{m,}``) starts at ``pattern[j]``."""
    if j >= len(pattern):
        return False
    if pattern[j] in "*+":
        return True
    if pattern[j] == "{":
        k = pattern.find("}", j)
        body = pattern[j + 1:k] if k != -1 else ""
        return body[:-1].isdigit() and body.endswith(",")  # {m,} is open-ended; {m} / {m,n} bounded
    return False


def _pattern_structure(pattern: str) -> tuple[bool, bool]:
    """One scan → ``(has_top_level_alternation, has_nested_unbounded_repeat)``.

    Top-level ``|`` defeats the literal-prefix guarantee (in ``ab|.*`` the prefix
    binds only the first branch; ``ab(?:x|y)`` is fine). An unbounded quantifier
    on a group containing one (``(a+)+``, ``(a{2,})+``) is the canonical ReDoS
    shape. Structural only; overlapping branches (``(a|aa)+``) are not detected.
    """
    top_level_alt = nested = False
    contains_unbounded = [False]  # per open group: does it contain an unbounded repeat?
    i = 0
    while i < len(pattern):
        ch = pattern[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "[":
            i = _skip_char_class(pattern, i)
        elif ch == "(":
            contains_unbounded.append(False)
        elif ch == ")":
            inner = contains_unbounded.pop() if len(contains_unbounded) > 1 else False
            if inner and _unbounded_quantifier_follows(pattern, i + 1):
                nested = True
            contains_unbounded[-1] = contains_unbounded[-1] or inner
        elif ch == "|" and len(contains_unbounded) == 1:
            top_level_alt = True
        elif _unbounded_quantifier_follows(pattern, i):
            contains_unbounded[-1] = True
            if ch == "{":
                i = pattern.find("}", i)  # skip the {m,} body
        i += 1
    return top_level_alt, nested


def _has_top_level_alternation(pattern: str) -> bool:
    return _pattern_structure(pattern)[0]


def _has_nested_unbounded_repeat(pattern: str) -> bool:
    return _pattern_structure(pattern)[1]


_PREFIX_SUBSTRINGS = tuple(_extract_literal_prefix(p) for p in _PREFIX_PATTERNS)


def _has_known_prefix_substring(text: str) -> bool:
    """Cheap pre-check before the expensive ``_PREFIX_RE``."""
    return any(p in text for p in _PREFIX_SUBSTRINGS)


# --- Plugin-registered redaction patterns -----------------------------------
# ADDITIVE-ONLY: a plugin can extend what gets masked but cannot weaken a
# built-in, so it can only over-redact. Keyed by registration source so plugin
# unload has a clean seam to drop ONE plugin's patterns.
# There is deliberately no public removal API — additive-only stands; unload is a host-owned lifecycle
# concern. See #64229.
_PLUGIN_PREFIX_PATTERNS: dict = {}
_registry_lock = threading.Lock()


def _plugin_patterns() -> list:
    """All plugin-registered patterns in registration order."""
    return [p for patterns in _PLUGIN_PREFIX_PATTERNS.values() for p in patterns]


def _rebuild_prefix_matcher() -> None:
    """Recompile the prefix alternation and pre-screen substrings; callers read the
    module globals at call time, so the swap propagates immediately."""
    global _PREFIX_RE, _PREFIX_SUBSTRINGS
    combined = _PREFIX_PATTERNS + _plugin_patterns()
    _PREFIX_RE = _compile_prefix_matcher(combined)
    _PREFIX_SUBSTRINGS = tuple(_extract_literal_prefix(p) for p in combined)


# Structural validators for register_redaction_patterns, in check order:
# (predicate -> reject when True, warning message with (source, pattern) args).
_PATTERN_REJECT_RULES = (
    (_has_top_level_alternation,
     "%s: skipping redaction pattern %r — top-level alternation escapes the literal-prefix "
     "guarantee (in 'ab|.*' the prefix binds only the first branch); wrap alternation in "
     "a group after the prefix, e.g. 'ab(?:x|y)'"),
    (_has_nested_unbounded_repeat,
     "%s: skipping redaction pattern %r — nested unbounded quantifiers (e.g. '(a+)+') can "
     "backtrack catastrophically, and registered patterns run on every log line and tool output"),
    (lambda pattern: len(_extract_literal_prefix(pattern)) < 2,
     "%s: skipping redaction pattern %r — must start with at least 2 literal characters "
     "(needed for the pre-screen substring gate)"),
)


def register_redaction_patterns(patterns, source: str = "plugin") -> int:
    """Additively register credential-token regexes; returns the count accepted.

    Invalid entries (non-compiling, top-level alternation, nested unbounded
    quantifiers, < 2 literal prefix chars) and duplicates are warned/skipped,
    never raised — a broken plugin must not break startup.
    """
    accepted = []
    for pattern in patterns or []:
        if not isinstance(pattern, str) or not pattern.strip():
            logger.warning("%s: skipping empty/non-string redaction pattern", source)
            continue
        pattern = pattern.strip()
        try:
            re.compile(pattern)
        except re.error as exc:
            logger.warning("%s: skipping invalid redaction pattern %r (%s)", source, pattern, exc)
            continue
        rejected = next((message for reject, message in _PATTERN_REJECT_RULES if reject(pattern)), None)
        if rejected:
            logger.warning(rejected, source, pattern)
            continue
        if pattern in _PREFIX_PATTERNS or pattern in _plugin_patterns() or pattern in accepted:
            logger.debug("%s: redaction pattern %r already registered", source, pattern)
            continue
        accepted.append(pattern)

    if accepted:
        with _registry_lock:
            _PLUGIN_PREFIX_PATTERNS.setdefault(source, []).extend(accepted)
            _rebuild_prefix_matcher()
        logger.info("%s: registered %d redaction pattern(s)", source, len(accepted))
    return len(accepted)


def _reset_plugin_redaction_patterns() -> None:
    """Drop all plugin-registered patterns (tests/teardown only)."""
    with _registry_lock:
        _PLUGIN_PREFIX_PATTERNS.clear()
        _rebuild_prefix_matcher()


class RedactingFormatter(logging.Formatter):
    """Log formatter that redacts secrets from all log messages."""

    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        # t_6561e4ed: the listener thread has no session context; the record factory stamped the ids.
        ids = getattr(record, "hermes_session_ids", None)
        if ids:
            text = redact_served_in_log(text, ids, getattr(record, "hermes_home", "") or "")
        return redact_sensitive_text(text)
