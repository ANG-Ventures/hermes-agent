"""Forget, restore and correction through ``POST /ext/fleet/retire`` (backend: hindsight). The same calls against a store without
the route, which is production until its switch FLEET_RECORDS is on ``read``, are in test_mem0_hindsight_backend.py."""
import pytest

from tests.plugins.memory import test_mem0_hindsight_backend as backend
from tests.plugins.memory.test_mem0_hindsight_backend import NEW, OLD, _call, _reasons, _save

stores, make, turn = backend.stores, backend.make, backend.turn   # its fixtures


FORGOTTEN = ("[FORGOTTEN]", "[SCRUBBED]", "[secret-scrubbed]")   # fleet_records.TOMBSTONES; all but the first are scrub marks


def _scrubbed(fact):
    """fleet_ops.scrubbed"""
    return (any(mark in (fact["invalidation_reason"] or "") for mark in FORGOTTEN[1:])
            or str(fact["metadata"].get("capture_scrubbed") or "").strip().lower() not in ("", "false", "0", "no", "off", "null", "none"))


class _Typed(backend._Hindsight):
    typed = True   # FLEET_RECORDS=read: the route is there. What it hides has no reason text here

    def retire(self, body):
        """hindsight/ext/fleet_ops.py, with the ``note`` of docs/ontology/e1-entities-assertions-status.md (E1-06)."""
        mine = {k: f for k, f in self.facts.items() if f["document_id"] == body["document_id"]}
        if body.get("restore"):
            if body["document_id"] not in self.docs:
                return 404, {"detail": "Document not found"}
            # what has no row is typed by its reason text, and what says that a secret was scrubbed stays hidden
            back = [k for k, f in mine.items() if f["state"] == "invalidated" and not _scrubbed(f)
                    and (f.get("kind") or ("forgotten" if (f["invalidation_reason"] or "").startswith(FORGOTTEN) else "")) == "forgotten"]
            for k in back:
                self.facts[k].update(state="valid", kind=None, successor=None, note=None)
            return 200, {"document_id": body["document_id"], "restored": back}
        note = body.get("note") or ""
        if (set(body) - {"bank_id", "document_id", "fact_ids", "kind", "successor", "retired_by", "note"} or not 1 <= len(body["fact_ids"]) <= 500
                or note.startswith("superseded_by:") or "[SCRUBBED]" in note or "[secret-scrubbed]" in note):
            return 400, {"detail": "malformed"}
        if missing := [i for i in body["fact_ids"] if i not in mine]:
            return 404, {"detail": f"Memory unit '{missing[0]}' not found in this document", "missing": missing}
        live = [i for i in body["fact_ids"] if mine[i]["state"] == "valid"]
        for i in live:
            self.facts[i].update(state="invalidated", kind=body["kind"], successor=body.get("successor"), note=body.get("note"),
                                 retired_by=body.get("retired_by"))
        return 200, {"document_id": body["document_id"], "retired": live, "unchanged": [i for i in body["fact_ids"] if i not in live]}

    def handle(self, method, path, body, params):
        if self.typed and (method, path) == ("POST", "/ext/fleet/retire"):
            return self.retire(body)
        return super().handle(method, path, body, params)


@pytest.fixture(autouse=True)
def typed_store(monkeypatch):
    monkeypatch.setattr(backend, "_Hindsight", _Typed)


def _asked(hs):
    """What was sent that can change a fact: the route's bodies, and "PATCH"."""
    return [c[2] if c[0] == "POST" else "PATCH" for c in hs.calls if c[1] == "/ext/fleet/retire" or c[0] == "PATCH"]


def test_a_restore_goes_by_the_type_and_not_by_the_reason_text(stores, make):
    _, hs, _ = stores
    _save(hs, "old", "a one", "b two", OLD)
    one, two, nas = hs.facts
    hs.facts[two].update(state="invalidated", kind="superseded")   # by Hindsight itself
    p = make("hindsight", supersedes_retires=True)
    out = p.remember(NEW, supersedes=OLD)
    (new,) = set(hs.docs) - {"old"}
    assert out["retired"] == {"id": "old", "facts": 1} and (hs.facts[nas]["kind"], hs.facts[nas]["successor"]) == ("forgotten", new)
    row, = _call(p, "memory_forget", memory_id="old", reason="moved")["results"]
    assert (row["outcome"], row["facts"], hs.facts[one]["note"], hs.live("old")) == ("forgotten", 1, "moved", [])
    assert _reasons(hs) == {None}
    out = _call(p, "memory_forget", memory_id="old", restore=True)
    assert out == {"tool": "memory_forget", "result": "restored", "id": "old", "facts": 2}
    assert hs.live("old") == ["a one", OLD] and hs.facts[two]["state"] == "invalidated"
    where = {"bank_id": "ace", "document_id": "old"}
    assert _asked(hs) == [{**where, "fact_ids": [nas], "kind": "forgotten", "successor": new, "retired_by": "apollo"},
                          {**where, "fact_ids": [one], "kind": "forgotten", "note": "moved", "retired_by": "apollo"},
                          {**where, "restore": True}]


@pytest.mark.parametrize("agent, sent", [("daedalus-opus", "daedalus-opus"), ("two words", None), ("a" * 101, None)])
def test_a_forget_carries_the_agents_name(stores, make, agent, sent):
    """The route refuses the whole request for a name it does not take: then the forget goes without one."""
    _, hs, _ = stores
    hs.retain({"document_id": "d", "content": "one\ntwo"})
    assert _call(make("hindsight", agent_id=agent), "memory_forget", memory_id="d")["forgotten"] == 1
    assert {f["retired_by"] for f in hs.facts.values()} == {sent} and hs.live("d") == []


def test_the_route_is_asked_on_every_call(stores, make):
    """The operator turns the store's switch at any time, in both directions, and the plugin runs on."""
    _, hs, _ = stores
    hs.retain({"document_id": "d", "content": "one\ntwo"})
    p = make("hindsight", hindsight_curate=True)
    for hs.typed in (False, True, False):
        hs.calls.clear()
        assert _call(p, "memory_forget", memory_id="d", reason="moved")["results"][0]["facts"] == 2 and hs.live("d") == []
        assert _asked(hs)[1:] == ([] if hs.typed else ["PATCH"] * 2)
        out = _call(p, "memory_forget", memory_id="d", restore=True)
        assert set(out["facts_restored"]) == {f"fact:{k}" for k in hs.facts} and len(hs.live("d")) == 2


def test_one_fact_id_restores_that_fact_alone_also_with_the_route(stores, turn):
    """The route restores whole documents only."""
    p, hs, ids = turn
    nas, ups = ids["the NAS is at .10"], ids["the UPS is a PR3000"]
    assert _call(p, "memory_forget", memory_id=nas)["forgotten"] == 1 and hs.live("turn") == ["the UPS is a PR3000"]
    assert _call(p, "memory_forget", memory_id=ups)["forgotten"] == 1 and hs.live("turn") == []
    for f in hs.facts.values():
        f["invalidation_reason"] = "[FORGOTTEN]"   # the real route writes it too
    hs.calls.clear()
    assert _call(p, "memory_forget", memory_id=nas, restore=True)["result"] == "restored"
    assert hs.live("turn") == ["the NAS is at .10"] and _asked(hs) == ["PATCH"]


@pytest.mark.parametrize("reason, facts", [("superseded_by:x", 1), ("was [secret-scrubbed]", 1), ("moved", 501)])
def test_what_the_route_refuses_is_forgotten_as_before(stores, make, reason, facts):
    _, hs, _ = stores
    hs.retain({"document_id": "d", "content": "\n".join(f"fact {i}" for i in range(facts))})
    assert _call(make("hindsight"), "memory_forget", memory_id="d", reason=reason)["results"][0]["facts"] == facts
    assert _asked(hs) == ["PATCH"] * facts and _reasons(hs) == {f"[FORGOTTEN] {reason}"}


@pytest.mark.parametrize("route_was, reason, facts", [(False, "moved", 2), (True, "superseded_by:x", 2), (True, "moved", 501)])
def test_what_was_hidden_by_patch_comes_back_through_the_route(stores, make, route_was, reason, facts):
    """Such a fact has no typed row: the route reads its reason text."""
    _, hs, _ = stores
    hs.retain({"document_id": "d", "content": "\n".join(f"fact {i}" for i in range(facts))})
    p, hs.typed = make("hindsight"), route_was
    _call(p, "memory_forget", memory_id="d", reason=reason)
    assert _asked(hs)[-facts:] == ["PATCH"] * facts and hs.live("d") == []
    hs.typed = True
    hs.calls.clear()
    out = _call(p, "memory_forget", memory_id="d", restore=True)
    assert (out["result"], out["facts"], len(hs.live("d"))) == ("restored", facts, facts)
    assert _asked(hs) == [{"bank_id": "ace", "document_id": "d", "restore": True}]


def test_a_restore_that_brings_nothing_back_says_so(stores, make):
    """The store keeps a fact hidden whose reason holds a scrub mark."""
    _, hs, home = stores
    hs.retain({"document_id": "d", "content": "one\ntwo"})
    p = make("hindsight")
    _call(p, "memory_forget", memory_id="d", reason="was [secret-scrubbed]")
    out = _call(p, "memory_forget", memory_id="d", restore=True)
    assert out == {"tool": "memory_forget", "result": "nothing eligible to restore", "id": "d", "facts": 0} and hs.live("d") == []
    row = backend._ledger(home)[-1]
    assert (row["op"], row["rows"], row["facts"], row["outcome"]) == ("restore", 0, 0, "noop")


@pytest.mark.parametrize("ids", ["x", {"x": 1}, None, [1], [["x"]], ["not asked"]])
def test_a_malformed_200_is_no_clear_answer(stores, make, monkeypatch, ids):
    _, hs, _ = stores
    hs.retain({"document_id": "d", "content": "one\ntwo"})
    p, asked = make("hindsight"), [f"fact:{k}" for k in hs.facts]
    monkeypatch.setattr(hs, "retire", lambda body: (200, {"document_id": "d", "retired": ids, "restored": ids}))
    row, = _call(p, "memory_forget", memory_id="d")["results"]
    assert (row["outcome"], row["facts_unknown"]) == ("fail", asked) and "no clear answer" in row["error"]
    if ids != ["not asked"]:   # a restore of a document names no facts, so any id may be one of its
        hs.facts[asked[0][5:]].update(state="invalidated", invalidation_reason="[FORGOTTEN]")
        assert "may NOT have been" in _call(p, "memory_forget", memory_id="d", restore=True)["error"]
    assert "PATCH" not in _asked(hs)


def test_a_fact_that_is_gone_does_not_keep_the_others_live(stores, make, monkeypatch):
    _, hs, _ = stores
    _save(hs, "old", "a one", "b two", text="what was typed")
    p, real = make("hindsight", supersedes_retires=True), hs.retire

    def one_goes(body):
        hs.facts.pop(next(iter(hs.facts)), None)
        return real(body)
    monkeypatch.setattr(hs, "retire", one_goes)
    assert p.remember(NEW, supersedes="what was typed")["retired"]["facts"] == 1 and hs.live("old") == []


def _breaks(hs, monkeypatch, answer):
    """The route hides the first fact, fails at the second, which is hidden too, and never comes to the third."""
    real = hs.retire

    def retire(body):
        ids = body.get("fact_ids") or [k for k, f in hs.facts.items() if f["state"] == "invalidated"]
        for i in ids[:2]:
            hs.facts[i].update(state="invalidated" if "fact_ids" in body else "valid", kind="forgotten")
        return answer(ids)
    monkeypatch.setattr(hs, "retire", retire)
    return lambda: monkeypatch.setattr(hs, "retire", real)


NAMES = (lambda ids: (503, {"detail": "not answered: X", "changed": ids[:1], "unknown": ids[1:2]}))
SILENT = (lambda ids: (None, None))


@pytest.mark.parametrize("answer, hidden, unknown", [(NAMES, 1, 1), (SILENT, 0, 3), (lambda ids: (502, {}), 0, 3), (lambda ids: (503, {}), 0, 3),
                                                     (lambda ids: (200, {}), 0, 3), (lambda ids: (503, {"changed": [], "unknown": ids[:2]}), 0, 2)])
def test_a_forget_that_fails_in_the_route_is_reported_and_not_undone(stores, make, monkeypatch, answer, hidden, unknown):
    _, hs, _ = stores
    hs.retain({"document_id": "d", "content": "one\ntwo\nthree"})
    p, ids = make("hindsight"), [f"fact:{k}" for k in hs.facts]
    mend = _breaks(hs, monkeypatch, answer)
    out = _call(p, "memory_forget", memory_id="d")
    row, = out["results"]
    assert hidden or "may NOT have been applied" in out["error"]   # two are hidden
    assert row["outcome"] == ("partial" if hidden else "fail") and row.get("facts_hidden", []) == ids[:hidden]
    assert row["facts_unknown"] == ids[hidden:hidden + unknown] and row.get("facts_not_hidden", []) == ids[hidden + unknown:]
    assert hs.live("d") == ["three"] and "PATCH" not in _asked(hs)
    mend()
    assert _call(p, "memory_forget", memory_id="d")["results"][0]["outcome"] == "forgotten" and hs.live("d") == []


def test_a_forget_the_store_refuses_hid_nothing(stores, make, monkeypatch):
    _, hs, _ = stores
    hs.retain({"document_id": "d", "content": "one\ntwo"})
    p = make("hindsight")
    monkeypatch.setattr(hs, "retire", lambda body: (403, {"detail": "no"}))
    row, = _call(p, "memory_forget", memory_id="d")["results"]
    assert row["outcome"] == "fail" and len(row["facts_not_hidden"]) == 2 and "facts_unknown" not in row
    assert len(hs.live("d")) == 2 and "PATCH" not in _asked(hs)


def test_a_restore_that_fails_in_the_route_names_what_is_back(stores, make, monkeypatch):
    _, hs, _ = stores
    hs.retain({"document_id": "d", "content": "one\ntwo\nthree"})
    p, ids = make("hindsight", hindsight_curate=True), [f"fact:{k}" for k in hs.facts]
    _call(p, "memory_forget", memory_id="d")
    mend = _breaks(hs, monkeypatch, NAMES)
    out = _call(p, "memory_forget", memory_id="d", restore=True)
    assert "error" in out and (out["facts_restored"], out["facts_unknown"]) == (ids[:1], ids[1:2])
    mend()
    assert _call(p, "memory_forget", memory_id="d", restore=True)["facts_restored"] == ids[2:] and len(hs.live("d")) == 3


@pytest.mark.parametrize("answer, said", [(SILENT, "may NOT have been"), (lambda ids: (503, {}), "may NOT have been"), (lambda ids: (200, {}), "may NOT have been"),
                                          (lambda ids: (503, {"changed": [], "unknown": ids[:1]}), "may NOT have been"),
                                          (lambda ids: (503, {"changed": [], "unknown": []}), "was NOT applied"), (NAMES, "a PART")])
def test_a_restore_that_fails_in_the_route_does_not_say_that_nothing_was_done(stores, make, monkeypatch, answer, said):
    _, hs, _ = stores
    hs.retain({"document_id": "d", "content": "one\ntwo\nthree"})
    p = make("hindsight")
    _call(p, "memory_forget", memory_id="d")
    _breaks(hs, monkeypatch, answer)
    assert said in _call(p, "memory_forget", memory_id="d", restore=True)["error"]


def test_a_route_without_the_note_field_forgets_as_before(stores, make, monkeypatch):
    """mem0-selfhost-deploy a1583b2d. A forget without a reason has words too: the tool's own."""
    _, hs, _ = stores
    hs.retain({"document_id": "d", "content": "one\ntwo"})
    real = hs.retire
    monkeypatch.setattr(hs, "retire", lambda body: (400, {"detail": "1 fields that this route does not read"}) if "note" in body else real(body))
    row, = _call(make("hindsight"), "memory_forget", memory_id="d")["results"]
    assert (row["outcome"], row["facts"], hs.live("d")) == ("forgotten", 2, []) and _reasons(hs) == {"[FORGOTTEN] superseded"}
    assert _asked(hs)[1:] == ["PATCH"] * 2


def test_a_correction_is_not_taken_back_fact_by_fact_from_a_store_that_is_down(stores, make, monkeypatch, caplog):
    _, hs, _ = stores
    _save(hs, "old", "a one", "b two", "c three", text="what was typed")
    p, ids = make("hindsight", supersedes_retires=True), list(hs.facts)
    _breaks(hs, monkeypatch, SILENT)
    real = hs.handle
    monkeypatch.setattr(hs, "handle", lambda method, *a: (None, None) if method == "PATCH" else real(method, *a))
    out = p.remember(NEW, supersedes="what was typed")
    assert out["not_retired"].startswith("hiding it failed") and "old memory old may be partly hidden" in out["result"]
    assert _asked(hs)[1:] == ["PATCH"] and all(i in caplog.text for i in ids)


@pytest.mark.parametrize("answer", [NAMES, SILENT, lambda ids: (502, {}), lambda ids: (200, {})])
def test_a_correction_that_fails_in_the_route_is_taken_back(stores, make, monkeypatch, answer):
    """Fact by fact: the route's restore would also bring back what was forgotten before."""
    _, hs, _ = stores
    _save(hs, "old", "a one", "b two", "c three", "d four", text="what was typed")
    next(f for f in hs.facts.values() if f["text"] == "d four").update(state="invalidated", kind="forgotten")
    p = make("hindsight", supersedes_retires=True)
    _breaks(hs, monkeypatch, answer)
    assert "hiding it failed" in p.remember(NEW, supersedes="what was typed")["not_retired"]
    assert hs.live("old") == ["a one", "b two", "c three"] and not any(isinstance(b, dict) and b.get("restore") for b in _asked(hs))
