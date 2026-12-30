"""One agent request. Only the store knows whether a keyed change committed."""
import logging
import time
import urllib.error
import uuid

from . import hindsight_backend as hs

# Never probe or fall back to memory-delete: old stores erase even on inspect.
_ROUTE = "/ext/fleet/memory-change"
_RETIRE = "/ext/fleet/retire"
_WRITING = "this memory is still being written; ask again when the write has ended"
# How the store words "nothing was changed, ask again" (its 409), and what the agent is told once this call stops asking.
_BUSY = {"not applied: this memory is still being written": _WRITING,
         "not applied: the save queue is busy": "the store's save queue is busy; ask again later",
         "not applied: another transaction holds this memory": "another transaction holds this memory; ask again later"}
_STOPPED = "call stopped or out of time"
_ANSWER_S = 11.0     # the store gives up on a lock after 10 s and then says so: hang up no earlier
_LAST_TRY_S = 12.0   # with less of the call left nothing is sent again: its answer, or its receipt, would come too late
OFF = "not applied: restore is switched off at the store and nothing was restored; an operator has to switch it on"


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


def _never_ends(answer):
    """What the agent is told of a save that no wait ends; "" while the store names none (an older one names no states)."""
    saves = answer.get("open_saves")
    state = next((s for s in ("failed", "cancelled") if isinstance(saves, dict) and saves.get(s)), "")
    return state and f"a {state} save of this memory is in the way and does not end by itself; an operator has to run it again or remove it"


def _timed_out(error):
    """This call hung up. A socket's own timeout can come just before the deadline's, inside the URLError that _request_once words."""
    return isinstance(error, TimeoutError) or isinstance(getattr(error.__cause__, "reason", None), TimeoutError)


def _inspected(provider, client, mid, until):
    """(the inspection, "") or ({}, why nothing is sent). A save that the store is still writing is waited for."""
    limit = until
    while True:
        try:
            snap = _inspect(client, mid, limit)
        except urllib.error.HTTPError as e:
            refusal = _refusal(client, e, mid)
            if not refusal and 500 <= e.code < 600:
                provider._record_failure()
            if refusal == "memory not found" and mid.startswith("fact:"):   # a turn that is saved anew gives its facts new ids
                refusal += "; search again for its id now"
            return {}, refusal or f"inspection failed (HTTP {e.code})"
        except Exception as e:
            if limit < until and time.monotonic() >= limit and _timed_out(e):   # the store's last word stands
                return {}, _WRITING
            logging.getLogger(__name__).warning("The store did not answer an inspection", exc_info=True)
            provider._record_failure()
            return {}, "store inspection failed"
        if why := _guard(provider, client, snap["document_id"], until):
            return {}, why
        if not snap["queued"]:
            return (snap, "") if snap["stored"] else ({}, "document not found")
        if why := _never_ends(snap):
            return {}, why
        limit = until - _LAST_TRY_S   # what the change itself needs is not spent on asking again
        if time.monotonic() + hs._DELETE_POLL_S > limit:
            return {}, _WRITING
        time.sleep(hs._DELETE_POLL_S)


def _receipt(answer, request):
    return (isinstance(answer, dict) and all(answer.get(k) == request[k] for k in ("operation_key", "generation", "action"))
            and answer.get("stored") is True and answer.get("erased") is (request["action"] == "erase")
            and (request["action"] not in ("replace", "undo") or isinstance(answer.get("successor"), str) and bool(answer["successor"]))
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


def _hard(mid):
    if mid.startswith("fact:"):
        return "scrubbed memory cannot be forgotten; memory_delete removes it for good"
    return ("a fact of this memory is scrubbed, and scrubbed memory cannot be forgotten; memory_delete removes all of it for good, "
            "or forget its other facts by their own fact: ids")


_REASONS = {"nothing": "this memory has no live fact to forget; delete removes it", "changed": "memory changed since inspection",
            "several": "this id is a whole conversation turn with several facts; name the one fact by its fact: id "
                       "(memory_search shows those only with hindsight_curate on)",
            "instant": "the store could not make the new text searchable at once; ask again later",
            "unedited": "this memory was not hidden by an edit", "later": "the edited text was itself edited or replaced since; undo that first",
            "isolation": "the store's database is at the wrong isolation level; an operator has to correct it"}


def _refusal(client, error, mid, *, keyed=True):
    # Never forward a server body: validation errors can quote the input.
    said = client._detail(error)
    if error.code == 400 and said == "invalid reason":
        return "the store refused the reason; it may not hold superseded_by:, [SCRUBBED], [secret-scrubbed] or unstorable characters"
    if error.code == 400 and said == "invalid memory action":
        return "this store cannot edit a memory yet; an operator has to update it"
    if error.code == 404:
        if client._object_missing(error):
            return "memory not found"
        if keyed:
            return "this store has no keyed route"
        if said == "Not Found":   # the app's own word for a route it does not have; a proxy's 404 says nothing about it
            return OFF.removeprefix("not applied: ")
    if error.code == 409:
        reason = client._answer(error).get("reason")
        if reason == "hard":
            return _hard(mid)
        if isinstance(reason, str) and reason in _REASONS:
            return _REASONS[reason]
    if error.code == 503 and client._answer(error).get("code") == "read_only":
        return "the store is read-only now; ask again when an operator has ended that"
    if error.code == 503 and said.startswith("not applied"):
        return "store refused the change (HTTP 503)"
    if error.code in (401, 403):
        return f"the store refused this profile's access (HTTP {error.code}); an operator has to look at its key"
    if 300 <= error.code < 500 and error.code != 408:
        return f"store refused the request (HTTP {error.code})"
    return ""


def _busy(client, error):
    """What the agent is told of a 409 after which the same key may be sent again; "" for any other answer."""
    if error.code != 409 or client._answer(error).get("reason") not in (None, "queue"):
        return ""
    return next((told for said, told in _BUSY.items() if client._detail(error).startswith(said)), "")


def _edited(body, answer):
    receipt = {k: answer[k] for k in ("operation_key", "generation", "action", "facts", "stored", "erased", "queued_dropped", "successor")}
    if body["action"] == "undo":   # worded as a restore: that is what was asked for
        return {"id": body["id"], "facts": answer["facts"], "result": "restored", "hidden_id": answer["successor"], "receipt": receipt}
    return {"results": [{"id": body["id"], "outcome": "updated", "new_id": answer["successor"], "facts": answer["facts"]}],
            "updated": 1, "receipt": receipt}


def _keyed(provider, client, doc, body, until, *, batch):
    # Reserve part of the remaining wait for receipt reads even if the reply stalls.
    while True:
        if why := _guard(provider, client, doc, until):
            return _no(why)
        now = time.monotonic()
        try:
            left = until - now
            answer = client._request("POST", _ROUTE, body=body, atomic=True,
                                     deadline=now + max(left * .8, min(_ANSWER_S, left - 1)))
            if _receipt(answer, body):
                break
        except urllib.error.HTTPError as e:
            if told := _busy(client, e):
                if why := _never_ends(client._answer(e)):
                    return _no(why)
                if time.monotonic() + hs._DELETE_POLL_S > until - _LAST_TRY_S:
                    return _no(told)
                time.sleep(hs._DELETE_POLL_S)
                continue
            if e.code == 409 and body.get("linked") and client._answer(e).get("reason") == "live":
                return {"results": [{"id": body["id"], "outcome": "kept_live"}], "deleted": 0}
            if batch and body["action"] == "hide" and e.code == 409 and client._answer(e).get("reason") == "nothing":
                return {"results": [{"id": body["id"], "outcome": "not_live"}], "forgotten": 0}
            if body["action"] == "replace" and e.code == 409 and client._answer(e).get("reason") == "nothing":
                return _no("this memory has no live text to edit: it was forgotten, edited or replaced before; search again for the current one")
            if why := _refusal(client, e, body["id"]):
                return _no(why)
        except Exception:
            pass  # lost answer: only receipt reads from here on
        answer = _poll(client, body, until)
        if not answer:
            return {"error": "unconfirmed, nothing more will be sent; do not repeat it, an operator can look the operation_key up "
                             "(mem0ctl hindsight-stack receipt --key)", "operation_key": body["operation_key"]}
        break
    if body["action"] in ("replace", "undo"):
        return _edited(body, answer)
    erase = body["action"] == "erase"
    count = "deleted" if erase else "forgotten"
    changed = erase or answer["facts"] > 0
    row = {"id": body["id"], "outcome": count if changed else "nothing_changed", "facts": answer["facts"]}
    receipt = {k: answer[k] for k in ("operation_key", "generation", "action", "facts", "stored", "erased", "queued_dropped")}
    if answer.get("document_closed") is True:
        receipt["document_closed"] = True
        row["note"] = (f"document {doc} lost a fact and takes no new text: a later save under that id is not stored, "
                       "until memory_delete of the whole document frees the id")
    return {"results": [row], count: int(changed), "receipt": receipt, **({"irreversible": True} if erase else {})}


def _strings(value):
    return isinstance(value, list) and all(isinstance(i, str) for i in value)


def _restore(client, mid, doc, until):
    # The typed route commits each eligible fact separately. It has no key or receipt.
    body = {"bank_id": client.bank, "document_id": doc, "restore": True}
    if fact := mid.startswith("fact:"):
        body["fact_ids"] = [mid[5:]]
    partly = {}
    try:
        answer = client._request("POST", _RETIRE, atomic=True, deadline=until, body=body)
        if (isinstance(answer, dict) and answer.get("document_id") == doc and _strings(answer.get("restored"))
                and (not fact or set(answer["restored"]) <= {mid[5:]})):
            n = len(answer["restored"])
            return {"id": mid, "facts": n, "result": "restored" if n else "nothing eligible to restore"}
    except urllib.error.HTTPError as e:
        if why := _refusal(client, e, mid, keyed=False):
            return _no(why)
        # It names the facts that it moved before it failed, and the one that it failed at.
        partly = {k: ["fact:" + i for i in ids] for k, said in (("restored_facts", "changed"), ("unknown_facts", "unknown"))
                  if _strings(ids := client._answer(e).get(said)) and ids}
    except Exception:
        pass
    return {"error": "restore unconfirmed, nothing more will be sent; check the document for partial changes", **partly}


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
    if delete and (why := provider._cap_check("delete", 1, force=forced, can_force=False)):
        return _no(why)
    return None


def reason_sent(args):
    return (args.get("reason") or "superseded").replace("\n", " ")[:120]


def _request_body(bank, entry, generation, args, version):
    delete = entry["op"] == "delete"
    body = {"action": {"delete": "erase", "forget": "hide", "update": "replace", "restore": "undo"}[entry["op"]], "id": entry["id"], "bank_id": bank,
            "generation": generation, "operation_key": str(uuid.uuid4())}
    if version:
        body["version"] = version
    if "linked_to" in entry:
        body["linked"] = True
    if not delete:
        body["reason"] = reason_sent(args)
    return body


def _outcome(result):
    if error := result.get("error"):
        return "restore_off" if error == OFF else "unconfirmed" if "unconfirmed" in error else "fail"
    outcome = result["results"][0]["outcome"] if result.get("results") else ""
    return outcome if outcome in ("kept_live", "not_live") else "ok"


def change_one(provider, client, tool, args, *, version=None, linked_to=None, forced=False, mode="id", deadline=None, batch=False, edit=None):
    """``edit``: the new text and its metadata, of memory_update; it counts as a forget."""
    delete = tool == "memory_delete"
    mid, restore = args.get("memory_id"), args.get("restore", False)
    if refusal := _validate(provider, args, mid, delete, restore, forced):
        return refusal
    until = time.monotonic() + hs._DELETE_WAIT_S
    if deadline is not None:
        until = min(until, deadline)
    if why := _guard(provider, client, None if mid.startswith("fact:") else mid, until):
        return _no(why)
    snap, why = _inspected(provider, client, mid, until)
    if why:
        return _no(why)
    doc = snap["document_id"]
    if not delete and not restore and snap["hard"]:
        return _no("scrubbed memory cannot be edited; memory_delete removes it for good" if edit else _hard(mid))
    # What an edit hid comes back by its own keyed change; a store or profile without edits never says or asks so.
    undo = restore and bool(snap.get("edited_into")) and provider._updates()
    budget = "delete" if delete else "forget"
    entry = {"op": "restore" if restore else "update" if edit else budget, "budget": budget, "mode": mode, "id": mid}
    if forced:
        entry["force"] = True
    if linked_to:
        entry["linked_to"] = linked_to
    if mid.startswith("fact:"):
        entry["document_id"] = doc
    if restore and not undo:
        entry["attempt"] = str(uuid.uuid4())   # a restore has no key; its slot is given back by this when restore is switched off
    else:
        body = _request_body(client.bank, entry, snap["generation"], args, version)
        if edit or undo:
            body.update(edit or {}, actor=provider._agent_id)
        entry["operation_key"] = body["operation_key"]
    if why := _admit(provider, entry, until):
        return _no(why)
    if restore and not undo:
        why = _guard(provider, client, doc, until)
        result = _no(why) if why else _restore(client, mid, doc, until)
    else:
        result = _keyed(provider, client, doc, body, until, batch=batch)
        if not delete and "document_id" in entry:   # what a restore of the whole turn takes
            for row in result.get("results", ()):
                row["document_id"] = doc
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
