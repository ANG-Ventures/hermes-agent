"""Fabric wire contracts against their vectors (card t_0b4248fa): every shape, the grant's signature, the copy
stream's hash chain, the outbound frame key and the switch defaults."""
from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from fabric.contracts import wire

VECTORS = json.loads((Path(wire.__file__).parent / "vectors.json").read_text(encoding="utf-8"))
KEYS = {key_id: text.encode("utf-8") for key_id, text in VECTORS["keys"].items()}
SHAPES = VECTORS["shapes"]
KNOWN = VECTORS["known"]
GRANT = SHAPES["lease_grant"]["valid"]
BATCH = SHAPES["push_batch"]["valid"]
MISMATCH = ["signature: does not match"]


def _at(value, path):
    """The container and last key that dotted *path* names inside *value* (list indexes are numbers)."""
    *parents, last = [int(part) if part.isdigit() else part for part in path.split(".")]
    for part in parents:
        value = value[part]
    return value, last


def _changed(shape, entry):
    value = copy.deepcopy(SHAPES[shape]["valid"])
    for path, new in entry.get("set", {}).items():
        holder, last = _at(value, path)
        holder[last] = new
    for path in entry.get("drop", []):
        holder, last = _at(value, path)
        del holder[last]
    return value


def _invalid(verify):
    return [pytest.param(shape, entry, id=f"{shape}: {entry['name']}")
            for shape, vectors in SHAPES.items() for entry in vectors["invalid"]
            if bool(entry.get("verify")) is verify]


def test_every_shape_has_a_schema_a_type_and_vectors():
    assert set(SHAPES) == set(wire.SCHEMAS) == set(wire.TYPES)
    for shape, vectors in SHAPES.items():
        assert set(wire.TYPES[shape].__annotations__) == set(wire.SCHEMAS[shape]), shape
        assert set(vectors["valid"]) == set(wire.SCHEMAS[shape]), shape
        assert sum(1 for entry in vectors["invalid"] if not entry.get("verify")) >= 2, shape


@pytest.mark.parametrize("shape", sorted(SHAPES))
def test_the_valid_vector_passes(shape):
    assert wire.validate(shape, SHAPES[shape]["valid"]) == []


@pytest.mark.parametrize("shape, entry", _invalid(verify=False))
def test_an_invalid_vector_is_rejected_for_its_reason(shape, entry):
    assert wire.validate(shape, _changed(shape, entry)) == [entry["reason"]]


@pytest.mark.parametrize("shape, entry", _invalid(verify=True))
def test_a_well_formed_grant_that_does_not_verify_is_refused_for_its_reason(shape, entry):
    grant = _changed(shape, entry)
    assert wire.validate("lease_grant", grant) == []
    assert wire.verify_grant(grant, KEYS) == [entry["reason"]]


def test_what_json_cannot_say_is_not_a_shape():
    not_json = ["value: must be JSON (string keys; no NaN, bytes or other types)"]
    batch = copy.deepcopy(BATCH)
    batch["rows"][0]["row"]["timestamp"] = float("nan")
    assert wire.validate("push_batch", batch) == not_json
    assert wire.validate("lease_grant", dict(GRANT, hold_reason=b"")) == not_json
    # json.dumps writes the key 9 as "9" but sorts it as a number: the hash would change once the row had been sent.
    numbered = dict(BATCH["rows"][0]["row"], display_metadata={9: "a", 10: "b"})
    assert wire.validate("push_batch", dict(BATCH, rows=[dict(BATCH["rows"][0], row=numbered)], row_count=1)) == not_json
    with pytest.raises(TypeError, match="keys must be strings"):
        wire.rows_digest([numbered])
    assert wire.validate("lease_grant", [GRANT]) == ["value: must be an object"]


def test_canonical_bytes_are_fixed():
    known = KNOWN["canonical"]
    assert wire.canonical(known["value"]).decode("ascii") == known["text"]
    assert wire.canonical(dict(reversed(list(known["value"].items())))) == wire.canonical(known["value"])


# ---- the lease grant's signature

def _fields(grant):
    return {name: value for name, value in grant.items() if name not in ("v", "alg", "key_id", "signature")}


def test_signing_the_vector_fields_gives_the_vector_signature():
    assert wire.sign_grant(_fields(GRANT), "test-1", KEYS["test-1"]) == GRANT
    assert wire.verify_grant(GRANT, KEYS) == []


def test_a_grant_signed_with_another_key_fails():
    forged = wire.sign_grant(_fields(GRANT), "test-1", KEYS["test-2"])
    assert forged["signature"] != GRANT["signature"]
    assert wire.verify_grant(forged, {"test-1": KEYS["test-1"]}) == MISMATCH
    assert wire.verify_grant(forged, {"test-1": KEYS["test-2"]}) == []
    assert wire.verify_grant(GRANT, {"test-2": KEYS["test-2"]}) == ["key_id: no such key"]


def test_a_grant_with_any_one_field_changed_fails():
    other = {"v": 2, "alg": "ed25519", "key_id": "test-2", "session_id": GRANT["session_id"] + "x",
             "host": "ci-box", "epoch": GRANT["epoch"] + 1, "expires_at_ms": GRANT["expires_at_ms"] + 1,
             "coordinator_epoch": GRANT["coordinator_epoch"] + 1, "held_until_ms": GRANT["expires_at_ms"],
             "hold_reason": "2-hour build"}
    assert set(other) == set(GRANT) - {"signature"}
    for name, value in other.items():
        assert wire.verify_grant(dict(GRANT, **{name: value}), KEYS) != [], name
    still_well_formed = ("key_id", "session_id", "host", "epoch", "expires_at_ms", "coordinator_epoch")
    for name in still_well_formed:
        assert wire.verify_grant(dict(GRANT, **{name: other[name]}), KEYS) == MISMATCH, name
    held = dict(GRANT, held_until_ms=other["held_until_ms"], hold_reason=other["hold_reason"])
    assert wire.validate("lease_grant", held) == []
    assert wire.verify_grant(held, KEYS) == MISMATCH


def test_a_short_key_signs_and_checks_nothing():
    with pytest.raises(ValueError, match="at least 32 bytes"):
        wire.sign_grant(_fields(GRANT), "test-1", b"too short")
    with pytest.raises(ValueError, match="at least 32 bytes"):
        wire.verify_grant(GRANT, {"test-1": b"too short"})


# ---- the credential of a door call

CALL = KNOWN["call"]


def _verify_call(**changed):
    call = {**CALL, "now_ms": CALL["at_ms"], **changed}
    return wire.verify_call(call["credential"], call["call"], call["body"].encode("ascii"), KEYS, call["now_ms"])


def test_signing_the_vector_call_gives_the_vector_credential_and_it_verifies_for_a_minute_either_way():
    key_id = CALL["key_id"]
    assert wire.sign_call(CALL["call"], CALL["body"].encode("ascii"), CALL["at_ms"], key_id, KEYS[key_id]) \
        == CALL["credential"]
    assert _verify_call() == []
    for now_ms in (CALL["at_ms"] + wire.CALL_FRESH_MS, CALL["at_ms"] - wire.CALL_FRESH_MS):
        assert _verify_call(now_ms=now_ms) == []
    with pytest.raises(ValueError, match="at least 32 bytes"):
        wire.verify_call(CALL["credential"], CALL["call"], b"", {key_id: b"too short"}, CALL["at_ms"])


@pytest.mark.parametrize("entry", CALL["refused"], ids=lambda entry: entry["name"])
def test_a_call_whose_credential_does_not_verify_is_refused_for_its_reason(entry):
    assert _verify_call(**entry["set"]) == [entry["reason"]]
    not_ascii = " ".join(CALL["credential"].split(" ")[:4] + ["caf\u00e9"])     # a mac that is not ASCII
    assert _verify_call(credential=not_ascii) == MISMATCH


@pytest.mark.parametrize("entry", CALL["refused"], ids=lambda entry: entry["name"])
def test_a_call_is_refused_before_its_body_is_read_unless_only_the_body_is_wrong(entry):
    """The caller is known from the header and the body's stated length: every refusal but the one of a body that
    is not the signed one, at the signed length, is given with no byte of the body."""
    call = {**CALL, "now_ms": CALL["at_ms"], **entry["set"]}
    unread = wire.verify_call_header(call["credential"], call["call"], len(call["body"]), KEYS, call["now_ms"])
    if entry["reason"].startswith("body_sha256"):
        assert unread == []
        assert wire.verify_call_body(call["credential"], call["body"].encode("ascii")) == [entry["reason"]]
    else:
        assert unread == [entry["reason"]]
    assert wire.verify_call_header(CALL["credential"], CALL["call"], len(CALL["body"]), KEYS, CALL["at_ms"]) == []
    assert wire.verify_call_body(CALL["credential"], CALL["body"].encode("ascii")) == []


# ---- the copy stream

def _next_batch(previous, uid):
    """A batch that follows *previous*: one new row, written after the version *previous* runs to."""
    at, last = previous["through_version"] + 1, previous["rows"][-1]
    return dict(previous, prev_hash=wire.batch_hash(previous), after_version=at - 1, through_version=at,
                row_count=previous["row_count"] + 1,
                rows=[{"row_id": last["row_id"] + 1, "version": at, "row": dict(last["row"], message_uid=uid)}])


def test_digests_and_the_batch_hash_are_fixed():
    rows = KNOWN["rows"]
    assert wire.rows_digest(rows) == KNOWN["rows_digest"]
    assert wire.rows_digest([]) == KNOWN["no_rows_digest"]
    assert wire.batch_hash(BATCH) == KNOWN["push_batch_hash"]
    rewritten = [dict(rows[0], content="rewritten by a compaction"), rows[1]]
    assert len({wire.rows_digest(rows), wire.rows_digest(rewritten), wire.rows_digest(rows[::-1]),
                wire.rows_digest(rows[:1])}) == 4


def test_a_row_with_bytes_travels_as_hex_and_comes_back_as_bytes():
    carried = KNOWN["wire_row"]
    stored = wire.row_from_wire(carried)
    assert stored == dict(carried, display_identity=bytes.fromhex("00ff10a3"))
    assert wire.row_to_wire(stored) == wire.row_to_wire(dict(stored, display_identity=memoryview(b"\x00\xff\x10\xa3"))) \
        == carried
    assert wire.validate("push_batch", dict(BATCH, rows=[dict(BATCH["rows"][0], row=carried)], row_count=1)) == []
    # A text column that holds the same JSON is text: only a bytes value was ever turned into the object.
    text = dict(stored, content=json.dumps(carried["display_identity"]))
    assert wire.row_from_wire(wire.row_to_wire(text)) == text


def test_a_compaction_is_a_batch_of_the_rows_it_wrote():
    """In-place compaction archives a row (active 0) and writes its copy under the same message_uid: the uid names
    the message, the row id names the row. The batch after it carries the archived rows and the copies, not the
    session."""
    kept, at = BATCH["rows"][3], BATCH["through_version"]
    archived = [dict(entry, version=at + 1, row=dict(entry["row"], active=0, compacted=1)) for entry in BATCH["rows"]]
    copies = [{"row_id": 5, "version": at + 2, "row": dict(kept["row"], message_uid="e" * 32, role="user",
                                                           content="[CONTEXT COMPACTION] summary")},
              {"row_id": 6, "version": at + 2, "row": kept["row"]}]
    after = dict(BATCH, prev_hash=wire.batch_hash(BATCH), after_version=at, through_version=at + 2, row_count=6,
                 rows=archived + copies)
    assert [entry["row"]["message_uid"] for entry in after["rows"]].count(kept["row"]["message_uid"]) == 2
    assert wire.validate("push_batch", after) == []
    # A version does not see a delete, so a batch that carries no row still says how many the session holds.
    assert wire.validate("push_batch", dict(after, after_version=at + 2, rows=[], row_count=5)) == []


def test_three_chained_batches_verify_and_a_gap_a_fork_and_a_repeat_are_named():
    second = _next_batch(BATCH, "uid-second")
    third = _next_batch(second, "uid-third")
    batches = [BATCH, second, third]
    chain = []
    for batch in batches:
        assert wire.validate("push_batch", batch) == []
        assert wire.chain_verdict(chain, batch) == "next"
        chain.append(wire.batch_hash(batch))
    assert len(set(chain)) == 3

    assert wire.chain_verdict(chain[:1], batches[2]) == "gap"       # the middle batch never arrived
    assert wire.chain_verdict([], batches[1]) == "gap"

    rival = _next_batch(BATCH, "uid-rival")                         # names the same previous batch as `second`
    assert rival["prev_hash"] == batches[1]["prev_hash"]
    assert wire.chain_verdict(chain[:2], rival) == "fork"
    assert wire.chain_verdict(chain, rival) == "fork"
    second_first = dict(BATCH, manifest=dict(BATCH["manifest"], at_ms=BATCH["manifest"]["at_ms"] + 1))
    assert wire.chain_verdict(chain, second_first) == "fork"

    assert wire.chain_verdict(chain, batches[1]) == "repeat"
    renewed = wire.sign_grant(dict(_fields(GRANT), expires_at_ms=GRANT["expires_at_ms"] + 15000), "test-1",
                              KEYS["test-1"])
    resent = dict(batches[1], grant=renewed)
    assert wire.batch_hash(resent) == chain[1]
    assert wire.chain_verdict(chain, resent) == "repeat"


# ---- outbound frames

def test_a_resent_part_has_the_first_key_and_two_parts_differ():
    first, second = KNOWN["frame_keys"]
    session, row = first["session_id"], first["message_uid"]
    assert wire.frame_key(session, row, 0) == first["digest"]
    assert wire.frame_key(session, row, 1) == second["digest"] != first["digest"]
    # A continuation re-sends part 0 on another computer under a higher epoch: the header changes, the key does not.
    sent = dict(SHAPES["frame_header"]["valid"], session_id=session, key=wire.frame_key(session, row, 0))
    resent = dict(sent, epoch=sent["epoch"] + 1, key=wire.frame_key(session, row, 0))
    assert wire.validate("frame_header", sent) == wire.validate("frame_header", resent) == []
    assert resent["key"] == sent["key"] == first["digest"]
    assert len({first["digest"], second["digest"], wire.frame_key(session, row + "x", 0),
                wire.frame_key(session + "x", row, 0)}) == 4
    for part in (-1, True, "0", 0.0):
        with pytest.raises(ValueError, match="part: must be a whole number >= 0"):
            wire.frame_key(session, row, part)


# ---- switches

def test_every_switch_defaults_to_todays_path():
    assert {name: wire.read_switch(name, {}) for name in wire.SWITCHES} == {
        "placement.sessions": "local", "carry": False, "hold": False, "brake": False, "paced_recovery": False,
        "runs_on": None, "dispatch.local_slot": True}
    for name, switch in wire.SWITCHES.items():
        assert wire.read_switch(name, None) == switch["default"], name
        assert switch["values"] is None or switch["default"] in switch["values"], name


@pytest.mark.parametrize("row", VECTORS["switches"], ids=lambda row: f"{row['name']} {json.dumps(row['config'])}")
def test_a_switch_reads_as_its_vector_says(row):
    value = wire.read_switch(row["name"], row["config"])
    assert value == row["value"] and type(value) is type(row["value"])


# ---- the file hermes-home vendors

def test_the_wire_file_runs_alone_on_a_bare_interpreter():
    """hermes-home runs a byte-identical copy of this one file under a system Python with nothing installed:
    no site-packages (-S), no environment (-I), and no package around it."""
    script = (
        "import importlib.util, json, sys\n"
        "spec = importlib.util.spec_from_file_location('fabric_contracts', sys.argv[1])\n"
        "wire = importlib.util.module_from_spec(spec); spec.loader.exec_module(wire)\n"
        "grant, key = json.loads(sys.argv[2]), sys.argv[3].encode()\n"
        "print(json.dumps([wire.verify_grant(grant, {'test-1': key}), wire.verify_grant(grant, {'test-1': key[::-1]})]))\n"
    )
    done = subprocess.run([sys.executable, "-I", "-S", "-c", script, wire.__file__, json.dumps(GRANT),
                           VECTORS["keys"]["test-1"]], capture_output=True, text=True, timeout=30, cwd=os.sep, check=False)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == [[], MISMATCH]