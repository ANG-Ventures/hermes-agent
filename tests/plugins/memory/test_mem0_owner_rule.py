"""A save that says something is the owner's rule names its message; recall labels the stored ones that do not (t_7fde7d9b)."""

import json

import pytest

from plugins.memory.mem0 import hindsight_hold, owner_rule
from tests.plugins.memory import test_mem0_hindsight_backend as backends
from tests.plugins.memory.test_mem0_hindsight_backend import _call, _drain

make, stores = backends.make, backends.stores  # fixtures

MSG = "1586311889003217016"
UNCITED = "Ace ruled that every rule carries its source."
CITED = f"Ace ruled that every rule carries its source (Discord {MSG})."
PLAIN = "The NAS is at 10.0.0.10."


def _save(p, tool, text):
    return _call(p, tool, conclusion=text) if tool == "mem0_conclude" else p.remember(text)


@pytest.mark.parametrize("backend", ["mem0", "hindsight"])
@pytest.mark.parametrize("tool", ["mem0_conclude", "mem0_remember"])
def test_an_uncited_owner_rule_is_refused_before_any_request(stores, make, backend, tool):
    mem0, hs, _ = stores
    p = make(backend)
    for text in (UNCITED, "Agents land their own PRs, per the owner.", f"{UNCITED} Seen in Discord {MSG}."):
        out = _save(p, tool, text)
        assert "Nothing was stored" in out["error"] and "message id" in out["error"]
    assert mem0.calls == hs.calls == []
    for text in (CITED, PLAIN, "Ace ruled it (Telegram msg 4184)."):
        assert _save(p, tool, text)["result"] == "Fact stored."


def test_a_refused_save_is_neither_held_nor_queued(stores, make, monkeypatch):
    _, hs, _ = stores
    p = make("hindsight")
    monkeypatch.setattr(hindsight_hold, "active", lambda: True)
    assert "error" in _call(p, "mem0_conclude", conclusion=UNCITED)
    assert p.remember(UNCITED)["verdict"] == "refused_uncited"
    assert hindsight_hold.held() == []
    monkeypatch.setattr(hindsight_hold, "active", lambda: False)
    hs.stop()
    assert "error" in _call(p, "mem0_conclude", conclusion=UNCITED)
    assert _call(p, "mem0_conclude", conclusion=CITED)["queued"] is True
    hs.start()
    _drain(p._get_capture_pipeline())
    (doc,) = hs.docs.values()
    assert doc["content"] == CITED and doc["metadata"][owner_rule.SOURCE_KEY] == MSG


def test_a_replayed_fact_is_stored(stores, make):
    """It was accepted before the check, and nobody is left to add an id."""
    p = make("hindsight")
    p._replay_at = 1_798_000_000.0
    assert p.remember(UNCITED)["verdict"] == "stored"


def test_a_register_id_counts_only_when_the_register_holds_it(stores, make):
    _, _, home = stores
    p = make("hindsight")
    text = "Ace ruled that every rule carries its source (sr_cite_rules)."
    assert "error" in _call(p, "mem0_conclude", conclusion=text)
    (home / "config").mkdir()
    (home / "config" / "owner-rules.jsonl").write_text(json.dumps({"op": "record", "id": "sr_cite_rules"}) + "\n")
    assert _call(p, "mem0_conclude", conclusion=text)["result"] == "Fact stored."


def _recall(p):
    """The three ways a row reaches the model: search, profile, automatic recall."""
    p.queue_prefetch("which rules carry their source")
    p._prefetch_future.result(timeout=10)
    return (_call(p, "mem0_search", query="which rules")["results"], _call(p, "mem0_profile")["result"],
            p.prefetch("which rules carry their source"))


def _fact(hs, doc, text, **metadata):
    hs.retain({"document_id": doc, "content": text, "metadata": metadata})


def test_recall_labels_only_an_owner_rule_without_a_message(stores, make):
    _, hs, _ = stores
    _fact(hs, "bare", UNCITED)
    _fact(hs, "plain", PLAIN)
    _fact(hs, "cited", CITED)
    _fact(hs, "moved", f"Ace ruled that ids are kept. | When: today | Where: Discord {MSG}")
    _fact(hs, "lost", "Ace ruled that ids can be lost.", owner_rule_source=MSG)
    before = json.dumps(hs.facts)
    rows, profile, auto = _recall(make("hindsight"))
    assert {r["id"]: r.get("owner_rule") for r in rows} == {
        "bare": owner_rule.LABEL, "plain": None, "cited": None, "moved": None, "lost": f"source: {MSG}"}
    assert rows[0]["memory"] == UNCITED  # the stored text stays as it is: forget and supersedes name a row by it
    for text in (profile, auto):
        assert f"{UNCITED} [{owner_rule.LABEL}]" in text and f"[source: {MSG}]" in text
        assert text.count(" [") == 2
    assert json.dumps(hs.facts) == before


def test_the_switch_turns_the_label_off(stores, make):
    _, hs, _ = stores
    _fact(hs, "bare", UNCITED)
    rows, profile, auto = _recall(make("hindsight", owner_rule_label=False))
    assert rows == [{"id": "bare", "memory": UNCITED, "score": 0.5}]
    assert profile == UNCITED and owner_rule.LABEL not in auto
