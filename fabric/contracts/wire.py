"""Fabric wire contracts: every shape the fabric's parts exchange, one validator, and the switch names.

Spec "the fleet as one fabric" v2.1, sections 4.3, 4.4, 4.6, 4.7, 4.13 and 4.16 (card t_0b4248fa). Nothing here
issues, checks against a clock or refuses a lease: the callers do, with these shapes.

This one file is the whole contract. It is stdlib only, runs on Python 3.9 and later, and reads no file, clock,
config or environment. hermes-home carries a byte-identical copy at ``scripts/lib/fabric_contracts.py`` (its
``tests/test_fabric_contracts_vendored.py`` pins the sha256), so change both together. Vectors:
``fabric/contracts/vectors.json`` in hermes-agent.

Conventions, for every shape:

* a JSON object with ``"v": 1``; a field the schema does not name is an error, so a new field arrives here with a
  vector first;
* times are whole milliseconds since the Unix epoch in fields named ``*_ms`` (a value in seconds is refused), and
  where a time may be unset, 0 says so;
* an epoch is a whole number from 1; a higher one wins;
* ``validate(shape, value)`` returns ``[]`` or one ``"<field path>: <reason>"`` per fault.

Bytes that are signed or hashed are ``canonical(value)``: JSON with sorted keys, no spaces, ASCII escapes.

The lease grant is signed with HMAC-SHA256 under a fleet key named by ``key_id``, so a holder and the receiver check
it from their own keyring without calling the coordinator. ``alg`` and ``key_id`` are inside the signed bytes.
A call of the receiver's door carries a credential made with the same keyring (``sign_call``).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
from typing import Any, Callable, Mapping, Optional, Sequence, TypedDict

VERSION = 1
ALG = "hmac-sha256"
MIN_KEY_BYTES = 32

MOVE_REASONS = ("host_lost", "host_excluded", "rebalance", "pin_changed", "brake_released", "coordinator_promoted",
                "moved")
#: A planned move loses nothing, so its note names no call that "may or may not have run".
PLANNED_MOVE_REASONS = ("host_excluded", "rebalance")
NOT_CARRIED_KINDS = ("work_tree", "file", "process", "service", "browser_identity", "other")
#: The parts of ``export_session_for_move``'s payload a push batch may carry beside the message rows.
SESSION_EXPORT_KEYS = ("session", "system_prompt", "tool_pin", "usage")
#: The receiver's answers to a push. ``applied`` and ``repeat``: the batch is in the copy. ``gap``: its ``prev_hash``
#: is not in the chain; send what follows ``position``. ``resend``: send the whole session, after a pull of the copy
#: when ``position`` holds a higher epoch than the batch's ``base_epoch``. ``tail``: filed beside the conversation, not
#: applied. ``refused``: malformed, or its grant does not verify.
PUSH_RESULTS = ("applied", "repeat", "gap", "resend", "tail", "refused")
#: The request header that carries a door call's credential, ``sign_call``'s answer.
CALL_HEADER = "X-Fabric-Call"
#: How far a call's ``at_ms`` may stand from the clock of the one that checks it, either way.
CALL_FRESH_MS = 60_000

#: name -> where it is set (``key`` inside ``where``), the values it takes, and the default. Every default is
#: today's path. ``values`` None = a host id. ``or_mapping``: the key may instead hold a mapping whose field of that
#: name is the value (``placement.sessions: {mode: fabric, host: msa2-3}``; ``host`` is the profile's pin).
SWITCHES: dict[str, dict[str, Any]] = {
    "placement.sessions": {"key": "placement.sessions", "where": "a profile's config.yaml",
                           "values": ("local", "fabric"), "default": "local", "or_mapping": "mode"},
    "carry": {"key": "fabric.carry", "where": "the root config.yaml", "values": (False, True), "default": False},
    "hold": {"key": "fabric.hold", "where": "the root config.yaml", "values": (False, True), "default": False},
    "brake": {"key": "fabric.brake", "where": "the root config.yaml", "values": (False, True), "default": False},
    "paced_recovery": {"key": "fabric.paced_recovery", "where": "the root config.yaml", "values": (False, True),
                       "default": False},
    "runs_on": {"key": "runs_on", "where": "a scheduled row of jobs.json", "values": None, "default": None},
    "dispatch.local_slot": {"key": "kanban.dispatch.local_slot", "where": "the root config.yaml",
                            "values": (True, False), "default": True},
}

_GRANT_DOMAIN = b"fabric/lease-grant/v1\n"
_CALL_DOMAIN = b"fabric/door-call/v2\n"
_BATCH_DOMAIN = b"fabric/push-batch/v1\n"
_ROWS_DOMAIN = b"fabric/rows-digest/v1\n"
_FRAME_DOMAIN = b"fabric/frame-key/v1\n"

Check = Callable[[Any, str, list[str]], None]
Rule = Callable[[dict[str, Any]], Optional[str]]


def canonical(value: Any) -> bytes:
    """The bytes that are signed or hashed for *value*. Raises TypeError or ValueError for what JSON cannot say.
    A key that is not a string is refused: json.dumps would write 9 as "9" but sort it as a number, so the bytes
    would change once the value had been through JSON."""
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            if not all(isinstance(key, str) for key in item):
                raise TypeError("keys must be strings")
            stack.extend(item.values())
        elif isinstance(item, (list, tuple)):
            stack.extend(item)
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")


# ---- checks ---------------------------------------------------------------------------------------------------------

def _is(holds: Callable[[Any], bool], reason: str) -> Check:
    def check(value: Any, path: str, errors: list[str]) -> None:
        if not holds(value):
            errors.append(f"{path}: {reason}")
    return check


def _int(low: int) -> Check:
    return _is(lambda v: type(v) is int and v >= low, f"must be a whole number >= {low}")


def _match(pattern: str, reason: str) -> Check:
    rx = re.compile(pattern)
    return _is(lambda v: isinstance(v, str) and rx.fullmatch(v) is not None, reason)


def _one_of(*values: Any) -> Check:
    return _is(lambda v: any(type(v) is type(x) and v == x for x in values),
               "must be " + " | ".join(json.dumps(x) for x in values))


def _nullable(check: Check) -> Check:
    return lambda value, path, errors: None if value is None else check(value, path, errors)


def _obj(fields: Mapping[str, Check], optional: Sequence[str] = (), rule: Optional[Rule] = None) -> Check:
    def check(value: Any, path: str, errors: list[str]) -> None:
        if not isinstance(value, dict):
            errors.append(f"{path or 'value'}: must be an object")
            return
        before = len(errors)
        prefix = path + "." if path else ""
        for name in sorted(str(k) for k in value if k not in fields):
            errors.append(f"{prefix}{name}: unknown field")
        for name, field_check in fields.items():
            if name in value:
                field_check(value[name], prefix + name, errors)
            elif name not in optional:
                errors.append(f"{prefix}{name}: missing")
        found = rule(value) if rule is not None and len(errors) == before else None
        if found:
            errors.append(prefix + found)
    return check


def _list(item: Check, unique: Optional[str] = None) -> Check:
    def check(value: Any, path: str, errors: list[str]) -> None:
        if not isinstance(value, list):
            errors.append(f"{path}: must be a list")
            return
        seen = set()
        for i, entry in enumerate(value):
            item(entry, f"{path}[{i}]", errors)
            key = entry.get(unique) if unique and isinstance(entry, dict) else None
            if isinstance(key, str):
                if key in seen:
                    errors.append(f"{path}[{i}].{unique}: listed twice")
                seen.add(key)
    return check


def _map(key: Check, item: Check) -> Check:
    """An object whose keys are not fixed: each key passes *key* and each value *item*."""
    def check(value: Any, path: str, errors: list[str]) -> None:
        if not isinstance(value, dict):
            errors.append(f"{path}: must be an object")
            return
        for name in sorted(value, key=str):
            key(name, f"{path}.{name}", errors)
            item(value[name], f"{path}.{name}", errors)
    return check


def _variant(tag: str, common: Mapping[str, Check], cases: Mapping[str, Mapping[str, Check]],
             rule: Optional[Rule] = None) -> Check:
    """An object whose *tag* field picks which further fields it carries."""
    def check(value: Any, path: str, errors: list[str]) -> None:
        picked = value.get(tag) if isinstance(value, dict) else None
        fields = dict(common, **{tag: _one_of(*cases)})
        fields.update(cases.get(picked, {}) if isinstance(picked, str) else {})
        _obj(fields, rule=rule)(value, path, errors)
    return check


_V = _one_of(VERSION)
_BOOL = _is(lambda v: type(v) is bool, "must be true or false")
_ID_RX = r"[!-~]{1,200}"
_ID = _match(_ID_RX, "must be an id (1 to 200 printable ASCII characters, no spaces)")
_HOST = _match(r"[a-z0-9][a-z0-9._-]{0,62}", "must be a host id (lower-case letters, digits, . _ -)")
_HOST_OR_EMPTY = _match(r"|[a-z0-9][a-z0-9._-]{0,62}", "must be a host id, or empty")
_HEX64 = _match(r"[0-9a-f]{64}", "must be 64 lower-case hex characters")
_HEX64_OR_EMPTY = _match(r"|[0-9a-f]{64}", "must be 64 lower-case hex characters, or empty")
_COMMIT = _match(r"[0-9a-f]{40}|[0-9a-f]{64}", "must be a full commit id (40 or 64 hex characters)")
_WIP_REF = _match(r"refs/wip/[!-~]+", "must be a ref under refs/wip/")
_WORDS = _is(lambda v: isinstance(v, str) and 0 < len(v.strip()) and len(v) <= 2000,
             "must be words (1 to 2,000 characters)")
_WORDS_OR_EMPTY = _is(lambda v: isinstance(v, str) and len(v) <= 2000, "must be a string of at most 2,000 characters")
_PATH = _is(lambda v: isinstance(v, str) and 0 < len(v.strip()) and len(v) <= 4096,
           "must be a path (1 to 4,096 characters)")
_EPOCH = _int(1)
_AT_MS = _is(lambda v: type(v) is int and v >= 10**12, "must be a time in whole milliseconds since the Unix epoch")
_AT_MS_OR_0 = _is(lambda v: type(v) is int and (v == 0 or v >= 10**12),
                  "must be a time in whole milliseconds since the Unix epoch, or 0")
_OBJECT = _is(lambda v: isinstance(v, dict), "must be an object")
_FILE_NAME = _is(lambda v: isinstance(v, str) and 0 < len(v) <= 255 and v not in (".", "..")
                 and not set(v) & set("/\\\x00"), "must be a file name (1 to 255 characters, no / or \\)")
_STR_OR_NULL = _is(lambda v: v is None or isinstance(v, str), "must be a string or null")
_ROW = _is(lambda v: isinstance(v, dict) and isinstance(v.get("message_uid"), str)
           and re.fullmatch(_ID_RX, v["message_uid"]) is not None, "must be a row object with a message_uid")


# ---- shapes ---------------------------------------------------------------------------------------------------------

def _grant_rule(grant: dict[str, Any]) -> Optional[str]:
    if (grant["held_until_ms"] == 0) != (grant["hold_reason"] == ""):
        return "hold_reason: must be set exactly when held_until_ms is"
    return None


def _own_grant_rule(item: dict[str, Any]) -> Optional[str]:
    if "grant" in item and item["grant"]["session_id"] != item["session_id"]:
        return "grant.session_id: must be this item's session_id"
    return None


def _renew_call_rule(call: dict[str, Any]) -> Optional[str]:
    for i, grant in enumerate(call["grants"]):
        if grant["host"] != call["host"]:
            return f"grants[{i}].host: must be the calling host"
    return None


def _push_batch_rule(batch: dict[str, Any]) -> Optional[str]:
    if any(batch["grant"][name] != batch[name] for name in ("session_id", "host", "epoch")):
        return "grant: must be the grant for this batch's session_id, host and epoch"
    if batch["base_epoch"] >= batch["epoch"]:
        return "base_epoch: must be below epoch"
    if batch["base_epoch"] == 0 and batch["base_version"] != 0:
        return "base_version: must be 0 when base_epoch is 0"
    low, high, rows = batch["after_version"], batch["through_version"], batch["rows"]
    if high < low:
        return "through_version: must be at least after_version"
    for i, row in enumerate(rows):
        if not low < row["version"] <= high:
            return f"rows[{i}].version: must be above after_version and at most through_version"
    if len({row["row_id"] for row in rows}) != len(rows):
        return "rows: must name each row_id once"
    if low == 0 and batch["row_count"] != len(rows):
        return "row_count: must be the number of rows when after_version is 0"
    return None


def _push_answer_rule(answer: dict[str, Any]) -> Optional[str]:
    result, held = answer["result"], answer["position"] is not None
    if (result in ("applied", "repeat")) != (answer["reason"] == ""):
        return "reason: must say why, and be empty when the batch is in the copy"
    if result == "refused" and held:
        return "position: must be null for a refused push"
    if result in ("applied", "repeat", "tail") and not held:
        return "position: must be set once the receiver holds the session"
    return None


def _move_note_rule(note: dict[str, Any]) -> Optional[str]:
    if note["epoch"] <= note["previous_epoch"]:
        return "epoch: must be higher than previous_epoch"
    if note["reason"] == "moved" and not note["reason_words"].strip():
        return "reason_words: must say why when reason is moved"
    if note["reason"] in PLANNED_MOVE_REASONS and note["unrecorded_call"]:
        return "unrecorded_call: must be empty for a planned move"
    return None


def _epoch_read_rule(answer: dict[str, Any]) -> Optional[str]:
    if (answer["coordinator_epoch"] == 0) != (answer["coordinator"] == ""):
        return "coordinator: must be empty exactly when coordinator_epoch is 0"
    return None


_GRANT_FIELDS: dict[str, Check] = {
    "v": _V, "alg": _one_of(ALG), "key_id": _ID, "session_id": _ID, "host": _HOST, "epoch": _EPOCH,
    "expires_at_ms": _AT_MS, "coordinator_epoch": _EPOCH, "held_until_ms": _AT_MS_OR_0,
    "hold_reason": _WORDS_OR_EMPTY,
    "signature": _HEX64,
}
_GRANT = _obj(_GRANT_FIELDS, rule=_grant_rule)
_MANIFEST_FIELDS: dict[str, Check] = {
    "v": _V, "at_ms": _AT_MS,
    "trees": _list(_obj({"path": _PATH, "repository": _WORDS, "branch": _WORDS, "ref": _WIP_REF, "commit": _COMMIT,
                         "at_ms": _AT_MS})),
    "files": _list(_obj({"path": _PATH, "size": _int(0), "sha256": _HEX64})),
    # `path` names the thing: a path, or for a process its command, for a service its port, for an identity its name.
    "not_carried": _list(_obj({"path": _PATH, "size": _int(0), "kind": _one_of(*NOT_CARRIED_KINDS),
                               "reason": _WORDS})),
}
_MANIFEST = _obj(_MANIFEST_FIELDS)
_LCM = _obj({"whole": _BOOL, "messages": _list(_OBJECT), "nodes": _list(_OBJECT), "lifecycle": _nullable(_OBJECT),
             "files": _map(_FILE_NAME, _OBJECT)})
_POSITION_FIELDS: dict[str, Check] = {
    "v": _V, "session_id": _ID, "host": _HOST, "epoch": _EPOCH, "head": _HEX64_OR_EMPTY, "version": _int(0),
    "row_count": _int(0),
}
_SESSION_ANSWERS = {"yours": {"grant": _GRANT}, "moved": {"epoch": _EPOCH}}

#: shape name -> its fields. The schema of record: ``validate`` reads it and the tests hold the TypedDicts to it.
SCHEMAS: dict[str, dict[str, Check]] = {
    # 4.3: the coordinator's signed word that `host` holds `session_id` at `epoch` until `expires_at_ms`.
    "lease_grant": _GRANT_FIELDS,
    # 4.3: one call per computer; it shows the grant of every session it holds (each names its epoch).
    "renew_call": {"v": _V, "host": _HOST, "grants": _list(_GRANT, unique="session_id")},
    "renew_answer": {"v": _V, "coordinator_epoch": _EPOCH, "answers": _list(_variant(
        "result", {"session_id": _ID},
        {"renewed": {"grant": _GRANT}, "moved": {"epoch": _EPOCH}, "refused": {"reason": _WORDS}},
        rule=_own_grant_rule), unique="session_id")},
    # 4.16 part 1: what a returning computer believes it holds, and the coordinator's word on each.
    "rejoin_call": {"v": _V, "host": _HOST,
                    "sessions": _list(_obj({"session_id": _ID, "epoch": _EPOCH}), unique="session_id"),
                    "runs": _list(_obj({"task_id": _ID, "run_id": _int(1)}))},
    "rejoin_answer": {"v": _V, "coordinator_epoch": _EPOCH,
                      "sessions": _list(_variant("answer", {"session_id": _ID}, _SESSION_ANSWERS,
                                                 rule=_own_grant_rule), unique="session_id"),
                      "runs": _list(_obj({"task_id": _ID, "run_id": _int(1), "answer": _one_of("yours", "moved")}))},
    # 4.4: `rows` are the rows the source store wrote after `after_version`, up to `through_version`
    # (after_version 0 = `rows` is the whole session, and the receiver replaces what it holds). A row's `version` is
    # the store's write counter when the row was last written, a compaction's change of `active` included. A version
    # does not see a delete, so `row_count` is how many rows the session holds after this batch. `prev_hash` is
    # batch_hash() of the batch before, "" for the first of this session and epoch.
    # `base_epoch` is the epoch the history was last written under before `epoch`: the epoch of the copy the host
    # pulled, or of its own earlier lease when it pulled nothing; 0 for a session that begins under `epoch`. The
    # receiver does not let an epoch start on a history built on an epoch below the one it holds: a computer that
    # comes back with an old copy pulls first, then pushes. `base_version` is the `version` of the copy at
    # `base_epoch` that the history holds: the copy_position of the pull, or of the host's own last applied push.
    # What the copy's host wrote after it is not in the history, so the receiver files it as that host's tail.
    # A `message_uid` names a message, not a row: a compaction keeps the archived row and writes its copy under the
    # same uid. A row is named by `row_id`, the source store's row id, within the batch's host and epoch. `row` is
    # row_to_wire() of the store's row.
    # `session_export.lcm` is the session's LCM summary tree (t_bd6e93fb): its LCM message rows, its nodes, its
    # lifecycle row and its payload files by name, with the numbers of the computer that sent them. `whole` true
    # replaces the copy's tree; false adds the rows sent to it. The first one of an epoch is whole: the numbers changed.
    "push_batch": {"v": _V, "session_id": _ID, "host": _HOST, "epoch": _EPOCH, "base_epoch": _int(0),
                   "base_version": _int(0), "prev_hash": _HEX64_OR_EMPTY,
                   "after_version": _int(0), "through_version": _int(0), "row_count": _int(0),
                   "rows": _list(_obj({"row_id": _int(1), "version": _int(1), "row": _ROW})),
                   "session_export": _obj({"session": _OBJECT, "system_prompt": _STR_OR_NULL,
                                           "tool_pin": _STR_OR_NULL, "usage": _list(_OBJECT), "lcm": _LCM},
                                          optional=SESSION_EXPORT_KEYS + ("lcm",)),
                   "manifest": _MANIFEST, "grant": _GRANT},
    # 4.4: what the receiver holds for a session: its epoch and host, the head of that epoch's chain, the version the
    # copy is at and its row count. The next batch of that epoch names `head` as prev_hash and `version` as
    # after_version; the first batch of a higher epoch names "" and 0, and `epoch` and `version` as its base_epoch
    # and base_version.
    "copy_position": _POSITION_FIELDS,
    # 4.4: the receiver's answer to a push (PUSH_RESULTS). `position` is null when it holds nothing for the session.
    "push_answer": {"v": _V, "result": _one_of(*PUSH_RESULTS), "reason": _WORDS_OR_EMPTY,
                    "position": _nullable(_obj(_POSITION_FIELDS))},
    # 4.16 part 3: what was copied off the computer and what exists only there.
    "carry_manifest": _MANIFEST_FIELDS,
    # 4.6: rides on every outbound frame; `key` is frame_key().
    "frame_header": {"v": _V, "session_id": _ID, "epoch": _EPOCH, "key": _HEX64},
    # 4.16 part 2: the facts the note to a continued agent is written from.
    "move_note": {"v": _V, "session_id": _ID, "reason": _one_of(*MOVE_REASONS), "reason_words": _WORDS_OR_EMPTY,
                  "from_host": _HOST, "to_host": _HOST, "stopped_at_ms": _AT_MS, "moved_at_ms": _AT_MS,
                  "epoch": _EPOCH, "previous_epoch": _EPOCH, "last_saved_step": _int(0),
                  "last_saved_what": _WORDS_OR_EMPTY, "last_saved_at_ms": _AT_MS_OR_0,
                  "unrecorded_call": _WORDS_OR_EMPTY, "manifest": _nullable(_MANIFEST)},
    # 4.7: a door's answer to "which coordinator epoch do you hold", and the raise call with its answer.
    "epoch_read_answer": {"v": _V, "coordinator_epoch": _int(0), "coordinator": _HOST_OR_EMPTY},
    "epoch_raise_call": {"v": _V, "coordinator_epoch": _EPOCH, "coordinator": _HOST, "why": _WORDS},
    "epoch_raise_answer": {"v": _V, "raised": _BOOL, "coordinator_epoch": _EPOCH, "coordinator": _HOST},
}
_RULES: dict[str, Rule] = {
    "lease_grant": _grant_rule, "renew_call": _renew_call_rule, "push_batch": _push_batch_rule,
    "push_answer": _push_answer_rule, "move_note": _move_note_rule, "epoch_read_answer": _epoch_read_rule,
}


def validate(shape: str, value: Any) -> list[str]:
    """``[]`` when *value* is a well-formed *shape* (a key of SCHEMAS), else one ``"<field path>: <reason>"`` per
    fault. Shape only: a grant's signature is ``verify_grant``'s, and no clock is read."""
    try:
        canonical(value)
    except (TypeError, ValueError):
        return ["value: must be JSON (string keys; no NaN, bytes or other types)"]
    errors: list[str] = []
    _obj(SCHEMAS[shape], rule=_RULES.get(shape))(value, "", errors)
    return errors


# ---- the lease grant's signature ------------------------------------------------------------------------------------

def _hmac(key: bytes, signed: bytes) -> str:
    if not isinstance(key, (bytes, bytearray)) or len(key) < MIN_KEY_BYTES:
        raise ValueError(f"a fabric signing key is at least {MIN_KEY_BYTES} bytes")
    return hmac.new(bytes(key), signed, hashlib.sha256).hexdigest()


def _mac(key: bytes, grant: Mapping[str, Any]) -> str:
    body = {name: value for name, value in grant.items() if name != "signature"}
    return _hmac(key, _GRANT_DOMAIN + canonical(body))


def sign_grant(fields: Mapping[str, Any], key_id: str, key: bytes) -> dict[str, Any]:
    """The lease grant for *fields* (session_id, host, epoch, expires_at_ms, coordinator_epoch, held_until_ms,
    hold_reason), signed with *key* and naming it *key_id*. ValueError when the result is not a valid grant."""
    grant = dict(fields, v=VERSION, alg=ALG, key_id=key_id)
    grant["signature"] = _mac(key, grant)
    errors = validate("lease_grant", grant)
    if errors:
        raise ValueError("; ".join(errors))
    return grant


def verify_grant(grant: Any, keys: Mapping[str, bytes]) -> list[str]:
    """``[]`` when *grant* is well formed and signed by the key its ``key_id`` names in *keys*; else the reasons.
    It does not read a clock or compare epochs: whether the grant is still current is the caller's check."""
    errors = validate("lease_grant", grant)
    if errors:
        return errors
    key = keys.get(grant["key_id"])
    if key is None:
        return ["key_id: no such key"]
    if not hmac.compare_digest(_mac(key, grant), grant["signature"]):
        return ["signature: does not match"]
    return []


# ---- the credential of a call of the receiver's door ----------------------------------------------------------------

_CALL_SHAPE = "credential: must be '<key_id> <at_ms> <body_bytes> <body_sha256> <mac>'"


def _call_mac(key: bytes, name: str, at_ms: int, body_bytes: int, body_sha256: str) -> str:
    signed = {"call": name, "at_ms": at_ms, "body_bytes": body_bytes, "body_sha256": body_sha256}
    return _hmac(key, _CALL_DOMAIN + canonical(signed))


def sign_call(name: str, body: bytes, at_ms: int, key_id: str, key: bytes) -> str:
    """The credential of the door call *name* whose request body is *body*, made at *at_ms* with *key*:
    ``"<key_id> <at_ms> <body_bytes> <body_sha256> <mac>"``, sent as the ``CALL_HEADER`` header. The mac is over
    the call's name and the three fields before it, so the one that checks it knows the caller, and how long a
    body to read, before it reads the body (``verify_call_header``), and knows the body after (``verify_call_body``)."""
    digest = hashlib.sha256(body).hexdigest()
    return f"{key_id} {at_ms} {len(body)} {digest} {_call_mac(key, name, at_ms, len(body), digest)}"


def verify_call_header(credential: Any, name: str, body_bytes: int, keys: Mapping[str, bytes],
                       now_ms: int) -> list[str]:
    """``[]`` when *credential* is ``sign_call``'s for this call name and a body of *body_bytes* bytes, made with
    the key it names in *keys* no more than ``CALL_FRESH_MS`` from *now_ms*, the caller's clock; else the reason.
    It reads no body: whether the body is the signed one is ``verify_call_body``'s check, after this one."""
    parts = credential.split(" ") if isinstance(credential, str) else []
    if len(parts) != 5 or not re.fullmatch(r"[0-9]{1,15} [0-9]{1,15} [0-9a-f]{64}", " ".join(parts[1:4])):
        return [_CALL_SHAPE]
    key = keys.get(parts[0])
    if key is None:
        return ["key_id: no such key"]
    at_ms, signed_bytes = int(parts[1]), int(parts[2])
    mac = _call_mac(key, name, at_ms, signed_bytes, parts[3])
    if not hmac.compare_digest(mac.encode("ascii"), parts[4].encode("utf-8")):
        return ["signature: does not match"]
    if signed_bytes != body_bytes:
        return ["body_bytes: is not the length of this body"]
    if abs(now_ms - at_ms) > CALL_FRESH_MS:
        return [f"at_ms: must be within {CALL_FRESH_MS} ms of the clock here"]
    return []


def verify_call_body(credential: str, body: bytes) -> list[str]:
    """``[]`` when *body* is the one *credential* was made for; else the reason. *credential* is one that
    ``verify_call_header`` answered ``[]`` for: this checks nothing else of it."""
    signed = credential.split(" ")[3]
    if not hmac.compare_digest(hashlib.sha256(body).hexdigest(), signed):
        return ["body_sha256: is not the digest of this body"]
    return []


def verify_call(credential: Any, name: str, body: bytes, keys: Mapping[str, bytes], now_ms: int) -> list[str]:
    """Both checks of a call whose body is already read: ``verify_call_header``, then ``verify_call_body``."""
    return verify_call_header(credential, name, len(body), keys, now_ms) or verify_call_body(credential, body)


# ---- the copy stream: rows, digests and the hash chain ---------------------------------------------------------------

def row_to_wire(row: Mapping[str, Any]) -> dict[str, Any]:
    """A store row (column -> value) as a batch carries it. JSON cannot say bytes, and every message row holds some
    (``display_identity``), so a bytes value travels as ``{"bytes_hex": "<hex>"}``."""
    return {name: {"bytes_hex": bytes(value).hex()} if isinstance(value, (bytes, bytearray, memoryview)) else value
            for name, value in row.items()}


def row_from_wire(row: Mapping[str, Any]) -> dict[str, Any]:
    """The store row a batch's row stands for: ``row_to_wire`` undone."""
    return {name: bytes.fromhex(value["bytes_hex"]) if isinstance(value, dict) and set(value) == {"bytes_hex"}
            else value for name, value in row.items()}


def rows_digest(rows: Sequence[Mapping[str, Any]]) -> str:
    """The digest of *rows* in order: two copies of a session hold the same rows when their digests are equal."""
    digest = hashlib.sha256(_ROWS_DOMAIN)
    for row in rows:
        digest.update(hashlib.sha256(canonical(row)).digest())
    return digest.hexdigest()


def batch_hash(batch: Mapping[str, Any]) -> str:
    """The hash the next batch names as ``prev_hash``. The grant is left out: it authorises the push and is renewed
    between a send and its re-send, so a batch sent twice keeps one hash."""
    body = {name: value for name, value in batch.items() if name != "grant"}
    return hashlib.sha256(_BATCH_DOMAIN + canonical(body)).hexdigest()


def chain_verdict(chain: Sequence[str], batch: Mapping[str, Any]) -> str:
    """Where *batch* stands against *chain*, the batch hashes already accepted for its session and epoch, oldest
    first: ``next`` (it names the head), ``repeat`` (already accepted), ``fork`` (it names a batch that already has
    another successor) or ``gap`` (it names a batch the chain does not hold)."""
    previous, head = batch["prev_hash"], chain[-1] if chain else ""
    if previous == head:
        return "next"
    if batch_hash(batch) in chain:
        return "repeat"
    return "fork" if previous == "" or previous in chain else "gap"


# ---- outbound frames -------------------------------------------------------------------------------------------------

def frame_key(session_id: str, message_uid: str, part: int) -> str:
    """The key of one outbound part: the session, the turn's row and the part number (from 0). The epoch is not in
    it, so a continuation that re-sends the part on another computer sends the same key."""
    errors: list[str] = []
    _ID(session_id, "session_id", errors)
    _ID(message_uid, "message_uid", errors)
    _int(0)(part, "part", errors)
    if errors:
        raise ValueError("; ".join(errors))
    return hashlib.sha256(_FRAME_DOMAIN + canonical([session_id, message_uid, part])).hexdigest()


# ---- switches --------------------------------------------------------------------------------------------------------

def read_switch(name: str, config: Any) -> Any:
    """The value of switch *name* in *config* (the mapping its ``where`` names). Anything but one of its values,
    a missing key included, reads as the default, which is today's path."""
    switch, value = SWITCHES[name], config
    for part in switch["key"].split("."):
        value = value.get(part) if isinstance(value, dict) else None
    if isinstance(value, dict):
        value = value.get(switch.get("or_mapping"))
    if switch["values"] is None:
        errors: list[str] = []
        _HOST(value, name, errors)
        return switch["default"] if errors else value
    return value if any(type(value) is type(x) and value == x for x in switch["values"]) else switch["default"]


# ---- typed definitions (for type checkers; SCHEMAS is what validate() enforces) --------------------------------------

LeaseGrant = TypedDict("LeaseGrant", {
    "v": int, "alg": str, "key_id": str, "session_id": str, "host": str, "epoch": int, "expires_at_ms": int,
    "coordinator_epoch": int, "held_until_ms": int, "hold_reason": str, "signature": str})
RenewCall = TypedDict("RenewCall", {"v": int, "host": str, "grants": list[LeaseGrant]})
#: result "renewed" carries grant; "moved" carries epoch (the current one); "refused" carries reason.
RenewItem = TypedDict("RenewItem", {"session_id": str, "result": str, "grant": LeaseGrant, "epoch": int,
                                    "reason": str}, total=False)
RenewAnswer = TypedDict("RenewAnswer", {"v": int, "coordinator_epoch": int, "answers": list[RenewItem]})
HeldSession = TypedDict("HeldSession", {"session_id": str, "epoch": int})
HeldRun = TypedDict("HeldRun", {"task_id": str, "run_id": int})
RejoinCall = TypedDict("RejoinCall", {"v": int, "host": str, "sessions": list[HeldSession], "runs": list[HeldRun]})
#: answer "yours" carries grant; "moved" carries epoch (the current one).
RejoinSession = TypedDict("RejoinSession", {"session_id": str, "answer": str, "grant": LeaseGrant, "epoch": int},
                          total=False)
RejoinRun = TypedDict("RejoinRun", {"task_id": str, "run_id": int, "answer": str})
RejoinAnswer = TypedDict("RejoinAnswer", {"v": int, "coordinator_epoch": int, "sessions": list[RejoinSession],
                                          "runs": list[RejoinRun]})
CarriedTree = TypedDict("CarriedTree", {"path": str, "repository": str, "branch": str, "ref": str, "commit": str,
                                        "at_ms": int})
CarriedFile = TypedDict("CarriedFile", {"path": str, "size": int, "sha256": str})
NotCarried = TypedDict("NotCarried", {"path": str, "size": int, "kind": str, "reason": str})
CarryManifest = TypedDict("CarryManifest", {"v": int, "at_ms": int, "trees": list[CarriedTree],
                                            "files": list[CarriedFile], "not_carried": list[NotCarried]})
LcmTree = TypedDict("LcmTree", {"whole": bool, "messages": list[dict[str, Any]], "nodes": list[dict[str, Any]],
                                "lifecycle": Optional[dict[str, Any]], "files": dict[str, dict[str, Any]]})
SessionExport = TypedDict("SessionExport", {"session": dict[str, Any], "system_prompt": Optional[str],
                                            "tool_pin": Optional[str], "usage": list[dict[str, Any]],
                                            "lcm": LcmTree}, total=False)
VersionedRow = TypedDict("VersionedRow", {"row_id": int, "version": int, "row": dict[str, Any]})
PushBatch = TypedDict("PushBatch", {
    "v": int, "session_id": str, "host": str, "epoch": int, "base_epoch": int, "base_version": int, "prev_hash": str,
    "after_version": int, "through_version": int, "row_count": int, "rows": list[VersionedRow],
    "session_export": SessionExport, "manifest": CarryManifest, "grant": LeaseGrant})
CopyPosition = TypedDict("CopyPosition", {"v": int, "session_id": str, "host": str, "epoch": int, "head": str,
                                          "version": int, "row_count": int})
PushAnswer = TypedDict("PushAnswer", {"v": int, "result": str, "reason": str, "position": Optional[CopyPosition]})
FrameHeader = TypedDict("FrameHeader", {"v": int, "session_id": str, "epoch": int, "key": str})
MoveNote = TypedDict("MoveNote", {
    "v": int, "session_id": str, "reason": str, "reason_words": str, "from_host": str, "to_host": str,
    "stopped_at_ms": int, "moved_at_ms": int, "epoch": int, "previous_epoch": int, "last_saved_step": int,
    "last_saved_what": str, "last_saved_at_ms": int, "unrecorded_call": str, "manifest": Optional[CarryManifest]})
EpochReadAnswer = TypedDict("EpochReadAnswer", {"v": int, "coordinator_epoch": int, "coordinator": str})
EpochRaiseCall = TypedDict("EpochRaiseCall", {"v": int, "coordinator_epoch": int, "coordinator": str, "why": str})
EpochRaiseAnswer = TypedDict("EpochRaiseAnswer", {"v": int, "raised": bool, "coordinator_epoch": int,
                                                  "coordinator": str})

#: shape name -> its TypedDict, in SCHEMAS' order.
TYPES: dict[str, Any] = {
    "lease_grant": LeaseGrant, "renew_call": RenewCall, "renew_answer": RenewAnswer, "rejoin_call": RejoinCall,
    "rejoin_answer": RejoinAnswer, "push_batch": PushBatch, "copy_position": CopyPosition,
    "push_answer": PushAnswer, "carry_manifest": CarryManifest,
    "frame_header": FrameHeader, "move_note": MoveNote, "epoch_read_answer": EpochReadAnswer,
    "epoch_raise_call": EpochRaiseCall, "epoch_raise_answer": EpochRaiseAnswer,
}