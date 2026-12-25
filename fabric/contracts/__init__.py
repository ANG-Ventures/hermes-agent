"""Fabric contracts: the shapes the fabric's parts exchange and the switch names (spec v2.1; card t_0b4248fa).

- ``wire``: the whole contract in one stdlib file: the schema and TypedDict of each shape, ``validate``, the lease
  grant's signature, the credential of a door call, the copy stream's digests and hash chain, the outbound frame
  key, and the switches with their defaults. hermes-home vendors that file byte for byte as
  ``scripts/lib/fabric_contracts.py``.
- ``vectors.json``: per shape one valid value and the invalid ones, each with the reason ``validate`` gives; the
  test keys; known answers for the signature, the digests and the frame key.

It has no behaviour and no caller of its own: other fabric code imports it.
"""
from .wire import (
    ALG,
    CALL_FRESH_MS,
    CALL_HEADER,
    MOVE_REASONS,
    NOT_CARRIED_KINDS,
    PLANNED_MOVE_REASONS,
    PUSH_RESULTS,
    SCHEMAS,
    SESSION_EXPORT_KEYS,
    SWITCHES,
    TYPES,
    VERSION,
    batch_hash,
    canonical,
    chain_verdict,
    frame_key,
    read_switch,
    row_from_wire,
    row_to_wire,
    rows_digest,
    sign_call,
    sign_grant,
    validate,
    verify_call,
    verify_call_body,
    verify_call_header,
    verify_grant,
)

__all__ = [
    "ALG",
    "CALL_FRESH_MS",
    "CALL_HEADER",
    "MOVE_REASONS",
    "NOT_CARRIED_KINDS",
    "PLANNED_MOVE_REASONS",
    "PUSH_RESULTS",
    "SCHEMAS",
    "SESSION_EXPORT_KEYS",
    "SWITCHES",
    "TYPES",
    "VERSION",
    "batch_hash",
    "canonical",
    "chain_verdict",
    "frame_key",
    "read_switch",
    "row_from_wire",
    "row_to_wire",
    "rows_digest",
    "sign_call",
    "sign_grant",
    "validate",
    "verify_call",
    "verify_call_body",
    "verify_call_header",
    "verify_grant",
]
