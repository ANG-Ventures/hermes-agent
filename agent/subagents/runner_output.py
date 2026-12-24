"""A finished unit's runner result as plain, redacted JSON for the durable delegation registry.

The result is untrusted: its values may be subclasses or objects whose methods raise or lie. Nothing
here needs a registry record, so ``tools.async_delegation_store`` runs it before taking the registry lock.
"""

from __future__ import annotations

import json
import math
from typing import Any

from agent.subagents.redaction import redact_child_result

SCHEMA_KEYS = ("schema_valid", "schema_retries", "schema_errors", "schema_note")


_MISSING = object()
# The real ``__name__`` descriptor on ``type`` itself. Bound to a type object
# directly, it cannot be intercepted by a hostile metaclass ``__getattribute__``
# or ``__name__`` property.
_TYPE_NAME_SLOT = type.__dict__["__name__"]


def _first_present(primary: Any, fallback: Any) -> Any:
    """``primary or fallback`` without truth-testing untrusted data."""
    if primary is None:
        return fallback
    # `type(x) in (...)` compares with ==, which a hostile METACLASS can
    # override. Use identity only -- `is` cannot be intercepted.
    primary_type = type(primary)
    for known in (str, bytes, list, tuple, dict, set):
        if primary_type is known:
            try:
                return primary if len(primary) else fallback
            except Exception:  # health: allow BLE001 -- untrusted runner value; never break the terminal write
                return fallback
    return primary


def _safe_get(mapping: Any, key: str, default: Any = None) -> Any:
    """Read one key from an untrusted mapping without running its code.

    A runner result (or a child entry) can be a dict SUBCLASS overriding
    ``get``/``__contains__``/``keys``/``__iter__``, or an object whose
    ``__class__`` raises. Any of those turns a plain lookup into an exception
    -- or, worse, silently drops real data. Read through ``dict`` itself so
    only the C-level slot is used, and never let a lookup escape.
    """
    if not isinstance_safe(mapping, dict):
        return default
    # Even dict.get() is not safe: a lookup hashes the probe key and, on a
    # hash collision, compares it against STORED keys with ==. A hostile key
    # sitting in the runner's result therefore executes its own __eq__ during
    # an ordinary get() and aborts the terminal write.
    #
    # Walk the real items instead and match by identity/exact-str value, so no
    # stored key's __eq__ or __hash__ is ever invoked.
    try:
        items = list(dict.items(mapping))
    except Exception:  # health: allow BLE001 -- untrusted runner value; never break the terminal write
        return default
    for stored_key, stored_value in items:
        if stored_key is key:
            return stored_value
        if type(stored_key) is str and str.__eq__(stored_key, key) is True:
            return stored_value
    return default


def isinstance_safe(value: Any, kind: type) -> bool:
    """``isinstance`` that cannot be defeated by a hostile ``__class__``."""
    try:
        return isinstance(value, kind)
    except Exception:  # health: allow BLE001 -- untrusted runner value; never break the terminal write
        return False


def _untrusted_type_name(value: Any) -> str:
    """Describe an unrepresentable entry without running its code.

    ``repr()``/``str()`` are user-defined: a runner child whose ``__repr__``
    raises aborted ``_terminal_payload`` before the terminal record or outbox
    existed, destroying its healthy siblings' answers. Read the name through
    ``type.__dict__["__name__"]`` -- the C-level slot on the real type object,
    which neither the instance nor a hostile metaclass can intercept -- and
    verify the result is an exact ``str`` before using it.
    """
    try:
        name = _TYPE_NAME_SLOT.__get__(type(value))
    except Exception:  # health: allow BLE001 -- untrusted runner value; never break the terminal write
        return "<unrepresentable>"
    if type(name) is not str:
        return "<unrepresentable>"
    return f"<unrepresentable {name}>"


def _safe_sequence(value: Any) -> list:
    """Return an EXACT list of entries from an untrusted sequence value.

    ``len()``/iteration are user-defined on a list subclass, so a hostile
    ``__len__`` can make a populated list look empty and silently discard every
    child's real answer.
    """
    if type(value) is list:
        return value
    if value is None:
        return []
    # Rebuild through the CONCRETE type's own slots. len()/tuple()/value[i]
    # are all virtual: a subclass can lie about its length or hand back
    # different items on indexing, silently dropping or fabricating answers.
    if isinstance_safe(value, list):
        try:
            size = list.__len__(value)
            return [list.__getitem__(value, index) for index in range(size)]
        except Exception:  # health: allow BLE001 -- untrusted runner value; never break the terminal write
            return []
    if isinstance_safe(value, tuple):
        try:
            size = tuple.__len__(value)
            return [tuple.__getitem__(value, index) for index in range(size)]
        except Exception:  # health: allow BLE001 -- untrusted runner value; never break the terminal write
            return []
    return [value]


def _envelope_representable(value: Any) -> bool:
    """True if the durable registry can persist ``value`` exactly.

    ``exact_json_archive`` returns ``None`` both for a VALID JSON null and for
    an unavailable archive, so it cannot be used directly as a validity test --
    doing so replaces a legitimate ``None`` result with a fabricated error.
    """
    if value is None:
        return True
    return exact_json_archive(value) is not None


def _envelope_safe(value: Any) -> Any:
    """Return ``value`` if the durable registry can persist it, else a marker.

    The delivery envelope is mandatory: it must always be writable. A lone
    surrogate (or any value the registry's UTF-8 serialization rejects) would
    otherwise raise inside ``_record_checksum`` and lose a completed job.
    """
    if _envelope_representable(value):
        return value
    return "<unrepresentable>"


def _is_exact_json_value(value: Any, _seen: frozenset[int] = frozenset()) -> bool:
    """True only for values JSON preserves EXACTLY, using exact types.

    ``type(x) is T`` (not ``isinstance``) so that ``dict``/``list``/``str``
    subclasses -- which may override ``__eq__`` -- are refused rather than
    trusted. ``bool`` is checked before ``int`` because ``bool`` is a subclass
    of ``int``; both round-trip exactly, so both are accepted. Containers track
    identity along the current path: a self-referential structure is simply not
    JSON-representable, and must be REFUSED rather than recursed into (a
    RecursionError here would abort the completion this archive is optional to).
    """
    if value is None or type(value) is bool or type(value) is str:
        return True
    if type(value) is int:
        return True
    if type(value) is float:
        return math.isfinite(value)
    if type(value) is list or type(value) is dict:
        if id(value) in _seen:
            return False
        nested = _seen | {id(value)}
        if type(value) is list:
            return all(_is_exact_json_value(item, nested) for item in value)
        return all(
            type(key) is str and _is_exact_json_value(item, nested)
            for key, item in value.items()
        )
    return False


def exact_json_archive(result: Any) -> Any | None:
    """Return ``result`` only if JSON preserves it EXACTLY, else ``None``.

    A round trip succeeds while silently rewriting non-JSON-native shapes:
    int keys become strings, tuples become lists, and a ``{1: ..., "1": ...}``
    collision discards a value outright. Presenting that transformed object as
    the original execution result is a wrong answer, so the archive is exact or
    it is unavailable.
    """
    # Exactness is decided STRUCTURALLY, never by caller-controlled __eq__:
    # a dict subclass can serialize fine, be rewritten by JSON (int keys ->
    # strings, tuples -> lists, colliding 1/"1" dropping a value), and still
    # return True from __eq__, which would certify transformed data as the
    # original execution result.
    #
    # The ENTIRE decision -- traversal included -- sits inside the guard. The
    # traversal itself can fail on input the caller controls (a deeply nested
    # but perfectly ordinary result exhausts the recursion limit), and this
    # archive is OPTIONAL: any failure must degrade to "unavailable", never
    # abort the terminal write and delivery of a completed job.
    try:
        if not _is_exact_json_value(result):
            return None
        # Validate with the registry's OWN serialization (ensure_ascii=False, then
        # UTF-8). json.dumps' default ensure_ascii=True happily encodes a lone
        # surrogate, so an archive accepted here could later raise
        # UnicodeEncodeError inside _record_checksum -- aborting the terminal
        # write and losing a completed job.
        json.dumps(result, allow_nan=False, ensure_ascii=False).encode("utf-8")
        return json.loads(json.dumps(result, allow_nan=False))
    except Exception:
        return None


def _redacted_output(result: Any) -> dict[str, Any]:
    """The child-output fields of a terminal payload (summary, error, schema outcome, results), redacted.

    Needs no registry record, so ``append_terminal`` runs it BEFORE taking the registry lock: redaction
    makes GIL-releasing syscalls per string, and in a busy gateway each one can wait a switch interval,
    which held the lock for 20 s and refused concurrent admissions."""
    output = {key: _safe_get(result, key) for key in ("summary", "error")}
    # The output_schema outcome of a single-goal result, so its completion says the answer is unvalidated
    # (process_registry_notifications._schema_lines; Prism c13e41309c6f).
    for key in SCHEMA_KEYS:
        value = _safe_get(result, key, _MISSING)
        if value is not _MISSING:
            output[key] = value
    for key, value in list(output.items()):
        output[key] = _envelope_safe(value)
    # "in" is user-defined (__contains__); read the key instead.
    if _safe_get(result, "results", _MISSING) is not _MISSING:
        # The delivery envelope is MANDATORY: it must always be persistable.
        # Child entries come from arbitrary runner output, so keep each one only
        # if it is exactly JSON-representable; otherwise fall back to its
        # flattened, known-safe fields. Copying them wholesale lets one
        # unsupported child value abort the terminal write and lose the job.
        entries = []
        # Only an EXACT list is iterable safely: a JSON-valid scalar such as
        # {"results": 1} would raise TypeError here, before the terminal record
        # and outbox exist, losing the completed job.
        for entry in _safe_sequence(_safe_get(result, "results")):
            if type(entry) is dict and _envelope_representable(entry):
                entries.append(entry)
            elif entry is None or _envelope_representable(entry):
                # Representable but NOT formattable: every consumer calls
                # .get() on each child, so a bare scalar/None raises in
                # process_registry._format_async_delegation and the completion
                # never reaches the user. Wrap it, keeping the value as data.
                entries.append({"status": "completed", "summary": None,
                                "value": entry})
            elif type(entry) is dict:
                # Exact dict only: a dict SUBCLASS can override get/__eq__ and
                # raise during extraction. task_index is the child's IDENTITY;
                # without it a degraded child renders under another task's goal.
                entries.append({
                    key: _envelope_safe(_safe_get(entry, key))
                    for key in ("task_index", "status", "summary", "error",
                                "model", "role", "goal", "api_calls",
                                "duration_seconds", "exit_reason")
                    if _safe_get(entry, key, _MISSING) is not _MISSING
                })
            else:
                # Consumers (process_registry._format_async_delegation,
                # tui_gateway) call .get() on every child, so a bare scalar
                # would raise in the FORMATTER and the completion would never
                # reach the user. Always emit a dict, and describe the entry
                # WITHOUT running any runner-controlled code: repr()/str() are
                # user-defined, so a raising __repr__ aborted the terminal
                # write and lost the healthy siblings' answers.
                entries.append({
                    "status": "error",
                    "error": "result entry was not representable",
                    "raw": _envelope_safe(_untrusted_type_name(entry)),
                })
        output["results"] = entries
    # Forced secret projection of the child's output, only now that every value is plain JSON: the
    # redactor walks and converts what it is given, which runner objects can turn into an exception.
    return redact_child_result(output)
