"""mem0 by-filter scope reads past one list page, or refuses (t_cd97b727).

2026-12-16: the store held 135,404 rows for user ace; the by-filter resolver
read one 100,000-row page, matched 0 on a row written minutes earlier and
reported total_in_scope 100000. Also: memory_search dropped the row id, so the
"search, then forget by memory id" path could not be followed from the tools.
No network: fake clients only.
"""

import json

from plugins.memory.mem0 import Mem0MemoryProvider

PAGE = 10


class _ListClient:
    """GET /memories emulation. honors_offset=False is the self-hosted route
    today: it caps at `limit` and ignores offset, so every call returns the
    same first page."""

    def __init__(self, n, honors_offset=True):
        self.honors_offset = honors_offset
        self.calls = []
        self.deleted = []
        self.updated = []
        self._store = {}
        for i in range(n):
            mid = f"m{i:04d}"
            text = f"needle-{i}" if i == n - 1 else f"hay {i}"
            self._store[mid] = {"id": mid, "user_id": "ace", "memory": text, "metadata": {}}

    def get_all(self, filters=None, limit=None, offset=None, **kwargs):
        self.calls.append({"limit": limit, "offset": offset})
        items = [dict(m) for m in self._store.values()
                 if m["user_id"] == (filters or {}).get("user_id", "ace")]
        start = int(offset or 0) if self.honors_offset else 0
        return {"results": items[start:start + int(limit or 20)]}

    def get(self, memory_id):
        return dict(self._store[memory_id])

    def search(self, query=None, filters=None, top_k=10, **kwargs):
        hits = [dict(m, score=0.9) for m in self._store.values()
                if query and query.lower() in m["memory"].lower()]
        return {"results": hits[:top_k]}

    def update(self, memory_id, text=None, metadata=None, **kwargs):
        self.updated.append(memory_id)
        if text is not None:
            self._store[memory_id]["memory"] = text
        if metadata is not None:
            self._store[memory_id]["metadata"] = metadata
        return {"id": memory_id}

    def delete(self, memory_id, delete_linked=False):
        self.deleted.append(memory_id)
        del self._store[memory_id]
        return {"id": memory_id}

    def history(self, memory_id):
        return []


def _provider(monkeypatch, tmp_path, client, page=PAGE):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("MEM0_API_KEY", "test-key")
    monkeypatch.setenv("MEM0_DESTRUCTIVE_TOOLS", "true")
    p = Mem0MemoryProvider()
    p.initialize("test-session")
    p._user_id = "ace"
    p._agent_id = "apollo"
    monkeypatch.setattr(p, "_get_client", lambda: client)
    monkeypatch.setattr(p, "_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(p, "_DESTRUCTIVE_LIST_LIMIT", page)
    return p


def _call(p, tool, args):
    return json.loads(p.handle_tool_call(tool, args))


class TestPagedScope:
    def test_filter_matches_row_beyond_first_page_and_total_is_real(self, monkeypatch, tmp_path):
        c = _ListClient(n=25)
        p = _provider(monkeypatch, tmp_path, c)
        out = _call(p, "memory_forget", {"filter": "needle-24"})
        assert out["dry_run"] is True
        assert out["count"] == 1
        assert [r["id"] for r in out["preview"]] == ["m0024"]
        assert out["total_in_scope"] == 25
        assert out["confirm_token"]
        assert [x["offset"] for x in c.calls] == [None, 10, 20]
        done = _call(p, "memory_forget", {"filter": "needle-24",
                                        "confirm_token": out["confirm_token"]})
        assert done["forgotten"] == 1
        assert c.updated == ["m0024"]

    def test_exact_page_multiple_ends_on_empty_page(self, monkeypatch, tmp_path):
        c = _ListClient(n=20)
        p = _provider(monkeypatch, tmp_path, c)
        assert p._in_scope_total(c) == 20


class TestTruncatedScopeRefuses:
    def test_capped_single_page_refuses_mints_nothing_deletes_nothing(self, monkeypatch, tmp_path):
        c = _ListClient(n=25, honors_offset=False)
        p = _provider(monkeypatch, tmp_path, c)
        for tool in ("memory_forget", "memory_delete"):
            out = p.handle_tool_call(tool, {"filter": "needle-24"})
            body = json.loads(out)
            assert "error" in body, out
            assert "truncated at 10 rows" in body["error"]
            assert "memory_search" in body["error"] and "memory_id" in body["error"]
            assert "confirm_token" not in body
            # search hides forgotten rows: only delete points at the ledger.
            assert ("forget ledger" in body["error"]) == (tool == "memory_delete")
        assert p._load_mint_store() == {}
        assert c.deleted == [] and c.updated == []
        assert len(c._store) == 25

    def test_capped_page_refuses_even_with_a_token(self, monkeypatch, tmp_path):
        c = _ListClient(n=25, honors_offset=False)
        p = _provider(monkeypatch, tmp_path, c)
        token = p._mint_token("delete", ["m0024"])
        out = json.loads(p.handle_tool_call("memory_delete", {"filter": "needle-24",
                                                            "confirm_token": token}))
        assert "truncated" in out["error"]
        assert c.deleted == []


class TestZeroMatchDryRun:
    def test_zero_match_has_no_token_instruction(self, monkeypatch, tmp_path):
        c = _ListClient(n=5)
        p = _provider(monkeypatch, tmp_path, c)
        for tool in ("memory_forget", "memory_delete"):
            raw = p.handle_tool_call(tool, {"filter": "no-such-text"})
            out = json.loads(raw)
            assert out["count"] == 0
            assert "no memory matched" in out["result"].lower()
            assert "confirm_token" not in raw
            assert "re-call" not in raw.lower()
        assert p._load_mint_store() == {}


class TestSearchCarriesId:
    def test_search_results_carry_id(self, monkeypatch, tmp_path):
        c = _ListClient(n=5)
        p = _provider(monkeypatch, tmp_path, c)
        out = _call(p, "memory_search", {"query": "hay"})
        assert out["count"] == len(out["results"]) > 0
        for r in out["results"]:
            assert set(r) == {"id", "memory", "score"}
            assert r["id"] in c._store
            assert c._store[r["id"]]["memory"] == r["memory"]
