"""``show_learned_date``: recall and memory_search show the day a fact was learned (t_3f5ee176)."""

import pytest

from plugins.memory.mem0 import owner_rule
from tests.plugins.memory import test_mem0_hindsight_backend as backends
from tests.plugins.memory.test_mem0_hindsight_backend import _call
from tests.plugins.memory.test_mem0_owner_rule import UNCITED, _fact, _recall

make, stores = backends.make, backends.stores  # fixtures


@pytest.mark.parametrize("backend", ["hindsight", None])
def test_a_recalled_fact_shows_the_day_it_was_learned(stores, make, backend):
    """show_learned_date (t_3f5ee176): off = both surfaces as before; on = the day in the user's zone, and none without a date."""
    mem0, hs, _ = stores
    for doc, text, stamp in (("d0", "The NAS is in the garage ", "2026-11-02T20:00:00+00:00"),
                             ("d1", "The NAS is in the garage", "2026-12-22T06:30:00+00:00"), ("d2", "The NAS is blue", None)):
        hs.retain({"document_id": doc, "content": text})
        next(f for f in hs.facts.values() if f["document_id"] == doc)["mentioned_at"] = stamp
        mem0.seed(doc, text)
        mem0.rows[doc]["created_at"] = stamp

    def shown(**extra):
        p = make(backend, **extra)
        p.queue_prefetch("where is the NAS in the house")
        p._prefetch_future.result(timeout=10)
        found = _call(p, "memory_search", query="where is the NAS in the house")["results"]
        return p.prefetch("where is the NAS in the house"), {r["memory"]: r.get("learned") for r in found}, found

    text, _, rows = shown()
    assert text.split("\n")[1:] == ["- The NAS is in the garage ", "- The NAS is in the garage", "- The NAS is blue"]
    assert all(set(r) == {"id", "memory", "score"} for r in rows)
    text, learned, _ = shown(show_learned_date=True)   # 22:30 on the 21st in Los Angeles; a repeated text once, also with a space after it
    assert text.split("\n")[1:] == ["- (learned 2026-12-21) The NAS is in the garage", "- The NAS is blue"]
    assert learned == {"The NAS is in the garage ": "2026-11-02", "The NAS is in the garage": "2026-12-21", "The NAS is blue": None}
    text, learned, _ = shown(show_learned_date=True, temporal_tz="No/Where")
    assert learned["The NAS is in the garage"] == "2026-12-22" and "(learned 2026-12-22)" in text


def test_the_automatic_recall_shows_the_label_and_the_day(stores, make):
    _, hs, _ = stores
    _fact(hs, "bare", UNCITED)
    next(iter(hs.facts.values()))["mentioned_at"] = "2026-12-22T20:00:00+00:00"
    rows, _, auto = _recall(make("hindsight", show_learned_date=True))
    assert f"- (learned 2026-12-22) {UNCITED} [{owner_rule.LABEL}]" in auto.split("\n")
    assert rows == [{"id": "bare", "memory": UNCITED, "owner_rule": owner_rule.LABEL, "score": 0.5, "learned": "2026-12-22"}]
