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


@pytest.mark.parametrize("mode", ["write", "read", "lost_sibling", "restore_all"])
def test_captured_siblings(profile, mode, capsys):
    hs, _ = profile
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
    if mode in ("lost_sibling", "restore_all"):
        assert rc != 0 and "PASS" not in output and hs.docs
        assert all(r["action"] == "hide" for r in receipts.values())
    else:
        assert rc == 0 and "PASS siblings_intact=1" in output and not hs.docs and not hs.facts
        assert ("selective_restore=1" in output) == (mode == "read")
        assert len(receipts) == (3 if mode == "read" else 2)
        assert len([b for _, path, b, *_ in hs.calls if path == ROUTE and b["action"] == "receipt"]) == len(receipts)
