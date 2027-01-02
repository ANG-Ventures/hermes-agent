"""``supersedes_retires``: what a correction may hide, copy and store twice, where a search shows it, and a store that gives no
answer to the hide (audit row A08, t_6ee22b7b). The store has no retire route here; with it, see
test_mem0_hindsight_retire_route.py."""
import itertools
import json

import pytest

from plugins.memory.mem0 import hindsight_backend
from tests.plugins.memory import test_mem0_hindsight_backend as backend
from tests.plugins.memory.test_mem0_hindsight_backend import MARKED, NEW, OLD, SECRET, WHOLE, _call, _save

stores, make = backend.stores, backend.make   # its fixtures


def _hide_unanswered(hs, monkeypatch, down=False):
    """The store applies the hide and its answer is lost. ``down``: from then on it takes no change at all."""
    real = hs.handle

    def handle(method, path, body, params):
        hides = method == "PATCH" and body["state"] == "invalidated"
        if method == "PATCH" and not hides and down:
            return None, None
        answer = real(method, path, body, params)
        return (None, None) if hides else answer
    monkeypatch.setattr(hs, "handle", handle)


def test_a_hide_without_an_answer_is_set_back_too(stores, make, monkeypatch):
    _, hs, home = stores
    _save(hs, "old", "a one", "b two", "c three")
    p = make("hindsight", supersedes_retires=True)
    _hide_unanswered(hs, monkeypatch)
    out = p.remember(NEW, supersedes="b two")
    assert hs.live("old") == ["a one", "b two", "c three"]
    assert "Nothing was retired: hiding it failed" in out["result"] and "partly hidden" not in out["result"]
    last = json.loads((home / "mem0-destructive-ledger.jsonl").read_text().splitlines()[-1])
    assert last["outcome"] == "fail" and p._velocity_count("forget") == 0


def test_a_correction_that_cannot_be_taken_back_names_the_memory(stores, make, monkeypatch):
    _, hs, home = stores
    _save(hs, "old", "a one", "b two", "c three")
    p, ids, real = make("hindsight", supersedes_retires=True), list(hs.facts), hs.handle
    _hide_unanswered(hs, monkeypatch, down=True)
    out = p.remember(NEW, supersedes="b two")
    assert hs.live("old") == ["a one", "c three"] and "Nothing was retired" not in out["result"]
    assert all("old memory old may be partly hidden" in out[k] for k in ("result", "not_retired"))
    last = json.loads((home / "mem0-destructive-ledger.jsonl").read_text().splitlines()[-1])
    assert (last["outcome"], last["id"], last["facts_unknown"]) == ("partial", "old", [f"fact:{ids[1]}"])
    assert "old memory old may be partly hidden" in last["error"]
    assert "partly hidden" in (home / "state" / "background-review-mem0.jsonl").read_text()
    monkeypatch.setattr(hs, "handle", real)
    assert _call(p, "memory_forget", memory_id="old", restore=True)["result"] == "restored" and len(hs.live("old")) == 3


@pytest.mark.parametrize("again", [False, True])
@pytest.mark.parametrize("kind", ["word for word", "one fact was made of it", "forgotten and saved again", "forgotten and extracted again",
                                  "forgotten and extracted again in other words"])
@pytest.mark.parametrize("named", ["text", "fact id"])
def test_a_correction_of_one_decision_leaves_a_save_of_three_live(stores, make, named, kind, again):
    """Such a save is one fact: naming it points at it, and does not say that all of it is wrong."""
    _, hs, _ = stores
    three = "The shed gets solar power, the museum room is closed on Tuesdays, and the ferry hull is blue."
    typed = three if kind in ("word for word", "forgotten and saved again") else "what was typed"
    p = make("hindsight", supersedes_retires=True)
    forgets = 0
    if "forgotten" in kind:
        _save(hs, "old", f"It was decided: {three}" if "other words" in kind else three, text=typed)
        assert _call(p, "memory_forget", memory_id="old")["forgotten"] == 1
        archived, forgets = dict(hs.facts), 1
    _save(hs, "old", three, text=typed)
    fact, = hs.facts
    if forgets:
        hs.facts.update(archived)   # saving again leaves the archive alone
    for _ in range(1 + again):   # pointing twice is still pointing
        out = p.remember("The shed gets tidal power.", supersedes=three if named == "text" else f"fact:{fact}")
        assert hs.live("old") == [three] and "retired" not in out and p._velocity_count("forget") == forgets
        assert out["old_save"] == {"id": WHOLE, "memory": three} and "live_facts" not in out
        assert out["not_retired"] in out["result"] and "ferry" not in out["not_retired"]
    (new,) = set(hs.docs) - {"old"}
    assert hs.live(new) == [f'The shed gets tidal power. (Corrects: "{three}")']
    assert p.remember("The shed gets tidal power.", supersedes=WHOLE)["retired"] == {"id": "old", "facts": 1}
    assert hs.live("old") == [] and set(hs.docs) == {"old", new}


@pytest.mark.parametrize("named", ["text", "fact id"])
def test_a_fact_that_is_all_of_the_saved_text_is_only_pointed_at_also_when_another_was_hidden(stores, make, named):
    """It says every decision of the save, so that it once had a neighbour is no reason to hide it at once."""
    _, hs, _ = stores
    three = "The shed gets solar power, the museum room is closed on Tuesdays, and the ferry hull is blue."
    _save(hs, "old", three, "the ferry hull is blue", text=three)
    fact, part = hs.facts
    p = make("hindsight", supersedes_retires=True, hindsight_curate=True)
    assert _call(p, "memory_forget", memory_id=f"fact:{part}")["forgotten"] == 1
    out = p.remember("The shed gets tidal power.", supersedes=three if named == "text" else f"fact:{fact}")
    assert hs.live("old") == [three] and out["old_save"]["id"] == WHOLE


@pytest.mark.parametrize("named", ["text", "fact id"])
@pytest.mark.parametrize("stored, hidden", [("2027-01-01T00:00:00", ["2027-01-02T00:00:00+00:00"]), ("2027-01-01T00:00:00+00:00", ["2027-01-02T00:00:00"]),
                                            ("2027-01-01T00:00:00+00:00", [""]), ("2027-01-01T00:00:00+00:00", ["2027-01-02T00:00:00+00:00", ""]),
                                            ("no time", ["2027-01-02T00:00:00+00:00"])])
def test_times_of_the_store_that_cannot_be_compared_hide_nothing_at_once(stores, make, named, stored, hidden):
    """Whether the hidden facts were live beside this one is then in doubt: it is pointed at, and the correction is stored."""
    _, hs, _ = stores
    _save(hs, "old", OLD, *(f"it has {n} disks" for n in range(len(hidden))), text="what was typed")
    fact, *others = hs.facts
    p = make("hindsight", supersedes_retires=True, hindsight_curate=True)
    for other, when in zip(others, hidden):
        assert _call(p, "memory_forget", memory_id=f"fact:{other}")["forgotten"] == 1
        hs.facts[other]["invalidated_at"] = when
    hs.written["old"] = stored
    out = p.remember(NEW, supersedes=OLD if named == "text" else f"fact:{fact}")
    assert hs.live("old") == [OLD] and out["old_save"] == {"id": WHOLE, "memory": OLD} and "retired" not in out
    (new,) = set(hs.docs) - {"old"}
    assert hs.live(new) == [MARKED]


@pytest.mark.parametrize("named", ["text", "fact id", "whole id"])
def test_a_correction_copies_no_secret_out_of_the_memory_it_names(stores, make, named):
    _, hs, home = stores
    _save(hs, "old", f"the NAS at .10 takes {SECRET}", text="what was typed")
    fact, = hs.facts
    p = make("hindsight", supersedes_retires=True)
    out = p.remember(NEW, supersedes={"text": "what was typed", "fact id": f"fact:{fact}", "whole id": WHOLE}[named])
    out.pop("matched")   # the nearest stored fact, as a search returns it
    (new,) = set(hs.docs) - {"old"}
    assert hs.live(new) == [f'{NEW} (Corrects: "[withheld: secret-shaped]")']
    assert SECRET not in json.dumps([out, hs.docs[new]]) + (home / "state" / "background-review-mem0.jsonl").read_text()
    assert p.remember(NEW, supersedes=WHOLE)["verdict"] in ("stored_supersedes", "deduped_exact")
    assert hs.live("old") == [] and set(hs.docs) == {"old", new}


def test_the_list_of_several_facts_shows_no_secret(stores, make):
    _, hs, _ = stores
    _save(hs, "old", OLD, f"it takes {SECRET}", text="what was typed")
    out = make("hindsight", supersedes_retires=True).remember(NEW, supersedes="what was typed")
    assert [f["memory"] for f in out["live_facts"]] == [OLD, "[withheld: secret-shaped]"]


@pytest.mark.parametrize("named", ["whole id", "fact id", "text of one of several"])
def test_a_retried_correction_is_stored_once(stores, make, named):
    """The reply of the call that hid the old fact was lost, and the same call comes again."""
    _, hs, _ = stores
    _save(hs, "old", OLD, *(["it runs TrueNAS"] if named != "whole id" else []), text="what was typed")
    p, fact = make("hindsight", supersedes_retires=True), next(iter(hs.facts))
    name = {"whole id": WHOLE, "fact id": f"fact:{fact}"}.get(named, OLD)
    assert p.remember(NEW, supersedes=name)["retired"]["facts"] == 1
    docs, facts = dict(hs.docs), json.dumps(hs.facts)
    assert p.remember(NEW, supersedes=name)["verdict"] == "deduped_exact"
    assert hs.docs == docs and json.dumps(hs.facts) == facts and p._velocity_count("forget") == 1


def test_a_correction_is_shown_before_a_memory_that_is_shown_as_it_was_typed(stores, make):
    _, hs, _ = stores
    _save(hs, "old", OLD, text="what was typed")
    hs.whole.add("old")
    p = make("hindsight", supersedes_retires=True)
    p.remember(NEW, supersedes="what was typed")
    assert [r["memory"] for r in _call(p, "memory_search", query="NAS")["results"]] == [MARKED, "what was typed"]


@pytest.mark.parametrize("ranked", list(itertools.permutations("ABC")))
def test_a_chain_of_corrections_is_shown_newest_first_however_it_is_ranked(ranked):
    """B corrects A and C corrects B: by the id in the row, or by the text alone (a row from before that id was kept)."""
    for link in ({"B": {"supersedes_id": "A"}, "C": {"supersedes_id": "B"}}, {"B": {"supersedes": "text A"}, "C": {"supersedes": "text B"}}):
        rows = [{"id": i, "memory": f"text {i}", "metadata": link.get(i, {})} for i in ("x", *ranked, "y")]
        assert [r["id"] for r in hindsight_backend._newer_first(rows)] == ["x", "C", "B", "A", "y"]
    loop = [{"id": i, "memory": i, "metadata": {"supersedes_id": {"A": "B", "B": "A", "C": "C"}[i]}} for i in ranked]
    assert sorted(r["id"] for r in hindsight_backend._newer_first(loop)) == ["A", "B", "C"]
