"""Exact-value redaction of secrets that transited a server-side vault fill (browser_vault).

Re-exported by ``agent.redact``. The fork adds long-lived configured credentials, the values served
this session and the never-print op-cache values (``agent.secret_served``), and keeps JSON valid.
"""

from __future__ import annotations

import contextvars
import json
import re
import threading

from agent.secret_served import (  # t_14d686fc, t_68a28e58: loaded once, never mid-turn
    redact_served_values, redact_vault_values, served_max_len, vault_max_len)

# ---------------------------------------------------------------------------
# Vault-value redaction registry (profile-scoped, bounded)
# ---------------------------------------------------------------------------
# Exact secret values that transited a server-side vault fill (browser_vault). Generic
# credential-shaped regexes cannot catch an arbitrary user password, so the fill path registers
# the exact bytes and every browser_* tool result (including browser_cdp Runtime.evaluate
# passthrough) is scrubbed against them before it can reach the model. Memory only: never
# persisted or logged. Keyed by profile home so a multiplex gateway never scrubs profile B's
# output with profile A's passwords (which would also confirm to B that the bytes exist), and
# bounded per profile: a fill-heavy session evicts its oldest entries rather than growing forever.
_VAULT_REDACTION_MAX_PER_PROFILE = 64
REDACTED_VAULT_VALUE = "«redacted-vault-secret»"
_VAULT_REDACTION_VALUES: dict = {}  # profile home → ordered {value: None}
_VAULT_REDACTION_LOCK = threading.Lock()


def vault_scope() -> str:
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
        _vault_bucket_add_locked(vault_scope(), _redaction_forms(value))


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
        _VAULT_REDACTION_VALUES.pop(vault_scope(), None)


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
        scope = vault_scope()
        slots = _CREDENTIAL_REDACTION_VALUES.setdefault(scope, {})
        displaced = slots.get(name)
        slots[name] = value
        if displaced and displaced != value:
            _vault_bucket_add_locked(scope, _redaction_forms(displaced))


# Set only by agent.redact.egress_rules, which decides and never masks: the exact-value masks are off (t_a8b33652) and a
# match of a harmless shape is spared (t_9ab6df44, "harmless shapes" in agent.redact). Everywhere else every match is masked.
_JUDGING = contextvars.ContextVar("redact_judging", default=False)


def vault_values(scope: str, min_fill: int = 0) -> tuple[str, ...]:
    """The vault values and configured credentials registered for the profile home *scope*, longest
    first (a substring never shadows its superstring); ``min_fill``: leave out shorter vault fills (a CVC)."""
    with _VAULT_REDACTION_LOCK:
        values = {v for v in (_VAULT_REDACTION_VALUES.get(scope) or ()) if len(v) >= min_fill}
        for current in (_CREDENTIAL_REDACTION_VALUES.get(scope) or {}).values():
            values.update(_redaction_forms(current))
    return tuple(sorted(values, key=len, reverse=True))


def redact_registered_vault_values(text: str) -> str:
    """Exact-substring scrub of every vault secret / configured credential registered for the current profile,
    every value served this session, and every never-print op-cache value (t_68a28e58). Valid JSON in stays
    valid JSON out, and a value written with JSON escapes is still found (``_exact_json_guard``)."""
    if not isinstance(text, str) or not text or _JUDGING.get():
        return text
    return _exact_json_guard(text)


def _exact_masker():
    """The exact-value passes as one function, with the registered values read once (a JSON walk calls it
    per string)."""
    values = vault_values(vault_scope())

    def mask(text: str) -> str:
        for value in values:
            if value in text:
                text = text.replace(value, REDACTED_VAULT_VALUE)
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
    # Lazy: agent.redact imports this module.
    from agent.redact import (
        _JSON_GUARD_MAX_BYTES, _json_dumps_literals, _json_dup_keys_hook, _json_layout, _JsonNumberLiteral)

    exact = exact or _exact_masker()
    out = exact(text)
    body = text.strip()
    if body[:1] not in ("{", "[") or len(body) > _JSON_GUARD_MAX_BYTES:
        return out
    escaped = "\\" in body
    if out == text and not escaped:
        return out
    parse = lambda t: json.loads(t, object_pairs_hook=_json_dup_keys_hook,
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
    longest = vault_values(vault_scope())[:1]
    return max(len(longest[0]) if longest else 0, served_max_len(), vault_max_len())
