"""Operator only: plant one synthetic captured turn, prove fact isolation, then erase it.

Run as a module in the Aegis profile environment. Without --apply-aegis no
profile is opened. On failure stop; use the printed document ID and ledger to
reconcile before cleanup. An error that is not the probe's own is named by its
class and the step it came in. Never print server responses or stored text.

--chain cleans up after itself, also after a failure: PASS or FAIL per step, then PROBE=ok|fail.
"""
import argparse
import contextlib
import json
import time
import uuid

from . import Mem0MemoryProvider, atomic_delete, capture_queue


BEFORE, AFTER = "solar", "tidal"
_LATE_S = 120   # a save without an answer may still land; longer than the client waits for a retain


class _ProbeProvider(Mem0MemoryProvider):
    def _get_capture_pipeline(self):
        # initialize() must not start draining other agents' pending turns.
        # The planted turn goes straight to the drain's synchronous add below.
        return None

    def _bgr_ledger(self, record):
        """--chain corrects as the background reviewer does; its made-up text is no review and is kept nowhere."""


class _Stop(Exception):
    pass


class _Failed(Exception):
    """A step of --chain that has printed its FAIL line."""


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


def _provider(session, at):
    """Aegis's own provider. ``at(step)`` names what is done next, for an error that is not a _Stop."""
    p = _ProbeProvider()
    _check(p._hermes_home().resolve().parts[-2:] == ("profiles", "aegis"), "not the Aegis home")
    print(f"probe_session={session}", flush=True)
    at("start the provider")
    p.initialize(session)
    _check(p._agent_id == "aegis", f"agent id is {p._agent_id}: agent_id in this profile's mem0.json must be aegis, or absent with MEM0_AGENT_ID=aegis set")
    return p


def _need_facts(provider, client, doc, snap, need, at):
    """A planted text of which the extractor kept too little is erased: there is nothing to reconcile."""
    if snap["queued"] or snap["facts"] >= need:
        return
    at("erase the planted text, of which too few facts were kept")
    if snap["stored"]:
        _change(provider, client, doc, "erase", snap["facts"])
    _check(not _inspect(client, doc)["stored"], "cleanup incomplete")
    raise _Stop(f"the extractor kept {snap['facts']} facts of the planted text, {need} needed; it is erased again, nothing is left")


def _run(at):
    session = "aegis-drill-" + uuid.uuid4().hex
    p = _provider(session, at)
    _check(p._pin_user_id and p._atomic_delete() and p._curates()
           and p._destructive_enabled and (p._config or {}).get("destructive_tools_enabled") is True
           and not p._window_open(), "need writable pinned Aegis, both keyed flags and no maintenance")
    client = p._get_client()
    at("read the store's status")
    status = client._request("GET", "/ext/fleet/status")
    _check(status.get("fleet_records") in ("write", "read") and not status.get("read_only"), "store not ready")
    restore = status["fleet_records"] == "read"
    for op, needed in (("forget", 3 if restore else 1), ("delete", 1)):
        _check(p._velocity_count(op, strict=True) + needed <= p._destructive_cfg[f"max_{op}_per_hour"], "hourly budget")

    label = session[-10:]
    # Said as decisions: of plain sentences about test objects production's extractor kept 0 facts, of these 3 (2026-12-30).
    user = (f"Please remember three decisions I made today about the house project {label}. "
            f"First, the observatory shed {label} will be powered only by solar panels. "
            f"Second, the garden museum room {label} stays closed every Tuesday for cleaning. "
            f"Third, the ferry model {label} must be painted with a blue hull before March.")
    answer = "Understood, I have noted all three decisions."
    doc = capture_queue.idem_key(session, 1, user, answer, host=client._target)
    at("look for the document before the save")
    empty = _inspect(client, doc)
    _check(not empty["stored"] and not empty["queued"] and not empty["facts"], "document collision")
    print(f"probe_document={doc}", flush=True)
    filters = p._write_filters()
    filters["metadata"]["capture_idem"] = doc
    at("save the turn")
    client.add([{"role": "user", "content": user}, {"role": "assistant", "content": answer}], **filters)
    at("read the turn's facts")
    ids = _live(client, doc)
    snap = _inspect(client, doc)
    _need_facts(p, client, doc, snap, 2, at)
    _check(snap["stored"] and not snap["queued"] and 2 <= len(ids) == snap["live"] == snap["facts"] <= 25,
           "need a completed multi-fact capture")
    first, second = sorted(ids)[:2]
    at("forget one fact")
    _change(p, client, first, "hide", 1)
    _check(_live(client, doc) == ids - {first} and _inspect(client, first)["live"] == 0, "sibling mismatch")
    print(f"before={len(ids)} hidden=1 siblings_live={len(ids) - 1}", flush=True)
    if restore:
        at("forget a second fact")
        _change(p, client, second, "hide", 1)
        _check(_live(client, doc) == ids - {first, second}, "second hide mismatch")
        at("restore the first fact")
        back = json.loads(p.handle_tool_call("memory_forget", {"memory_id": first, "restore": True}))
        _check(back.get("result") == "restored" and back["facts"] == 1 and not back.get("warning")
               and _live(client, doc) == ids - {second} and _inspect(client, second)["live"] == 0,
               "selective restore mismatch")
    at("erase the turn")
    _change(p, client, doc, "erase", len(ids))
    gone = _inspect(client, doc)
    _check(not any(gone[k] for k in ("stored", "facts", "live", "queued")), "cleanup incomplete")
    print(f"PASS siblings_intact=1 selective_restore={'1' if restore else 'OFF'} cleanup=1")


def _found(provider, label):
    """The words BEFORE and AFTER of the made-up memory that a search shows now."""
    said = json.loads(provider.handle_tool_call("memory_search", {"query": f"what powers the observatory shed {label}"}))
    _check("error" not in said, "the search failed")
    rows = said.get("results", [])
    texts = [f["memory"] for r in rows for f in (r, *r.get("same_document", ())) if label in f["memory"]]
    return {w for w in (BEFORE, AFTER) if any(w in x for x in texts)}


def _run_edit(at):
    """One made-up save: edited, searched, read back with its history, undone, erased."""
    p = _provider("aegis-edit-" + uuid.uuid4().hex, at)
    _check(p._pin_user_id and p._updates() and not p._window_open(),
           "need writable pinned Aegis, hindsight_update with hindsight_atomic_delete, and no maintenance")
    client = p._get_client()
    for op in ("forget", "delete"):
        _check(p._velocity_count(op, strict=True) + 2 <= p._destructive_cfg[f"max_{op}_per_hour"], "hourly budget")
    label = "zq" + uuid.uuid4().hex[:10]
    text = f"Decision of today about the house project {label}: the observatory shed {label} will be powered only by {{}} energy."
    filters = p._write_filters("deliberate")
    old = capture_queue.conclude_idem_key(filters["user_id"], filters["agent_id"], text.format(BEFORE), client._target)
    print(f"probe_label={label} probe_document={old}", flush=True)
    at("save the first text")
    saved = client.add([{"role": "user", "content": text.format(BEFORE)}], **filters, infer=False, wait=True)["results"]
    _check(all(r["id"] == old for r in saved), "the save has another document id than the printed one")
    at("inspect the first text")
    _need_facts(p, client, old, _inspect(client, old), 1, at)
    at("search the first text")
    _check(_found(p, label) == {BEFORE}, "the planted memory is not found")
    at("edit it")
    said = json.loads(p.handle_tool_call("memory_update", {"memory_id": old, "text": text.format(AFTER), "reason": "probe"}))
    _check(said.get("updated") == 1 and not said.get("warning"), "edit not confirmed; check ledger")
    new = said["results"][0]["new_id"]
    print(f"replace operation_key={said['receipt']['operation_key']} new_document={new}", flush=True)
    at("search the new text")
    _check(_found(p, label) == {AFTER}, "the search does not show the new text alone")
    at("read the history")
    past = client.history(old)
    _check([e["event"] for e in past["events"]] == ["EDIT"] and past["events"][0]["actor"] == "aegis"
           and BEFORE in past["memories"][old]["text"] and AFTER in past["memories"][new]["text"], "the history lacks a text or the actor")
    at("wait for the new text's extraction")
    until = time.monotonic() + 120
    while _inspect(client, new)["queued"]:   # an undo waits for the new text's extraction
        _check(time.monotonic() < until, "the new text is still being extracted")
        time.sleep(1)
    _check(_found(p, label) == {AFTER}, "the extraction changed what is found")
    fact = min(_live(client, new))
    at("undo the edit")
    back = json.loads(p.handle_tool_call("memory_forget", {"memory_id": old, "restore": True}))
    _check(back.get("result") == "restored" and back.get("hidden_id") == new and not back.get("warning"), "undo not confirmed; check ledger")
    print(f"undo operation_key={back['receipt']['operation_key']}", flush=True)
    _check(_found(p, label) == {BEFORE}, "the undo did not bring back the old text alone")
    at("erase both texts")
    for mid in (new, old):
        gone = json.loads(p.handle_tool_call("memory_delete", {"memory_id": mid}))
        left = _inspect(client, mid)
        _check(gone.get("deleted") == 1 and not any(left[k] for k in ("stored", "facts", "live", "queued")), "cleanup incomplete")
    _check(not _found(p, label), "cleanup incomplete")
    at("read the history by an erased fact's id")
    past = client.history(fact)
    _check([e["event"] for e in past["events"]] == ["EDIT", "UNDO", "DELETE", "DELETE"] and label not in json.dumps(past)
           and not any(m.get("text") for m in past["memories"].values()),
           "both texts are erased, but the history by an erased fact's id lacks a change or still has text")
    print("PASS edit=1 old_hidden=1 history=2 undo=1 cleanup=2 history_after_erase=1")


@contextlib.contextmanager
def _step(name):
    try:
        yield
    except (Exception, KeyboardInterrupt) as exc:  # health: allow BLE001 -- as in main(); what was planted is erased next
        print(f"FAIL {name}: {exc if isinstance(exc, _Stop) else type(exc).__name__}", flush=True)
        raise _Failed from None
    print(f"PASS {name}", flush=True)


def _settled(client, mid):
    """The inspection of a memory that the store is no longer writing."""
    until = time.monotonic() + _LATE_S
    while (snap := _inspect(client, mid))["queued"]:
        _check(time.monotonic() < until, "a save is still open")
        time.sleep(1)
    return snap


def _is_gone(client, mid):
    snap = _inspect(client, mid)
    return not any(snap[k] for k in ("stored", "facts", "live", "queued"))


class _Chain:
    """Three wordings of one made-up memory, each the correction of the one before, and an unrelated one."""

    def __init__(self, provider):
        self.p, self.client = provider, provider._get_client()
        self.label = "zq" + uuid.uuid4().hex[:10]
        about = f"Decision of today about the house project {self.label}: the"
        self.said = [f"{about} observatory shed {self.label} will be powered only by {w} energy." for w in (BEFORE, AFTER, "geothermal")]
        self.texts = self.said[:1]   # as they are stored: a correction quotes the text it corrects
        for new in self.said[1:]:
            self.texts.append(f'{new} (Corrects: "{self.texts[-1][:300]}")')
        self.beside = f"{about} ferry model {self.label} gets a blue hull."
        self.ids = [self._id(t) for t in self.texts]
        self.other = self._id(self.beside)
        # What remember() saves, without waiting, when it does not find the memory that wording 1 or 2 replaces.
        self.unlinked = [self._id(f'{new} (Supersedes: "whole:{old}")') for old, new in zip(self.ids, self.said[1:])]
        self.tried = []       # the ids this run may have written; no other id is ever erased
        self.sent = ()        # a save that was not seen to land has one of these ids
        self.taken = False    # the store, or the queue of a maintenance window, said it has that save

    def _id(self, text):
        scope = self.p._write_filters("deliberate")
        return capture_queue.conclude_idem_key(scope["user_id"], scope["agent_id"], text, self.client._target)

    def unused(self):
        """Before the first save: a memory that is already at one of the ids is not the probe's."""
        used = [i for i in (*self.ids, self.other, *self.unlinked) if not _is_gone(self.client, i)]
        _check(not used, f"already in the store, nothing was sent: {' '.join(used)}")

    def save(self, text):
        self.sent = mid, = (self._id(text),)
        self.tried.append(mid)
        self.client.add([{"role": "user", "content": text}], **self.p._write_filters("deliberate"), infer=False, wait=True)
        snap = _settled(self.client, mid)
        self.sent = ()
        _check(snap["stored"] and snap["live"] == snap["facts"] >= 1, "the store kept no fact of a save")

    def correct(self, n):
        """Wording ``n`` replaces the one before it."""
        old, self.sent = self.ids[n - 1], (self.ids[n], self.unlinked[n - 1])
        self.tried += self.sent
        said = self.p.remember(self.said[n], supersedes=f"whole:{old}")
        self.taken = "error" not in said
        _check((said.get("retired") or {}).get("id") == old, f"the correction did not replace the old text (verdict {said['verdict']})")
        self.sent = ()
        self.tried.remove(self.unlinked[n - 1])   # it was saved under its own id
        new, was = _settled(self.client, self.ids[n]), _settled(self.client, old)
        _check(new["live"] >= 1 and was["stored"] and not was["live"], "not the new text alone is live")

    def delete(self, **token):
        return json.loads(self.p.handle_tool_call("memory_delete", {"memory_id": self.ids[-1], "delete_linked": True, **token}))

    def preview(self):
        def state():
            return [[_inspect(self.client, i)[k] for k in ("stored", "facts", "live")] for i in (*self.ids, self.other)]
        before, said = state(), self.delete()
        shown = [(r["id"], r["live"]) for r in said.get("preview", ())]
        _check(said.get("dry_run") is True and shown == list(zip(self.ids, (False, False, True))), "the preview is not the three, oldest first")
        _check(said.get("confirm_token"), "no confirm_token")
        _check(state() == before, "the preview changed a memory")
        return said["confirm_token"]

    def confirm(self, token):
        said = self.delete(confirm_token=token)
        rows = said.get("results", [])
        for r in rows:
            if key := r.get("operation_key") or r.get("receipt", {}).get("operation_key"):
                print(f"erase operation_key={uuid.UUID(key)}", flush=True)
        _check([(r["id"], r["outcome"]) for r in rows] == [(i, "deleted") for i in self.ids] and not said.get("error")
               and not any("warning" in r for r in rows), "not all three were confirmed as deleted; check ledger")
        _check((said["deleted"], said["linked_deleted"]) == (3, 2), "wrong counts in the reply")

    def _landed(self):
        with contextlib.suppress(Exception):  # a failed read is no answer: asked again until the time is over
            return any(snap["stored"] or snap["queued"] for snap in (_inspect(self.client, i) for i in self.sent))
        return False

    def _others(self, known):
        """Documents with the made-up label that this probe did not write, as far as it knows: named, never erased."""
        page = self.client._request("GET", f"{self.client._bank_path}/documents", params={"q": self.label, "limit": 50})
        return [d["id"] for d in page["items"] if d["id"] not in known]

    def _erase(self, mid):
        """True when nothing is left of ``mid``."""
        try:
            snap = _settled(self.client, mid)
            if snap["stored"]:
                _change(self.p, self.client, mid, "erase", snap["facts"])
            return _is_gone(self.client, mid)
        except Exception:  # health: allow BLE001 -- the others are erased all the same; this one is named by the caller
            return False

    def erase_rest(self):
        until = time.monotonic() + _LATE_S
        while self.sent and not (landed := self._landed()) and time.monotonic() < until:
            time.sleep(1)
        left = [mid for mid in self.tried if not self._erase(mid)]
        why = [f"LEFT BEHIND {' '.join(left)}"] if left else []
        if self.sent and self.taken and not landed:
            why.append(f"A SAVE MAY STILL LAND as one of {' '.join(self.sent)}")
        try:
            if others := self._others(self.tried):
                why.append(f"NOT ERASED, the label is in it but it may not be the probe's: {' '.join(others)}")
        except Exception as exc:  # health: allow BLE001 -- what is known to be left must be named all the same
            why.append(f"the search for the label failed ({type(exc).__name__})")
        _check(not why, "; ".join(why))


def _start_chain():
    p = _provider("aegis-chain-" + uuid.uuid4().hex, lambda step: None)
    _check(p._pin_user_id and p._atomic_delete() and p._destructive_enabled and p._supersedes_retires() and not p._window_open(),
           "need writable pinned Aegis, hindsight_atomic_delete, supersedes_retires, destructive tools and no maintenance")
    # At worst the linked delete sends three that are not confirmed, and then all four are erased one by one.
    for op, needed in (("forget", 2), ("delete", 7)):
        _check(p._velocity_count(op, strict=True) + needed <= p._destructive_cfg[f"max_{op}_per_hour"], "hourly budget")
    chain = _Chain(p)
    print(f"probe_label={chain.label} probe_documents={','.join(chain.ids)} unrelated={chain.other}", flush=True)
    chain.unused()
    return chain


def _prove_chain(chain):
    with _step("save a memory and an unrelated one"):
        chain.save(chain.texts[0])
        chain.save(chain.beside)
    for n in (1, 2):
        with _step(f"correction {n} replaces the text before it"):
            chain.correct(n)
    with _step("the preview names the three, gives a token and erases nothing"):
        token = chain.preview()
    with _step("the delete with the token confirms all three"):
        chain.confirm(token)
    with _step("all three are erased"):
        _check(all(_is_gone(chain.client, i) for i in chain.ids), "a memory of the chain is still there")
    with _step("the unrelated memory is still there"):
        snap = _inspect(chain.client, chain.other)
        _check(snap["stored"] and snap["live"] == snap["facts"] >= 1, "the unrelated memory was changed")


def _run_chain():
    """A made-up memory, corrected twice, goes with ``delete_linked``: previewed, confirmed, read back. True when every step passed."""
    ok = True
    try:
        with _step("Aegis profile, switches and hourly budget"):
            chain = _start_chain()
    except _Failed:   # nothing was sent
        return False
    try:
        _prove_chain(chain)
    except _Failed:
        ok = False
    try:
        with _step("erase the rest; nothing made-up is left"):
            chain.erase_rest()
    except _Failed:
        ok = False
    return ok


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--apply-aegis", action="store_true", help="retain, hide and erase the synthetic turn")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--edit", action="store_true", help="with --apply-aegis: prove memory_update on one made-up save instead")
    mode.add_argument("--chain", action="store_true", help="with --apply-aegis: prove a confirmed linked delete on one made-up chain instead")
    args = parser.parse_args(argv)
    if not args.apply_aegis:
        print("OFF: pass --apply-aegis to write one synthetic turn")
        return 0
    if args.chain:
        ok = _run_chain()
        print(f"PROBE={'ok' if ok else 'fail'}", flush=True)
        return 0 if ok else 1
    steps = ["open the profile"]
    try:
        (_run_edit if args.edit else _run)(steps.append)
    except Exception as exc:  # health: allow BLE001 -- operator output must not include a response body or stored text
        why = str(exc) if isinstance(exc, _Stop) else f"{type(exc).__name__} at step: {steps[-1]}"
        print("STOP:", why, "— reconcile before cleanup", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
