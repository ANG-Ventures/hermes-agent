"""One agent request. Only the store knows whether a keyed change committed."""
import logging
import time
import urllib.error
import uuid

from . import hindsight_backend as hs

# Never probe or fall back to memory-delete: old stores erase even on inspect.
_ROUTE = "/ext/fleet/memory-change"
_RETIRE = "/ext/fleet/retire"
_BUSY = ("not applied: this memory is still being written", "not applied: the save queue is busy",
         "not applied: another transaction holds this memory")
_STOPPED = "call stopped or out of time"


def _no(why):
    return {"error": f"not applied: {why}"}


def _guard(provider, client, doc, until):
    remaining = until - time.monotonic()
    if remaining <= 0 or hs.is_interrupted():
        return _STOPPED
    if doc:
        try:
            if client._on_queue(doc, "SELECT 1 " + client._QUEUED + "status IN ('pending','inflight')",
                                timeout=remaining):
                return "a save of this document is queued on this machine"
        except Exception:
            return "cannot check the local save queue"
    if provider._replay_at is not None or provider._window_open():
        return "maintenance window; no hold or replay"
    if provider._is_breaker_open():
        return "store unavailable"
    if hs.is_interrupted() or time.monotonic() >= until:
        return _STOPPED
    return ""


def _inspect(client, mid, until):
    snap = client._request("POST", _ROUTE, body={"bank_id": client.bank, "id": mid, "action": "inspect"},
                           atomic=True, deadline=until)
    if (not isinstance(snap, dict) or not all(isinstance(snap.get(k), str) and snap[k] for k in ("document_id", "generation"))
            or not mid.startswith("fact:") and snap["document_id"] != mid
            or any(type(snap.get(k)) is not bool for k in ("hard", "stored"))
            or any(type(snap.get(k)) is not int or snap[k] < 0 for k in ("queued", "facts", "live"))):
        raise ValueError("invalid inspection")
    return snap


def _receipt(answer, request):
    return (isinstance(answer, dict) and all(answer.get(k) == request[k] for k in ("operation_key", "generation", "action"))
            and answer.get("stored") is True and answer.get("erased") is (request["action"] == "erase")
            and type(answer.get("facts")) is int and answer["facts"] >= 0
            and type(answer.get("queued_dropped")) is int and answer["queued_dropped"] == 0)


def _poll(client, request, until):
    lookup = {**{k: request[k] for k in ("operation_key", "bank_id", "id")}, "action": "receipt"}
    while (now := time.monotonic()) < until and not hs.is_interrupted():
        try:
            answer = client._request("POST", _ROUTE, body=lookup, atomic=True, deadline=min(until, now + 2))
            if _receipt(answer, request):
                return answer
        except Exception:  # a failed read says nothing about the write
            pass
        time.sleep(max(0, min(hs._DELETE_POLL_S, until - time.monotonic())))
    return None


def _refusal(client, error, *, keyed=True):
    # Never forward a server body: validation errors can quote the input.
    if error.code == 400 and client._detail(error) == "invalid reason":
        return "store refused the reason"
    if error.code == 404:
        if client._object_missing(error):
            return "memory not found"
        if keyed:
            return "this store has no keyed route"
    if error.code == 409:
        reason = client._answer(error).get("reason")
        if reason == "nothing":
            return "this memory has no live fact to forget; delete removes it"
        if reason == "hard":
            return "scrubbed memory cannot be forgotten"
        if reason == "changed":
            return "memory changed since inspection"
    if error.code == 503 and client._detail(error).startswith("not applied"):
        return "store refused the change (HTTP 503)"
    if 300 <= error.code < 500 and error.code != 408:
        return f"store refused the request (HTTP {error.code})"
    return ""


def _keyed(provider, client, doc, body, until, *, batch):
    # Reserve part of the remaining wait for receipt reads even if the reply stalls.
    while True:
        if why := _guard(provider, client, doc, until):
            return _no(why)
        now = time.monotonic()
        try:
            answer = client._request("POST", _ROUTE, body=body, atomic=True, deadline=now + (until - now) * .8)
            if _receipt(answer, body):
                break
        except urllib.error.HTTPError as e:
            if e.code == 409 and client._detail(e).startswith(_BUSY) and client._answer(e).get("reason") in (None, "queue"):
                if time.monotonic() + hs._DELETE_POLL_S >= until:
                    return _no("store busy; try again later")
                time.sleep(hs._DELETE_POLL_S)
                continue
            if e.code == 409 and body.get("linked") and client._answer(e).get("reason") == "live":
                return {"results": [{"id": body["id"], "outcome": "kept_live"}], "deleted": 0}
            if batch and body["action"] == "hide" and e.code == 409 and client._answer(e).get("reason") == "nothing":
                return {"results": [{"id": body["id"], "outcome": "already_forgotten"}], "forgotten": 0,
                        "already_forgotten": 1}
            if why := _refusal(client, e):
                return _no(why)
        except Exception:
            pass  # lost answer: only receipt reads from here on
        answer = _poll(client, body, until)
        if not answer:
            return {"error": "unconfirmed, nothing more will be sent", "operation_key": body["operation_key"]}
        break
    erase = body["action"] == "erase"
    count = "deleted" if erase else "forgotten"
    changed = erase or answer["facts"] > 0
    row = {"id": body["id"], "outcome": count if changed else "nothing_changed", "facts": answer["facts"]}
    receipt = {k: answer[k] for k in ("operation_key", "generation", "action", "facts", "stored", "erased", "queued_dropped")}
    return {"results": [row], count: int(changed), "receipt": receipt, **({"irreversible": True} if erase else {})}


def _restore(client, doc, until):
    # The typed route commits each eligible fact separately. It has no key or receipt.
    try:
        answer = client._request("POST", _RETIRE, atomic=True, deadline=until,
                                 body={"bank_id": client.bank, "document_id": doc, "restore": True})
        if (isinstance(answer, dict) and answer.get("document_id") == doc and isinstance(answer.get("restored"), list)
                and all(isinstance(i, str) for i in answer["restored"])):
            n = len(answer["restored"])
            return {"id": doc, "facts": n, "result": "restored" if n else "nothing eligible to restore"}
    except urllib.error.HTTPError as e:
        if why := _refusal(client, e, keyed=False):
            return _no(why)
    except Exception:
        pass
    return {"error": "restore unconfirmed, nothing more will be sent; check the document for partial changes"}


class _LimitReached(Exception):
    pass


def _admit(provider, entry, until):
    # Serialize count + fsync across providers/processes. Never lock across HTTP.
    budget = entry["budget"]

    def stop():
        return hs.is_interrupted() or time.monotonic() >= until

    def check_budget():
        if stop():
            raise TimeoutError
        if provider._velocity_count(budget, strict=True) >= provider._destructive_cfg[f"max_{budget}_per_hour"]:
            raise _LimitReached
        if stop():
            raise TimeoutError

    try:
        provider._ledger_append({**entry, "outcome": "sent", "rows": 1}, stop=stop, before_write=check_budget)
    except _LimitReached:
        return f"hourly {budget} limit reached"
    except TimeoutError:
        return _STOPPED
    except Exception:
        return "cannot read or append the destructive ledger"
    return ""


def _validate(provider, args, mid, delete, restore, forced):
    allowed = {"memory_id"} if delete else {"memory_id", "reason", "restore"}
    if not isinstance(mid, str) or not mid.strip() or set(args) - allowed:
        return _no("one memory per call; supply memory_id only, with optional forget reason or restore")
    if type(restore) is not bool or not isinstance(args.get("reason", ""), str):
        return _no("restore must be boolean and reason must be text")
    if restore and mid.startswith("fact:"):
        return _no("restore needs a document id and affects all its eligible forgotten facts")
    if delete and (why := provider._cap_check("delete", 1, force=forced, can_force=False)):
        return _no(why)
    return None


def _request_body(bank, entry, generation, args, version):
    delete = entry["op"] == "delete"
    body = {"action": "erase" if delete else "hide", "id": entry["id"], "bank_id": bank,
            "generation": generation, "operation_key": str(uuid.uuid4())}
    if version:
        body["version"] = version
    if "linked_to" in entry:
        body["linked"] = True
    if not delete:
        body["reason"] = (args.get("reason") or "superseded").replace("\n", " ")[:120]
    return body


def _outcome(result):
    if error := result.get("error"):
        return "unconfirmed" if "unconfirmed" in error else "fail"
    if result.get("results") and result["results"][0]["outcome"] == "kept_live":
        return "kept_live"
    return "already_forgotten" if result.get("already_forgotten") else "ok"


def change_one(provider, client, tool, args, *, version=None, linked_to=None, forced=False, mode="id", deadline=None, batch=False):
    delete = tool == "memory_delete"
    mid, restore = args.get("memory_id"), args.get("restore", False)
    if refusal := _validate(provider, args, mid, delete, restore, forced):
        return refusal
    until = time.monotonic() + hs._DELETE_WAIT_S
    if deadline is not None:
        until = min(until, deadline)
    if why := _guard(provider, client, None if mid.startswith("fact:") else mid, until):
        return _no(why)
    try:
        snap = _inspect(client, mid, until)
    except urllib.error.HTTPError as e:
        refusal = _refusal(client, e)
        if not refusal and 500 <= e.code < 600:
            provider._record_failure()
        return _no(refusal or f"inspection failed (HTTP {e.code})")
    except Exception:
        provider._record_failure()
        return _no("store inspection failed")
    doc = snap["document_id"]
    if why := _guard(provider, client, doc, until):
        return _no(why)
    if snap["queued"] or not snap["stored"]:
        return _no("still being written at the store" if snap["queued"] else "document not found")
    if not delete and not restore and snap["hard"]:
        return _no("scrubbed memory cannot be forgotten")
    budget = "delete" if delete else "forget"
    entry = {"op": "restore" if restore else budget, "budget": budget, "mode": mode, "id": mid}
    if forced:
        entry["force"] = True
    if linked_to:
        entry["linked_to"] = linked_to
    if mid.startswith("fact:"):
        entry["document_id"] = doc
    if not restore:
        body = _request_body(client.bank, entry, snap["generation"], args, version)
        entry["operation_key"] = body["operation_key"]
    if why := _admit(provider, entry, until):
        return _no(why)
    if restore:
        why = _guard(provider, client, doc, until)
        result = _no(why) if why else _restore(client, doc, until)
    else:
        result = _keyed(provider, client, doc, body, until, batch=batch)
    error = result.get("error", "")
    outcome = _outcome(result)
    if outcome == "unconfirmed":
        provider._record_failure()
    elif not error:
        provider._record_success()
    try:
        provider._ledger_append({**entry, "outcome": outcome, "rows": 0, **({"error": error} if error else {})},
                                stop=lambda: hs.is_interrupted() or time.monotonic() >= until)
    except Exception:
        logging.getLogger(__name__).warning("Hindsight outcome not logged; sent attempt still counts")
        result["warning"] = "ledger outcome append failed; attempt counted"
    return {"tool": tool, **result}
