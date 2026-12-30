"""Operator only: plant one synthetic captured turn, prove fact isolation, then erase it.

Run as a module in the Aegis profile environment. Without --apply-aegis no
profile is opened. On failure stop; use the printed document ID and ledger to
reconcile before cleanup. Never print server responses or stored text.
"""
import argparse
import json
import time
import uuid

from . import Mem0MemoryProvider, atomic_delete, capture_queue


BEFORE, AFTER = "solar", "tidal"


class _ProbeProvider(Mem0MemoryProvider):
    def _get_capture_pipeline(self):
        # initialize() must not start draining other agents' pending turns.
        # The planted turn goes straight to the drain's synchronous add below.
        return None


class _Stop(Exception):
    pass


def _check(ok, why):
    if not ok:
        raise _Stop(why)


def _inspect(client, mid):
    return atomic_delete._inspect(client, mid, time.monotonic() + 30)


def _live(client, doc):
    rows, complete = client._facts(document_id=doc, cap=25)
    _check(complete and all(f["document_id"] == doc for f in rows), "unexpected document selection")
    ids = {"fact:" + str(uuid.UUID(f["id"])) for f in rows}
    _check(len(ids) == len(rows), "duplicate fact")
    return ids


def _change(provider, client, mid, action, count):
    tool = "memory_delete" if action == "erase" else "memory_forget"
    result = json.loads(provider.handle_tool_call(tool, {"memory_id": mid}))
    _check(not result.get("error") and not result.get("warning"), f"{action} not confirmed; check ledger")
    row, = result["results"]
    receipt = result["receipt"]
    _check(row["id"] == mid and receipt["action"] == action and receipt["facts"] == count, "wrong change")
    key = str(uuid.UUID(receipt["operation_key"]))
    print(f"{action} operation_key={key}", flush=True)
    read = client._request("POST", atomic_delete._ROUTE, atomic=True, body={
        "bank_id": client.bank, "id": mid, "action": "receipt", "operation_key": key})
    _check(all(read.get(k) == v for k, v in receipt.items()), "receipt mismatch")


def _run():
    p = _ProbeProvider()
    _check(p._hermes_home().resolve().parts[-2:] == ("profiles", "aegis"), "not the Aegis home")
    session = "aegis-drill-" + uuid.uuid4().hex
    p.initialize(session)
    _check(p._agent_id == "aegis" and p._pin_user_id and p._atomic_delete() and p._curates()
           and p._destructive_enabled and (p._config or {}).get("destructive_tools_enabled") is True
           and not p._window_open(), "need writable pinned Aegis, both keyed flags and no maintenance")
    client = p._get_client()
    status = client._request("GET", "/ext/fleet/status")
    _check(status.get("fleet_records") in ("write", "read") and not status.get("read_only"), "store not ready")
    restore = status["fleet_records"] == "read"
    for op, needed in (("forget", 3 if restore else 1), ("delete", 1)):
        _check(p._velocity_count(op, strict=True) + needed <= p._destructive_cfg[f"max_{op}_per_hour"], "hourly budget")

    label = session[-10:]
    user = (f"The test observatory {label} runs on solar power.\n"
            f"The test museum {label} closes every Tuesday.\n"
            f"The test ferry {label} has a blue hull.")
    answer = "Noted."
    doc = capture_queue.idem_key(session, 1, user, answer, host=client._target)
    empty = _inspect(client, doc)
    _check(not empty["stored"] and not empty["queued"] and not empty["facts"], "document collision")
    print(f"probe_document={doc}", flush=True)
    filters = p._write_filters()
    filters["metadata"]["capture_idem"] = doc
    client.add([{"role": "user", "content": user}, {"role": "assistant", "content": answer}], **filters)
    ids = _live(client, doc)
    snap = _inspect(client, doc)
    _check(snap["stored"] and not snap["queued"] and 2 <= len(ids) == snap["live"] == snap["facts"] <= 25,
           "need a completed multi-fact capture")
    first, second = sorted(ids)[:2]
    _change(p, client, first, "hide", 1)
    _check(_live(client, doc) == ids - {first} and _inspect(client, first)["live"] == 0, "sibling mismatch")
    print(f"before={len(ids)} hidden=1 siblings_live={len(ids) - 1}", flush=True)
    if restore:
        _change(p, client, second, "hide", 1)
        _check(_live(client, doc) == ids - {first, second}, "second hide mismatch")
        back = json.loads(p.handle_tool_call("memory_forget", {"memory_id": first, "restore": True}))
        _check(back.get("result") == "restored" and back["facts"] == 1 and not back.get("warning")
               and _live(client, doc) == ids - {second} and _inspect(client, second)["live"] == 0,
               "selective restore mismatch")
    _change(p, client, doc, "erase", len(ids))
    gone = _inspect(client, doc)
    _check(not any(gone[k] for k in ("stored", "facts", "live", "queued")), "cleanup incomplete")
    print(f"PASS siblings_intact=1 selective_restore={'1' if restore else 'OFF'} cleanup=1")


def _found(provider, label):
    """The words BEFORE and AFTER of the made-up memory that a search shows now."""
    said = json.loads(provider.handle_tool_call("memory_search", {"query": f"what powers the test observatory {label}"}))
    _check("error" not in said, "the search failed")
    rows = said.get("results", [])
    texts = [f["memory"] for r in rows for f in (r, *r.get("same_document", ())) if label in f["memory"]]
    return {w for w in (BEFORE, AFTER) if any(w in x for x in texts)}


def _run_edit():
    """One made-up save: edited, searched, read back with its history, undone, erased."""
    p = _ProbeProvider()
    _check(p._hermes_home().resolve().parts[-2:] == ("profiles", "aegis"), "not the Aegis home")
    p.initialize("aegis-edit-" + uuid.uuid4().hex)
    _check(p._agent_id == "aegis" and p._pin_user_id and p._updates() and p._destructive_enabled and not p._window_open(),
           "need writable pinned Aegis, hindsight_update with hindsight_atomic_delete, and no maintenance")
    client = p._get_client()
    for op in ("forget", "delete"):
        _check(p._velocity_count(op, strict=True) + 2 <= p._destructive_cfg[f"max_{op}_per_hour"], "hourly budget")
    label = "zq" + uuid.uuid4().hex[:10]
    text = f"The test observatory {label} runs on {{}} power."
    old, = {r["id"] for r in client.add([{"role": "user", "content": text.format(BEFORE)}], **p._write_filters("deliberate"),
                                        infer=False, wait=True)["results"]}
    print(f"probe_document={old}", flush=True)
    _check(_found(p, label) == {BEFORE}, "the planted memory is not found")
    said = json.loads(p.handle_tool_call("memory_update", {"memory_id": old, "text": text.format(AFTER), "reason": "probe"}))
    _check(said.get("updated") == 1 and not said.get("warning"), "edit not confirmed; check ledger")
    new = said["results"][0]["new_id"]
    print(f"replace operation_key={said['receipt']['operation_key']} new_document={new}", flush=True)
    _check(_found(p, label) == {AFTER}, "the search does not show the new text alone")
    past = client.history(old)
    _check([e["event"] for e in past["events"]] == ["EDIT"] and past["events"][0]["actor"] == "aegis"
           and BEFORE in past["memories"][old]["text"] and AFTER in past["memories"][new]["text"], "the history lacks a text or the actor")
    until = time.monotonic() + 120
    while _inspect(client, new)["queued"]:   # an undo waits for the new text's extraction
        _check(time.monotonic() < until, "the new text is still being extracted")
        time.sleep(1)
    _check(_found(p, label) == {AFTER}, "the extraction changed what is found")
    back = json.loads(p.handle_tool_call("memory_forget", {"memory_id": old, "restore": True}))
    _check(back.get("result") == "restored" and back.get("hidden_id") == new and not back.get("warning"), "undo not confirmed; check ledger")
    print(f"undo operation_key={back['receipt']['operation_key']}", flush=True)
    _check(_found(p, label) == {BEFORE}, "the undo did not bring back the old text alone")
    for mid in (new, old):
        gone = json.loads(p.handle_tool_call("memory_delete", {"memory_id": mid}))
        left = _inspect(client, mid)
        _check(gone.get("deleted") == 1 and not any(left[k] for k in ("stored", "facts", "live", "queued")), "cleanup incomplete")
    _check(not _found(p, label), "cleanup incomplete")
    print("PASS edit=1 old_hidden=1 history=2 undo=1 cleanup=2")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--apply-aegis", action="store_true", help="retain, hide and erase the synthetic turn")
    parser.add_argument("--edit", action="store_true", help="with --apply-aegis: prove memory_update on one made-up save instead")
    args = parser.parse_args(argv)
    if not args.apply_aegis:
        print("OFF: pass --apply-aegis to write one synthetic turn")
        return 0
    try:
        _run_edit() if args.edit else _run()
    except Exception as exc:  # health: allow BLE001 -- operator output must not include a response body or stored text
        print("STOP:", str(exc) if isinstance(exc, _Stop) else type(exc).__name__, "— reconcile before cleanup")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
