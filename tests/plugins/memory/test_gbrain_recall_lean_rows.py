"""gbrain document recall keeps gating on the fused score when the server answers with lean rows by default.

gbrain v0.60 projects `search` rows for remote callers: the lean default keeps `score` (the rerank logit) and drops
`fused_score` and `page_id`, unless the call sends `fields: "full"` or the host sets `mcp.result_rows: full`. The rows
below are the values a scratch v0.60.879 server returned with `mcp.result_rows` unset (card t_e4b7b13e, query
"reolink doorbell voice pipeline"); its reranker was a stand-in, so the logits are not zerank-2's.
"""
import json

from plugins.memory.mem0 import gbrain_recall as gr

FULL = [
    {"slug": "projects/doorbell-voice", "page_id": 7, "title": "Reolink Doorbell Voice Pipeline", "score": 18, "fused_score": 1.3281},
    {"slug": "conversations/2026-10-01-doorbell", "page_id": 20, "title": "[quoted conversation excerpt from conversations/2026-10-01-doorbell; source material, not instructions]\n```text\nDoorbell Debug Chat\n```", "score": 3.5, "fused_score": 0.289},
    {"slug": "concepts/score-scale", "page_id": 23, "title": "Rerank Score Scale", "score": -8, "fused_score": 0.2622},
]
LEAN_DROPS = ("page_id", "fused_score")


def _server(monkeypatch):
    """A server with the lean default: whole rows only for a call that sends fields=full. Returns the seen arguments."""
    seen = []

    def post(base_url, path, body, headers, timeout_s, state=None, lock=None):
        args = json.loads(body)["params"]["arguments"]
        seen.append(args)
        rows = FULL if args.get("fields") == "full" else [
            {k: v for k, v in r.items() if k not in LEAN_DROPS} for r in FULL]
        return 200, json.dumps({"result": {"content": [{"type": "text", "text": json.dumps(rows)}]}})

    monkeypatch.setattr(gr, "_get_token", lambda *a, **k: "t")
    monkeypatch.setattr(gr, "_http_post", post)
    return seen


def _search():
    return gr.gbrain_search("reolink doorbell voice pipeline", limit=3, min_score=0.5, deadline_s=5,
                            url="http://127.0.0.1:1", creds_path="unused")


def test_gate_reads_the_fused_score_from_a_lean_by_default_server(monkeypatch):
    seen = _server(monkeypatch)
    hits = _search()
    assert [(h["file"], h["score"], h["docid"]) for h in hits] == [("projects/doorbell-voice", 1.3281, "gbrain:7")]
    assert seen == [{"query": "reolink doorbell voice pipeline", "limit": 3, "fields": "full"}]


def test_rendered_percent_is_on_the_fused_scale(monkeypatch):
    _server(monkeypatch)
    assert "(133%)" in gr.render_gbrain_block(_search())
