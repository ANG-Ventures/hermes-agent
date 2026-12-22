"""mem0.json ``backend``: mem0 (default) | dual | hindsight.

Each store is a real local HTTP server, so an outage is a genuine ECONNREFUSED and every assertion
about "no calls" counts requests that reached a socket. Drains are driven by hand.
"""

import http.server
import json
import logging
import re
import threading
import urllib.parse
import uuid

import pytest

from plugins.memory.mem0 import Mem0MemoryProvider, _resolve_backend
from plugins.memory.mem0 import capture_pipeline as cp
from plugins.memory.mem0 import config_schema, hindsight_backend, window
from plugins.memory.mem0.capture_drain import CaptureDrainWorker

SECRET = "ghp_" + "a1B2" * 8


class _Fake:
    """A store on a fixed port; ``up = False`` closes the socket (connection refused)."""

    def __init__(self):
        self.calls, self.fail_status, self._httpd = [], None, None
        self.port = 0
        self.start()

    def start(self):
        fake = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _serve(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"null")
                url = urllib.parse.urlsplit(self.path)
                params = dict(urllib.parse.parse_qsl(url.query))
                path = urllib.parse.unquote(url.path)
                fake.calls.append((self.command, path, body, params, dict(self.headers)))
                code, out = ((fake.fail_status, {}) if fake.fail_status
                             else fake.handle(self.command, path, body, params))
                raw = json.dumps(out).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _serve

        class S(http.server.ThreadingHTTPServer):
            allow_reuse_address = True

        self._httpd = S(("127.0.0.1", self.port), H)
        self.port = self._httpd.server_address[1]
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()

    def stop(self):
        if self._httpd:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"


class _Mem0(_Fake):
    def __init__(self):
        self.rows = {}
        super().__init__()

    def seed(self, mid, text, **metadata):
        self.rows[mid] = {"id": mid, "memory": text, "metadata": metadata}

    def handle(self, method, path, body, params):
        if (method, path) == ("POST", "/memories"):
            # Server-side extraction: a turn yields two rows, a verbatim save one.
            texts = [m["content"] for m in body["messages"]]
            ids = []
            for t in texts:
                ids.append(str(uuid.uuid4()))
                self.seed(ids[-1], t, **(body.get("metadata") or {}))
            return 200, {"results": [{"id": i} for i in ids]}
        if (method, path) == ("POST", "/search"):
            flt = body.get("filters") or {}
            hits = [r for r in self.rows.values() if all(r["metadata"].get(k) == v for k, v in flt.items())]
            return 200, {"results": hits[: int(body.get("top_k") or 10)]}
        mid = path.rsplit("/", 1)[-1]
        if mid not in self.rows:
            return 404, {}
        if method == "PUT":
            self.rows[mid].update(memory=body["text"], metadata=body["metadata"])
        elif method == "DELETE":
            return 200, self.rows.pop(mid)
        return 200, self.rows[mid]


class _Hindsight(_Fake):
    """v1.3.2 routes the client uses. Extraction = one fact per non-empty line."""

    def __init__(self):
        self.docs, self.facts = {}, {}
        super().__init__()

    def retain(self, item):
        doc = item["document_id"]
        self.docs[doc] = item
        self.facts = {k: f for k, f in self.facts.items() if f["document_id"] != doc}
        for line in filter(None, item["content"].split("\n")):
            fid = str(uuid.uuid4())
            self.facts[fid] = {"id": fid, "text": line, "fact_type": "world", "document_id": doc, "state": "valid",
                               "tags": item.get("tags") or [], "metadata": item.get("metadata") or {},
                               "mentioned_at": item.get("timestamp") or "2026-12-22T00:00:00+00:00",
                               "invalidation_reason": None}

    def live(self, doc):
        return [f["text"] for f in self.facts.values() if f["document_id"] == doc and f["state"] == "valid"]

    def handle(self, method, path, body, params):
        if (method, path) == ("POST", "/ext/fleet/recall"):
            return 200, {"results": [{**f, "scores": {"final": 0.5}} for f in self.facts.values()
                                     if f["state"] == "valid"]}
        m = re.fullmatch(r"/v1/default/banks/ace/(memories|documents)(?:/(.+))?", path)
        if not m:
            return 404, {}
        kind, rest = m.groups()
        if kind == "memories" and method == "POST":
            assert all(isinstance(v, str) for i in body["items"] for v in i["metadata"].values())
            for item in body["items"]:
                self.retain(item)
            return 200, {"success": True}
        if kind == "memories" and rest == "list":
            hits = [f for f in self.facts.values() if f["state"] == params.get("state", "valid")
                    and params.get("document_id", f["document_id"]) == f["document_id"]
                    and ("tags" not in params or params["tags"] in f["tags"])]
            off, lim = int(params.get("offset", 0)), min(1000, int(params.get("limit", 100)))
            return 200, {"items": hits[off:off + lim], "total": len(hits), "limit": lim, "offset": off}
        if kind == "memories" and method == "PATCH":
            self.facts[rest].update(state=body["state"], invalidation_reason=body.get("reason"))
            return 200, self.facts[rest]
        if rest not in self.docs:
            return 404, {}
        if method == "DELETE":
            self.facts = {k: f for k, f in self.facts.items() if f["document_id"] != rest}
            return 200, {"document_id": self.docs.pop(rest)["document_id"]}
        return 200, {"id": rest, "original_text": self.docs[rest]["content"]}


@pytest.fixture
def stores(monkeypatch, tmp_path):
    monkeypatch.setattr(cp, "_DEFAULT_QUEUE_PATH", str(tmp_path / "q" / "mem0.db"))
    monkeypatch.setattr(hindsight_backend, "_DEFAULT_QUEUE_PATH", str(tmp_path / "q" / "hindsight.db"))
    monkeypatch.setattr(cp, "_CONCLUDE_FIRST_DRAIN_DELAY_S", 0.0)
    monkeypatch.setattr(CaptureDrainWorker, "start", lambda self: None)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    for name in ("MEM0_HOST", "MEM0_API_KEY", "MEM0_ADMIN_API_KEY", "MEM0_CAPTURE", "MEM0_USER_ID",
                 "MEM0_AGENT_ID", "MEM0_DESTRUCTIVE_TOOLS", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    mem0, hs = _Mem0(), _Hindsight()
    yield mem0, hs, tmp_path
    mem0.stop()
    hs.stop()


@pytest.fixture
def make(stores):
    mem0, hs, home = stores

    def _make(backend=None, **extra):
        cfg = {"host": mem0.url, "admin_api_key": "mem0-admin", "user_id": "ace", "agent_id": "apollo",
               "hindsight_host": hs.url, "hindsight_api_key": "hs-key", "capture": "auto",
               "destructive_tools_enabled": True, **({"backend": backend} if backend else {}), **extra}
        (home / "mem0.json").write_text(json.dumps(cfg))
        provider = Mem0MemoryProvider()
        provider.initialize("session")
        return provider
    return _make


def _call(provider, tool, **args):
    return json.loads(provider.handle_tool_call(tool, args))


def _drain(pipe):
    """Retry every row now (no backoff wait), until a pass makes no progress."""
    def left():
        c = pipe._queue.counts()
        return c["pending"] + c["inflight"]
    for _ in range(6):
        conn = pipe._queue._connect()
        conn.execute("UPDATE capture_queue SET next_attempt_at=0 WHERE status='pending'")
        conn.close()
        for _ in range(left()):
            pipe._worker.drain_once()
        if not left():
            return


def _hs_pipe(provider):
    return provider._hindsight().pipe


# ---------------------------------------------------------------- default
@pytest.mark.parametrize("backend", [None, "mem0"])
def test_default_backend_never_contacts_hindsight(stores, make, backend):
    mem0, hs, home = stores
    p = make(backend)
    p.sync_turn("my DNS is AdGuard", "noted", session_id="s")
    _drain(p._capture_pipeline)
    assert _call(p, "mem0_conclude", conclusion="the NAS is at .10") == {"result": "Fact stored."}
    mid = _call(p, "mem0_search", query="where is the NAS")["results"][0]["id"]
    _call(p, "mem0_forget", memory_id=mid)
    _call(p, "mem0_delete", memory_id=mid)
    p.queue_prefetch("where is the NAS")
    p.prefetch("where is the NAS")
    p.shutdown()
    assert mem0.calls and hs.calls == []
    assert p._hindsight_writer is None
    assert not (home / "q" / "hindsight.db").exists()


@pytest.mark.parametrize("cfg, problem", [
    ({"backend": "hindsigth", "hindsight_host": "http://h"}, "not one of"),
    ({"backend": "hindsight"}, "hindsight_host"),
    ({"backend": "dual", "hindsight_host": "http://h"}, "self-hosted mem0"),
])
def test_unusable_backend_stays_on_mem0_and_names_the_problem(cfg, problem):
    backend, why = _resolve_backend(cfg)
    assert backend == "mem0" and problem in why
    assert any(level == "error" for level, _, _ in config_schema.validate({"admin_api_key": "k", **cfg}))


def test_schema_accepts_hindsight_without_mem0_keys():
    assert config_schema.validate({"backend": "hindsight", "hindsight_host": "http://h", "user_id": "ace"}) == []


# ---------------------------------------------------------------- dual
def test_dual_save_lands_in_both_stores_under_the_mem0_id(stores, make):
    mem0, hs, _ = stores
    p = make("dual")
    assert _call(p, "mem0_conclude", conclusion="the NAS is at .10") == {"result": "Fact stored."}
    assert not hs.docs  # the turn waited for mem0 only
    _drain(_hs_pipe(p))
    (mid,) = mem0.rows
    assert hs.live(mid) == ["the NAS is at .10"]
    assert {"write_kind:deliberate", "agent_id:apollo"} <= set(hs.docs[mid]["tags"])
    before = len(hs.calls)
    assert _call(p, "mem0_search", query="where is the NAS")["results"][0]["id"] == mid
    assert len(hs.calls) == before  # reads come from mem0


def test_dual_background_review_save_is_mirrored(stores, make):
    mem0, hs, _ = stores
    p = make("dual")
    assert p.remember("the printer is an X2D")["verdict"] == "stored"
    _drain(_hs_pipe(p))
    assert hs.live(next(iter(mem0.rows))) == ["the printer is an X2D"]


def test_dual_turn_is_captured_by_both_and_forgettable_by_mem0_id(stores, make):
    mem0, hs, _ = stores
    p = make("dual")
    p.sync_turn("my DNS is AdGuard", "noted", session_id="s", turn_user_at=1_797_000_000.0)
    _drain(_hs_pipe(p))
    assert not mem0.rows  # Hindsight did not wait for mem0's drain
    _drain(p._capture_pipeline)
    (doc,) = hs.docs
    assert {r["metadata"]["capture_idem"] for r in mem0.rows.values()} == {doc}
    assert "write_kind:auto" in hs.docs[doc]["tags"] and hs.docs[doc]["timestamp"].startswith("2026-12-1")

    mid = next(iter(mem0.rows))
    assert _call(p, "mem0_forget", memory_id=mid)["forgotten"] == 1
    _drain(_hs_pipe(p))
    assert hs.live(doc) == [] and doc in hs.docs
    _call(p, "mem0_forget", memory_id=mid, restore=True)
    _drain(_hs_pipe(p))
    assert len(hs.live(doc)) == 2
    assert _call(p, "mem0_delete", memory_id=mid)["deleted"] == 1
    _drain(_hs_pipe(p))
    assert doc not in hs.docs


def test_dual_hindsight_outage_costs_mem0_nothing_and_catches_up(stores, make):
    mem0, hs, _ = stores
    p = make("dual")
    hs.stop()
    for i in range(7):  # past the breaker threshold
        assert _call(p, "mem0_conclude", conclusion=f"fact {i}") == {"result": "Fact stored."}
    p.sync_turn("my DNS is AdGuard", "noted", session_id="s")
    _drain(_hs_pipe(p))
    _drain(p._capture_pipeline)
    assert len(mem0.rows) == 9 and p._consecutive_failures == 0
    assert p._capture_pipeline._queue.counts()["pending"] == 0
    assert _hs_pipe(p)._queue.counts()["pending"] == 8
    hs.start()
    _drain(_hs_pipe(p))
    assert _hs_pipe(p)._queue.counts() == {"pending": 0, "inflight": 0, "done": 8, "dead": 0}
    assert len(hs.docs) == 8


def test_dual_mem0_outage_does_not_hold_up_hindsight_or_duplicate_later(stores, make):
    mem0, hs, _ = stores
    p = make("dual")
    mem0.stop()
    for _ in range(6):  # re-issued while mem0 is down: still one fact
        assert _call(p, "mem0_conclude", conclusion="the NAS is at .10")["queued"] is True
    assert p._is_breaker_open()
    p.sync_turn("my DNS is AdGuard", "noted", session_id="s")
    _drain(_hs_pipe(p))
    assert len(hs.docs) == 2 and not mem0.rows
    mem0.start()
    p._consecutive_failures = 0
    _drain(p._capture_pipeline)
    _drain(_hs_pipe(p))
    assert len(mem0.rows) == 3 and len(hs.docs) == 2
    mid = next(m for m, r in mem0.rows.items() if r["memory"] == "the NAS is at .10")
    doc = next(d for d, i in hs.docs.items() if i["content"] == "the NAS is at .10")
    assert doc != mid
    _call(p, "mem0_forget", memory_id=mid)
    _drain(_hs_pipe(p))
    assert hs.live(doc) == []


def test_dual_forget_never_overtakes_the_save_it_undoes(stores, make):
    mem0, hs, _ = stores
    p = make("dual")
    hs.stop()
    _call(p, "mem0_conclude", conclusion="the NAS is at .10")
    (mid,) = mem0.rows
    _call(p, "mem0_forget", memory_id=mid)
    hs.start()
    pipe = _hs_pipe(p)
    conn = pipe._queue._connect()  # the save backed off, the forget is due first
    conn.execute("UPDATE capture_queue SET next_attempt_at=next_attempt_at+3600 WHERE idem_key LIKE 'add:%'")
    conn.close()
    pipe._worker.drain_once()
    assert pipe._queue.counts()["pending"] == 2
    _drain(pipe)
    assert mid in hs.docs and hs.live(mid) == []


def test_dual_forget_of_a_row_not_imported_yet_waits_for_the_import(stores, make):
    mem0, hs, _ = stores
    # A turn captured before dual: its capture_idem names no Hindsight document.
    mem0.seed("old-row", "the NAS is at .9", capture_idem="k" * 64)
    p = make("dual")
    _call(p, "mem0_forget", memory_id="old-row")
    _drain(_hs_pipe(p))
    assert _hs_pipe(p)._queue.counts()["pending"] == 1
    hs.retain({"document_id": "old-row", "content": "the NAS is at .9"})
    _drain(_hs_pipe(p))
    assert hs.live("old-row") == [] and _hs_pipe(p)._queue.counts()["pending"] == 0


def test_dual_forget_of_a_turn_another_host_captured_uses_its_capture_key(stores, make):
    mem0, hs, _ = stores
    mem0.seed("m-1", "the NAS is at .9", capture_idem="k" * 64)
    hs.retain({"document_id": "k" * 64, "content": "the NAS is at .9"})
    p = make("dual")
    _call(p, "mem0_delete", memory_id="m-1")
    _drain(_hs_pipe(p))
    assert hs.docs == {}


@pytest.mark.parametrize("status", [401, 404, 503])
def test_hindsight_misconfiguration_or_5xx_never_dead_letters_a_write(stores, make, status):
    _, hs, _ = stores
    p = make("dual")
    hs.fail_status = status
    _call(p, "mem0_conclude", conclusion="the NAS is at .10")
    p.sync_turn("my DNS is AdGuard", "noted", session_id="s")
    for _ in range(3):
        _drain(_hs_pipe(p))
    counts = _hs_pipe(p)._queue.counts()
    hs.fail_status = None
    assert counts["dead"] == 0 and counts["pending"] == 2
    _drain(_hs_pipe(p))
    assert len(hs.docs) == 2


def test_local_hindsight_fault_does_not_reach_the_turn(make, monkeypatch, caplog):
    p = make("dual")
    monkeypatch.setattr(p, "_hindsight", lambda: (_ for _ in ()).throw(OSError("disk full")))
    p.sync_turn("my DNS is AdGuard", "noted", session_id="s")
    assert _call(p, "mem0_conclude", conclusion="the NAS is at .10") == {"result": "Fact stored."}
    assert "Hindsight will miss it" in caplog.text


def test_kill_switch_back_to_mem0_leaves_the_hindsight_queue_alone(stores, make):
    mem0, hs, _ = stores
    p = make("dual")
    _call(p, "mem0_conclude", conclusion="the NAS is at .10")
    p.shutdown()
    q = make("mem0")
    _call(q, "mem0_conclude", conclusion="the UPS is a PR3000")
    _drain(q._get_capture_pipeline())
    assert hs.calls == [] and len(mem0.rows) == 2
    r = make("dual")  # and forward again: the row it still holds lands
    _drain(_hs_pipe(r))
    assert len(hs.docs) == 1


# ---------------------------------------------------------------- hindsight
def test_hindsight_recall_maps_the_search_knobs(stores, make):
    mem0, hs, _ = stores
    hs.retain({"document_id": "mem0-row-1", "content": "the NAS is at .10\nit runs TrueNAS"})
    hs.retain({"document_id": "mem0-row-2", "content": "the UPS is a PR3000"})
    p = make("hindsight", temporal_search=True)
    out = _call(p, "mem0_search", query="what did we say about the NAS yesterday", top_k=1)
    assert out == {"results": [{"id": "mem0-row-1", "memory": "the NAS is at .10 it runs TrueNAS",
                                "score": 0.5}], "count": 1}
    (method, path, body, _, headers), = hs.calls
    assert (method, path) == ("POST", "/ext/fleet/recall")
    assert body["bank_id"] == "ace" and body["types"] == ["world", "experience"]
    assert body["temporal_window"]["start"] < body["temporal_window"]["end"]
    assert headers["X-Fleet-Caller"] == "apollo" and headers["Authorization"] == "Bearer hs-key"
    assert "X-Mem0-No-Recall-Log" not in headers and "X-API-Key" not in {k.title() for k in headers}
    assert p._rerank_incidents is None  # no mem0 rerank alarm over a store that reranks itself
    p._client.search("q", filters={"agent_id": "aegis"}, no_recall_log=True)
    assert hs.calls[-1][4]["X-Mem0-No-Recall-Log"] == "1"
    assert hs.calls[-1][2]["tags"] == ["agent_id:aegis"] and hs.calls[-1][2]["tags_match"] == "all_strict"
    assert mem0.calls == []


def test_hindsight_rerank_deadline_bounds_the_exchange(make, stores, monkeypatch):
    _, hs, _ = stores
    p = make("hindsight")
    release = threading.Event()
    monkeypatch.setattr(hs, "handle", lambda *a: (release.wait(10), (200, {"results": []}))[1])
    try:
        with pytest.raises(TimeoutError):
            p._get_client().search("q", rerank_deadline_ms=100)
    finally:
        release.set()


def test_hindsight_save_forget_restore_delete_and_profile(stores, make):
    mem0, hs, _ = stores
    p = make("hindsight")
    assert _call(p, "mem0_conclude", conclusion="the NAS is at .10") == {"result": "Fact stored."}
    assert hs.calls[-1][2]["async"] is True
    assert _call(p, "mem0_profile") == {"result": "the NAS is at .10", "count": 1}
    doc = _call(p, "mem0_search", query="where is the NAS")["results"][0]["id"]
    assert p.remember("the NAS is at .10")["verdict"] == "deduped_exact"
    assert _call(p, "mem0_forget", memory_id=doc, reason="moved")["forgotten"] == 1
    assert "No relevant" in _call(p, "mem0_search", query="where is the NAS")["result"]
    assert _call(p, "mem0_forget", memory_id=doc)["results"][0]["outcome"] == "already_forgotten"
    assert _call(p, "mem0_forget", memory_id=doc, restore=True)["result"] == "restored"
    assert hs.live(doc) == ["the NAS is at .10"]
    assert _call(p, "mem0_delete", memory_id=doc)["deleted"] == 1
    assert hs.docs == {} and mem0.calls == []


def test_hindsight_restore_keeps_superseded_facts_hidden(stores, make):
    _, hs, _ = stores
    hs.retain({"document_id": "d", "content": "old value"})
    next(iter(hs.facts.values())).update(state="invalidated", invalidation_reason="superseded_by:x")
    p = make("hindsight")
    assert "not forgotten" in _call(p, "mem0_forget", memory_id="d", restore=True)["result"]
    p._get_client().update("d", text="old value", metadata={"forgotten": False})
    assert hs.live("d") == []


def test_ids_written_in_dual_still_resolve_after_the_flip(stores, make):
    mem0, hs, _ = stores
    p = make("dual")
    p.sync_turn("my DNS is AdGuard", "noted", session_id="s")
    _drain(p._capture_pipeline)
    _drain(_hs_pipe(p))
    mid = next(iter(mem0.rows))
    p.shutdown()
    mem0.stop()
    q = make("hindsight")
    assert _call(q, "mem0_forget", memory_id=mid)["forgotten"] == 1
    (doc,) = hs.docs
    assert doc != mid and hs.live(doc) == []


def test_hindsight_outage_recall_is_empty_with_one_log_line(stores, make, caplog):
    _, hs, _ = stores
    p = make("hindsight")
    hs.stop()
    caplog.set_level(logging.INFO)
    p.queue_prefetch("where is the NAS")
    p._prefetch_future.result(timeout=10)
    assert p.prefetch("where is the NAS") == ""
    assert len([r for r in caplog.records if "hindsight recall failed" in r.getMessage()]) == 1
    # The tool says the store is down instead of claiming nothing is stored; it does not raise.
    assert "DOWN" in _call(p, "mem0_search", query="where is the NAS")["error"]


def test_hindsight_outage_queues_saves_and_turns_until_it_is_back(stores, make):
    mem0, hs, _ = stores
    p = make("hindsight")
    hs.stop()
    assert _call(p, "mem0_conclude", conclusion="the NAS is at .10")["queued"] is True
    p.sync_turn("my DNS is AdGuard", "noted", session_id="s")
    _drain(_hs_pipe(p))
    hs.start()
    p._consecutive_failures = 0
    _drain(_hs_pipe(p))
    assert sorted(len(hs.live(d)) for d in hs.docs) == [1, 2] and mem0.calls == []


def test_captured_secret_is_erased_not_archived(stores, make):
    _, hs, _ = stores
    p = make("hindsight")
    p.sync_turn(f"the token is {SECRET}", "noted", session_id="s")
    _drain(_hs_pipe(p))
    assert any(c[:2] == ("POST", "/v1/default/banks/ace/memories") for c in hs.calls)
    assert hs.docs == {} and hs.facts == {}
    assert _hs_pipe(p)._queue.counts()["done"] == 1


def test_by_filter_scope_reads_past_the_list_page_cap(stores, make, monkeypatch):
    _, hs, _ = stores
    for i in range(1500):
        hs.retain({"document_id": f"d{i}", "content": f"fact {i}"})
    p = make("hindsight")
    out = _call(p, "mem0_forget", filter="fact 1499")
    assert (out["count"], out["total_in_scope"]) == (1, 1500)
    monkeypatch.setattr(Mem0MemoryProvider, "_DESTRUCTIVE_LIST_LIMIT", 1000)
    assert "truncated" in _call(p, "mem0_forget", filter="fact 1499")["error"]


# ---------------------------------------------------------------- maintenance window
@pytest.mark.parametrize("backend, in_mem0", [("dual", 1), ("hindsight", 0)])
def test_window_replay_follows_the_backend(stores, make, backend, in_mem0):
    mem0, hs, _ = stores
    p = make(backend)
    window.default_add_fn()({"user_id": "ace", "agent_id": "apollo", "text": "the NAS is at .10",
                             "ts": "2026-12-20T00:00:00Z"})
    _drain(_hs_pipe(p))
    assert len(mem0.rows) == in_mem0
    (item,) = hs.docs.values()
    assert item["content"] == "the NAS is at .10" and item["timestamp"] == "2026-12-20T00:00:00Z"
