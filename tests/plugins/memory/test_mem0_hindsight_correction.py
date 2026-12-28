"""``supersedes_retires`` when the store gives no answer to one of the hides (audit row A08, t_6ee22b7b). The store has no
retire route here; with it, see test_mem0_hindsight_retire_route.py."""
import json

from tests.plugins.memory import test_mem0_hindsight_backend as backend
from tests.plugins.memory.test_mem0_hindsight_backend import NEW, _call, _save

stores, make = backend.stores, backend.make   # its fixtures


def _second_hide_unanswered(hs, monkeypatch, down=False):
    """The store applies the second hide and its answer is lost. ``down``: from then on it takes no change at all."""
    real, hides = hs.handle, []

    def handle(method, path, body, params):
        if method == "PATCH" and body["state"] == "invalidated":
            hides.append(path)
        elif method == "PATCH" and down:
            return None, None
        answer = real(method, path, body, params)
        return (None, None) if method == "PATCH" and body["state"] == "invalidated" and len(hides) == 2 else answer
    monkeypatch.setattr(hs, "handle", handle)


def test_a_hide_without_an_answer_is_set_back_too(stores, make, monkeypatch):
    _, hs, home = stores
    _save(hs, "old", "a one", "b two", "c three", text="what was typed")
    p = make("hindsight", supersedes_retires=True)
    _second_hide_unanswered(hs, monkeypatch)
    out = p.remember(NEW, supersedes="what was typed")
    assert hs.live("old") == ["a one", "b two", "c three"]
    assert "Nothing was retired: hiding it failed" in out["result"] and "partly hidden" not in out["result"]
    last = json.loads((home / "mem0-destructive-ledger.jsonl").read_text().splitlines()[-1])
    assert last["outcome"] == "fail" and p._velocity_count("forget") == 0


def test_a_correction_that_cannot_be_taken_back_names_the_memory(stores, make, monkeypatch):
    _, hs, home = stores
    _save(hs, "old", "a one", "b two", "c three", text="what was typed")
    p, ids, real = make("hindsight", supersedes_retires=True), list(hs.facts), hs.handle
    _second_hide_unanswered(hs, monkeypatch, down=True)
    out = p.remember(NEW, supersedes="what was typed")
    assert hs.live("old") == ["c three"] and "Nothing was retired" not in out["result"]
    assert all("old memory old may be partly hidden" in out[k] for k in ("result", "not_retired"))
    last = json.loads((home / "mem0-destructive-ledger.jsonl").read_text().splitlines()[-1])
    assert (last["outcome"], last["id"], last["facts_unknown"]) == ("partial", "old", [f"fact:{i}" for i in ids[:2]])
    assert "old memory old may be partly hidden" in last["error"]
    assert "partly hidden" in (home / "state" / "background-review-mem0.jsonl").read_text()
    monkeypatch.setattr(hs, "handle", real)
    assert _call(p, "memory_forget", memory_id="old", restore=True)["result"] == "restored" and len(hs.live("old")) == 3
