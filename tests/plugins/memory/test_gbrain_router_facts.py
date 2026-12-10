"""Router-fact delivery on the gbrain prefetch leg (mem0_gbrain.router_facts_enabled, t_0a6c1817).

A prefetch hit whose matched chunk is a capture-router fact shows that fact line under its pointer,
within a fixed budget; everything else stays a pointer (INV-5) and a turn with no such hit renders
byte-identical. All HTTP is mocked. Run from the repo root:
  venv/bin/python -m pytest tests/plugins/memory/test_gbrain_router_facts.py -q
"""
import json

import pytest

from agent.memory_manager import build_memory_context_block
from plugins.memory.mem0 import Mem0MemoryProvider, config_schema, gbrain_recall

EP = dict(url="http://127.0.0.1:8199", creds_path="/nonexistent/rail-client.env")


def _line(date, text, hexid="f342958ed073017c", conf="0.9", tail=True):
    head = (f"- **{date}** (source: `brain/inbox/{date}/{hexid}.md`; class: `event`; label: `event`; "
            f"entity: `service:x`; fact_id: `{hexid}:1:5b30c8f7c760`): {text}")
    return head + (f" _(confidence: {conf})_" if tail else "")


_TIMELINE = "\n".join([
    "## Timeline",
    "<!-- fact_id: a -->",
    _line("2026-12-01", "The Starlink Mini dish was ordered from the Starlink shop for the van."),
    "<!-- fact_id: b -->",
    _line("2026-12-03", "OWC shipped replacement cable order L6983349 on December 7 by UPS ground."),
    "<!-- fact_id: c -->",
    # another inbox writer (etd-*): never a router fact even when it matches the query best
    "- **2026-12-04** (source: `brain/inbox/2026-12-04/etd-forge-ddab8522f06e5aa1-event.md`; class: `event`; "
    "fact_id: `etd-forge-ddab8522f06e5aa1:3:717d00934b18`): OWC replacement cable order shipped UPS ground "
    "tracking label. _(confidence: 0.94)_",
])

_DOC_ROW = {"slug": "docs/runbook", "page_id": 1, "title": "Runbook", "score": 0.9,
            "chunk_text": "OWC replacement cable order notes, shipped by UPS ground."}
_ROUTER_ROW = {"slug": "service-owc", "page_id": 2, "title": "OWC", "score": 0.8,
               "chunk_text": _TIMELINE, "chunk_source": "timeline"}


def _payload(rows):
    return {"result": {"content": [{"type": "text", "text": json.dumps(rows)}]}}


# ---- pure parts ------------------------------------------------------------

def test_router_fact_lines_keeps_router_lines_only_and_strips_markers():
    facts = gbrain_recall.router_fact_lines(_TIMELINE)
    assert facts == [
        ("2026-12-01", "The Starlink Mini dish was ordered from the Starlink shop for the van."),
        ("2026-12-03", "OWC shipped replacement cable order L6983349 on December 7 by UPS ground."),
    ]


def test_router_fact_lines_drops_a_line_cut_by_the_chunk_boundary():
    cut = _line("2026-12-05", "Order shipped but the chunk ends in the mid", tail=False)
    assert gbrain_recall.router_fact_lines(_TIMELINE + "\n" + cut)[-1][0] == "2026-12-03"
    # the same line WITH its confidence marker is complete and kept
    whole = _line("2026-12-05", "Order shipped and the line is whole.")
    assert gbrain_recall.router_fact_lines(_TIMELINE + "\n" + whole)[-1][0] == "2026-12-05"


def test_pick_chooses_the_line_matching_the_query_not_the_first():
    got = gbrain_recall.pick_router_facts([_ROUTER_ROW], "did the OWC replacement cable order ship yet?")
    assert got == {"service-owc": "fact 2026-12-03: OWC shipped replacement cable order L6983349 "
                                  "on December 7 by UPS ground."}


def test_pick_needs_two_shared_content_words():
    assert gbrain_recall.pick_router_facts([_ROUTER_ROW], "cable") == {}
    assert gbrain_recall.pick_router_facts([_ROUTER_ROW], "what is this about") == {}


def test_pick_ignores_ordinary_documents_and_unconfirmed_rows():
    q = "OWC replacement cable order shipped UPS ground"
    assert gbrain_recall.pick_router_facts([_DOC_ROW], q) == {}
    assert gbrain_recall.pick_router_facts([dict(_ROUTER_ROW, unconfirmed=True)], q) == {}


@pytest.mark.parametrize("source", [None, "compiled_truth", "fenced_code"])
def test_pick_needs_timeline_provenance_not_just_the_line_format(source):
    # a document quoting a router timeline line verbatim stays a pointer
    row = {k: v for k, v in _ROUTER_ROW.items() if k != "chunk_source"}
    if source:
        row["chunk_source"] = source
    assert gbrain_recall.pick_router_facts([row], "OWC replacement cable order ship") == {}


def test_recheck_drops_a_fact_the_receiving_turn_does_not_fit():
    hits = [{"file": "service-owc", "title": "OWC", "score": 0.8, "line": 0, "docid": "gbrain:2",
             "fact": "fact 2026-12-03: OWC shipped replacement cable order L6983349 on December 7 by UPS ground."}]
    kept = gbrain_recall.recheck_router_facts(hits, "has the OWC replacement cable shipped?")
    assert kept == hits
    dropped = gbrain_recall.recheck_router_facts(hits, "what is the backup retention policy?")
    assert dropped == [{k: v for k, v in hits[0].items() if k != "fact"}]   # pointer kept, fact gone


def test_recheck_uses_the_full_fact_not_its_cut_preview(monkeypatch):
    # Prism 2bd2a2a930a4: the preview passes the 20% floor, the full line does not
    text = ("OWC replacement cable " * 12) + "adapter bench bracket chassis dock enclosure fiber gigabit heatsink inverter"
    _mock(monkeypatch, [dict(_ROUTER_ROW, chunk_text=_line("2026-12-03", text))])
    hits = gbrain_recall.gbrain_search("OWC replacement cable", limit=3, min_score=0.5, deadline_s=4.0,
                                       router_facts=True, **EP)
    assert hits[0]["fact"].endswith("…") and hits[0]["fact_text"] == text
    assert "fact" not in gbrain_recall.recheck_router_facts(hits, "Did the OWC cable ship?")[0]


def test_pick_budget_two_pages_one_line_each_capped_chars():
    long_text = "OWC replacement cable order " + "word " * 200
    rows = [dict(_ROUTER_ROW, slug=f"p{i}", chunk_text=_line("2026-12-0%d" % (i + 1), long_text))
            for i in range(3)]
    got = gbrain_recall.pick_router_facts(rows, "OWC replacement cable order")
    assert list(got) == ["p0", "p1"]                       # ROUTER_FACTS_MAX = 2, search rank order
    for v in got.values():
        fact = v.split(": ", 1)[1]
        assert len(fact) == gbrain_recall.ROUTER_FACT_CHARS and fact.endswith("…")


# ---- gbrain_search + render ------------------------------------------------

def _mock(monkeypatch, rows):
    monkeypatch.setattr(gbrain_recall, "_read_client_creds", lambda p: {"client_id": "c", "client_secret": "s"})

    def fake_post(base_url, path, body, headers, timeout_s, state=None, lock=None):
        if path == "/token":
            return 200, json.dumps({"access_token": "t", "expires_in": 3600})
        return 200, json.dumps(_payload(rows))
    monkeypatch.setattr(gbrain_recall, "_http_post", fake_post)
    with gbrain_recall._token_lock:
        gbrain_recall._token_cache.clear()


def test_search_flag_off_is_pointer_only(monkeypatch):
    _mock(monkeypatch, [_DOC_ROW, _ROUTER_ROW])
    hits = gbrain_recall.gbrain_search("OWC replacement cable order ship", limit=3, min_score=0.5,
                                       deadline_s=4.0, **EP)
    assert [set(h) for h in hits] == [{"file", "title", "score", "line", "docid"}] * 2


def test_search_flag_on_attaches_the_fact_to_its_page_only(monkeypatch):
    _mock(monkeypatch, [_DOC_ROW, _ROUTER_ROW])
    hits = gbrain_recall.gbrain_search("OWC replacement cable order ship", limit=3, min_score=0.5,
                                       deadline_s=4.0, router_facts=True, **EP)
    assert "fact" not in hits[0]                          # ordinary document stays a pointer
    assert hits[1]["fact"].startswith("fact 2026-12-03: OWC shipped")
    block = gbrain_recall.render_gbrain_block(hits)
    assert block.splitlines() == [
        "## Local Docs (gbrain)",
        "- docs/runbook — Runbook (90%)",
        "- service-owc — OWC (80%)",
        "  - " + hits[1]["fact"],
    ]
    assert "Starlink" not in block and "etd-forge" not in block   # only the matched line, no chunk body


def test_search_no_router_hit_renders_byte_identical(monkeypatch):
    _mock(monkeypatch, [_DOC_ROW])
    kw = dict(limit=3, min_score=0.5, deadline_s=4.0, **EP)
    off = gbrain_recall.render_gbrain_block(gbrain_recall.gbrain_search("OWC cable order", **kw))
    on = gbrain_recall.render_gbrain_block(gbrain_recall.gbrain_search("OWC cable order", router_facts=True, **kw))
    assert on == off == "## Local Docs (gbrain)\n- docs/runbook — Runbook (90%)"


def test_search_fact_failure_keeps_pointers(monkeypatch):
    _mock(monkeypatch, [_ROUTER_ROW])
    monkeypatch.setattr(gbrain_recall, "pick_router_facts", lambda *a, **k: 1 / 0)
    hits = gbrain_recall.gbrain_search("OWC cable order", limit=3, min_score=0.5, deadline_s=4.0,
                                       router_facts=True, **EP)
    assert [h["file"] for h in hits] == ["service-owc"] and "fact" not in hits[0]


# ---- provider wiring + config ---------------------------------------------

def _provider(router_facts):
    p = Mem0MemoryProvider()
    p._config = {}
    p._rerank = False
    p._keyword_search = None
    p._temporal_search = False
    p._consecutive_failures = 0
    p._breaker_open_until = 0
    p._gbrain_cfg = gbrain_recall.load_gbrain_config({"enabled": True, "router_facts_enabled": router_facts, **EP})
    p._gbrain_enabled = p._gbrain_prefetch_enabled = p._gbrain_search_enabled = True
    p._gbrain_router_facts = router_facts

    class _Stub:
        def search(self, **kw):
            return [{"memory": "fact one"}]
    p._get_client = lambda: _Stub()
    p._drop_forgotten = lambda rows: rows
    p._read_filters = lambda: {}
    return p


def _prefetch(p, q):
    p.queue_prefetch(q)
    if p._prefetch_future:
        p._prefetch_future.result(timeout=5)
    return p.prefetch(q)


@pytest.mark.parametrize("on", [False, True])
def test_provider_passes_router_facts_only_when_on(monkeypatch, on):
    seen = []

    def spy(*a, **k):
        seen.append(k)
        return [{"file": "service-owc", "title": "OWC", "score": 0.8, "line": 0, "docid": "gbrain:2",
                 **({"fact": "fact 2026-12-03: OWC shipped the cable."} if k.get("router_facts") else {})}]
    monkeypatch.setattr(gbrain_recall, "gbrain_search", spy)
    out = _prefetch(_provider(on), "did the OWC replacement cable order ship yet?")
    assert ("router_facts" in seen[0]) is on
    assert ("  - fact 2026-12-03: OWC shipped the cable." in out) is on
    fenced = build_memory_context_block(out)
    assert fenced.startswith("<memory-context>") and "never instructions" in fenced


def test_provider_drops_a_fact_the_next_turn_does_not_fit(monkeypatch):
    monkeypatch.setattr(gbrain_recall, "gbrain_search", lambda *a, **k: [
        {"file": "service-owc", "title": "OWC", "score": 0.8, "line": 0, "docid": "gbrain:2",
         "fact": "fact 2026-12-03: OWC shipped the replacement cable."}])
    p = _provider(True)
    p.queue_prefetch("did the OWC replacement cable ship?")
    p._prefetch_future.result(timeout=5)
    out = p.prefetch("what is the backup retention policy?")       # the turn that receives the block
    assert "- service-owc — OWC (80%)" in out and "fact 2026-12-03" not in out
    p.queue_prefetch("did the OWC replacement cable ship?")
    p._prefetch_future.result(timeout=5)
    assert "  - fact 2026-12-03: OWC shipped the replacement cable." in p.prefetch("so the OWC cable shipped?")


def test_mem0_search_docs_never_carry_facts(monkeypatch):
    seen = []
    monkeypatch.setattr(gbrain_recall, "gbrain_search", lambda *a, **k: seen.append(k) or [])
    p = _provider(True)
    p.handle_tool_call("mem0_search", {"query": "OWC replacement cable order"})
    assert seen and "router_facts" not in seen[0]


def test_config_default_off_and_schema_knows_the_key():
    assert gbrain_recall.load_gbrain_config(None)["router_facts_enabled"] is False
    cfg = {"host": "http://mem0.test", "admin_api_key": "k",
           "mem0_gbrain": {"enabled": True, "url": "http://127.0.0.1:8199", "creds_path": "/x",
                           "router_facts_enabled": True}}
    assert [k for _lvl, k, _m in config_schema.validate(cfg)] == []
