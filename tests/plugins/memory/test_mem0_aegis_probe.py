"""Operator drill over the real provider and an isolated HTTP store."""
import json

import pytest

from plugins.memory.mem0 import aegis_probe
from plugins.memory.mem0.hindsight_backend import NOT_FOUND, HindsightClient
from tests.plugins.memory import test_mem0_hindsight_backend as backend
from tests.plugins.memory.test_mem0_hindsight_atomic_batch import LINKED
from tests.plugins.memory.test_mem0_hindsight_atomic_delete import RETIRE, ROUTE

stores, make = backend.stores, backend.make


@pytest.fixture
def profile(stores, make, monkeypatch):
    _, hs, root = stores
    home = root / "profiles" / "aegis"
    home.mkdir(parents=True)
    make("hindsight", agent_id="aegis", pin_user_id=True, hindsight_atomic_delete=True, hindsight_curate=True)
    (root / "mem0.json").rename(home / "mem0.json")
    monkeypatch.setenv("HERMES_HOME", str(home))
    return hs, home


def test_probe_requires_explicit_apply_and_both_switches(profile):
    hs, home = profile
    assert aegis_probe.main([]) == 0 and not hs.calls
    conf = home / "mem0.json"
    conf.write_text(json.dumps({**json.loads(conf.read_text()), "hindsight_curate": False}))
    assert aegis_probe.main(["--apply-aegis"]) != 0 and not hs.calls


@pytest.fixture
def extracts(monkeypatch):
    """The store keeps this many facts of a save, each with the save's own words."""
    kept, retain = {"n": 3}, backend._Hindsight.retain

    def some(self, item):
        retain(self, {**item, "content": "\n".join([item["content"].replace("\n", " ")] * kept["n"])})
        self.docs[item["document_id"]] = item
    monkeypatch.setattr(backend._Hindsight, "retain", some)
    return kept


@pytest.mark.parametrize("mode", ["write", "read", "lost_sibling", "restore_all", "no_facts"])
def test_captured_siblings(profile, extracts, mode, capsys):
    hs, _ = profile
    extracts["n"] = 0 if mode == "no_facts" else 3
    records = "read" if mode in ("read", "restore_all") else "write"
    handle, receipts = hs.handle, {}

    def serve(method, path, body, params):
        if path == "/ext/fleet/status":
            return 200, {"fleet_records": records}
        if path == RETIRE:
            assert body["restore"] and len(body["fact_ids"]) == 1
            for fid, f in hs.facts.items():
                if mode == "restore_all" or fid in body["fact_ids"]:
                    f["state"] = "valid"
            return 200, {"document_id": body["document_id"], "restored": body["fact_ids"]}
        if path != ROUTE:
            return handle(method, path, body, params)
        mid, action = body["id"], body["action"]
        fact = mid.startswith("fact:")
        doc = hs.facts[mid[5:]]["document_id"] if fact else mid
        rows = [f for f in hs.facts.values() if f["document_id"] == doc and (not fact or f["id"] == mid[5:])]
        if action == "inspect":
            return 200, dict(document_id=doc, generation="v1", hard=False, stored=doc in hs.docs,
                             queued=0, facts=len(rows), live=sum(f["state"] == "valid" for f in rows))
        key = body["operation_key"]
        if action == "receipt":
            return 200, receipts[key]
        assert key not in receipts and body["generation"] == "v1"
        if action == "hide":
            assert fact and len(rows) == 1
            for f in hs.facts.values() if mode == "lost_sibling" else rows:
                f["state"] = "invalidated"
        else:
            assert action == "erase" and not fact
            hs.memory_delete(doc)
        receipts[key] = dict(action=action, generation="v1", operation_key=key, stored=True,
                             erased=action == "erase", facts=len(rows), queued_dropped=0)
        return 200, receipts[key]

    hs.handle = serve
    rc = aegis_probe.main(["--apply-aegis"])
    output = capsys.readouterr().out
    retain, = [b for _, path, b, *_ in hs.calls if path.endswith("/memories")]
    item, = retain["items"]
    assert not retain["async"] and item["metadata"]["capture_idem"] == item["document_id"]
    assert "write_kind:auto" in item["tags"] and "agent_id:aegis" in item["tags"]
    assert not any(line in output for line in item["content"].splitlines() if line)
    assert f"probe_document={item['document_id']}" in output and "probe_session=aegis-drill-" in output
    if mode == "no_facts":
        assert rc != 0 and "kept 0 facts" in output and "erased again" in output and not hs.docs
        assert [r["action"] for r in receipts.values()] == ["erase"]
    elif mode in ("lost_sibling", "restore_all"):
        assert rc != 0 and "PASS" not in output and hs.docs
        assert all(r["action"] == "hide" for r in receipts.values())
    else:
        assert rc == 0 and "PASS siblings_intact=1" in output and not hs.docs and not hs.facts
        assert ("selective_restore=1" in output) == (mode == "read")
        assert len(receipts) == (3 if mode == "read" else 2)
        assert len([b for _, path, b, *_ in hs.calls if path == ROUTE and b["action"] == "receipt"]) == len(receipts)


@pytest.mark.parametrize("in_file,in_env", [(None, "apollo"), ("apollo", "aegis")])
def test_another_agents_id_is_named(profile, monkeypatch, capsys, in_file, in_env):
    """mem0.json wins over the environment, so setting MEM0_AGENT_ID alone does not always help."""
    hs, home = profile
    conf = home / "mem0.json"
    conf.write_text(json.dumps({**json.loads(conf.read_text()), "agent_id": in_file}))
    monkeypatch.setenv("MEM0_AGENT_ID", in_env)
    assert aegis_probe.main(["--apply-aegis"]) == 1 and not hs.calls
    out = capsys.readouterr().out
    assert "agent id is apollo: agent_id in this profile's mem0.json must be aegis, or absent with MEM0_AGENT_ID=aegis" in out


@pytest.mark.parametrize("edit", [False, True])
def test_a_lost_save_leaves_its_ids_and_its_step(profile, edit, capsys):
    """The store takes the save and its answer is an error: what to look for is printed already, and where it stopped."""
    hs, home = profile
    conf = home / "mem0.json"
    conf.write_text(json.dumps({**json.loads(conf.read_text()), "hindsight_update": True}))
    handle, before = hs.handle, []

    def serve(method, path, body, params):
        if path == "/ext/fleet/status":
            return 200, {"fleet_records": "read"}
        if path == ROUTE:
            return 200, dict(document_id=body["id"], generation="v1", hard=False, stored=False, queued=0, facts=0, live=0)
        if path.endswith("/memories") and method == "POST":
            before.append(capsys.readouterr().out)
            handle(method, path, body, params)
            return 500, {"detail": "quoted: " + body["items"][0]["content"]}
        return handle(method, path, body, params)
    hs.handle = serve
    assert aegis_probe.main(["--apply-aegis", *(["--edit"] if edit else [])]) == 1
    doc, = hs.docs
    assert f"probe_document={doc}" in before[0] and "probe_session=aegis-" in before[0]
    after = capsys.readouterr().out
    assert f"Error at step: save the {'first text' if edit else 'turn'}" in after and "quoted" not in after
    assert hs.docs[doc]["content"] not in before[0] + after


@pytest.fixture
def edited(profile, monkeypatch):
    """The keyed store with replace, undo and history. ``hs.fault`` may answer a request first; ``hs.kept``: text an erase leaves."""
    hs, home = profile
    conf = home / "mem0.json"
    conf.write_text(json.dumps({**json.loads(conf.read_text()), "hindsight_update": True}))
    handle, receipts, events, known = hs.handle, {}, [], {}
    hs.fault, hs.kept = lambda *request: None, None

    def put(doc, state):
        for f in hs.facts.values():
            if f["document_id"] == doc:
                f["state"] = state

    def keyed(body):
        mid, action, key = body["id"], body["action"], body.get("operation_key")
        if action == "history":
            gone = {"erased": True, **({"text": hs.kept} if hs.kept else {})}
            return 200, {"events": events, "memories": {d: {"text": hs.docs[d]["content"]} if d in hs.docs else gone for d in known}}
        rows = [f for f in hs.facts.values() if f["document_id"] == mid]
        if action == "inspect":
            return 200, dict(document_id=mid, generation="v1", hard=False, stored=mid in hs.docs, queued=0, facts=len(rows),
                             live=sum(f["state"] == "valid" for f in rows), **({"edited_into": known[mid]} if known.get(mid) else {}))
        if action == "receipt":
            return 200, receipts[key]
        said = dict(action=action, generation="v1", operation_key=key, stored=True, erased=action == "erase", facts=len(rows), queued_dropped=0)
        if action == "replace":
            known.update({mid: "new", "new": None})
            put(mid, "invalidated")
            hs.retain({"document_id": "new", "content": body["text"], "tags": ["agent_id:aegis"]})
        elif action == "undo":
            known[mid] = None
            put(mid, "valid")
            put("new", "invalidated")
        else:
            hs.memory_delete(mid)
        if action != "erase":
            said.update(id=mid, document_id=mid, fact_ids=[f["id"] for f in rows], successor="new", actor="aegis")
        events.append({"event": {"replace": "EDIT", "undo": "UNDO", "erase": "DELETE"}[action], "actor": "aegis"})
        receipts[key] = said
        return 200, said

    def serve(method, path, body, params):
        if (answer := hs.fault(method, path, body)) is not None:
            return answer
        return keyed(body) if path == ROUTE else handle(method, path, body, params)
    monkeypatch.setattr(hs, "handle", serve)
    return hs


@pytest.mark.parametrize("kept", [None, "a fragment without the label"])
def test_an_edit_passes_only_when_no_erased_text_is_left_in_the_history(edited, capsys, kept):
    edited.kept = kept
    rc = aegis_probe.main(["--apply-aegis", "--edit"])
    out = capsys.readouterr().out
    assert not edited.docs and (rc, "PASS edit=1" in out) == ((1, False) if kept else (0, True))
    assert ("the history by an erased fact's id lacks a change or still has text" in out) is bool(kept)
    assert "fragment" not in out


@pytest.mark.parametrize("kept,step", [(1, "inspect the first text"), (0, "erase the planted text, of which too few facts were kept")])
def test_a_failure_after_the_save_is_not_called_a_failed_save(edited, extracts, capsys, kept, step):
    """The store stops answering inspections after the save, or after the erase of a save that left no fact."""
    extracts["n"], erased = kept, []

    def answer(method, path, body):
        if path == ROUTE and body["action"] == "receipt":
            erased.append(1)
        return (500, {"detail": "quoted"}) if path == ROUTE and body["action"] == "inspect" and (kept or erased) else None
    edited.fault = answer
    assert aegis_probe.main(["--apply-aegis", "--edit"]) == 1
    out = capsys.readouterr().out
    assert f"at step: {step} " in out and "quoted" not in out


@pytest.fixture
def chained(profile, monkeypatch):
    """The keyed store, its links read from the reasons that the corrections left. ``hs.fault`` may answer a request first."""
    hs, home = profile
    conf = home / "mem0.json"
    conf.write_text(json.dumps({**json.loads(conf.read_text()), "supersedes_retires": True}))
    handle, hs.receipts, hs.fault = hs.handle, {}, lambda *request: None

    def replaced(doc):
        old = {f["document_id"] for f in hs.facts.values() if str(f["invalidation_reason"]).endswith(f"superseded_by:{doc}")}
        return [i for o in old for i in (*replaced(o), o)]

    def keyed(body):
        mid, action, key = body["id"], body["action"], body.get("operation_key")
        rows = [f for f in hs.facts.values() if f["document_id"] == mid]
        if action == "inspect":
            return 200, dict(document_id=mid, generation="v1", hard=False, stored=mid in hs.docs, queued=0,
                             facts=len(rows), live=sum(f["state"] == "valid" for f in rows))
        if action == "receipt":
            return 200, hs.receipts.get(key, {})
        assert action == "erase"
        code, said = hs.memory_delete(mid, body.get("version"), body.get("linked", False))
        if code != 200:
            return code, said
        hs.receipts[key] = dict(action=action, generation="v1", operation_key=key, stored=True, erased=True, facts=len(rows), queued_dropped=0)
        return 200, hs.receipts[key]

    def serve(method, path, body, params):
        if (answer := hs.fault(method, path, body)) is not None:
            return answer
        if path == ROUTE:
            return keyed(body)
        if path == LINKED:
            hs.links = {body["id"]: {"ids": replaced(body["id"])}}
        return handle(method, path, body, params)
    monkeypatch.setattr(hs, "handle", serve)
    monkeypatch.setattr(aegis_probe, "_LATE_S", 0)
    hs.retain({"document_id": "real", "content": "the NAS is at .10", "tags": ["agent_id:aegis"]})
    return hs, home


def _probe_chain(hs, capsys):
    """(exit code, the PASS/FAIL words, the whole output). No made-up text may be printed or kept, and nothing real may go."""
    rc = aegis_probe.main(["--apply-aegis", "--chain"])
    said = capsys.readouterr()
    assert "observatory" not in said.out + said.err and "ferry" not in said.out + said.err and "quoted" not in said.out + said.err
    assert hs.live("real") == ["the NAS is at .10"]
    lines = said.out.splitlines()
    assert lines[-1] == f"PROBE={'fail' if rc else 'ok'}"
    return rc, [w for w in (line.split()[0] for line in lines) if w in ("PASS", "FAIL")], said.out


def test_a_chain_is_previewed_confirmed_and_erased(chained, capsys):
    hs, home = chained
    rc, steps, out = _probe_chain(hs, capsys)
    assert rc == 0 and steps == ["PASS"] * 9 and set(hs.docs) == {"real"}
    erased = [b for _, path, b, *_ in hs.calls if path == ROUTE and b["action"] == "erase"]
    ids = out.split("probe_documents=")[1].split()[0].split(",")
    assert [(b["id"], b.get("linked", False), "version" in b) for b in erased] == [
        (ids[0], True, True), (ids[1], True, True), (ids[2], False, True), (out.split("unrelated=")[1].split()[0], False, False)]
    assert not (home / "state" / "background-review-mem0.jsonl").exists()


@pytest.mark.parametrize("fault,failed", [
    ("preview_erases", "FAIL the preview"), ("live_link", "FAIL the delete with the token"), ("other_goes_too", "FAIL the unrelated memory"),
    ("not_retired", "FAIL correction 2"), ("lost_save", "FAIL save"), ("lost_correction", "FAIL correction 1"), ("lying_erase", "FAIL all three")])
def test_a_failed_chain_leaves_nothing_behind(chained, capsys, fault, failed):
    hs, _ = chained
    saves, before = [], hs.handle

    def answer(method, path, body):
        made_up = [d for d in hs.docs if d != "real"]
        if path.endswith("/memories") and method == "POST":
            saves.append(body["items"][0])
            if (fault, len(saves)) in (("lost_save", 2), ("lost_correction", 3)):
                hs.retain(saves[-1])
                return 500, {"detail": "quoted: " + saves[-1]["content"]}
        if fault == "not_retired" and method == "PATCH" and len(saves) == 4:
            return 500, {"detail": "quoted"}
        if path == LINKED and fault == "preview_erases":
            hs.fault = lambda *request: None
            said = before(method, path, body, {})
            hs.memory_delete(made_up[0])
            return said
        if path == ROUTE and body["action"] == "erase" and body.get("version"):
            if fault == "live_link":
                return 409, {"detail": "not applied: this memory is live", "reason": "live"}
            if fault == "other_goes_too" and saves[1]["document_id"] in hs.docs:
                hs.memory_delete(saves[1]["document_id"])
            if fault == "lying_erase":
                key = body["operation_key"]
                return 200, dict(action="erase", generation="v1", operation_key=key, stored=True, erased=True, facts=1, queued_dropped=0)
        return None
    hs.fault = answer
    rc, steps, out = _probe_chain(hs, capsys)
    assert rc == 1 and failed in out and steps.count("FAIL") == 1 and out.splitlines()[-2].startswith("PASS erase the rest")
    assert set(hs.docs) == {"real"}


def test_a_save_that_lands_after_its_lost_answer_is_erased_too(chained, monkeypatch, capsys):
    hs, _ = chained
    late = []

    def answer(method, path, body):
        if path.endswith("/memories") and method == "POST":
            late.append(body["items"][0])
            return 504, {"detail": "quoted"}
        if path == ROUTE and len(late) == 1:
            late.append("asked once: not there yet")
        elif path == ROUTE and len(late) == 2:
            late.append(hs.retain(late[0]))
        return None
    hs.fault = answer
    monkeypatch.setattr(aegis_probe, "_LATE_S", 60)
    monkeypatch.setattr(aegis_probe.time, "sleep", lambda s: None)
    rc, steps, _ = _probe_chain(hs, capsys)
    assert rc == 1 and steps == ["PASS", "FAIL", "PASS"] and len(late) == 3 and set(hs.docs) == {"real"}


@pytest.mark.parametrize("lands", [True, False])
def test_a_correction_that_lands_later_under_another_id_is_erased_or_named(chained, monkeypatch, capsys, lands):
    """remember() did not find the old text: it saves the correction in other words and does not wait."""
    hs, _ = chained
    queued, asked = [], []

    def answer(method, path, body):
        if path.endswith("/memories") and method == "POST" and body["async"]:
            queued.append(body["items"][0])
            return 200, {}
        if path == ROUTE and queued and body["id"] == queued[0]["document_id"]:
            asked.append(1)
            if lands and len(asked) == 3:
                hs.retain(queued[0])
        return None
    hs.fault = answer
    monkeypatch.setattr(HindsightClient, "find_superseded", lambda self, text: ([], NOT_FOUND))
    if lands:
        monkeypatch.setattr(aegis_probe, "_LATE_S", 60)
        monkeypatch.setattr(aegis_probe.time, "sleep", lambda s: None)
    rc, steps, out = _probe_chain(hs, capsys)
    assert rc == 1 and steps == ["PASS", "PASS", "FAIL", "PASS" if lands else "FAIL"] and set(hs.docs) == {"real"}
    assert lands or queued[0]["document_id"] in out.split("MAY STILL LAND")[1]


@pytest.mark.parametrize("n", range(6))
def test_a_chain_stops_before_the_first_save_when_one_of_its_ids_is_in_use(chained, monkeypatch, capsys, n):
    hs, _ = chained
    init, used = aegis_probe._Chain.__init__, []

    def seeded(chain, provider):
        init(chain, provider)
        used.append((*chain.ids, chain.other, *chain.unlinked)[n])
        hs.retain({"document_id": used[0], "content": "not the probe's", "tags": ["agent_id:aegis"]})
    monkeypatch.setattr(aegis_probe._Chain, "__init__", seeded)
    rc, steps, out = _probe_chain(hs, capsys)
    assert rc == 1 and steps == ["FAIL"] and f"nothing was sent: {used[0]}\n" in out and set(hs.docs) == {"real", used[0]}
    assert all(path == ROUTE and body["action"] == "inspect" for method, path, body, *_ in hs.calls if method != "GET")


@pytest.mark.parametrize("fault,kept", [(None, (4, 5)), ("first_save", (1, 2, 3, 4, 5)), ("correction_1", (2, 5))])
def test_the_cleanup_never_erases_an_id_that_the_run_did_not_reach(chained, monkeypatch, capsys, fault, kept):
    """Something else is saved under those ids after the check that they are unused."""
    hs, _ = chained
    start, foreign, saves = aegis_probe._start_chain, set(), []

    def started():
        chain = start()
        foreign.update((*chain.ids, chain.other, *chain.unlinked)[n] for n in kept)
        for mid in foreign:
            hs.retain({"document_id": mid, "content": "not the probe's", "tags": ["agent_id:aegis"]})
        return chain

    def answer(method, path, body):
        if path.endswith("/memories") and method == "POST":
            saves.append(1)
            if (fault, len(saves)) in (("first_save", 1), ("correction_1", 3)):
                return 500, {"detail": "quoted"}
        return None
    hs.fault = answer
    monkeypatch.setattr(aegis_probe, "_start_chain", started)
    rc, steps, _ = _probe_chain(hs, capsys)
    assert rc == (1 if fault else 0) and steps[-1] == "PASS" and set(hs.docs) == {"real"} | foreign


@pytest.mark.parametrize("n", [1, 2])
@pytest.mark.parametrize("linked", [True, False])
def test_a_correction_that_landed_without_an_answer_is_erased_under_either_id(chained, monkeypatch, capsys, n, linked):
    hs, _ = chained
    saves, find = [], HindsightClient.find_superseded

    def answer(method, path, body):
        if path.endswith("/memories") and method == "POST":
            saves.append(body["items"][0])
            if len(saves) == n + 2:
                hs.retain(saves[-1])
                return 500, {"detail": "quoted"}
        return None
    hs.fault = answer
    monkeypatch.setattr(HindsightClient, "find_superseded",
                        lambda self, text: find(self, text) if linked or len(saves) < n + 1 else ([], NOT_FOUND))
    rc, steps, out = _probe_chain(hs, capsys)
    assert rc == 1 and f"FAIL correction {n}" in out and steps[-1] == "PASS" and set(hs.docs) == {"real"}
    assert ("Supersedes:" in saves[-1]["content"], "Corrects:" in saves[-1]["content"]) == (not linked, linked)


@pytest.mark.parametrize("linked", [True, False])
def test_a_correction_that_is_interrupted_after_it_was_sent_is_erased(chained, monkeypatch, capsys, linked):
    hs, _ = chained
    remember = aegis_probe._ProbeProvider.remember

    def interrupted(self, *args, **kwargs):
        remember(self, *args, **kwargs)
        assert len(hs.docs) == 4
        raise KeyboardInterrupt
    monkeypatch.setattr(aegis_probe._ProbeProvider, "remember", interrupted)
    if not linked:
        monkeypatch.setattr(HindsightClient, "find_superseded", lambda self, text: ([], NOT_FOUND))
    rc, steps, out = _probe_chain(hs, capsys)
    assert rc == 1 and "FAIL correction 1 replaces the text before it: KeyboardInterrupt" in out
    assert steps[-1] == "PASS" and set(hs.docs) == {"real"}


def test_a_document_that_only_quotes_the_label_is_named_and_kept(chained, capsys):
    hs, _ = chained

    def answer(method, path, body):
        if path.endswith("/memories") and method == "POST" and "quotes" not in hs.docs:
            label = next(w for w in body["items"][0]["content"].split() if w.startswith("zq")).strip(":")
            hs.retain({"document_id": "quotes", "content": f"the operator ran the probe {label}", "tags": ["agent_id:aegis"]})
        return None
    hs.fault = answer
    rc, steps, out = _probe_chain(hs, capsys)
    assert rc == 1 and steps == ["PASS"] * 8 + ["FAIL"] and set(hs.docs) == {"real", "quotes"}
    assert "NOT ERASED" in out and out.splitlines()[-2].endswith(" quotes")


def test_a_failed_search_for_the_label_does_not_stop_the_cleanup(chained, capsys):
    hs, _ = chained

    def answer(method, path, body):
        if path == ROUTE and body["action"] == "erase" and body.get("version"):
            hs.fault = lambda method, path, body: (503, {"detail": "quoted"}) if path.endswith("/documents") else None
            return 409, {"detail": "not applied: this memory is live", "reason": "live"}
        return None
    hs.fault = answer
    rc, steps, out = _probe_chain(hs, capsys)
    assert rc == 1 and steps[-2:] == ["FAIL", "FAIL"] and "the search for the label failed" in out and set(hs.docs) == {"real"}


def test_a_chain_that_cannot_be_cleaned_up_names_what_is_left(chained, capsys):
    hs, _ = chained
    hs.fault = lambda method, path, body: (403, {"detail": "quoted"}) if path == ROUTE and body["action"] == "erase" else None
    rc, _, out = _probe_chain(hs, capsys)
    left = next(line for line in out.splitlines() if "LEFT BEHIND" in line)
    assert rc == 1 and set(left.split("LEFT BEHIND ")[1].split()) == set(hs.docs) - {"real"}


@pytest.mark.parametrize("change", [{"supersedes_retires": False}, {"hindsight_atomic_delete": False}, {"pin_user_id": False},
                                    {"max_delete_per_hour": 6}, {"agent_id": "apollo"}])
def test_a_chain_is_refused_before_anything_is_sent(chained, capsys, change):
    hs, home = chained
    conf = home / "mem0.json"
    conf.write_text(json.dumps({**json.loads(conf.read_text()), **change}))
    rc, steps, _ = _probe_chain(hs, capsys)
    assert rc == 1 and steps == ["FAIL"] and not hs.calls


def test_a_chain_needs_the_aegis_home_and_the_apply_flag(chained, monkeypatch, capsys):
    hs, home = chained
    assert aegis_probe.main(["--chain"]) == 0 and "OFF" in capsys.readouterr().out
    monkeypatch.setenv("HERMES_HOME", str(home.parent))
    rc, steps, out = _probe_chain(hs, capsys)
    assert rc == 1 and steps == ["FAIL"] and "not the Aegis home" in out and not hs.calls
