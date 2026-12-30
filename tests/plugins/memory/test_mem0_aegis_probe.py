"""Operator drill over the real provider and an isolated HTTP store."""
import json

import pytest

from plugins.memory.mem0 import aegis_probe
from tests.plugins.memory import test_mem0_hindsight_backend as backend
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


def test_another_agents_id_is_named(profile, monkeypatch, capsys):
    hs, home = profile
    conf = home / "mem0.json"
    conf.write_text(json.dumps({k: v for k, v in json.loads(conf.read_text()).items() if k != "agent_id"}))
    monkeypatch.setenv("MEM0_AGENT_ID", "apollo")
    assert aegis_probe.main(["--apply-aegis"]) == 1 and not hs.calls
    assert "agent id is apollo, set MEM0_AGENT_ID=aegis" in capsys.readouterr().out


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
