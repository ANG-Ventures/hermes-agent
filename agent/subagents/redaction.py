"""Delegation-owned output projections, using the existing text redactor.

Child output is scrubbed before it is shortened or handed to another consumer.
Parent-authored instructions and delivery coordinates retain their exact values.
Live streamed text needs its own buffering policy and does not pass through here.

Policy (``force``): copies that leave the process or persist (spill files, the
async_delegations rows and their replay/recovery, worker IPC, memory providers,
lifecycle hooks) are always scrubbed (``force=True``, the default). The parent
model's own in-process copy and live progress honour ``security.redact_secrets:
false`` (``force=False``), the same as any other tool result the parent reads.
Registered vault values are scrubbed in both modes.

A unit's error is stored through ``stored_error``, whatever wrote its text: the URLs in it keep only
scheme, host and path.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Callable

import agent.redact as _redact
from agent.redact import (
    REDACTION_UNAVAILABLE,
    is_secret_field_name,
    redact_for_egress,
    redact_sensitive_text,
)

_PARENT_EVENT_FIELDS = frozenset(
    {
        "type",
        "delegation_id",
        "session_key",
        "origin_ui_session_id",
        "origin_session_id",
        "parent_session_id",
        "goal",
        "goals",
        "context",
        "toolsets",
        "role",
        "model",
        "group",
        "scope_id",
        "user_id",
        "user_name",
        "dispatched_at",
        "completed_at",
    }
)
_RESULT_METADATA = frozenset(
    {"task_index", "model", "group", "_child_role", "status", "exit_reason", "effect_fence"}
)


#: A URL up to the quote it was opened with, else up to whitespace. A raw quote inside a query value must not end it
#: early, so the closing quote is one that no more of the URL can follow. Before its query, a URL also ends where
#: another one begins.
_URL_RE = re.compile(
    r"""(?i)(?P<quote>["'`])(?P<scheme>https?://)(?P<rest>(?:(?!https?://)\S)*?)"""
    r"""(?=(?P=quote)(?:[,:;.)\]}>"'`]{0,8}(?:\s|\Z)|[,:;.)\]}>]{1,8}["'`{\[(]))"""
    r"""|(?P<bare_scheme>https?://)(?P<bare_rest>(?:(?!https?://)[^\s?#])*(?:[?#]\S*)?)"""
)
#: Host and optional port, with a bracket the surrounding text may close right after it. Not ``user:pa`` of a
#: password that holds a raw ``/``, ``?`` or ``#``.
_HOST_RE = re.compile(r"(?:\[[^\]@]*\]|[^:@\[]*)(?::\d*)?[\])}]*")
_UNPARSEABLE_URL = "(unparseable url)"


def _bare_url(match: re.Match[str]) -> str:
    rest = match["rest"] if match["quote"] else match["bare_rest"]
    body = rest if match["quote"] else rest.rstrip("\"'`>,.;:)}")
    address = re.split(r"[?#]", body, maxsplit=1)[0]
    authority, slash, path = address.partition("/")
    host = authority.rpartition("@")[2]
    shown = (match["scheme"] or match["bare_scheme"]) + host + slash + path
    # ``alice:1234/secret@host`` reads as a host and port with an ``@`` further on: it may be a password.
    maybe_password = ":" in host and not host.startswith("[") and "@" in body[len(authority):]
    if maybe_password or not _HOST_RE.fullmatch(host) or _URL_RE.search(path):
        shown = _UNPARSEABLE_URL
    return (match["quote"] or "") + shown + rest[len(body):]


def stored_error(error: Any) -> Any:
    """``error`` as a unit's record may keep it: every http(s) URL in it cut to scheme, host and path.

    Every write of a unit's error goes through here (``redact_child_result`` does it for a whole result), so no
    message has to clean the URL it names. Any query value may be a credential, so the whole query goes."""
    if isinstance(error, str):
        return _URL_RE.sub(_bare_url, error)
    if isinstance(error, dict):
        return {stored_error(key) if isinstance(key, str) else key: stored_error(value) for key, value in error.items()}
    if isinstance(error, (list, tuple)):
        return [stored_error(item) for item in error]
    return error


def with_stored_errors(result: Any) -> Any:
    """``result`` with its own error and each child's as ``stored_error``, everything else as it is."""
    if not isinstance(result, dict):
        return result
    cleaned = dict(result)
    if "error" in cleaned:
        cleaned["error"] = stored_error(cleaned["error"])
    if isinstance(cleaned.get("results"), list):
        cleaned["results"] = [with_stored_errors(r) for r in cleaned["results"]]
    return cleaned


def read_log_tail(path: Path, limit: int = 2048) -> str:
    """The last ``limit`` bytes of a dead unit's log, for its error. A word the cut went through is dropped: the end of
    a URL without its scheme is no URL to ``stored_error``. Raises ``OSError``."""
    # One byte more than asked for tells a cut inside a word from one at its start.
    with open(path, "rb") as log:
        start = max(0, log.seek(0, os.SEEK_END) - limit - 1)
        log.seek(start)
        tail = log.read().decode("utf-8", "replace")
    return re.sub(r"\A(?:\S+|\s)", "", tail) if start else tail


class _ParentCopy(str):
    """The parent's own (opt-out) text carrying the forced projection of the same output.

    The forced copy is made from the complete output *before* the parent's copy is
    budget-trimmed: a head/tail cut can drop a PEM ``BEGIN`` marker and leave a key body
    the text redactor no longer recognizes. Persistent/external sinks read ``forced``."""

    forced: str


def parent_copy(text: str, forced: str) -> str:
    """``text`` for the parent, remembering ``forced`` for persistent sinks (plain str when equal)."""
    if text == forced:
        return text
    carrier = _ParentCopy(text)
    carrier.forced = forced
    return carrier


def unwrap_parent_copies(value: Any) -> Any:
    """``value`` with every parent copy replaced by its plain forced text. Only plain dicts and lists are
    rebuilt: any other shape reaches the exact-archive check as it is. The value is untrusted runner output,
    so a level that cannot be rebuilt (a hostile key, runaway nesting) is returned unchanged."""
    try:
        if type(value) is _ParentCopy:
            return value.forced
        if type(value) is dict:
            return {key: unwrap_parent_copies(item) for key, item in value.items()}
        if type(value) is list:
            return [unwrap_parent_copies(item) for item in value]
    except Exception:  # health: allow BLE001 -- runner-controlled __hash__/__eq__ may raise anything
        pass
    return value


def _settled(scrub: Callable[[str], str], text: str) -> str:
    """``scrub`` repeated until it changes nothing: a mask can match a rule of its own (``secret: 'abc...xyz'``),
    and a stored result is redacted again on every read, which must return what was delivered."""
    for _ in range(5):
        cleaned = scrub(text)
        if cleaned == text:
            break
        text = cleaned
    return text


def redact_child_text(text: Any, *, force: bool = True) -> str:
    """Scrub one child-produced string. ``force=False`` honours the user's opt-out."""
    if isinstance(text, _ParentCopy):  # already projected; forced sinks take the pre-trim projection
        return text.forced if force else text
    if force or _redact._redact_enabled():
        return _settled(redact_for_egress, text)
    try:  # opted out: vault values only (still a hard boundary)
        return _settled(redact_sensitive_text, str(text or ""))
    except Exception:  # health: allow BLE001 -- fail closed, never return raw text on redactor faults
        return REDACTION_UNAVAILABLE


def _redact_field(key: str, value: str, force: bool) -> str:
    """Redact a string value with its key as context: once a JSON summary is parsed apart, the
    key-gated ``"api_key": "<opaque>"`` rule no longer sees the key, so credential-named fields
    get that pass on a one-field document. Fails closed for those fields only."""
    cleaned = redact_child_text(value, force=force)
    if not is_secret_field_name(key):
        return cleaned
    raw = json.dumps({key: cleaned})
    scrubbed = redact_child_text(raw, force=force)
    if scrubbed == raw:
        return cleaned
    try:
        probe = json.loads(scrubbed)
    except ValueError:
        return REDACTION_UNAVAILABLE
    only = next(iter(probe.values()), None) if isinstance(probe, dict) and len(probe) == 1 else None
    return only if isinstance(only, str) else REDACTION_UNAVAILABLE


def redact_child_value(value: Any, *, force: bool = True, _depth: int = 0) -> Any:
    """Copy JSON-shaped child data; unsupported or excessively deep values are withheld."""
    if _depth > 64:
        return REDACTION_UNAVAILABLE
    if isinstance(value, str):
        return redact_child_text(value, force=force)
    if isinstance(value, dict):
        return {
            redact_child_text(str(key), force=force): (
                _redact_field(str(key), item, force)
                if isinstance(item, str)
                else redact_child_value(item, force=force, _depth=_depth + 1)
            )
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact_child_value(item, force=force, _depth=_depth + 1) for item in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return REDACTION_UNAVAILABLE


def mask_numeric_fields(text: str) -> str:
    """Mask bare numbers under credential keys (``"api_key": 1234`` becomes ``"***"``); JSON stays parseable.
    ``redact_child_value`` keeps every number, so a structured answer written to a file needs this as well."""
    return _redact._NUMERIC_FIELD_RE.sub(_redact._redact_numeric_field, text)


def redact_summary(summary: Any, structured: bool, force: bool) -> Any:
    """Structured (schema) summaries are redacted per value and re-serialized: a text
    pass can eat JSON delimiters (``KEY=***`` swallowing the closing quote and comma)
    and break an answer that was valid. The JSON is located with the validator's own
    extraction grammar (code fence / surrounding prose), so every wrapper the validator
    accepts stays accepted; the wrapper text gets the text pass. Unchanged output keeps
    its original formatting; anything without a parseable candidate gets the text pass."""
    if isinstance(summary, _ParentCopy):
        return redact_child_text(summary, force=force)
    if structured and isinstance(summary, str):
        from agent.subagents.output_schema import extract_json_candidate

        candidate = extract_json_candidate(summary)
        start = summary.find(candidate) if candidate else -1
        parsed: Any = None
        try:
            parsed = json.loads(candidate) if start >= 0 else None
        except ValueError:
            start = -1
        if start >= 0:
            prefix, suffix = summary[:start], summary[start + len(candidate):]
            cleaned = redact_child_value(parsed, force=force)
            body = candidate if cleaned == parsed else json.dumps(cleaned, ensure_ascii=False)
            return redact_child_text(prefix, force=force) + body + redact_child_text(suffix, force=force)
    return redact_child_value(summary, force=force)


def redact_child_result(result: dict[str, Any], output_schema=None, *, force: bool = True) -> dict[str, Any]:
    """Project a result or batch, preserving accounting and host-owned model/task identity.

    Revalidation here is only for a summary changed by redaction. General schema
    revalidation after annotations/truncation belongs to the output-schema owner.
    Old durable entries do not retain the schema, so their previous positive verdict
    cannot certify a newly redacted summary.

    A copy that is stored (``force``) keeps its error as ``stored_error``.
    """
    structured = isinstance(output_schema, dict) or "schema_valid" in result
    cleaned = {}
    for key, value in result.items():
        if key == "results" and isinstance(value, list):
            cleaned[key] = [
                redact_child_result(entry, force=force)
                if isinstance(entry, dict)
                else redact_child_value(entry, force=force)
                for entry in value
            ]
        elif key == "summary":
            cleaned[key] = redact_summary(value, structured, force)
        elif key == "error" and force:
            cleaned[key] = redact_child_value(stored_error(unwrap_parent_copies(value)))
        else:
            cleaned[key] = (
                value if key in _RESULT_METADATA else redact_child_value(value, force=force)
            )
    if "schema_valid" in result and cleaned.get("summary") != result.get("summary"):
        valid, errors = (
            False,
            [
                "The redacted summary has not been validated against the original output_schema."
            ],
        )
        if isinstance(output_schema, dict):
            from agent.subagents.output_schema import validate_output

            try:
                summary = cleaned.get("summary")
                valid, errors = validate_output(
                    summary if isinstance(summary, str) else "", output_schema
                )
            except Exception:  # health: allow BLE001 -- validator faults must not restore raw output or render a secret-bearing exception
                errors = ["Output validation was unavailable after secret redaction."]
        cleaned["schema_valid"] = valid
        cleaned.pop("schema_errors", None)
        cleaned.pop("schema_note", None)
        if not valid:
            cleaned["schema_errors"] = redact_child_value(errors, force=force)
            cleaned["schema_note"] = (
                "Secret redaction changed the delivered summary; do not treat it as validated output."
            )
    return cleaned


def redact_completion_event(event: dict[str, Any], *, force: bool = True) -> dict[str, Any]:
    """Scrub output while leaving parent instructions and routing outside the projection."""
    cleaned = redact_child_result(
        {key: value for key, value in event.items() if key not in _PARENT_EVENT_FIELDS}, force=force
    )
    cleaned.update(
        {key: value for key, value in event.items() if key in _PARENT_EVENT_FIELDS}
    )
    return cleaned
