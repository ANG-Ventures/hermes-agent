"""What a delegation record must look like before a reader may use it, whichever store it came from."""
from __future__ import annotations

import math
from typing import Any

# sqlite3 binds Python ints as signed 64-bit INTEGER and raises OverflowError
# outside this range. Persisted timestamps are bound as parameters by the
# recovery/replay mirrors, so a wider int is not a usable number here.
_SQLITE_INT_MIN = -(2 ** 63)
_SQLITE_INT_MAX = 2 ** 63 - 1

#: Of the registry, beside its rows and in a JSON file to import.
SCHEMA_VERSION = 1


class RegistryError(RuntimeError):
    """Registry cannot be safely read or mutated."""


def _is_optional_number(value: Any) -> bool:
    """True for None or a real finite number the consumers can actually use.

    ``bool`` is a subclass of ``int``, so an ``isinstance`` check would accept
    ``completed_at: true`` and persist it as timestamp ``1``.

    An ``int`` must also survive the ``float()`` conversion the recovery and
    replay loops perform: a checksum-valid ``created_at`` of ``10**400`` passes
    a bare type check, then raises ``OverflowError`` mid-scan and aborts
    recovery for every healthy delegation in the profile. A value the consumer
    cannot convert is not a valid number.

    ``float()`` is not the only conversion, and it is not the tightest one:
    these numbers are bound as SQLite parameters, and sqlite3 refuses any int
    outside the signed 64-bit range with ``OverflowError: Python int too large
    to convert to SQLite INTEGER``. ``2 ** 100`` is a finite JSON integer whose
    ``float()`` succeeds, so the isfinite check alone let it through validation
    and it then raised out of the per-record recovery loop, aborting
    restoration of every healthy sibling. Bound ints to what the consumer can
    actually bind. Floats are NOT range-limited: sqlite3 binds any finite float
    as REAL.
    """
    if value is None:
        return True
    if type(value) is int:
        if not (_SQLITE_INT_MIN <= value <= _SQLITE_INT_MAX):
            return False
        try:
            return math.isfinite(float(value))
        except (OverflowError, ValueError):
            return False
    if type(value) is float:
        return math.isfinite(value)
    return False


def has_usable_structure(delegation_id: str, record: dict[str, Any]) -> bool:
    """False for a record whose state, identity, outbox or numbers would raise in a per-record loop."""
    # Reuse the existing per-record quarantine for malformed structures.
    # Sparse historical terminal outboxes may lack an embedded self ID;
    # active records and any explicitly supplied self ID must match the key.
    outbox = record.get("outbox", [])
    state = record.get("state", "")
    invalid_state = not isinstance(state, str)
    invalid_identity = (
        ((not invalid_state and state in {"running", "recoverable"})
         or "delegation_id" in record)
        and record.get("delegation_id") != delegation_id
    )
    invalid_outbox = (
        not isinstance(outbox, list)
        or any(
            not isinstance(event, dict)
            or (event.get("payload") is not None
                and not isinstance(event.get("payload"), dict))
            # The deliverable path binds the ENVELOPE's own completed_at:
            # _sync_completion writes payload["completed_at"] straight into
            # the mirror's REAL column. Validating only the record-level
            # terminal timestamp below let the same unbindable int reach
            # SQLite through this sibling field and abort recovery for every
            # healthy delegation in the profile.
            or (isinstance(event, dict)
                and isinstance(event.get("payload"), dict)
                and not _is_optional_number(event["payload"].get("completed_at")))
            # enqueue_pending_outbox ages the event with `now - created_at`
            # and supersedes restart notices with
            # `int(payload["attempt_generation"] or -1)`. Both conversions
            # are unguarded, sit in the same per-record replay loop as the
            # timestamps above, and raise on a value that merely LOOKS
            # numeric: `-(10 ** 400)` overflows float(), and inf/nan cannot
            # convert to int. One malformed sibling field would abort replay
            # for every healthy delegation in the profile.
            or (isinstance(event, dict)
                and not _is_optional_number(event.get("created_at")))
            # The admitted-age ceiling computes `now - admitted_at` across the whole
            # registry; an unconvertible value would abort it for every sibling (7aaf4b17dca7).
            or (isinstance(event, dict)
                and not _is_optional_number(event.get("admitted_at")))
            or (isinstance(event, dict)
                and isinstance(event.get("payload"), dict)
                and not _is_optional_number(event["payload"].get("attempt_generation")))
            for event in outbox
        )
    )
    # The recovery loops convert these without guards (float(created_at),
    # int(generation/redispatch_count)) and .get() into attempt. A
    # valid-checksum record carrying a bad scalar would raise out of the
    # per-record loop and abort the WHOLE profile's recovery/replay, so it
    # is quarantined here like any other malformed structure. bool is
    # rejected explicitly: it is an int subclass, so `completed_at: true`
    # would otherwise persist as timestamp 1.
    attempt_field = record.get("attempt")
    invalid_numeric = (
        (attempt_field is not None and not isinstance(attempt_field, dict))
        or not _is_optional_number(record.get("created_at"))
        or not _is_optional_number(record.get("updated_at"))
    )
    if isinstance(attempt_field, dict) and not invalid_numeric:
        invalid_numeric = (
            not _is_optional_number(attempt_field.get("generation"))
            or not _is_optional_number(attempt_field.get("redispatch_count"))
            or not _is_optional_number(attempt_field.get("started_at"))
            or not _is_optional_number(attempt_field.get("submitted_at"))
        )
    terminal_field = record.get("terminal")
    if not invalid_numeric and terminal_field is not None:
        invalid_numeric = (
            not isinstance(terminal_field, dict)
            or not _is_optional_number(terminal_field.get("completed_at"))
        )
    return not (invalid_state or invalid_identity or invalid_outbox or invalid_numeric)
