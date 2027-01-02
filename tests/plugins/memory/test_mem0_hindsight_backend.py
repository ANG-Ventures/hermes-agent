"""mem0.json ``backend`` and ``recall_backend``: mem0 (default) | hindsight.

Each store is a real local HTTP server, so an outage is a genuine ECONNREFUSED and every assertion
about "no calls" counts requests that reached a socket. Drains are driven by hand.
"""

import http.server
import itertools
import json
import logging
import re
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from pathlib import Path

import pytest

from plugins.memory.mem0 import Mem0MemoryProvider, _iso_utc, _resolve_backend
from plugins.memory.mem0 import capture_pipeline as cp
from plugins.memory.mem0 import config_schema, hindsight_backend, window
from plugins.memory.mem0.capture_drain import CaptureDrainWorker
from plugins.memory.mem0.capture_queue import CaptureQueue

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
                if code is None:   # handled, and the connection is reset instead of an answer
                    self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                    self.connection.close()
                    return
                raw = out if isinstance(out, bytes) else json.dumps(out).encode()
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

    def seed(self, mid, text, agent_id=None, **metadata):
        self.rows[mid] = {"id": mid, "memory": text, "metadata": metadata, "agent_id": agent_id}

    def handle(self, method, path, body, params):
        if (method, path) == ("POST", "/memories"):
            # Server-side extraction: a turn yields two rows, a verbatim save one.
            texts = [m["content"] for m in body["messages"]]
            ids = []
            for t in texts:
                ids.append(str(uuid.uuid4()))
                self.seed(ids[-1], t, body.get("agent_id"), **(body.get("metadata") or {}))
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


def _ilike(q, text):
    """``text ILIKE '%<q>%'`` with Postgres' default escape, as v1.3.2 builds it."""
    parts = re.findall(r"\\(.)|(%)|(_)|(.)", q, re.S)
    rx = "".join(".*" if pct else "." if one else re.escape(esc or ch) for esc, pct, one, ch in parts)
    return re.search(rx, text, re.S | re.I) is not None


class _Hindsight(_Fake):
    """v1.3.2 routes the client uses. Extraction = one fact per non-empty line."""

    def __init__(self):
        self.docs, self.facts, self.no_route, self.writing = {}, {}, None, set()
        self.clock = (f"2027-01-01T00:00:00.{n:06d}+00:00" for n in itertools.count(1))   # the database's: no two changes at once
        self.written = {}   # document -> when it was stored last
        self.said = {}   # what /ext/fleet/memory-delete adds to its answer
        self.closed = set()   # documents that lost a fact
        self.links = {}   # memory id -> what /ext/fleet/linked answers
        self.version = {}   # memory id -> its version there
        self.whole = set()   # documents that a search shows as their own text (fleet_saved_text)
        self.waiting = set()   # documents that are only in the store's own queue
        self.open_saves = {}   # document -> the state of a save of it in the store's queue
        super().__init__()

    def retain(self, item):
        doc = item["document_id"]
        self.docs[doc], self.written[doc] = item, next(self.clock)
        self.facts = {k: f for k, f in self.facts.items() if f["document_id"] != doc}
        for line in filter(None, item["content"].split("\n")):
            fid = str(uuid.uuid4())
            self.facts[fid] = {"id": fid, "text": line, "fact_type": "world", "document_id": doc, "state": "valid",
                               "tags": item.get("tags") or [], "metadata": item.get("metadata") or {},
                               "mentioned_at": item.get("timestamp") or "2026-12-22T00:00:00+00:00",
                               "invalidation_reason": None}

    def live(self, doc):
        return [f["text"] for f in self.facts.values() if f["document_id"] == doc and f["state"] == "valid"]

    def memory_delete(self, mid, version=None, linked=False):
        """hindsight/ext/fleet_curate.py: one fact, or the whole document. One that lost a fact stays, and takes no text."""
        fact = self.facts.get(mid[5:]) if mid.startswith("fact:") else None
        doc = fact["document_id"] if fact else mid
        if doc in self.open_saves and (version or linked):
            return 409, {"detail": "not applied", "reason": "live" if linked else "changed", "saves": self.open_saves[doc]}
        if doc in self.waiting:
            self.waiting.discard(doc)
            return 200, {"deleted": "queued", "facts_left": 0, "queued_dropped": 1}
        if doc not in self.docs:
            return 404, {"detail": "Memory unit not found" if mid.startswith("fact:") else "Document not found"}
        if doc in self.writing:
            return 409, {"detail": "not applied: this memory is still being written"}
        if linked and (fact["state"] == "valid" if fact else self.live(doc)):
            return 409, {"detail": "not applied: this memory is live", "reason": "live"}
        if version and version != self.version.get(mid, "v"):
            return 409, {"detail": "not applied: not in the version that was confirmed", "reason": "changed"}
        left = [k for k, f in self.facts.items() if f["document_id"] == doc and fact and k != fact["id"]]
        self.facts = {k: f for k, f in self.facts.items() if f["document_id"] != doc or k in left}
        if fact:
            self.docs[doc] = {**self.docs[doc], "content": "\n".join(self.facts[k]["text"] for k in left)}
            self.closed.add(doc)
        else:
            self.docs.pop(doc)
            self.closed.discard(doc)
        return 200, {"deleted": "fact" if fact else "document", "facts_left": len(left), **self.said}

    def handle(self, method, path, body, params):
        if (method, path) == ("POST", "/ext/fleet/recall"):
            live, shown = [{**f, "scores": {"final": 0.5}} for f in self.facts.values() if f["state"] == "valid"], {}
            for f in live:   # hindsight/ext/fleet_recall.py, with_saved_text: once, under the id of its first fact
                if f["document_id"] in self.whole:
                    f = {**f, "text": self.docs[f["document_id"]]["content"], "saved_text": True}
                    shown.setdefault(f["document_id"], f)
                else:
                    shown[f["id"]] = f
            return 200, {"results": list(shown.values())}
        if (method, path) == ("POST", "/ext/fleet/select"):
            text = body["text"].strip()   # hindsight/ext/fleet_curate.py: a filter is its trimmed text, and this alone decides its length
            if not 3 <= len(text) <= 500 or "\0" in text:
                return 400, {"detail": "text must be 3 to 500 storable characters"}
            hits = sorted(f"fact:{k}" for k, f in self.facts.items() if text.lower() in f["text"].lower())
            return 200, {"total": len(self.facts), "count": len(hits), "ids": hits[:body["limit"]],
                         "versions": {i: self.version.get(i, "v") for i in hits[:body["limit"]]}}
        if (method, path) == ("POST", "/ext/fleet/linked"):
            out = {"ambiguous": 0, "unattributed": 0, "ids": [], **(self.links.get(body["id"], {}) if body.get("chain", True) else {})}
            return 200, {**out, "about": {i: {"saved": "2026-12-22", "live": bool(self.live(i)), "version": self.version.get(i, "v")}
                                          for i in [body["id"], *out["ids"]]}}
        if (method, path) == ("POST", "/ext/fleet/memory-delete"):
            return self.memory_delete(body["id"], body.get("version"), body.get("linked", False))
        m = re.fullmatch(r"/v1/default/banks/([^/]+)/(memories|documents)(?:/(.+))?", path)
        if not m or method == self.no_route:
            return 404, {"detail": "Not Found"}
        _, kind, rest = m.groups()
        if kind == "memories" and method == "POST":
            assert all(isinstance(v, str) for i in body["items"] for v in i["metadata"].values())
            for item in body["items"]:
                if item["document_id"] in self.closed:
                    return 409, {"detail": f"document {item['document_id']} lost a fact to a delete and takes no new text; "
                                           "delete the document to write it again"}
                self.retain(item)
            return 200, {"success": True}
        if kind == "memories" and rest == "list":
            hits = [f for f in self.facts.values() if f["state"] == params.get("state", "valid")
                    and params.get("document_id", f["document_id"]) == f["document_id"]
                    and ("tags" not in params or params["tags"] in f["tags"])
                    and _ilike(params.get("q", ""), f["text"])]
            off, lim = int(params.get("offset", 0)), min(1000, int(params.get("limit", 100)))
            return 200, {"items": hits[off:off + lim], "total": len(hits), "limit": lim, "offset": off}
        if kind == "memories" and method == "GET":
            fact = self.facts.get(rest)
            return (200, {**fact, "type": fact["fact_type"]}) if fact else (404, {"detail": f"Memory unit '{rest}' not found"})
        if kind == "memories" and method == "PATCH":
            if rest not in self.facts:
                return 404, {"detail": f"Memory unit '{rest}' not found"}
            self.facts[rest].update(state=body["state"], invalidation_reason=body.get("reason"),
                                    invalidated_at=next(self.clock) if body["state"] == "invalidated" else None)
            return 200, self.facts[rest]
        if rest is None:  # the document list, two to a page
            ids = sorted(d for d, i in self.docs.items() if params.get("q", "").lower() in i["content"].lower()
                         and ("tags" not in params or params["tags"] in (i.get("tags") or [])))
            at = int(params.get("cursor", 0))
            more = {"next_cursor": str(at + 2)} if at + 2 < len(ids) else {}
            return 200, {"items": [{"id": i} for i in ids[at:at + 2]], "total": len(ids), **more}
        if rest not in self.docs:
            return 404, {"detail": "Document not found"}
        if method == "DELETE":  # the archive of invalidated facts is left alone
            self.facts = {k: f for k, f in self.facts.items()
                          if f["document_id"] != rest or f["state"] == "invalidated"}
            return 200, {"document_id": self.docs.pop(rest)["document_id"]}
        return 200, {"id": rest, "original_text": self.docs[rest]["content"], "updated_at": self.written[rest]}


@pytest.fixture
def stores(monkeypatch, tmp_path):
    monkeypatch.setattr(cp, "_DEFAULT_QUEUE_PATH", str(tmp_path / "q" / "mem0.db"))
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

    def _make(backend=None, recall=None, **extra):
        cfg = {"host": mem0.url, "admin_api_key": "mem0-admin", "user_id": "ace", "agent_id": "apollo",
               "hindsight_host": hs.url, "hindsight_api_key": "hs-key", "capture": "auto",
               "destructive_tools_enabled": True, **({"backend": backend} if backend else {}),
               **({"recall_backend": recall} if recall else {}), **extra}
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


def test_default_backend_never_imports_the_hindsight_module(stores):
    mem0, hs, home = stores
    (home / "mem0.json").write_text(json.dumps({
        "host": mem0.url, "admin_api_key": "k", "user_id": "ace", "hindsight_host": hs.url, "capture": "auto"}))
    code = """
import json, sys
from plugins.memory.mem0 import Mem0MemoryProvider, capture_pipeline, window
capture_pipeline._DEFAULT_QUEUE_PATH = sys.argv[1]
p = Mem0MemoryProvider()
p.initialize("s")
p.sync_turn("a", "b", session_id="s")
print(p.handle_tool_call("memory_conclude", {"conclusion": "the NAS is at .10"}))
window.default_add_fn()({"user_id": "ace", "agent_id": "a", "text": "the UPS is a PR3000"})
p.capture_stats()
p.shutdown()
assert not [m for m in sys.modules if "hindsight_backend" in m]
"""
    out = subprocess.run([sys.executable, "-c", code, str(home / "q" / "sub.db")], capture_output=True, text=True,
                         timeout=60, cwd=str(Path(hindsight_backend.__file__).parents[3]))
    assert out.returncode == 0, out.stderr
    assert "Fact stored." in out.stdout and hs.calls == []


def test_schema_accepts_hindsight_without_mem0_keys():
    assert config_schema.validate({"backend": "hindsight", "hindsight_host": "http://h", "user_id": "ace"}) == []


@pytest.mark.parametrize("status", [401, 404, 503])
def test_hindsight_misconfiguration_or_5xx_never_dead_letters_a_write(stores, make, status):
    _, hs, _ = stores
    p = make("hindsight")
    hs.fail_status = status
    _call(p, "memory_conclude", conclusion="the NAS is at .10")
    p.sync_turn("my DNS is AdGuard", "noted", session_id="s")
    for _ in range(3):
        _drain(p._get_capture_pipeline())
    counts = p._get_capture_pipeline()._queue.counts()
    hs.fail_status = None
    p._consecutive_failures = 0
    assert counts["dead"] == 0 and counts["pending"] == 2
    _drain(p._get_capture_pipeline())
    assert len(hs.docs) == 2


def test_hindsight_recall_maps_the_search_knobs(stores, make):
    mem0, hs, _ = stores
    hs.retain({"document_id": "mem0-row-1", "content": "the NAS is at .10\nit runs TrueNAS"})
    hs.retain({"document_id": "mem0-row-2", "content": "the UPS is a PR3000"})
    p = make("hindsight", temporal_search=True)
    out = _call(p, "memory_search", query="what did we say about the NAS yesterday", top_k=1)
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


def _recalls(hs):
    return [c[2] for c in hs.calls if c[1] == "/ext/fleet/recall"]


def test_hindsight_search_asks_the_route_for_what_top_k_needs(stores, make):
    _, hs, _ = stores
    for i in range(60):
        hs.retain({"document_id": f"d{i}", "content": f"fact {i}\nmore of {i}"})
    p = make("hindsight")
    assert _call(p, "memory_search", query="facts", top_k=50)["count"] == 50
    assert _call(p, "memory_search", query="facts", top_k=500)["count"] == 50
    _call(p, "memory_search", query="facts", top_k=20)
    wide, over, twenty = _recalls(hs)
    assert (wide["top_k"], wide["max_tokens"]) == (over["top_k"], over["max_tokens"]) == (50, 10240)
    assert (twenty["top_k"], twenty["max_tokens"]) == (20, 4096)


def test_hindsight_search_says_how_much_of_the_answer_an_agent_sees(stores, make):
    """Tool, automatic recall, and the duplicate lookup of a save: a reply can quote its one match, but that is no recall."""
    _, hs, _ = stores
    for i in range(7):
        hs.retain({"document_id": f"d{i}", "content": "\n".join(f"the NAS fact {i} {n}" for n in range(5))})
    p = make("hindsight")
    seen = _call(p, "mem0_search", query="NAS facts", top_k=2)
    p.queue_prefetch("what do we know of the NAS")
    p._prefetch_future.result(timeout=10)
    p._bgr_nearest(p._client, "the NAS is at .10")
    said = [c[4]["X-Fleet-Shown"] for c in hs.calls if c[1] == "/ext/fleet/recall"]
    assert said == ["2,3", "5,3", "0,3"]
    assert seen["count"] == 2 and all(r["memory"].count("the NAS fact") == 3 for r in seen["results"])


def test_hindsight_default_and_automatic_recall_send_only_these_fields(stores, make):
    """Also with a kill flag that the canary set from mem0's results, and for a literal query (mem0: no rerank)."""
    _, hs, _ = stores
    hs.retain({"document_id": "d", "content": "the NAS is at 10.0.0.10"})
    p = make("hindsight", retrieval_kill={"rerank": True, "keyword": True}, keyword_search=False)
    _call(p, "memory_search", query="where is the NAS")
    _call(p, "memory_search", query="what is on 10.0.0.10")
    p.queue_prefetch("where is the NAS in the house")
    p._prefetch_future.result(timeout=10)
    assert len(_recalls(hs)) == 3
    for body in _recalls(hs):
        assert set(body) == {"bank_id", "query", "types", "budget", "max_tokens", "include", "query_timestamp"}
        assert body["max_tokens"] == 4096


def test_hindsight_automatic_recall_names_its_wait_and_logs_a_late_answer(stores, make, monkeypatch, caplog):
    """The store may answer from keywords only for a turn that stops waiting, and that answer is never counted as a full one."""
    _, hs, _ = stores
    hs.retain({"document_id": "d", "content": "the NAS is at 10.0.0.10"})
    said, request, answer = [], hindsight_backend.HindsightClient._request, {}

    def spy(self, method, path, **kw):
        said.append((kw.get("headers") or {}).get("X-Fleet-Answer-Within-Ms"))
        return {**request(self, method, path, **kw), **answer}
    monkeypatch.setattr(hindsight_backend.HindsightClient, "_request", spy)
    p = make("hindsight", prefetch_on_current_turn=True, prefetch_wait_s=60)
    q = "where is the NAS in the house"

    def turn():
        with caplog.at_level(logging.INFO):
            caplog.clear()
            assert "10.0.0.10" in p.prefetch(q, turn_handle=p.on_turn_start(1, q))
        return next(r.getMessage() for r in caplog.records if "mem0.prefetch_wait" in r.getMessage())
    assert "late=" not in turn()
    assert 0 < int(said[-1]) <= 60000
    answer["fleet"] = {"late": "keywords"}
    assert "outcome=ok" in (line := turn()) and " late=keywords sent_ms=" in line
    _call(p, "memory_search", query=q)
    assert said[-1] is None   # an agent's own search waits for the full answer


def test_hindsight_kill_turns_a_leg_off_without_a_restart(stores, make):
    _, hs, home = stores
    p = make("hindsight")
    cfg = json.loads((home / "mem0.json").read_text())
    (home / "mem0.json").write_text(json.dumps({**cfg, "hindsight_kill": {"rerank": True, "keyword": False}}))
    _call(p, "memory_search", query="where is the NAS")
    p.queue_prefetch("where is the NAS in the house")
    p._prefetch_future.result(timeout=10)
    assert [b.get("skip_legs") for b in _recalls(hs)] == [["rerank"]] * 2
    (home / "mem0.json").write_text(json.dumps({**cfg, "hindsight_kill": {"keyword": True}}))
    _call(p, "memory_search", query="where is the NAS")
    assert _recalls(hs)[-1]["skip_legs"] == ["keyword"]
    # either of these hands the whole search to the store's stock engine, not just one leg less
    assert not any({"use_rerank", "use_keywords"} & set(b) for b in _recalls(hs))
    (home / "mem0.json").write_text(json.dumps(cfg))
    _call(p, "memory_search", query="where is the NAS")
    assert "skip_legs" not in _recalls(hs)[-1]


def test_hindsight_search_filters_by_tag_or_refuses(stores, make):
    _, hs, _ = stores
    client = make("hindsight")._get_client()
    client.search("q", filters={"user_id": "ace", "agent_id": "aegis", "write_kind": "deliberate"})
    assert _recalls(hs)[-1]["tags"] == ["agent_id:aegis", "write_kind:deliberate"]
    assert _recalls(hs)[-1]["tags_match"] == "all_strict"
    with pytest.raises(ValueError, match="run_id"):
        client.search("q", filters={"run_id": "r"})
    assert len(_recalls(hs)) == 1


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
    assert _call(p, "memory_conclude", conclusion="the NAS is at .10") == {"result": "Fact stored."}
    assert hs.calls[-1][2]["async"] is True
    assert _call(p, "memory_profile") == {"result": "the NAS is at .10", "count": 1}
    doc = _call(p, "memory_search", query="where is the NAS")["results"][0]["id"]
    assert p.remember("the NAS is at .10")["verdict"] == "deduped_exact"
    assert _call(p, "memory_forget", memory_id=doc, reason="moved")["forgotten"] == 1
    assert "No relevant" in _call(p, "memory_search", query="where is the NAS")["result"]
    assert _call(p, "memory_forget", memory_id=doc)["results"][0]["outcome"] == "already_forgotten"
    assert _call(p, "memory_forget", memory_id=doc, restore=True)["result"] == "restored"
    assert hs.live(doc) == ["the NAS is at .10"]
    assert _call(p, "memory_delete", memory_id=doc)["deleted"] == 1
    assert hs.docs == {} and mem0.calls == []


def test_hindsight_restore_keeps_superseded_facts_hidden(stores, make):
    _, hs, _ = stores
    hs.retain({"document_id": "d", "content": "old value"})
    next(iter(hs.facts.values())).update(state="invalidated", invalidation_reason="superseded_by:x")
    p = make("hindsight")
    assert "not forgotten" in _call(p, "memory_forget", memory_id="d", restore=True)["result"]
    p._get_client().update("d", text="old value", metadata={"forgotten": False})
    assert hs.live("d") == []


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
    assert "DOWN" in _call(p, "memory_search", query="where is the NAS")["error"]


def test_hindsight_outage_queues_saves_and_turns_until_it_is_back(stores, make):
    mem0, hs, _ = stores
    p = make("hindsight")
    hs.stop()
    assert _call(p, "memory_conclude", conclusion="the NAS is at .10")["queued"] is True
    p.sync_turn("my DNS is AdGuard", "noted", session_id="s")
    _drain(p._get_capture_pipeline())
    hs.start()
    p._consecutive_failures = 0
    _drain(p._get_capture_pipeline())
    assert sorted(len(hs.live(d)) for d in hs.docs) == [1, 2] and mem0.calls == []


def test_by_filter_scope_reads_past_the_list_page_cap(stores, make, monkeypatch):
    _, hs, _ = stores
    for i in range(1500):
        hs.retain({"document_id": f"d{i}", "content": f"fact {i}"})
    p = make("hindsight")
    out = _call(p, "memory_forget", filter="fact 1499")
    assert (out["count"], out["total_in_scope"]) == (1, 1500)
    monkeypatch.setattr(Mem0MemoryProvider, "_DESTRUCTIVE_LIST_LIMIT", 1000)
    assert "truncated" in _call(p, "memory_forget", filter="fact 1499")["error"]


def test_purge_scope_holds_forgotten_and_factless_documents(stores, make):
    _, hs, _ = stores
    for i in range(20):
        hs.retain({"document_id": f"d{i}", "content": f"fact {i}"})
    hs.retain({"document_id": "gone", "content": "the old door code"})
    hs.retain({"document_id": "bare", "content": ""})
    p = make("hindsight")
    _call(p, "memory_forget", memory_id="gone")
    out = _call(p, "memory_delete", filter="door code")
    assert (out["count"], out["total_in_scope"]) == (1, 22)
    assert _call(p, "memory_delete", filter="door code", confirm_token=out["confirm_token"])["deleted"] == 1
    assert "gone" not in hs.docs and "bare" in {r["id"] for r in p._client.list_scope(100)[0]}
    assert p._client.list_scope(3)[1] is False


def test_delete_takes_the_archived_facts_too(stores, make):
    _, hs, _ = stores
    hs.retain({"document_id": "d", "content": "old value\nnew value"})
    next(iter(hs.facts.values())).update(state="invalidated", invalidation_reason="superseded_by:x")
    p = make("hindsight")
    assert _call(p, "memory_delete", memory_id="d")["deleted"] == 1
    assert hs.docs == {} and hs.facts == {}


def test_raw_turn_text_never_reaches_the_tool_result_or_the_ledger(stores, make):
    _, hs, home = stores
    hs.retain({"document_id": "d", "content": f"the token is {SECRET}"})
    hs.facts.clear()
    p = make("hindsight")
    reply = p.handle_tool_call("memory_delete", {"memory_id": "d"})
    assert json.loads(reply)["deleted"] == 1 and hs.docs == {}
    assert SECRET not in reply and SECRET not in (home / "mem0-destructive-ledger.jsonl").read_text()


def test_forget_and_delete_return_no_stored_text(stores, make):
    _, hs, home = stores
    for i in range(9):
        hs.retain({"document_id": f"d{i}", "content": f"door code {i}"})
    p = make("hindsight")
    replies = [p.handle_tool_call("memory_forget", a) for a in (
        {"memory_id": "d1"}, {"memory_id": "d1", "restore": True}, {"filter": "door code 2"})]
    dry = p.handle_tool_call("memory_delete", {"filter": "door code 3"})
    assert json.loads(dry)["preview"] == [{"id": "d3"}]
    replies += [dry, p.handle_tool_call("memory_delete", {
        "filter": "door code 3", "confirm_token": json.loads(dry)["confirm_token"]})]
    assert "d3" not in hs.docs and "error" not in "".join(replies)
    assert "door code" not in "".join(replies) + (home / "mem0-destructive-ledger.jsonl").read_text()


def test_get_all_honours_an_agent_filter(stores, make):
    _, hs, _ = stores
    for agent in ("a", "b"):
        hs.retain({"document_id": agent, "content": f"fact of {agent}", "tags": [f"agent_id:{agent}"]})
    rows = make("hindsight")._get_client().get_all(filters={"agent_id": "a"})["results"]
    assert [r["id"] for r in rows] == ["a"]


def test_a_fixed_bank_needs_a_pinned_user(stores, make):
    def banks(**cfg):
        make("hindsight", hindsight_bank="team", **cfg)
        out = []
        for sender in ("ace", "bob"):
            p = Mem0MemoryProvider()
            p.initialize("session", user_id=sender)
            out.append(p._get_client().bank)
        return out
    assert banks() == ["ace", "bob"]
    assert banks(pin_user_id=True) == ["team", "team"]
    assert config_schema.validate({"backend": "hindsight", "hindsight_host": "http://h", "hindsight_bank": "team",
                                   "user_id": "ace"})[0][1] == "hindsight_bank"


def test_the_same_save_queued_for_two_banks_lands_in_both(stores, make):
    _, hs, _ = stores
    providers = [make("hindsight", user_id=u) for u in ("ace", "bob")]
    hs.stop()
    for p in providers:
        assert _call(p, "memory_conclude", conclusion="the office opens at nine")["queued"] is True
    hs.start()
    for p in providers:
        p._consecutive_failures = 0
        _drain(p._get_capture_pipeline())
        hs.facts.clear()  # the fake has one fact table for every bank
    retained = [c[1].split("/")[4] for c in hs.calls if c[0] == "POST" and c[1].endswith("/memories")]
    assert sorted(retained) == ["ace", "bob"]


def test_rerank_gate_and_gap_keep_every_hindsight_row(stores, make):
    _, hs, _ = stores
    for i in range(3):
        hs.retain({"document_id": f"d{i}", "content": f"NAS fact {i}"})
    p = make("hindsight", prefetch_rerank_gate={"enabled": True, "min_rerank": 5.0},
             prefetch_rerank_gap={"enabled": True, "max_gap": 0.1})
    assert p._rerank_gate_enabled()
    p.queue_prefetch("where is the storage box these days")
    p._prefetch_future.result(timeout=10)
    text = p.prefetch("where is the storage box these days")
    assert all(f"NAS fact {i}" in text for i in range(3))


def test_capture_stats_report_the_hindsight_pipeline(make):
    assert make("hindsight").capture_stats()["queue"]["pending"] == 0


def test_a_failed_delete_leaves_forgotten_facts_forgotten(stores, make):
    _, hs, _ = stores
    hs.retain({"document_id": "d", "content": "the old door code"})
    p = make("hindsight")
    _call(p, "memory_forget", memory_id="d", reason="moved")
    hs.no_route = "DELETE"
    assert _call(p, "memory_delete", memory_id="d")["results"][0]["outcome"] == "fail"
    assert hs.live("d") == []
    assert _call(p, "memory_forget", memory_id="d", restore=True)["result"] == "restored"  # reason kept


def test_a_turn_whose_retain_is_not_authorised_is_never_given_up(stores, make, monkeypatch):
    _, hs, _ = stores
    p, real = make("hindsight"), hs.handle
    monkeypatch.setattr(hs, "handle", lambda method, path, *a: (
        (403, {}) if (method, path.rsplit("/", 1)[-1]) == ("POST", "memories") else real(method, path, *a)))
    p.sync_turn("my DNS is AdGuard", "noted", session_id="s")
    _drain(p._get_capture_pipeline())  # six attempts
    assert p._get_capture_pipeline()._queue.counts()["pending"] == 1
    monkeypatch.setattr(hs, "handle", real)
    _drain(p._get_capture_pipeline())
    assert len(hs.docs) == 1


# ---------------------------------------------------------------- one fact of a turn (hindsight_curate)
def _ledger(home):
    return [json.loads(ln) for ln in (home / "mem0-destructive-ledger.jsonl").read_text().splitlines()]


@pytest.fixture
def turn(stores, make):
    """A captured turn of two facts, and a provider that names single facts: (provider, store, id by text)."""
    _, hs, _ = stores
    hs.retain({"document_id": "turn", "content": "the NAS is at .10\nthe UPS is a PR3000"})
    p = make("hindsight", hindsight_curate=True)
    found, = _call(p, "memory_search", query="where is the NAS")["results"]
    ids = {f["memory"]: f["id"] for f in [found, *found["same_document"]]}
    assert found["memory"] == "the NAS is at .10" and found["document_id"] == "turn"
    assert found["id"].startswith("fact:") and len(set(ids.values())) == 2
    return p, hs, ids


def test_a_forget_hides_one_fact_and_a_restore_brings_back_that_one(stores, turn):
    p, hs, ids = turn
    nas, ups = ids["the NAS is at .10"], ids["the UPS is a PR3000"]
    assert _call(p, "memory_forget", memory_id=nas)["forgotten"] == 1 and hs.live("turn") == ["the UPS is a PR3000"]
    assert _call(p, "memory_forget", memory_id=nas)["results"][0]["outcome"] == "already_forgotten"
    assert _call(p, "memory_forget", memory_id=ups)["forgotten"] == 1 and hs.live("turn") == []
    assert _call(p, "memory_forget", memory_id=nas, restore=True)["result"] == "restored"
    assert hs.live("turn") == ["the NAS is at .10"]
    assert {(r["id"], r["document_id"]) for r in _ledger(stores[2]) if r["outcome"] == "pending"} == {
        (nas, "turn"), (ups, "turn")}


@pytest.mark.parametrize("whole", [True, False])
def test_the_restore_of_a_turn_names_every_fact_it_brings_back(stores, turn, whole):
    """Also the one that was forgotten on its own before, whether or not the rest of the turn was forgotten too."""
    p, hs, ids = turn
    nas, ups = ids["the NAS is at .10"], ids["the UPS is a PR3000"]
    _call(p, "memory_forget", memory_id=nas)
    if whole:
        assert _call(p, "memory_forget", memory_id="turn")["results"][0]["facts"] == 1
    out = _call(p, "memory_forget", memory_id="turn", restore=True)
    assert out["result"] == "restored" and len(hs.live("turn")) == 2
    assert set(out["facts_restored"]) == ({nas, ups} if whole else {nas})
    assert _ledger(stores[2])[-1]["facts_restored"] == out["facts_restored"]
    assert _call(p, "memory_forget", memory_id=nas)["forgotten"] == 1 and hs.live("turn") == ["the UPS is a PR3000"]


@pytest.mark.parametrize("curate", [True, False])
@pytest.mark.parametrize("whole", [True, False])
@pytest.mark.parametrize("fails_at", [1, 2])
def test_a_restore_that_stops_halfway_names_the_facts_that_are_back(stores, make, monkeypatch, curate, whole, fails_at):
    """The same call again names only the rest, so the first reply must name what it did."""
    _, hs, home = stores
    hs.retain({"document_id": "turn", "content": "one\ntwo\nthree\nfour"})
    p, real, asked = make("hindsight", hindsight_curate=curate), hs.handle, []
    ids = [f"fact:{k}" for k in hs.facts]
    _call(p, "memory_forget", memory_id="turn")
    if not whole:   # one fact is live: the other way through the restore
        next(iter(hs.facts.values()))["state"] = "valid"
        ids = ids[1:]
    before = len(_ledger(home))

    def one_fails(method, path, *a):
        if method == "PATCH":
            asked.append(path)
            if len(asked) == fails_at:
                return 500, {"detail": "boom"}
        return real(method, path, *a)
    monkeypatch.setattr(hs, "handle", one_fails)
    out, rows = _call(p, "memory_forget", memory_id="turn", restore=True), _ledger(home)[before:]
    assert "error" in out
    if not curate:
        assert set(out) == {"error"} and rows == []
        return
    back, unknown, rest = ids[:fails_at - 1], ids[fails_at - 1:fails_at], ids[fails_at:]
    assert (out.get("facts_restored", []), out["facts_unknown"], out["facts_not_restored"]) == (back, unknown, rest)
    assert (rows[-1]["op"], rows[-1]["outcome"], rows[-1].get("facts_restored", [])) == ("restore", "partial" if back else "fail", back)
    again = _call(p, "memory_forget", memory_id="turn", restore=True)
    assert again["facts_restored"] == unknown + rest and len(hs.live("turn")) == 4


@pytest.mark.parametrize("fails_at", [1, 2])
@pytest.mark.parametrize("answer, known", [("reset", False), ("http422", False), ((503, {}), False), ((422, {}), True), ("refused", True)])
def test_a_restore_calls_a_fact_not_restored_only_with_proof(stores, make, monkeypatch, answer, known, fails_at):
    """A reset or a 503 may follow the commit: the fact is live then, and "not restored" would hide that from the agent."""
    _, hs, home = stores
    hs.retain({"document_id": "turn", "content": "one\ntwo\nthree"})
    p, real, asked = make("hindsight", hindsight_curate=True), hs.handle, []
    ids = [f"fact:{k}" for k in hs.facts]
    _call(p, "memory_forget", memory_id="turn")
    client = p._get_client()
    if answer == "http422":   # done, but the answer is cut off, and the error text only looks like a refusal
        client._LABEL, answer = "http422", (200, b"{")
    send = client._set_state

    def store_down(fact, change):
        if len(asked) == fails_at - 1:
            hs.stop()
        return send(fact, change)

    def one_fails(method, path, *a):
        if method == "PATCH":
            asked.append(path)
            if len(asked) == fails_at and answer != "refused":
                if not known:
                    real(method, path, *a)
                return (None, None) if answer == "reset" else answer
        return real(method, path, *a)
    monkeypatch.setattr(hs, "handle", one_fails)
    if answer == "refused":
        monkeypatch.setattr(client, "_set_state", store_down)
    out, row = _call(p, "memory_forget", memory_id="turn", restore=True), _ledger(home)[-1]
    back, failed, rest = ids[:fails_at - 1], ids[fails_at - 1:fails_at], ids[fails_at:]
    if known and not back:   # nothing changed for certain: a plain failure
        assert set(out) == {"error"} and "NOT applied" in out["error"] and hs.live("turn") == []
        return
    want = {"facts_restored": back, "facts_unknown": [] if known else failed, "facts_not_restored": failed + rest if known else rest}
    for said in (out, row):
        assert {k: said.get(k, []) for k in want} == want
    assert "was NOT applied" not in out["error"] and len(hs.live("turn")) == len(back) + (not known)
    monkeypatch.setattr(hs, "handle", real)   # not undo(): the fixture's own home stays
    monkeypatch.setattr(client, "_set_state", send)
    if answer == "refused":
        hs.start()
    again = _call(p, "memory_forget", memory_id="turn", restore=True)
    assert again["facts_restored"] == want["facts_not_restored"] and len(hs.live("turn")) == 3


def test_a_restore_without_the_switch_answers_as_before(stores, make):
    _, hs, _ = stores
    hs.retain({"document_id": "turn", "content": "the NAS is at .10\nthe UPS is a PR3000"})
    p = make("hindsight")
    _call(p, "memory_forget", memory_id="turn")
    assert "facts_restored" not in _call(p, "memory_forget", memory_id="turn", restore=True) and len(hs.live("turn")) == 2
    assert "facts_restored" not in _ledger(stores[2])[-1]


def test_a_delete_takes_one_fact_live_or_forgotten_and_a_document_id_what_is_left(turn):
    p, hs, ids = turn
    nas, ups = ids.values()
    _call(p, "memory_forget", memory_id=nas)
    assert _call(p, "memory_delete", memory_id=nas)["deleted"] == 1
    assert hs.live("turn") == ["the UPS is a PR3000"] and len(hs.facts) == 1
    assert _call(p, "memory_delete", memory_id=nas)["results"][0]["outcome"] == "not_found"
    assert _call(p, "memory_delete", memory_id=ups)["deleted"] == 1 and hs.facts == {} and hs.docs["turn"]["content"] == ""
    assert _call(p, "memory_delete", memory_id="turn")["deleted"] == 1 and hs.docs == {}


def test_saving_again_what_was_deleted_says_that_nothing_was_stored(stores, make):
    _, hs, _ = stores
    p = make("hindsight", hindsight_curate=True)
    assert _call(p, "memory_conclude", conclusion="The NAS is at .10")["result"] == "Fact stored."
    doc = next(iter(hs.docs))
    assert _call(p, "memory_delete", memory_id=f"fact:{next(iter(hs.facts))}")["deleted"] == 1
    error = _call(p, "memory_conclude", conclusion="The NAS is at .10")["error"]
    assert "nothing was stored" in error and "NOT applied" in error and f"memory_id={doc}" in error
    assert "does not expire" in error and f"ask the operator to delete memory {doc}" in error   # most profiles have no memory_delete
    assert not hs.facts and CaptureQueue(cp.default_queue_path()).counts().get("pending", 0) == 0   # a retry cannot help
    _call(p, "memory_delete", memory_id=doc)
    assert _call(p, "memory_conclude", conclusion="The NAS is at .10")["result"] == "Fact stored." and len(hs.facts) == 1


def test_a_turn_sent_again_after_a_fact_of_it_was_deleted_is_done_and_adds_nothing(turn):
    p, hs, ids = turn
    _call(p, "memory_delete", memory_id=ids["the NAS is at .10"])
    out = p._get_client().add([{"role": "user", "content": "the NAS is at .10"}], metadata={"capture_idem": "turn"})
    assert len(out["results"]) == 1 and hs.live("turn") == ["the UPS is a PR3000"]


def test_a_document_id_still_takes_the_whole_turn(turn):
    p, hs, _ = turn
    assert _call(p, "memory_forget", memory_id="turn")["forgotten"] == 1 and hs.live("turn") == []
    assert _call(p, "memory_forget", memory_id="turn", restore=True)["result"] == "restored" and len(hs.live("turn")) == 2
    assert _call(p, "memory_delete", memory_id="turn")["deleted"] == 1 and hs.docs == {} and hs.facts == {}


@pytest.mark.parametrize("bad", ["fact:", "fact:not-a-uuid", "fact:00000000-0000-4000-8000-000000000000"])
def test_an_unknown_fact_id_is_not_found_and_changes_nothing(turn, bad):
    p, hs, _ = turn
    for tool in ("memory_forget", "memory_delete"):
        assert _call(p, tool, memory_id=bad)["results"][0]["outcome"] == "not_found"
    assert len(hs.live("turn")) == 2


@pytest.mark.parametrize("unit", ["fact", "document"])
def test_forgetting_what_is_superseded_changes_nothing_and_costs_nothing(turn, stores, unit):
    p, hs, ids = turn
    for f in hs.facts.values():
        f.update(state="invalidated", invalidation_reason="superseded_by:x")
    out = _call(p, "memory_forget", memory_id=ids["the NAS is at .10"] if unit == "fact" else "turn")
    assert out["forgotten"] == 0 and out["results"][0]["outcome"] == "nothing_changed"
    assert {f["invalidation_reason"] for f in hs.facts.values()} == {"superseded_by:x"}
    assert [r["outcome"] for r in _ledger(stores[2])] == ["pending", "noop"] and p._velocity_count("forget") == 0


@pytest.mark.parametrize("tool", ["memory_forget", "memory_delete"])
def test_a_fact_whose_document_was_written_anew_meanwhile_is_not_found_and_never_deleted(turn, stores, monkeypatch, tool):
    p, hs, ids = turn
    real, item = hs.handle, hs.docs["turn"]

    def rewritten_first(method, path, *a):
        if method == "PATCH" or path == "/ext/fleet/memory-delete":
            hs.retain(item)   # the same words under new fact ids
        return real(method, path, *a)
    monkeypatch.setattr(hs, "handle", rewritten_first)
    out = _call(p, tool, memory_ids=[ids["the NAS is at .10"], "nobody"])
    assert out["results"][0]["outcome"] == "not_found" and "search again" in out["results"][0]["error"]
    assert out["results"][1]["outcome"] == "not_found" and "error" not in out and len(hs.live("turn")) == 2
    assert [r["outcome"] for r in _ledger(stores[2]) if r["id"] != "nobody"] == ["pending", "not_found"]
    assert p._velocity_count(tool[5:]) == 0


def test_forgetting_a_turn_that_was_written_anew_meanwhile_is_an_error(turn, stores, monkeypatch):
    p, hs, _ = turn
    real, item = hs.handle, hs.docs["turn"]

    def rewritten_first(method, path, *a):
        if method == "PATCH":
            hs.retain(item)
        return real(method, path, *a)
    monkeypatch.setattr(hs, "handle", rewritten_first)
    out = json.dumps(_call(p, "memory_forget", memory_id="turn"))
    assert "written anew" in out and "nothing_changed" not in out and len(hs.live("turn")) == 2
    assert p._velocity_count("forget") == 0


def _waiting(target, kind="conclude"):
    """A write of "turn" for ``target`` waits in the shared queue."""
    q = CaptureQueue(cp.default_queue_path())
    assert q.enqueue("turn", {"text": "text"}, kind=kind, target=target)
    return lambda: q.counts().get("pending", 0)


@pytest.mark.parametrize("curate, before", [(on, was) for on in (True, False) for was in (
    "live", "superseded", "superseded fact", "forgotten", "not stored yet") if on or was != "superseded fact"])
def test_a_forget_always_drops_a_waiting_save_and_says_so(turn, stores, make, curate, before):
    p, hs, ids = turn
    p = p if curate else make("hindsight")
    mid = ids["the NAS is at .10"] if before == "superseded fact" else "turn"
    if before.startswith("superseded"):
        for f in hs.facts.values():
            f.update(state="invalidated", invalidation_reason="superseded_by:x")
    elif before == "forgotten":
        _call(p, "memory_forget", memory_id=mid)
    elif before == "not stored yet":
        _call(p, "memory_delete", memory_id=mid)
    used = p._velocity_count("forget")
    p._get_capture_pipeline().enqueue_conclude("turn", {"text": "text"})
    out = _call(p, "memory_forget", memory_id=mid)
    row, hid = out["results"][0], 2 if before == "live" else 0
    assert (out["forgotten"], row["outcome"], row["facts"], row["queued_save_dropped"]) == (1, "forgotten", hid, True)
    assert ("restore" in row.get("note", "")) == (hid == 0)
    assert CaptureQueue(cp.default_queue_path()).counts().get("pending", 0) == 0 and hs.live("turn") == []
    last = _ledger(stores[2])[-1]
    assert (last["outcome"], last["facts"], last["queued_save_dropped"]) == ("ok", hid, True)
    assert p._velocity_count("forget") == used + 1
    again = _call(p, "memory_forget", memory_id=mid)   # nothing live, nothing waiting
    assert again["forgotten"] == 0 and "queued_save_dropped" not in again["results"][0]


@pytest.mark.parametrize("curate", [True, False])
def test_only_a_save_for_this_bank_on_this_host_is_dropped(stores, make, curate):
    _, hs, _ = stores
    p = make("hindsight", hindsight_curate=curate)
    client = p._get_client()
    for other in (f"{hs.url}#someone", "http://elsewhere#ace"):
        hs.retain({"document_id": "turn", "content": "one"})
        left = _waiting(other)
        assert "queued_save_dropped" not in _call(p, "memory_forget", memory_id="turn")["results"][0] and hs.live("turn") == []
        assert _call(p, "memory_forget", memory_id="turn")["results"][0]["outcome"] == "already_forgotten" and left() == 1
        client._drop_queued("turn", erase=True)
        assert left() == 1 and not client.has_queued("turn")
        CaptureQueue(cp.default_queue_path())._connect().execute("DELETE FROM capture_queue")
    for ours in (client._target, ""):   # "" = queued before a row had its target
        left = _waiting(ours)
        assert _call(p, "memory_forget", memory_id="turn")["results"][0]["queued_save_dropped"] is True and left() == 0


@pytest.mark.parametrize("curate", [True, False])
@pytest.mark.parametrize("fails", ["PATCH", "store down", "store down, not asked any more"])
def test_a_dropped_save_is_said_and_counted_when_the_stored_copy_stays(stores, make, curate, fails):
    _, hs, home = stores
    hs.retain({"document_id": "turn", "content": "one"})
    p = make("hindsight", hindsight_curate=curate)
    left = _waiting(p._get_client()._target)
    if fails == "PATCH":
        hs.no_route = "PATCH"
    else:
        hs.stop()
        for _ in range(9 if "not asked" in fails else 0):
            p._record_failure()
    assert p._is_breaker_open() == ("not asked" in fails)
    out = _call(p, "memory_forget", memory_id="turn")
    row, = out["results"]
    assert (out["forgotten"], row["outcome"], row["queued_save_dropped"], left()) == (0, "fail", True, 0)
    assert row["error"].startswith("queued save dropped; the stored copy was NOT forgotten, re-issue") and "1 of 1 ids failed" in out["error"]
    assert [(r["outcome"], r.get("queued_save_dropped")) for r in _ledger(home)][-2:] == [("ok", True), ("fail", None)]
    assert p._velocity_count("forget") == 1 and p._is_breaker_open() == ("not asked" in fails)
    if "not asked" in fails:   # nothing waits now, so the store is left alone as before
        assert "DOWN" in _call(p, "memory_forget", memory_id="turn")["error"]


@pytest.mark.parametrize("waits", [False, True])
@pytest.mark.parametrize("curate", [True, False])
@pytest.mark.parametrize("answer, known", [((422, {}), True), ((403, {}), True), ((503, {}), True), ((502, {}), False)])
def test_a_forget_that_stops_halfway_says_which_facts_are_hidden(stores, make, monkeypatch, curate, answer, known, waits):
    _, hs, home = stores
    hs.retain({"document_id": "turn", "content": "one\ntwo\nthree"})
    p, real, asked = make("hindsight", hindsight_curate=curate), hs.handle, []
    left = _waiting(p._get_client()._target) if waits else lambda: 0

    def second_fails(method, path, *a):
        if method == "PATCH":
            asked.append(path)
            if len(asked) == 2:
                return answer
        return real(method, path, *a)
    monkeypatch.setattr(hs, "handle", second_fails)
    out = _call(p, "memory_forget", memory_id="turn")
    one, two, three = (f"fact:{k}" for k in hs.facts)
    row, = out["results"]
    assert (out["forgotten"], row["outcome"], row["facts_hidden"], left()) == (0, "partial", [one], 0)
    assert (row["facts_not_hidden"], row.get("facts_unknown")) == (([two, three], None) if known else ([three], [two]))
    assert "NOT forgotten" not in row["error"] and "1 of 3 facts are hidden" in row["error"] and "restore=true" in row["error"]
    assert row["error"].startswith("queued save dropped; ") == waits and "1 of them in part" in out["error"]
    last = _ledger(home)[-1]
    assert (last["outcome"], last["facts_hidden"], p._velocity_count("forget")) == ("partial", [one], 1)
    # both ways out that the reply names
    assert _call(p, "memory_forget", memory_id="turn", restore=True)["result"] == "restored" and len(hs.live("turn")) == 3
    asked.clear()
    assert _call(p, "memory_forget", memory_id="turn")["results"][0]["outcome"] == "partial"
    assert _call(p, "memory_forget", memory_id="turn")["results"][0]["facts"] == 2 and hs.live("turn") == []


def test_a_forget_whose_first_answer_is_lost_does_not_say_that_nothing_was_forgotten(stores, make, monkeypatch):
    _, hs, _ = stores
    hs.retain({"document_id": "turn", "content": "one"})
    p, real = make("hindsight", hindsight_curate=True), hs.handle
    _waiting(p._get_client()._target)
    monkeypatch.setattr(hs, "handle", lambda method, *a: (real(method, *a), (502, {}))[1] if method == "PATCH" else real(method, *a))
    row, = _call(p, "memory_forget", memory_id="turn")["results"]
    assert row["outcome"] == "fail" and "NOT KNOWN" in row["error"] and row["facts_unknown"] == [f"fact:{k}" for k in hs.facts]


def test_a_queued_turn_that_is_not_stored_yet_is_not_found_as_before_without_the_switch(stores, make):
    off, on = make("hindsight"), make("hindsight", hindsight_curate=True)
    left = _waiting(on._get_client()._target, kind="turn")
    assert _call(off, "memory_forget", memory_id="turn")["results"] == [{"id": "turn", "outcome": "not_found"}]
    assert "still being written" in _call(on, "memory_forget", memory_id="turn")["results"][0]["error"] and left() == 1


def test_a_delete_repeats_what_the_store_did_besides(turn, stores):
    p, hs, ids = turn
    hs.said = {"queued_dropped": 1, "reembedded": False, "graph_edges_removed": None, "graph_edges_held": 2,
               "graph_skipped": "HS_GRAPH_WRITE_KINDS is off"}
    row = _call(p, "memory_delete", memory_id=ids["the NAS is at .10"])["results"][0]
    assert {k: row[k] for k in hs.said} == hs.said
    assert {k: _ledger(stores[2])[-1][k] for k in hs.said} == hs.said
    hs.said = {"queued_dropped": 0, "reembedded": True, "graph_edges_removed": 3}
    hs.retain({"document_id": "turn", "content": "one\ntwo"})
    assert set(_call(p, "memory_delete", memory_id=f"fact:{next(iter(hs.facts))}")["results"][0]) == {"id", "outcome"}


def test_any_spelling_of_a_fact_id_names_the_fact(turn):
    p, hs, ids = turn
    assert _call(p, "memory_delete", memory_id="fact:" + ids["the NAS is at .10"][5:].upper())["deleted"] == 1
    assert hs.live("turn") == ["the UPS is a PR3000"]


def test_forgetting_a_scrubbed_fact_deletes_that_fact(stores, make):
    """Invalidating would keep the secret in the archive."""
    _, hs, _ = stores
    hs.retain({"document_id": "turn", "content": "one\ntwo", "metadata": {"capture_scrubbed": "true"}})
    _call(make("hindsight", hindsight_curate=True), "memory_forget", memory_id=f"fact:{next(iter(hs.facts))}")
    assert [f["text"] for f in hs.facts.values()] == ["two"]


def test_the_automatic_recall_still_reads_the_joined_facts(turn):
    text = _auto_recall(turn[0], "where is the NAS")
    assert "the NAS is at .10 the UPS is a PR3000" in text and "fact:" not in text


def test_single_facts_are_named_only_when_switched_on(stores, make):
    _, hs, _ = stores
    hs.retain({"document_id": "turn", "content": "the NAS is at .10\nthe UPS is a PR3000"})
    p = make("hindsight")
    assert _call(p, "memory_search", query="NAS")["results"] == [
        {"id": "turn", "memory": "the NAS is at .10 the UPS is a PR3000", "score": 0.5}]
    fact = "fact:" + next(iter(hs.facts))
    assert _call(p, "memory_delete", memory_id=fact)["results"][0]["outcome"] == "not_found"
    _call(p, "memory_delete", memory_id="turn")
    assert not [c for c in hs.calls if c[1] == "/ext/fleet/memory-delete"]
    hs.retain({"document_id": "turn", "content": "one"})
    hs.calls.clear()
    _call(p, "memory_forget", memory_id="turn")   # the same requests as before there was a switch
    assert hs.calls and not [c for c in hs.calls if c[3].get("state") == "valid"]

    def told(provider):
        return ["fact:" in s["description"] for s in provider.get_tool_schemas()[-2:]]
    assert told(p) == [False, False] and told(make("hindsight", hindsight_curate=True)) == [True, True]
    assert told(make("mem0", hindsight_curate=True)) == [False, False]


# ---------------------------------------------------------------- delete_linked (hindsight_curate)
def _replace(hs, doc, by="new"):
    for f in hs.facts.values():
        if f["document_id"] == doc:
            f.update(state="invalidated", invalidation_reason=f"superseded_by:{by}")


def _chain(hs, n=2):
    """old-0 .. old-(n-1), each replaced by the next, the last by "new"; the store lists them oldest first."""
    for doc in [f"old-{i}" for i in range(n)] + ["new"]:
        hs.retain({"document_id": doc, "content": f"text of {doc}"})
        if doc != "new":
            _replace(hs, doc)
    hs.links["new"] = {"ids": [f"old-{i}" for i in range(n)]}


def _linked(p, **kw):
    """delete_linked on "new", previewed and confirmed: (the preview, the reply)."""
    args = {"memory_id": "new", "delete_linked": True, **kw}
    dry = _call(p, "memory_delete", **args)
    return dry, _call(p, "memory_delete", **args, confirm_token=dry.get("confirm_token"))


def test_delete_linked_shows_the_chain_first_then_takes_it_oldest_first_and_counts_it(stores, make):
    _, hs, home = stores
    _chain(hs)
    p = make("hindsight", hindsight_curate=True)
    dry = _call(p, "memory_delete", memory_id="new", delete_linked=True)
    assert (dry["dry_run"], dry["count"], dry["linked"]) == (True, 3, 2) and len(hs.docs) == 3
    told = {"saved": "2026-12-22", "live": False}
    assert dry["preview"] == [{"id": "old-0", **told, "linked_to": "new"}, {"id": "old-1", **told, "linked_to": "new"},
                              {"id": "new", **told, "live": True}] and "text of" not in json.dumps(dry)
    assert not (home / "mem0-destructive-ledger.jsonl").exists()
    hs.links["new"]["ids"].insert(0, "late")   # the chain grew since: that was not shown
    assert "TOCTOU" in _call(p, "memory_delete", memory_id="new", delete_linked=True, confirm_token=dry["confirm_token"])["error"]
    assert len(hs.docs) == 3
    hs.links["new"]["ids"].pop(0)
    out = _call(p, "memory_delete", memory_id="new", delete_linked=True, confirm_token=dry["confirm_token"])
    assert [r["id"] for r in out["results"]] == ["old-0", "old-1", "new"] and hs.docs == {}
    assert (out["deleted"], out["linked"], out["linked_deleted"]) == (3, 2, 2)
    done = [r for r in _ledger(home) if r["outcome"] == "ok"]
    assert sum(r["rows"] for r in done) == 3
    assert [r.get("linked_to") for r in _ledger(home) if r["outcome"] == "pending"] == ["new", "new", None]
    assert {c[2]["agent_id"] for c in hs.calls if c[1] == "/ext/fleet/linked"} == {"apollo"}


@pytest.mark.parametrize("route", ["/ext/fleet/linked", "/ext/fleet/memory-delete"])
def test_an_app_without_the_route_deletes_nothing_and_never_says_so(turn, stores, monkeypatch, route):
    p, hs, _ = turn
    real = hs.handle
    monkeypatch.setattr(hs, "handle", lambda method, path, *a: (404, {"detail": "Not Found"}) if path == route
                        else real(method, path, *a))
    out = json.dumps(_call(p, "memory_delete", memory_id="turn", delete_linked=True))
    assert "route problem" in out and '"deleted": 1' not in out and len(hs.live("turn")) == 2


def test_a_confirmed_delete_is_refused_when_the_chain_has_gone_since(turn):
    p, hs, _ = turn
    hs.retain({"document_id": "old", "content": "old text"})
    _replace(hs, "old")
    hs.links["turn"] = {"ids": ["old"]}
    token = _call(p, "memory_delete", memory_id="turn", delete_linked=True)["confirm_token"]
    hs.links.clear()
    assert "error" in _call(p, "memory_delete", memory_id="turn", delete_linked=True, confirm_token=token)
    assert len(hs.live("turn")) == 2


def test_the_preview_of_a_long_chain_names_every_memory(turn):
    p, hs, _ = turn
    old = [f"old-{i}" for i in range(30)]
    for i in old:
        hs.retain({"document_id": i, "content": i})
    hs.links["turn"] = {"ids": old}
    dry = _call(p, "memory_delete", memory_id="turn", delete_linked=True, force=True)
    assert [r["id"] for r in dry["preview"]] == [*old, "turn"] and dry["count"] == 31


def test_a_chain_past_a_cap_deletes_nothing(stores, make):
    _, hs, _ = stores
    _chain(hs, 3)
    p = make("hindsight", hindsight_curate=True, max_delete_per_hour=3)
    out = _call(p, "memory_delete", memory_id="new", delete_linked=True)
    assert "velocity" in out["error"] and "3 of them linked" in out["error"] and len(hs.docs) == 4
    p._destructive_cfg.update(max_delete_per_hour=50, max_bulk=3, max_bulk_hard_force=4)
    dry, out = _linked(p)
    assert "force=true" in dry["note"] and "soft review cap" in out["error"] and len(hs.docs) == 4
    p._destructive_cfg["max_bulk_hard_force"] = 3
    dry, _ = _linked(p, force=True)
    assert "absolute ceiling" in dry["error"] and len(hs.docs) == 4
    assert _call(p, "memory_delete", memory_id="new")["deleted"] == 1   # without the flag: that memory only
    assert len(hs.docs) == 3


@pytest.mark.parametrize("where", ["in the store", "in the queue"])
def test_a_linked_memory_that_is_live_is_left_alone_and_the_rest_of_the_chain_goes(stores, make, where):
    _, hs, home = stores
    _chain(hs, 3)
    p = make("hindsight", hindsight_curate=True)
    left = lambda: None  # noqa: E731
    if where == "in the store":
        for f in hs.facts.values():
            f["state"] = "valid" if f["document_id"] == "old-1" else f["state"]
    else:   # saved again on this machine, and not sent yet
        q = CaptureQueue(cp.default_queue_path())
        assert q.enqueue("old-1", {"text": "text of old-1"}, kind="conclude", target=p._get_client()._target)
        left = lambda: q.counts()["pending"]  # noqa: E731
    dry, out = _linked(p)
    assert [r["live"] for r in dry["preview"]] == [False, where == "in the store", False, True]
    assert [(r["id"], r["outcome"]) for r in out["results"]] == [
        ("old-0", "deleted"), ("old-1", "kept_live"), ("old-2", "deleted"), ("new", "deleted")] and "error" not in out
    assert (out["deleted"], out["linked"], out["linked_deleted"], out["linked_kept"]) == (3, 3, 2, 1)
    assert out["results"][1]["linked_to"] == "new" and list(hs.docs) == ["old-1"] and left() in (None, 1)
    assert [(r["id"], r["rows"]) for r in _ledger(home) if r["outcome"] == "kept_live"] == [("old-1", 0)]
    assert p._velocity_count("delete") == 3
    asked = {c[2]["id"]: c[2].get("linked", False) for c in hs.calls if c[1] == "/ext/fleet/memory-delete"}
    assert asked == {"old-0": True, "old-2": True, "new": False, **({"old-1": True} if where == "in the store" else {})}
    if left():   # named by the caller: it goes, and the save that waits with it
        assert _call(p, "memory_delete", memory_id="old-1")["deleted"] == 1 and left() is None or not left()


def test_a_memory_written_anew_after_the_plugins_last_look_is_not_deleted(stores, make, monkeypatch):
    """Between the token's check and the delete: only the store can see it, by the version that comes with the request."""
    _, hs, _ = stores
    _chain(hs)
    p, real = make("hindsight", hindsight_curate=True), hs.handle

    def rewritten_first(method, path, body, *a):
        if path == "/ext/fleet/memory-delete" and body["id"] == "new":
            hs.version["new"] = "written anew"
        return real(method, path, body, *a)
    monkeypatch.setattr(hs, "handle", rewritten_first)
    out = _linked(p)[1]
    assert [r["outcome"] for r in out["results"]] == ["deleted", "deleted", "fail"] and list(hs.docs) == ["new"]
    assert "changed since" in out["results"][2]["error"] and "was NOT applied" in out["error"]
    assert _call(p, "memory_delete", memory_id="new")["deleted"] == 1   # nothing was confirmed: the id is what was asked for


def test_a_token_is_good_for_what_was_shown_only(stores, make):
    """Not for another operation on the same ids, and not for a memory written anew under its id."""
    _, hs, _ = stores
    _chain(hs)
    p = make("hindsight", hindsight_curate=True)
    args = {"memory_id": "new", "delete_linked": True}
    dry = _call(p, "memory_delete", **args)
    hs.version["old-1"] = "written anew"
    assert "changed" in _call(p, "memory_delete", **args, confirm_token=dry["confirm_token"])["error"] and len(hs.docs) == 3
    hs.version.clear()
    assert _call(p, "memory_delete", **args, confirm_token=dry["confirm_token"])["deleted"] == 3


@pytest.mark.parametrize("backend", ["mem0", "hindsight"])
def test_a_filter_token_is_good_for_what_was_shown_only(stores, make, backend, monkeypatch):
    mem0, hs, _ = stores
    for i in range(4):
        hs.retain({"document_id": f"d{i}", "content": f"fact {i}"})
        mem0.seed(f"d{i}", f"fact {i}")
    p = make(backend)
    if backend == "mem0":   # the stand-in has no listing
        monkeypatch.setattr(p, "_read_scope", lambda client: list(mem0.rows.values()))
    dry = _call(p, "memory_forget", filter="fact 1")
    assert "another operation's" in _call(p, "memory_delete", filter="fact 1", confirm_token=dry["confirm_token"])["error"]
    hs.retain({"document_id": "d1", "content": "fact 1, corrected"})
    mem0.rows["d1"]["memory"] = "fact 1, corrected"
    assert "changed" in _call(p, "memory_forget", filter="fact 1", confirm_token=dry["confirm_token"])["error"]
    assert len(hs.live("d1")) == 1 and not p._ledger_path().exists()


@pytest.mark.parametrize("backend", ["mem0", "hindsight"])
def test_force_does_not_lift_the_soft_cap_without_the_switch(stores, make, backend):
    mem0, hs, _ = stores
    ids = [f"d{i}" for i in range(4)]
    for i in ids:
        hs.retain({"document_id": i, "content": "text"})
        mem0.seed(i, "text")
    p = make(backend, max_bulk=3, **({"hindsight_curate": True} if backend == "mem0" else {}))
    error = _call(p, "memory_delete", memory_ids=ids, force=True)["error"]
    assert "soft review cap" in error and "force=true" not in error and "at most 3 ids" in error   # what does help
    assert len(hs.docs) == 4 and len(mem0.rows) == 4


def test_the_ledger_says_when_force_lifted_the_soft_cap(stores, make):
    _, hs, home = stores
    _chain(hs, 5)
    p = make("hindsight", hindsight_curate=True, max_bulk=2)
    _call(p, "memory_delete", memory_ids=["old-0", "old-1"], force=True)   # within the cap: it lifted nothing
    _call(p, "memory_delete", memory_ids=["old-2", "old-3", "old-4"], force=True)
    assert [r.get("force") for r in _ledger(home) if r["outcome"] == "pending"] == [None, None, True, True, True]


def test_force_lifts_the_soft_cap_of_a_delete_by_id_as_its_refusal_says(stores, make):
    _, hs, _ = stores
    _chain(hs, 3)
    p = make("hindsight", hindsight_curate=True, max_bulk=3)
    ids = list(hs.docs)
    assert "force=true" in _call(p, "memory_delete", memory_ids=ids)["error"] and len(hs.docs) == 4
    assert _linked(p, force=True)[1]["deleted"] == 4 and hs.docs == {}


def test_a_chain_that_fails_halfway_keeps_the_memory_that_leads_to_it(stores, make, quick):
    _, hs, _ = stores
    _chain(hs)
    hs.writing = {"old-1"}
    p = make("hindsight", hindsight_curate=True)
    out = _linked(p)[1]
    assert [r["outcome"] for r in out["results"]] == ["deleted", "fail", "skipped"] and set(hs.docs) == {"old-1", "new"}
    hs.writing, hs.links["new"] = set(), {"ids": ["old-1"]}
    assert _linked(p)[1]["linked_deleted"] == 1 and hs.docs == {}


def test_links_that_were_left_alone_are_reported(stores, make):
    _, hs, _ = stores
    _chain(hs, 0)
    hs.links["new"] = {"ids": [], "ambiguous": 1, "unattributed": 1, "other_agents": 3, "untagged": 2}
    out = _call(make("hindsight", hindsight_curate=True), "memory_delete", memory_id="new", delete_linked=True)
    assert out["deleted"] == 1 and out["linked"] == 0   # nothing to show first
    assert out["note"].startswith("2 more link(s)") and "3 linked memory(ies) of another agent" in out["note"]
    assert "2 linked memory(ies) with no agent tag" in out["note"]


@pytest.mark.parametrize("backend", ["mem0", "hindsight"])
def test_a_store_without_links_says_that_it_ignored_the_flag(stores, make, backend):
    mem0, hs, _ = stores
    mem0.seed("new", "text")
    hs.retain({"document_id": "new", "content": "text"})
    out = _call(make(backend), "memory_delete", memory_id="new", delete_linked=True)
    assert out["deleted"] == 1 and "not available" in out["note"]
    assert "note" not in _call(make(backend), "memory_delete", memory_id="new")


def test_the_hosted_client_is_not_said_to_ignore_the_flag(stores, make, monkeypatch):
    """Its SDK passes delete_linked on, and that server deletes the chain."""
    calls = []

    class Hosted:
        def get(self, mid):
            return {"id": mid, "memory": "text"}

        def delete(self, mid, delete_linked=False):
            calls.append((mid, delete_linked))
    p = make("mem0")
    monkeypatch.setattr(p, "_get_client", Hosted)
    assert "note" not in _call(p, "memory_delete", memory_id="new", delete_linked=True) and calls == [("new", True)]


# ---------------------------------------------------------------- by filter, applied by the store (hindsight_curate)
@pytest.fixture
def big(stores, make, monkeypatch):
    """1,500 one-fact documents and one turn, with a provider that may read 1,000 rows at most."""
    _, hs, _ = stores
    for i in range(1500):
        hs.retain({"document_id": f"d{i}", "content": f"fact {i}"})
    hs.retain({"document_id": "turn", "content": "the old Door Code\nthe UPS is a PR3000"})
    monkeypatch.setattr(Mem0MemoryProvider, "_DESTRUCTIVE_LIST_LIMIT", 1000)
    hs.calls.clear()
    return make("hindsight", hindsight_curate=True), hs


@pytest.mark.parametrize("tool", ["memory_forget", "memory_delete"])
def test_by_filter_takes_the_matching_fact_whatever_the_size_of_the_store(big, stores, tool):
    p, hs = big
    dry = _call(p, tool, filter="door code")
    assert (dry["dry_run"], dry["count"], dry["total_in_scope"]) == (True, 1, 1502)
    assert dry["preview"] == [{"id": next(f"fact:{k}" for k, f in hs.facts.items() if "Door" in f["text"])}]
    assert [c[1] for c in hs.calls] == ["/ext/fleet/select"]   # nothing else is read
    out = _call(p, tool, filter="door code", confirm_token=dry["confirm_token"])
    assert out["results"][0]["outcome"] in ("forgotten", "deleted") and hs.live("turn") == ["the UPS is a PR3000"]
    assert "token" in _call(p, tool, filter="door code", confirm_token=dry["confirm_token"])["error"]
    assert [(r["outcome"], r["document_id"]) for r in _ledger(stores[2]) if r["outcome"] == "pending"] == [("pending", "turn")]


def test_the_floor_the_caps_and_the_token_hold_for_a_filter_the_store_applies(big):
    p, hs = big
    assert "mass" in _call(p, "memory_delete", filter="fact")["error"]
    p._destructive_cfg["absolute_mass_floor"] = 1200
    p._destructive_cfg["max_bulk_forget_force"] = 5
    assert "exceeds the absolute ceiling" in _call(p, "memory_delete", filter="fact 14")["note"]
    dry = _call(p, "memory_forget", filter="fact 14")
    assert "exceeds the ceiling" in _call(p, "memory_forget", filter="fact 14", force=True,
                                          confirm_token=dry["confirm_token"])["error"]
    dry = _call(p, "memory_delete", filter="fact 1499")
    hs.retain({"document_id": "late", "content": "fact 1499 again"})
    assert "TOCTOU" in _call(p, "memory_delete", filter="fact 1499", confirm_token=dry["confirm_token"])["error"]
    assert _call(p, "memory_delete", filter="no such text")["count"] == 0
    assert len(hs.docs) == 1502


@pytest.mark.parametrize("tool", ["memory_forget", "memory_delete"])
def test_a_token_by_filter_is_good_for_the_facts_as_they_were_shown(big, tool):
    p, hs = big
    dry = _call(p, tool, filter="door code")
    fact = dry["preview"][0]["id"]
    hs.version[fact] = "written anew"
    assert "changed since" in _call(p, tool, filter="door code", confirm_token=dry["confirm_token"])["error"]
    assert len(hs.live("turn")) == 2
    hs.version.clear()
    assert _call(p, tool, filter="door code", confirm_token=dry["confirm_token"])["results"][0]["outcome"] in ("forgotten", "deleted")


def test_a_fact_that_changes_after_the_last_look_is_not_deleted_by_filter(big, monkeypatch):
    p, hs = big
    dry, real = _call(p, "memory_delete", filter="door code"), hs.handle

    def restored_first(method, path, body, *a):
        if path == "/ext/fleet/memory-delete":
            hs.version[body["id"]] = "restored since"
        return real(method, path, body, *a)
    monkeypatch.setattr(hs, "handle", restored_first)
    out = _call(p, "memory_delete", filter="door code", confirm_token=dry["confirm_token"])
    assert out["deleted"] == 0 and "changed since" in out["results"][0]["error"] and len(hs.live("turn")) == 2


@pytest.mark.parametrize("tool", ["memory_forget", "memory_delete"])
def test_the_ledger_says_when_force_lifted_the_soft_cap_by_filter(big, stores, tool):
    p, _ = big
    p._destructive_cfg.update(max_bulk=1, max_bulk_forget=1)
    for text, forced in (("door code", None), ("fact 149", True)):   # one match, then "fact 149" and 1490 to 1499
        token = _call(p, tool, filter=text)["confirm_token"]
        _call(p, tool, filter=text, confirm_token=token, force=True)
        assert {r.get("force") for r in _ledger(stores[2]) if r["outcome"] == "pending"} == {None, forced}


@pytest.mark.parametrize("tool", ["memory_forget", "memory_delete"])
def test_a_filter_that_names_everything_stays_here_and_the_store_decides_the_length(big, tool):
    p, hs = big
    for everything in ("", "  ", "\n", "*", " ALL ", "everything"):
        assert "mass" in _call(p, tool, filter=everything)["error"]
    assert not hs.calls
    for text in ("f", " fa ", "x" * 501, "fa\0ct"):
        assert "3 to 500 characters" in _call(p, tool, filter=text)["error"]
        assert hs.calls[-1][2]["text"] == text.strip()


def test_a_filter_on_superseded_facts_forgets_nothing_and_costs_nothing(big):
    p, hs = big
    fact = next(f for f in hs.facts.values() if "Door" in f["text"])
    fact.update(state="invalidated", invalidation_reason="superseded_by:x")
    dry = _call(p, "memory_forget", filter="door code")
    out = _call(p, "memory_forget", filter="door code", confirm_token=dry["confirm_token"])
    assert (out["forgotten"], out["results"][0]["outcome"]) == (0, "nothing_changed") and p._velocity_count("forget") == 0


def test_a_match_the_store_does_not_name_in_full_is_refused(big, monkeypatch):
    p, _ = big
    p._destructive_cfg["absolute_mass_floor"] = 5000
    monkeypatch.setattr(hindsight_backend, "_SELECT_MAX", 100)
    assert "narrower" in _call(p, "memory_forget", filter="fact 1")["error"]


# ---------------------------------------------------------------- a delete while the memory is written (hindsight_curate)
@pytest.fixture
def quick(monkeypatch):
    monkeypatch.setattr(hindsight_backend, "_DELETE_POLL_S", 0.02)
    monkeypatch.setattr(hindsight_backend, "_DELETE_WAIT_S", 0.3)


def test_a_delete_waits_for_the_stores_worker(stores, make, monkeypatch):
    _, hs, _ = stores
    monkeypatch.setattr(hindsight_backend, "_DELETE_POLL_S", 0.02)
    hs.retain({"document_id": "d", "content": "the NAS is at .10"})
    hs.writing = {"d"}
    threading.Timer(0.3, hs.writing.clear).start()
    assert _call(make("hindsight", hindsight_curate=True), "memory_delete", memory_id="d")["deleted"] == 1
    assert hs.docs == {} and len([c for c in hs.calls if c[1] == "/ext/fleet/memory-delete"]) > 1


def test_a_delete_that_waited_in_vain_changed_nothing_and_says_so(stores, make, quick):
    _, hs, home = stores
    p = make("hindsight", hindsight_curate=True)
    hs.stop()
    _call(p, "memory_conclude", conclusion="the NAS is at .10")   # queued here ...
    hs.start()
    _call(p, "memory_conclude", conclusion="the NAS is at .10")   # ... and landed by a second call
    (doc,) = hs.docs
    hs.writing = {doc}
    out = _call(p, "memory_delete", memory_ids=[doc, "other"])
    assert out["results"] == [{"id": doc, "outcome": "fail", "error": "not applied, retry: this memory is still being written"},
                              {"id": "other", "outcome": "skipped"}]
    assert "was NOT applied" in out["error"] and "may NOT" not in out["error"]
    assert hs.live(doc) and p._get_capture_pipeline()._queue.counts()["pending"] == 1   # the queued write is back
    assert [r["outcome"] for r in _ledger(home)] == ["pending", "fail"]
    hs.writing = set()
    assert _call(p, "memory_delete", memory_id=doc)["deleted"] == 1
    _drain(p._get_capture_pipeline())
    assert hs.docs == {}


def test_a_fact_whose_document_is_written_anew_during_the_wait_is_not_reported_deleted(stores, make, monkeypatch):
    _, hs, _ = stores
    monkeypatch.setattr(hindsight_backend, "_DELETE_POLL_S", 0.02)
    hs.retain({"document_id": "d", "content": "the NAS is at .10"})
    fact = f"fact:{next(iter(hs.facts))}"
    hs.writing = {"d"}

    def finish():
        hs.retain({"document_id": "d", "content": "the NAS is at .10\nit has ten disks"})
        hs.writing.clear()
    threading.Timer(0.2, finish).start()
    out = _call(make("hindsight", hindsight_curate=True), "memory_delete", memory_id=fact)
    assert out["deleted"] == 0 and out["results"][0]["outcome"] == "not_found" and len(hs.live("d")) == 2


def test_a_stopped_call_deletes_nothing_more(stores, make, monkeypatch):
    from tools.context import set_interrupt
    _, hs, _ = stores
    monkeypatch.setattr(hindsight_backend, "_DELETE_POLL_S", 0.02)
    for doc in ("d", "e"):
        hs.retain({"document_id": doc, "content": f"text of {doc}"})
    hs.writing = {"d"}
    p, me = make("hindsight", hindsight_curate=True), threading.get_ident()
    # the write ends a while after the stop: a request that was already on its way then still meets it
    threading.Timer(0.2, lambda: (set_interrupt(True, me), time.sleep(0.3), hs.writing.clear())).start()
    try:
        out = _call(p, "memory_delete", memory_ids=["d", "e"])
    finally:
        set_interrupt(False)
    time.sleep(0.5)
    assert [r["outcome"] for r in out["results"]] == ["fail", "skipped"] and "stopped" in out["results"][0]["error"]
    assert "was NOT applied" in out["error"] and set(hs.docs) == {"d", "e"}


def test_the_wait_and_the_time_of_one_call_are_shared_by_its_ids(stores, make, quick, monkeypatch):
    _, hs, _ = stores
    docs = [f"d{i}" for i in range(4)]
    for doc in docs:
        hs.retain({"document_id": doc, "content": f"text of {doc}"})
    hs.writing = set(docs)

    asked, real = threading.Event(), hs.handle

    def handle(method, path, *a):
        if path == "/ext/fleet/memory-delete":
            asked.set()
        return real(method, path, *a)
    monkeypatch.setattr(hs, "handle", handle)

    def one_after_another():   # each is free 0.2 s after the one before it: past 0.3 s in all, within it for each
        asked.wait(30)         # from the first delete on: a slow start of the provider is not part of the wait
        while hs.writing:
            time.sleep(0.2 if len(hs.writing) < 4 else 0.05)
            hs.writing.discard(min(hs.writing))
    freed = threading.Thread(target=one_after_another)
    freed.start()
    p = make("hindsight", hindsight_curate=True)
    out = _call(p, "memory_delete", memory_ids=docs)
    freed.join()
    assert [r["outcome"] for r in out["results"]][0] == "deleted" and out["deleted"] < 4 and "retry" in str(out["results"])
    monkeypatch.setattr(hindsight_backend, "_DELETE_CALL_S", -1)
    assert "out of time" in _call(p, "memory_delete", memory_id="d3")["results"][0]["error"] and "d3" in hs.docs


@pytest.mark.parametrize("answer, back", [
    ((503, {"detail": "not applied: DeadlockDetectedError"}), 1), ((503, {}), 0), ((504, {"detail": "not known"}), 0),
    ((404, {"detail": "Memory unit 'x' not found"}), 1), ("down", 1), ((401, {}), 1), ((403, {}), 1), ((404, {}), 1),
    ((422, {}), 1), ((429, {}), 1), ((409, {"detail": "not applied: another version", "reason": "changed"}), 1)])
def test_a_queued_write_is_back_when_the_store_says_that_nothing_was_deleted(stores, make, monkeypatch, answer, back):
    _, hs, _ = stores
    p = make("hindsight", hindsight_curate=True)
    hs.stop()
    _call(p, "memory_conclude", conclusion="the NAS is at .10")
    hs.start()
    _call(p, "memory_conclude", conclusion="the NAS is at .10")
    fact, real = f"fact:{next(iter(hs.facts))}", hs.handle
    request = hindsight_backend.HindsightClient._request

    def refused(self, method, path, **kw):
        if path == "/ext/fleet/memory-delete" and answer == "down":
            hs.stop()
        return request(self, method, path, **kw)
    monkeypatch.setattr(hindsight_backend.HindsightClient, "_request", refused)
    monkeypatch.setattr(hs, "handle", lambda method, path, *a: answer if path == "/ext/fleet/memory-delete"
                        else real(method, path, *a))
    out = _call(p, "memory_delete", memory_id=fact)
    assert out["deleted"] == 0 and p._get_capture_pipeline()._queue.counts().get("pending", 0) == back
    said = {True} if not back else {None}   # not known: it stays out, and that is not silent
    assert {out["results"][0].get("queued_save_dropped"), _ledger(stores[2])[-1].get("queued_save_dropped")} == said


def test_a_read_only_client_takes_no_queued_write_out(stores, make):
    _, hs, _ = stores
    hs.retain({"document_id": "d", "content": "text"})
    make("hindsight")._get_capture_pipeline().enqueue_conclude("d", {"text": "text"})   # another profile's
    with pytest.raises(PermissionError):
        make("hindsight", hindsight_curate=True, read_only=True)._get_client().delete("d")
    assert CaptureQueue(cp.default_queue_path()).counts()["pending"] == 1 and hs.docs


def test_a_delete_waits_for_the_turn_this_machine_is_sending(stores, make, quick):
    _, hs, _ = stores
    p = make("hindsight", hindsight_curate=True)
    p.sync_turn("my DNS is AdGuard", "noted", session_id="s")
    queue = p._get_capture_pipeline()._queue
    turn = queue._connect().execute("SELECT idem_key FROM capture_queue").fetchone()[0]
    hs.retain({"document_id": turn, "content": "my DNS is AdGuard\nnoted"})
    fact = f"fact:{next(iter(hs.facts))}"
    assert "not applied" in _call(p, "memory_delete", memory_id=fact)["results"][0]["error"]   # its secret scrub is unfinished
    assert queue.lease_one()["idem_key"] == turn
    assert "not applied" in _call(p, "memory_delete", memory_id=turn)["results"][0]["error"] and turn in hs.docs
    done = threading.Timer(0.1, queue.mark_done, [turn])
    done.start()
    assert _call(p, "memory_delete", memory_id=turn)["deleted"] == 1 and hs.docs == {}
    done.join()


def test_a_delete_without_an_answer_does_not_leave_a_write_that_revives_it(stores, make, monkeypatch):
    _, hs, _ = stores
    p = make("hindsight", hindsight_curate=True)
    hs.stop()
    _call(p, "memory_conclude", conclusion="the NAS is at .10")
    hs.start()
    _call(p, "memory_conclude", conclusion="the NAS is at .10")
    (doc,), real = hs.docs, hs.handle

    def applied_then_502(method, path, *a):
        answer = real(method, path, *a)
        return (502, {}) if path == "/ext/fleet/memory-delete" else answer
    monkeypatch.setattr(hs, "handle", applied_then_502)
    assert "may NOT have been applied" in _call(p, "memory_delete", memory_id=doc)["error"]
    monkeypatch.setattr(hs, "handle", real)
    _drain(p._get_capture_pipeline())
    assert hs.docs == {}


# ---------------------------------------------------------------- default and config
@pytest.mark.parametrize("backend", [None, "mem0", "dual"])
def test_default_backend_never_contacts_hindsight(stores, make, backend):
    mem0, hs, _ = stores
    p = make(backend)
    p.sync_turn("my DNS is AdGuard", "noted", session_id="s")
    _drain(p._capture_pipeline)
    assert _call(p, "memory_conclude", conclusion="the NAS is at .10") == {"result": "Fact stored."}
    mid = _call(p, "memory_search", query="where is the NAS")["results"][0]["id"]
    _call(p, "memory_forget", memory_id=mid)
    _call(p, "memory_delete", memory_id=mid)
    p.queue_prefetch("where is the NAS")
    p.prefetch("where is the NAS")
    p.shutdown()
    assert mem0.calls and hs.calls == []


@pytest.mark.parametrize("cfg, key", [
    ({"backend": "hindsigth", "hindsight_host": "http://h"}, "backend"),
    ({"backend": "dual", "hindsight_host": "http://h"}, "backend"),
    ({"recall_backend": "both", "hindsight_host": "http://h"}, "recall_backend"),
    ({"backend": "hindsight"}, "hindsight_host"),
    ({"backend": "hindsight", "hindsight_host": "nas:8888"}, "hindsight_host"),
    ({"recall_backend": "hindsight"}, "hindsight_host"),
    ({"backend": "hindsight", "recall_backend": "mem0", "hindsight_host": "http://h"}, "recall_backend"),
])
def test_unusable_backend_stays_on_mem0_and_names_the_problem(cfg, key):
    backend, recall, why = _resolve_backend(cfg)
    assert (backend, recall) == ("mem0", "mem0") and key in why
    assert ("error", key) in {(level, k) for level, k, _ in config_schema.validate(cfg)}


# ---------------------------------------------------------------- search on Hindsight, the rest on mem0
def _import(mem0, hs, mid, text):
    """A mem0 row and its Hindsight document, as the migration tool writes it."""
    mem0.seed(mid, text)
    hs.retain({"document_id": mid, "content": text, "metadata": {"mem_id": mid}, "tags": ["import:mem0"]})


def _auto_recall(p, query):
    p.queue_prefetch(query)
    p._prefetch_future.result(timeout=10)
    return p.prefetch(query)


def test_recall_backend_moves_search_and_nothing_else(stores, make):
    mem0, hs, _ = stores
    _import(mem0, hs, "row-1", "the NAS is at .10")
    p = make(recall="hindsight")
    assert _call(p, "memory_search", query="where is the NAS")["results"][0]["id"] == "row-1"
    assert "the NAS is at .10" in _auto_recall(p, "where is the NAS")
    assert mem0.calls == [] and {c[1] for c in hs.calls} == {"/ext/fleet/recall"}
    reads = len(hs.calls)
    assert _call(p, "memory_conclude", conclusion="the UPS is a PR3000") == {"result": "Fact stored."}
    assert p.remember("the printer is an X2D")["verdict"] == "stored"
    p.sync_turn("my DNS is AdGuard", "noted", session_id="s")
    _drain(p._capture_pipeline)
    _call(p, "memory_profile")
    assert _call(p, "memory_forget", memory_id="row-1")["forgotten"] == 1  # the id the search returned
    assert mem0.rows["row-1"]["metadata"]["forgotten"] is True and len(mem0.rows) == 5
    assert _call(p, "memory_delete", memory_id="row-1")["deleted"] == 1 and "row-1" not in mem0.rows
    assert len(hs.calls) == reads


@pytest.mark.parametrize("tool", ["memory_forget", "memory_delete"])
def test_a_result_without_a_mem0_id_is_refused(stores, make, tool):
    mem0, hs, _ = stores
    mem0.seed("row-1", "the UPS is a PR3000")
    hs.retain({"document_id": "note", "content": "the NAS is at .10"})
    p = make(recall="hindsight")
    found = _call(p, "memory_search", query="where is the NAS")["results"][0]["id"]
    assert "has no mem0 id" in _call(p, tool, memory_ids=["row-1", found])["error"]
    assert mem0.calls == [] and hs.live("note")


def test_a_failed_hindsight_search_reads_mem0(stores, make, caplog):
    mem0, hs, _ = stores
    mem0.seed("row-1", "the NAS is at .10")
    p = make(recall="hindsight")
    hs.fail_status = 503
    assert "the NAS is at .10" in _auto_recall(p, "where is the NAS")
    assert len([r for r in caplog.records if "this one reads mem0" in r.getMessage()]) == 1
    for _ in range(6):
        assert _call(p, "memory_search", query="where is the NAS")["results"][0]["id"] == "row-1"
    assert len(hs.calls) == 5  # then it is left alone for the cooldown
    assert _call(p, "memory_conclude", conclusion="the UPS is a PR3000") == {"result": "Fact stored."}
    assert not p._is_breaker_open() and not p._recall_side()._is_breaker_open()


def test_a_hung_hindsight_leaves_a_waiting_turn_time_for_mem0(stores, make, monkeypatch):
    mem0, hs, _ = stores
    mem0.seed("row-1", "the NAS is at .10")
    p = make(recall="hindsight", prefetch_on_current_turn=True, prefetch_wait_s=3)
    release = threading.Event()
    monkeypatch.setattr(hs, "handle", lambda *a: (release.wait(20), (200, {"results": []}))[1])
    try:
        handle = p.on_turn_start(1, "where is the NAS", session_id="s")
        assert "the NAS is at .10" in p.prefetch("where is the NAS", session_id="s", turn_handle=handle)
    finally:
        release.set()


@pytest.mark.parametrize("current_turn", [False, True])
def test_a_mem0_outage_does_not_pause_the_search(stores, make, current_turn):
    mem0, hs, _ = stores
    _import(mem0, hs, "row-1", "the NAS is at .10")
    p = make(recall="hindsight", prefetch_on_current_turn=current_turn)
    mem0.stop()
    for i in range(6):
        assert _call(p, "memory_conclude", conclusion=f"fact {i}")["queued"] is True
    assert p._is_breaker_open()
    assert _call(p, "memory_search", query="where is the NAS")["count"] == 1
    if current_turn:
        handle = p.on_turn_start(1, "where is the NAS", session_id="s")
        text = p.prefetch("where is the NAS", session_id="s", turn_handle=handle)
    else:
        text = _auto_recall(p, "where is the NAS")
    assert "the NAS is at .10" in text
    assert p._is_breaker_open()  # a good search says nothing about mem0


def test_both_stores_down_is_said_to_be_down(stores, make):
    mem0, hs, _ = stores
    p = make(recall="hindsight")
    mem0.stop()
    hs.stop()
    for _ in range(6):
        out = _call(p, "memory_search", query="where is the NAS")
        assert "DOWN" in out["error"]
    assert f"DOWN ({hs.url}:" in out["error"] and "not retried for" in out["error"]   # a search asks Hindsight


def test_kill_switch_back_to_mem0_needs_no_migration(stores, make):
    mem0, hs, _ = stores
    p = make(recall="hindsight")
    _call(p, "memory_conclude", conclusion="the NAS is at .10")
    p.shutdown()
    q = make()
    assert _call(q, "memory_search", query="where is the NAS")["count"] == 1
    assert hs.calls == []


# ---------------------------------------------------------------- hindsight: queued writes, secrets
def test_a_mem0_worker_never_lands_a_hindsight_row(stores, make):
    mem0, hs, _ = stores
    p = make("hindsight")
    hs.stop()
    _call(p, "memory_conclude", conclusion="the NAS is at .10")
    p.sync_turn("my DNS is AdGuard", "noted", session_id="s")
    q = make("mem0")
    _drain(q._get_capture_pipeline())
    assert mem0.calls == [] and q._capture_pipeline._queue.counts()["pending"] == 2


def test_a_row_imported_under_its_mem0_id_is_curated_by_that_id(stores, make):
    _, hs, _ = stores
    hs.retain({"document_id": "row-1", "content": "the NAS is at .10"})
    p = make("hindsight")
    assert _call(p, "memory_forget", memory_id="row-1")["forgotten"] == 1 and hs.live("row-1") == []
    assert _call(p, "memory_delete", memory_id="row-1")["deleted"] == 1 and hs.docs == {}


@pytest.mark.parametrize("tool", ["memory_forget", "memory_delete"])
def test_a_queued_save_never_revives_a_memory(stores, make, tool):
    _, hs, _ = stores
    p = make("hindsight")
    hs.stop()
    assert _call(p, "memory_conclude", conclusion="the NAS is at .10")["queued"] is True
    hs.start()
    assert _call(p, "memory_conclude", conclusion="the NAS is at .10") == {"result": "Fact stored."}
    (doc,) = hs.docs
    out = _call(p, tool, memory_id=doc)
    assert out["results"][0]["outcome"] in ("forgotten", "deleted")
    _drain(p._get_capture_pipeline())
    assert hs.live(doc) == []


def test_forget_and_delete_refuse_while_the_write_is_being_sent(stores, make):
    _, hs, _ = stores
    p = make("hindsight")
    p.sync_turn("my DNS is AdGuard", "noted", session_id="s")
    queue = p._get_capture_pipeline()._queue
    turn = queue._connect().execute("SELECT idem_key FROM capture_queue").fetchone()[0]
    hs.retain({"document_id": turn, "content": "my DNS is AdGuard"})
    # Queued = its secret scrub is unfinished: a forget may not drop that.
    assert _call(p, "memory_forget", memory_id=turn)["results"][0]["outcome"] == "fail"
    assert queue.lease_one()["idem_key"] == turn
    assert _call(p, "memory_delete", memory_id=turn)["results"][0]["outcome"] == "fail" and turn in hs.docs
    queue.mark_scrub_retry(turn, backoff_s=60)
    assert _call(p, "memory_delete", memory_id=turn)["deleted"] == 1
    assert queue.counts()["pending"] == 0


def test_a_secret_in_an_extracted_fact_erases_the_document(stores, make):
    _, hs, _ = stores
    p = make("hindsight")
    hs.no_route = "DELETE"  # an unknown route is not "already deleted"
    p.sync_turn(f"the token is {SECRET}", "noted", session_id="s")
    _drain(p._get_capture_pipeline())
    assert p._get_capture_pipeline()._queue.counts()["pending"] == 1 and hs.docs
    hs.no_route = None
    _drain(p._get_capture_pipeline())
    assert hs.docs == {} and hs.facts == {} and p._get_capture_pipeline()._queue.counts()["done"] == 1


def test_a_forget_that_fails_says_so(stores, make):
    _, hs, _ = stores
    hs.retain({"document_id": "d", "content": "the NAS is at .10"})
    p = make("hindsight")
    hs.no_route = "PATCH"
    assert _call(p, "memory_forget", memory_id="d")["results"][0]["outcome"] == "fail"


def test_writes_queued_in_an_outage_keep_their_date(stores, make, monkeypatch):
    _, hs, _ = stores
    p = make("hindsight")
    hs.stop()
    with monkeypatch.context() as m:
        m.setattr("plugins.memory.mem0._iso_utc", lambda ts, real=_iso_utc: real(ts - 11 * 86400))
        _call(p, "memory_conclude", conclusion="the NAS is at .10")
    p.sync_turn("my DNS is AdGuard", "noted", session_id="s", turn_user_at=1_797_000_000.0)
    hs.start()
    p._consecutive_failures = 0
    _drain(p._get_capture_pipeline())
    dates = {d["content"][:4]: d["timestamp"][:10] for d in hs.docs.values()}
    assert dates == {"the ": _iso_utc(time.time() - 11 * 86400)[:10], "user": "2026-12-11"}


def test_mem0_maintenance_window_does_not_stop_hindsight_saves(stores, make, monkeypatch):
    mem0, hs, home = stores
    monkeypatch.setattr(window, "state_dir", lambda: home / "state")
    window.write_flag(window.window_flag_path(), minutes=5, reason="t")
    assert "journaled" in _call(make(), "memory_conclude", conclusion="the UPS is a PR3000")["result"]
    assert _call(make("hindsight"), "memory_conclude", conclusion="the NAS is at .10") == {"result": "Fact stored."}
    assert len(hs.docs) == 1 and not mem0.rows


# ---------------------------------------------------------------- memory_remember: a correction and what it replaces
OLD, NEW = "the NAS is at .10", "the NAS is at .20"
WHOLE, MARKED = "whole:old", f'{NEW} (Corrects: "{OLD}")'


def _save(hs, doc, *facts, agent="apollo", text=None, **metadata):
    hs.retain({"document_id": doc, "content": "\n".join(facts), "tags": [f"agent_id:{agent}"], "metadata": metadata})
    if text:
        hs.docs[doc]["content"] = text


def _reasons(hs):
    return {f["invalidation_reason"] for f in hs.facts.values() if f["state"] == "invalidated"}


@pytest.mark.parametrize("cfg", [{}, {"supersedes_retires": False}])
def test_by_default_a_correction_leaves_the_old_fact_live(stores, make, cfg):
    _, hs, _ = stores
    _save(hs, "old", OLD)
    out = make("hindsight", **cfg).remember(NEW, supersedes=OLD)
    assert (out["result"], out["verdict"]) == ("Fact stored.", "stored_supersedes")
    assert not {"retired", "not_retired"} & set(out) and hs.live("old") == [OLD]
    (retain,) = [c for c in hs.calls if c[0] == "POST" and c[1].endswith("/memories")]
    assert retain[2]["async"] is True and retain[2]["items"][0]["content"] == f'{NEW} (Supersedes: "{OLD}")'


def test_a_correction_forgets_the_fact_it_names_and_restore_brings_it_back(stores, make):
    _, hs, home = stores
    _save(hs, "old", OLD)
    _save(hs, "other", "the UPS is a PR3000")
    p = make("hindsight", supersedes_retires=True)
    out = p.remember(NEW, supersedes=WHOLE)
    assert out["verdict"] == "stored_supersedes" and out["retired"] == {"id": "old", "facts": 1}
    (new,) = set(hs.docs) - {"old", "other"}
    assert hs.live("old") == [] and hs.live(new) == [MARKED] and hs.live("other")
    assert _reasons(hs) == {f"[FORGOTTEN] superseded_by:{new}"}
    assert hs.docs[new]["metadata"]["supersedes"] == OLD
    order = [c[0] for c in hs.calls if c[0] == "PATCH" or c[1].endswith("/memories")]
    assert order == ["POST", "PATCH"]  # never a moment without either
    ledger = (home / "mem0-destructive-ledger.jsonl").read_text()
    assert '"mode": "supersedes"' in ledger and OLD not in ledger and p._velocity_count("forget") == 1
    assert _call(p, "memory_forget", memory_id="old", restore=True)["result"] == "restored"
    assert hs.live("old") == [OLD] and hs.live(new) == [MARKED]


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


def test_a_statement_of_several_facts_cannot_be_named_whole(stores, make):
    _, hs, _ = stores
    _save(hs, "old", OLD, "it runs TrueNAS", text="what was typed")
    out = make("hindsight", supersedes_retires=True).remember(NEW, supersedes=WHOLE)
    assert len(out["live_facts"]) == 2 and len(hs.live("old")) == 2


@pytest.mark.parametrize("switch", [True, False])
def test_a_correction_is_shown_before_the_memory_it_corrects(stores, make, switch):
    _, hs, _ = stores
    _save(hs, "first", "the UPS is a PR3000")
    _save(hs, "old", OLD)
    _save(hs, "between", "my DNS is AdGuard")
    p = make("hindsight", supersedes_retires=True)
    p.remember(NEW, supersedes=OLD)
    shown = [r["memory"] for r in _call(make("hindsight", supersedes_retires=switch), "memory_search", query="NAS")["results"]]
    rest = ["the UPS is a PR3000", OLD, "my DNS is AdGuard"]
    assert shown == (rest[:1] + [MARKED] + rest[1:] if switch else [*rest, MARKED])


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


@pytest.mark.parametrize("named", [OLD, OLD.replace(" ", "\n "), f"{OLD} | When: today"])
def test_one_fact_of_a_document_goes_and_its_others_stay(stores, make, named):
    _, hs, _ = stores
    _save(hs, "turn", f"{OLD} | When: today | Involving: Ace", "my DNS is AdGuard", capture_idem="turn")
    p = make("hindsight", supersedes_retires=True)
    assert p.remember(NEW, supersedes=named)["retired"] == {"id": "turn", "facts": 1}
    assert hs.live("turn") == ["my DNS is AdGuard"]
    assert _call(p, "memory_forget", memory_id="turn", restore=True)["facts"] == 1
    assert len(hs.live("turn")) == 2


@pytest.mark.parametrize("turn", [{}, {"capture_idem": "old"}])
@pytest.mark.parametrize("named", [f"it runs TrueNAS {OLD}", "what was typed", OLD])
def test_a_statement_of_several_facts_loses_only_the_one_that_is_then_named(stores, make, named, turn):
    """Named by its facts as a search joins them (in any order), or by the text that was saved, which may also be word for word
    one of its facts. What the correction did not mention stays; the facts are listed, and an id from there names one."""
    _, hs, home = stores
    _save(hs, "old", OLD, "it runs TrueNAS", text=OLD if named == OLD else "what was typed", **turn)
    p, ids = make("hindsight", supersedes_retires=True), {f["text"]: f"fact:{k}" for k, f in hs.facts.items()}
    out = p.remember(NEW, supersedes=named)
    assert hs.live("old") == [OLD, "it runs TrueNAS"] and "retired" not in out and p._velocity_count("forget") == 0
    assert out["live_facts"] == [{"id": ids[t], "memory": t} for t in (OLD, "it runs TrueNAS")]
    assert "several facts" in out["not_retired"] and out["not_retired"] in out["result"] and "TrueNAS" not in out["not_retired"]
    (new,) = set(hs.docs) - {"old"}
    assert hs.live(new) == [NEW]   # without the quote: that would say that the whole statement is replaced
    assert p.remember(NEW, supersedes=ids[OLD])["retired"] == {"id": "old", "facts": 1}
    assert hs.live("old") == ["it runs TrueNAS"] and set(hs.docs) == {"old", new} and hs.docs[new]["metadata"]["supersedes"] == OLD


def test_the_rest_of_a_corrected_statement_stays_when_all_of_it_is_named_again(stores, make):
    _, hs, _ = stores
    _save(hs, "old", OLD, "it runs TrueNAS", text="what was typed")
    p = make("hindsight", supersedes_retires=True)
    assert p.remember(NEW, supersedes=OLD)["retired"]["facts"] == 1
    out = p.remember("the NAS is at .30", supersedes="what was typed")
    assert hs.live("old") == ["it runs TrueNAS"] == [f["memory"] for f in out["live_facts"]]
    assert p.remember("it runs Unraid", supersedes="it runs TrueNAS")["retired"]["facts"] == 1 and hs.live("old") == []


@pytest.mark.parametrize("which", ["hidden", "another agent's", "unknown", "malformed"])
def test_an_id_that_names_no_live_fact_of_this_agent_retires_nothing(stores, make, which):
    _, hs, _ = stores
    _save(hs, "old", OLD, agent="aegis" if which == "another agent's" else "apollo")
    fact, = hs.facts
    if which == "hidden":
        hs.facts[fact].update(state="invalidated", invalidation_reason="superseded_by:x")
    before = dict(hs.facts[fact])
    named = {"unknown": f"fact:{uuid.uuid4()}", "malformed": "fact:x"}.get(which, f"fact:{fact}")
    out = make("hindsight", supersedes_retires=True).remember(NEW, supersedes=named)
    assert "no live stored fact" in out["not_retired"] and hs.facts[fact] == before


@pytest.mark.parametrize("seed, named, why", [
    ([("a", OLD), ("b", OLD)], OLD, "2 stored memories"),
    ([("a", OLD), ("b", f"{OLD} | When: today")], OLD, "2 stored memories"),
    ([("a", OLD)], "the NAS is at .1", "no live stored fact"),
    ([("a", OLD)], "the NAS is at .1_", "no live stored fact"),
    ([("a", "the NAS is at .10 since May")], OLD, "no live stored fact"),
    ([(f"d{i}", f"{OLD} rack {i}") for i in range(51)], OLD, "too common"),
])
def test_a_text_that_does_not_name_one_fact_changes_nothing(stores, make, seed, named, why):
    _, hs, _ = stores
    for doc, text in seed:
        _save(hs, doc, text)
    out = make("hindsight", supersedes_retires=True).remember(NEW, supersedes=named)
    assert why in out["not_retired"] and why in out["result"] and "retired" not in out
    assert out["verdict"] == "stored_supersedes" and len(hs.docs) == len(seed) + 1
    assert _reasons(hs) == set() and all(hs.live(d) for d, _ in seed)


def test_another_agents_or_a_whole_turns_facts_are_not_retired(stores, make):
    _, hs, _ = stores
    _save(hs, "aegis", OLD, agent="aegis")
    _save(hs, "turn", "a my DNS is AdGuard", "b the UPS is a PR3000", capture_idem="turn")
    p = make("hindsight", supersedes_retires=True)
    assert "no live stored fact" in p.remember(NEW, supersedes=OLD)["not_retired"]
    out = p.remember("the DNS moved", supersedes="a my DNS is AdGuard b the UPS is a PR3000")
    assert len(out["live_facts"]) == 2 and _reasons(hs) == set()


@pytest.mark.parametrize("text", ["the share is C:\\data\\nas_1", "100% of backups go to nas_1"])
def test_the_names_own_wildcards_are_plain_characters(stores, make, text):
    _, hs, _ = stores
    _save(hs, "old", text)
    assert make("hindsight", supersedes_retires=True).remember(NEW, supersedes=text)["old_save"]["id"] == WHOLE


def test_a_correction_that_cannot_hide_the_old_fact_says_so(stores, make):
    _, hs, _ = stores
    _save(hs, "old", OLD)
    p = make("hindsight", supersedes_retires=True)
    hs.no_route = "PATCH"
    out = p.remember(NEW, supersedes=WHOLE)
    assert "hiding it failed" in out["not_retired"] and "error" not in out
    assert hs.live("old") == [OLD] and len(hs.docs) == 2


def test_a_half_done_retirement_is_taken_back(stores, make, monkeypatch):
    """A correction names one fact; ``retire`` itself takes several of one document."""
    _, hs, _ = stores
    _save(hs, "old", "a one", "b two")
    client, real = make("hindsight")._get_client(), hs.handle
    hidden = []

    def handle(method, path, body, params):
        if method == "PATCH" and body["state"] == "invalidated":
            hidden.append(path)
            if len(hidden) == 2:
                return 503, {}
        return real(method, path, body, params)
    monkeypatch.setattr(hs, "handle", handle)
    with pytest.raises(RuntimeError, match="503"):
        client.retire(list(hs.facts.values()), "new")
    assert len(hidden) == 2 and len(hs.live("old")) == 2


def test_nothing_is_retired_for_a_correction_that_left_no_fact(stores, make, monkeypatch):
    _, hs, _ = stores
    _save(hs, "old", OLD)
    p, real = make("hindsight", supersedes_retires=True), hs.retain
    monkeypatch.setattr(hs, "retain", lambda item: real({**item, "content": ""}))
    assert "no fact" in p.remember(NEW, supersedes=WHOLE)["not_retired"] and hs.live("old") == [OLD]


def test_retiring_counts_against_the_hourly_forget_limit(stores, make):
    _, hs, _ = stores
    _save(hs, "old", OLD)
    out = make("hindsight", supersedes_retires=True, max_forget_per_hour=0).remember(NEW, supersedes=WHOLE)
    assert "hourly forget limit" in out["not_retired"] and hs.live("old") == [OLD]


@pytest.mark.parametrize("status,verdict", [(200, True), (404, False), (403, False)])
def test_the_pages_probe_asks_the_store_in_use(stores, make, status, verdict):
    """``GET /pages`` tells whether the no-log header is honoured. With backend hindsight it goes to
    Hindsight with Hindsight's key, never to mem0; 404 = the app's /pages switch is off."""
    mem0, hs, _ = stores
    real = hs.handle
    hs.handle = lambda method, path, body, params: (
        (status, {"topics": []}) if (method, path) == ("GET", "/pages") else real(method, path, body, params))
    client = make("hindsight")._get_client()
    assert client.recall_log_suppressible() is verdict
    assert client.recall_log_suppressible() is verdict           # one probe per key
    probes = [h for m, p, _, _, h in hs.calls if (m, p) == ("GET", "/pages")]
    assert [h.get("Authorization") for h in probes] == ["Bearer hs-key"]
    assert not [h for h in probes if "X-Api-Key" in {k.title() for k in h}]
    assert mem0.calls == []


# -- read_only and auto_recall --------------------------------------------------------------------

_READS = {("POST", "/ext/fleet/recall"), ("POST", "/search")}


def _managed(home):
    """The tool list a session offers: the provider goes through the real manager."""
    from agent.memory_manager import MemoryManager
    manager = MemoryManager()
    manager.add_provider(Mem0MemoryProvider())
    manager.initialize_all("s", hermes_home=str(home), platform="cli")
    return manager, [t["name"] for t in manager.get_all_tool_schemas()]


@pytest.mark.parametrize("backend", ["hindsight", "mem0"])
def test_read_only_offers_two_tools_and_a_write_changes_nothing(stores, make, monkeypatch, backend):
    mem0, hs, home = stores
    hs.retain({"document_id": "d", "content": "the NAS is at .10"})
    mem0.seed("d", "the NAS is at .10")
    make("hindsight").sync_turn("another profile's turn", "noted", session_id="s")  # in the shared queue
    before = (dict(hs.docs), json.dumps(hs.facts), json.dumps(mem0.rows))
    monkeypatch.setenv("MEM0_CAPTURE", "auto")  # neither switch reopens saving
    monkeypatch.setenv("MEM0_DESTRUCTIVE_TOOLS", "true")
    make(backend, read_only=True, prefetch_on_current_turn=True)
    hs.calls, mem0.calls = [], []

    manager, offered = _managed(home)
    p = manager.providers[0]
    assert offered == ["memory_profile", "memory_search"]
    prompt = p.system_prompt_block()
    assert "read-only" in prompt and "memory_conclude" not in prompt

    if backend == "hindsight":
        assert _call(p, "memory_search", query="where is the NAS")["count"] == 1
        assert _call(p, "memory_profile")["count"] == 1
        handle = p.on_turn_start(1, "where is the NAS")
        assert "the NAS is at .10" in p.prefetch("where is the NAS", turn_handle=handle)

    for tool, args in (("memory_conclude", {"conclusion": "x"}), ("memory_forget", {"memory_id": "d"}),
                       ("memory_delete", {"memory_id": "d"}), ("memory_forget", {"filter": "NAS"})):
        assert "read-only" in _call(p, tool, **args)["error"]
        assert "error" in json.loads(manager.handle_tool_call(tool, args))
    assert p.remember("the UPS is a PR3000")["verdict"] == "refused"
    p.sync_turn("my DNS is AdGuard", "noted", session_id="s")
    assert p._get_capture_pipeline() is None  # so it neither fills nor drains the shared queue

    client = p._get_client()  # below every tool: the client itself
    for write in (lambda: client.add([{"role": "user", "content": "x"}]), lambda: client.delete("d"),
                  lambda: client.update("d", text="[FORGOTTEN]", metadata={"forgotten": True})):
        with pytest.raises(PermissionError):
            write()

    assert (dict(hs.docs), json.dumps(hs.facts), json.dumps(mem0.rows)) == before
    assert all(c[0] == "GET" or c[:2] in _READS for c in hs.calls + mem0.calls)
    counts = CaptureQueue(cp.default_queue_path()).counts()
    assert counts["pending"] == 1 and counts["done"] == 0


@pytest.mark.parametrize("value,locked", [(True, True), ("true", True), ("ture", True), (1, True),
                                          (False, False), ("false", False), (None, False)])
def test_read_only_locks_on_anything_but_a_plain_no(make, value, locked):
    names = [t["name"] for t in make("hindsight", read_only=value).get_tool_schemas()]
    assert ("memory_conclude" not in names) is locked


def test_auto_recall_off_searches_only_through_the_tool(stores, make):
    _, hs, _ = stores
    hs.retain({"document_id": "d", "content": "the NAS is at .10"})
    for current in (True, False):
        p = make("hindsight", auto_recall=False, prefetch_on_current_turn=current)
        assert p.on_turn_start(1, "where is the NAS") is None
        p.queue_prefetch("where is the NAS", session_id="s")
        assert p.prefetch("where is the NAS") == "" and hs.calls == []
    assert _call(p, "memory_search", query="where is the NAS")["count"] == 1


def test_read_only_retires_nothing_a_correction_names(stores, make):
    """``supersedes_retires`` forgets the replaced fact; a read-only profile must reach neither half of that."""
    _, hs, home = stores
    _save(hs, "old", OLD)
    _save(hs, "gone", "the UPS is a PR3000")
    make("hindsight", supersedes_retires=True).remember("the UPS is a PR2200", supersedes="whole:gone")
    assert hs.live("gone") == []  # the same call from a writable profile does retire
    p = make("hindsight", read_only=True, supersedes_retires=True)
    ledger = home / "mem0-destructive-ledger.jsonl"
    before = (dict(hs.docs), json.dumps(hs.facts), ledger.read_text())
    hs.calls = []

    out = p.remember(NEW, supersedes=WHOLE)
    assert out["verdict"] == "refused" and "retired" not in out and hs.calls == []
    assert "read-only" in _call(p, "memory_forget", memory_id="gone", restore=True)["error"]

    client = p._get_client()  # below the tool: the lookup may read, the retire may not write
    facts, why = client.find_superseded(WHOLE)
    assert len(facts) == 1 and why == ""
    with pytest.raises(PermissionError):
        client.retire(facts, "new")
    with pytest.raises(PermissionError):
        client._set_state(facts[0], {"state": "invalidated", "reason": "x"})
    assert (dict(hs.docs), json.dumps(hs.facts), ledger.read_text()) == before
    assert hs.live("old") == [OLD] and all(c[0] == "GET" or c[:2] in _READS for c in hs.calls)
