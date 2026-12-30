"""Resolve a bounded set of targets, then make independent single-memory calls."""
import json
import logging
import time
import uuid

from . import atomic_delete as single
from . import hindsight_backend as hs


def _valid(tool, args):
    allowed = {"memory_id", "memory_ids", "filter", "confirm_token", "force"}
    allowed.update({"delete_linked"} if tool == "memory_delete" else {"restore", "reason"})
    if set(args) - allowed or any(type(args.get(k, False)) is not bool for k in ("force", "restore", "delete_linked")):
        return False
    if not isinstance(args.get("reason", ""), str):
        return False
    if "confirm_token" in args and (not isinstance(args["confirm_token"], str) or not args["confirm_token"]):
        return False
    if "filter" in args:
        return (isinstance(args["filter"], str) and not args.get("restore") and not args.get("delete_linked")
                and not {"memory_id", "memory_ids"}.intersection(args))
    if "confirm_token" in args and not args.get("delete_linked"):
        return False
    ids = args.get("memory_ids", [])
    if not isinstance(ids, list):
        return False
    if "memory_id" in args:
        ids = [args["memory_id"], *ids]
    return bool(ids) and all(isinstance(i, str) and i.strip() for i in ids)


def change(provider, client, tool, args):
    reply = _change(provider, client, tool, args)
    if reply.get("forgotten") and (sent := single.reason_sent(args)) != args.get("reason"):
        reply["reason"] = sent   # what is stored is not what was given
    return reply


def _change(provider, client, tool, args):
    if not _valid(tool, args):
        return single._no("supply valid ids or a filter; restore takes ids only; confirm only a filter or linked delete")
    if "memory_id" in args and not any(args.get(k) for k in ("memory_ids", "delete_linked", "force")):
        one = {k: args[k] for k in ("memory_id", "reason", "restore") if k in args}
        try:
            one["memory_id"] = canonical(one["memory_id"])
        except ValueError:
            return single._no("invalid fact id")
        return single.change_one(provider, client, tool, one)
    until = time.monotonic() + hs._DELETE_CALL_S
    if why := single._guard(provider, client, None, until):
        return single._no(why)
    op = "delete" if tool == "memory_delete" else "forget"
    try:
        if "filter" in args:
            return json.loads(provider._bulk(op, client, args, atomic_until=until))
        return _by_id(provider, client, tool, args, op, until)
    except hs.NotApplied as e:
        return single._no(str(e))
    except Exception as e:
        http = getattr(e, "http", None) or getattr(e.__cause__, "http", None)
        # Any other 503 is a lookup that failed, whatever its words: only a change can be "not applied".
        refused = http is not None and (http.code in (401, 403) or http.code == 503 and client._answer(http).get("code") == "read_only")
        if refused and (why := single._refusal(client, http, "")):
            return single._no(why)
        if isinstance(e, hs.LookupFailed):   # counts like a failed inspection; a lookup that works closes nothing
            provider._record_failure()
        logging.getLogger(__name__).exception("Cannot resolve the memory selection")
        return single._no("cannot read or confirm the target set")


def canonical(mid):
    return "fact:" + str(uuid.UUID(mid[5:])) if mid.startswith("fact:") else mid


def filter_rows(selection):
    versions = {}
    for raw in selection["ids"]:
        mid, version = canonical(raw), selection["versions"][raw]
        if versions.setdefault(mid, version) != version:
            raise ValueError("conflicting fact versions")
    rows = [{"id": i, "version": v} for i, v in versions.items()]
    count = selection["count"]
    # A truncated selection must still trip the mass or incomplete-set guard.
    if type(count) is not int or count < len(selection["ids"]):
        raise ValueError("invalid selection count")
    if count == len(selection["ids"]):
        count = len(rows)
    return rows, count, selection["total"]


def with_documents(client, rows, until):
    """The previewed facts, each with the ``document_id`` that a restore of its whole turn takes. The selection does not name
    it, so each is inspected; one that the store does not answer for goes without."""
    until = min(until, time.monotonic() + hs._DELETE_WAIT_S)
    for row in rows:
        if hs.is_interrupted() or time.monotonic() >= until:
            break
        try:
            row["document_id"] = single._inspect(client, row["id"], until)["document_id"]
        except Exception:
            logging.getLogger(__name__).warning("A previewed fact has no document id", exc_info=True)
    return rows


def ordered_walks(chains, roots):
    # Each store walk is already oldest first. Finish it before starting the
    # next, retaining the first position of a shared or explicitly named ID.
    positions, linked, about = {}, {}, {}
    for root, chain in chains:
        last = -1
        for raw in [*chain["ids"], root]:
            mid, row = canonical(raw), chain["about"][raw]
            pos = positions.setdefault(mid, len(positions))
            if pos < last or about.setdefault(mid, row)["version"] != row["version"]:
                raise ValueError("inconsistent linked walks")
            last = pos
            if mid not in roots:
                linked.setdefault(mid, root)
    return positions, linked, about


def _roots(provider, ids, token):
    # Read only the caller's original traversal order here. Consumption under
    # the token lock below checks the complete ordered preview and its expiry.
    if not token:
        return ids
    roots = provider._load_mint_store().get(token, {}).get("roots", [])
    return roots if len(roots) == len(ids) and set(roots) == set(ids) else None


def velocity_error(provider, op, ids):
    cap = provider._destructive_cfg[f"max_{op}_per_hour"]
    if provider._velocity_count(op, strict=True) + len(ids) > cap:
        return f"{op} velocity exceeded: requested {len(ids)} with hourly limit {cap}"
    return ""


def _by_id(provider, client, tool, args, op, until):
    ids = list(dict.fromkeys(map(canonical, provider._collect_ids(args))))
    linked, note, versions = {}, {}, {}
    scope = None
    if args.get("delete_linked"):
        if why := provider._cap_check(op, len(ids), force=True):
            return single._no(why)
        roots = _roots(provider, ids, args.get("confirm_token"))
        if not roots:
            return single._no("linked roots changed or invalid token; preview again")
        ids, linked, note, about = provider._with_linked(client, roots, deadline=until)
        versions = {i: about[i]["version"] for i in ids}
        if not all(isinstance(v, str) and v for v in versions.values()):
            return single._no("missing linked memory version")
    force = args.get("force", False)
    direct = op == "delete" and not args.get("delete_linked")
    can_force = not (direct and provider._config.get("hindsight_direct_delete_cap") is True)
    over = provider._cap_check(op, len(ids), force=force and can_force, can_force=can_force)
    if args.get("delete_linked"):
        # A listed root may be deleted live, an inferred predecessor never may.
        # Don't let a second request present the same set with different roles.
        scope = json.dumps([client._target, provider._agent_id, "linked", roots, sorted(linked.items())])
        if not args.get("confirm_token") and not provider._cap_check(op, len(ids), force=True):
            return {"tool": tool, "dry_run": True, "count": len(ids), **note,
                    "note": " ".join(filter(None, (over, note.get("note")))),
                    "preview": [{"id": i, **{k: about[i][k] for k in ("saved", "live")},
                                 **({"linked_to": linked[i]} if i in linked else {})} for i in ids],
                    "confirm_token": provider._mint_token(scope, ids, versions, deadline=until, roots=roots),
                    "hint": "IRREVERSIBLE. Nothing deleted. Repeat with confirm_token. A live inferred link stops the chain."}
    if over:
        return single._no(over)
    if why := velocity_error(provider, op, ids):
        return single._no(why)
    if scope is not None:
        ok, why = provider._consume_token(args["confirm_token"], scope, ids, versions, deadline=until)
        if not ok:
            return single._no(why)
    forced = bool(provider._cap_check(op, len(ids), force=False))
    return {**note, **run(provider, client, tool, args, ids, versions, until, linked=linked, forced=forced)}


def _record(row, result, count):
    if error := result.get("error"):
        row.update(outcome=single._outcome(result), error=error)
        return error
    if count == "restored":
        row.update(outcome=result["result"], facts=result["facts"])
    else:
        row.update(result["results"][0])
    return ""


def run(provider, client, tool, args, ids, versions, until, *, linked=None, forced=False):
    delete = tool == "memory_delete"
    count = "deleted" if delete else "restored" if args.get("restore") else "forgotten"
    results: list[dict] = []
    reply: dict = {"tool": tool, "results": results, count: 0}
    if delete:
        reply["irreversible"] = True
    options = {k: args[k] for k in ("restore", "reason") if k in args}
    for index, mid in enumerate(ids):
        parent = (linked or {}).get(mid)
        try:
            result: dict = single.change_one(
                provider, client, tool, {"memory_id": mid, **options}, version=versions.get(mid),
                linked_to=parent, forced=forced, mode="filter" if "filter" in args else "id", deadline=until, batch=True)
        except Exception:
            logging.getLogger(__name__).exception("Stopped after an unexpected memory change error")
            result = {"error": "unconfirmed, nothing more will be sent; check this memory"}
        row: dict = {"id": mid, **({"linked_to": parent} if parent else {})}
        row.update({k: result[k] for k in ("receipt", "operation_key", "warning", "restored_facts", "unknown_facts") if k in result})
        results.append(row)
        error = _record(row, result, count)
        if error == single.OFF:   # about the store, not about this id
            continue
        if error:
            reply["error"] = f"Stopped at {mid}: {error}. Earlier changes stand; see results."
        if error or row["outcome"] == "kept_live":
            results.extend({"id": i, "outcome": "skipped"} for i in ids[index + 1:])
            break
        reply[count] += int(row["outcome"] == count)
    if "error" not in reply and (off := sum(r["outcome"] == "restore_off" for r in results)):
        reply["error"] = single.OFF if off == len(results) else (   # another id was answered: it may be on again
            f"{off} of {len(results)} not restored: restore was switched off at the store when they were asked for. Ask for those "
            "again; if it is still off, an operator has to switch it on. What was restored stands; see results.")
    if count == "forgotten":
        if n := sum(r["outcome"] == "not_live" for r in results):
            reply.update(not_live=n, note="not_live: no live fact to forget; it was hidden before, forgotten or replaced, "
                                          "and the store does not say which.")
    if args.get("delete_linked"):
        reply["linked_deleted"] = sum(r["outcome"] == "deleted" and "linked_to" in r for r in results)
        reply["linked_kept"] = sum(r["outcome"] == "kept_live" for r in results)
    return reply
