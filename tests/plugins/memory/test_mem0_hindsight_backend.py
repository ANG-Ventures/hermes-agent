"""mem0.json ``backend``: mem0 (default) | dual | hindsight.

Each store is a real local HTTP server, so an outage is a genuine ECONNREFUSED and every assertion
about "no calls" counts requests that reached a socket. Drains are driven by hand.
"""

import http.server
import json
import logging
import re
import subprocess
import sys
import threading
import urllib.parse
import uuid
from pathlib import Path

import pytest

from plugins.memory.mem0 import Mem0MemoryProvider, _DirectRestMem0Client, _resolve_backend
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


class _Hindsight(_Fake):
    """v1.3.2 routes the client uses. Extraction = one fact per non-empty line."""

    def __init__(self):
        self.docs, self.facts, self.banks, self.no_route = {}, {}, set(), None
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
        m = re.fullmatch(r"/v1/default/banks/([^/]+)/(memories|documents)(?:/(.+))?", path)
        if not m or method == self.no_route:
            return 404, {"detail": "Not Found"}
        bank, kind, rest = m.groups()
        self.banks.add(bank)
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
            if rest not in self.facts:
                return 404, {"detail": f"Memory unit '{rest}' not found"}
            self.facts[rest].update(state=body["state"], invalidation_reason=body.get("reason"))
            return 200, self.facts[rest]
        if rest is None:  # the document list, two to a page
            ids = sorted(self.docs)
            at = int(params.get("cursor", 0))
            more = {"next_cursor": str(at + 2)} if at + 2 < len(ids) else {}
            return 200, {"items": [{"id": i} for i in ids[at:at + 2]], "total": len(ids), **more}
        if rest not in self.docs:
            return 404, {"detail": "Document not found"}
        if method == "DELETE":  # the archive of invalidated facts is left alone
            self.facts = {k: f for k, f in self.facts.items()
                          if f["document_id"] != rest or f["state"] == "invalidated"}
            return 200, {"document_id": self.docs.pop(rest)["document_id"]}
        return 200, {"id": rest, "original_text": self.docs[rest]["content"]}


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
def make(stores, monkeypatch):
    mem0, hs, home = stores

    def _make(backend=None, profile=None, **extra):
        cfg = {"host": mem0.url, "admin_api_key": "mem0-admin", "user_id": "ace", "agent_id": "apollo",
               "hindsight_host": hs.url, "hindsight_api_key": "hs-key", "capture": "auto",
               "destructive_tools_enabled": True, **({"backend": backend} if backend else {}), **extra}
        where = home / profile if profile else home
        where.mkdir(exist_ok=True)
        monkeypatch.setenv("HERMES_HOME", str(where))
        (where / "mem0.json").write_text(json.dumps(cfg))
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
    assert not Path(hindsight_backend.queue_path(home)).exists()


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
print(p.handle_tool_call("mem0_conclude", {"conclusion": "the NAS is at .10"}))
window.default_add_fn()({"user_id": "ace", "agent_id": "a", "text": "the UPS is a PR3000"})
p.capture_stats()
p.shutdown()
assert not [m for m in sys.modules if "hindsight_backend" in m]
"""
    out = subprocess.run([sys.executable, "-c", code, str(home / "q" / "sub.db")], capture_output=True, text=True,
                         timeout=60, cwd=str(Path(hindsight_backend.__file__).parents[3]))
    assert out.returncode == 0, out.stderr
    assert "Fact stored." in out.stdout and hs.calls == []


@pytest.mark.parametrize("cfg, problem", [
    ({"backend": "hindsigth", "hindsight_host": "http://h"}, "not one of"),
    ({"backend": "hindsight"}, "hindsight_host"),
    ({"backend": "hindsight", "hindsight_host": "nas:8888"}, "hindsight_host"),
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


def test_dual_delete_waits_for_a_turn_that_has_not_landed(stores, make):
    mem0, hs, _ = stores
    p = make("dual")
    hs.stop()
    p.sync_turn("my DNS is AdGuard", "noted", session_id="s")
    pipe = _hs_pipe(p)
    turn = pipe._queue._connect().execute("SELECT idem_key FROM capture_queue").fetchone()[0]
    mem0.seed("m-1", "my DNS is AdGuard", capture_idem=turn)  # captured, no id_map entry here
    _call(p, "mem0_delete", memory_id="m-1")
    hs.start()
    conn = pipe._queue._connect()  # the turn backed off, the delete is due first
    conn.execute("UPDATE capture_queue SET next_attempt_at=next_attempt_at+3600 WHERE idem_key=?", (turn,))
    conn.close()
    pipe._worker.drain_once()
    assert pipe._queue.counts()["pending"] == 2
    _drain(pipe)
    assert pipe._queue.counts()["pending"] == 0 and hs.docs == {}


def test_dual_reissued_save_leaves_no_second_document(stores, make):
    mem0, hs, _ = stores
    p = make("dual")
    _call(p, "mem0_conclude", conclusion="the NAS is at .10")
    _drain(_hs_pipe(p))
    (mid,) = mem0.rows
    mem0.stop()
    assert _call(p, "mem0_conclude", conclusion="the NAS is at .10")["queued"] is True
    _drain(_hs_pipe(p))
    assert len(hs.docs) == 2
    mem0.start()
    p._consecutive_failures = 0
    _drain(p._capture_pipeline)
    _drain(_hs_pipe(p))
    assert list(mem0.rows) == [mid] and list(hs.docs) == [mid]
    _call(p, "mem0_delete", memory_id=mid)
    _drain(_hs_pipe(p))
    assert hs.docs == {}


def test_dual_reissued_save_keeps_the_document_of_the_first_outage(stores, make):
    mem0, hs, _ = stores
    p = make("dual")
    for _ in range(2):  # the second outage finds the row that the first one's save became
        mem0.stop()
        _call(p, "mem0_conclude", conclusion="the NAS is at .10")
        _drain(_hs_pipe(p))
        mem0.start()
        p._consecutive_failures = 0
        _drain(p._capture_pipeline)
        _drain(_hs_pipe(p))
        assert len(mem0.rows) == len(hs.docs) == 1
    _call(p, "mem0_forget", memory_id=next(iter(mem0.rows)))
    _drain(_hs_pipe(p))
    assert hs.live(next(iter(hs.docs))) == []


def test_dual_forget_finds_the_outage_save_of_another_profile(stores, make):
    mem0, hs, home = stores
    p = make("dual")
    mem0.stop()
    _call(p, "mem0_conclude", conclusion="the NAS is at .10")
    _drain(_hs_pipe(p))
    mem0.start()
    p._consecutive_failures = 0
    _drain(p._capture_pipeline)
    (mid,), (doc,) = mem0.rows, hs.docs
    Path(hindsight_backend.queue_path(home)).unlink()  # = a profile whose id map has no such row
    q = make("dual")
    hs.retain({"document_id": mid, "content": "the NAS is at .10"})  # and the import brought it over too
    _call(q, "mem0_forget", memory_id=mid)
    _drain(_hs_pipe(q))
    assert hs.live(doc) == hs.live(mid) == []


def test_dual_delete_does_not_depend_on_the_lookup(stores, make, monkeypatch):
    mem0, hs, _ = stores
    p = make("dual")
    _call(p, "mem0_conclude", conclusion="the NAS is at .10")
    _drain(_hs_pipe(p))
    (mid,) = mem0.rows
    client = p._get_client()
    monkeypatch.setattr(client, "get", lambda i: (_ for _ in ()).throw(TimeoutError("read timed out")))
    client.delete(mid)
    _drain(_hs_pipe(p))
    assert mem0.rows == {} and hs.docs == {}


def test_queue_is_per_profile(stores, make, monkeypatch):
    _, _, home = stores
    a = make("dual")
    monkeypatch.setenv("HERMES_HOME", str(home / "b"))
    (home / "b").mkdir()
    (home / "b" / "mem0.json").write_text((home / "mem0.json").read_text())
    b = Mem0MemoryProvider()
    b.initialize("session")
    paths = [_hs_pipe(p)._queue.db_path for p in (a, b)]
    assert paths == [str(h / "state" / "mem0-capture" / "hindsight_queue.db") for h in (home, home / "b")]


def test_writes_waiting_over_a_week_are_counted_and_logged_once_a_day(stores, make, caplog):
    mem0, hs, _ = stores
    mem0.seed("old-row", "the NAS is at .9")
    p = make("dual")
    _call(p, "mem0_forget", memory_id="old-row")
    assert p.capture_stats()["hindsight"]["pending_over_7d"] == 0
    p._hindsight()._sql("UPDATE capture_queue SET created_at=created_at-8*86400")
    for _ in range(3):  # each a new process: the once-a-day mark is in the file
        q = make("dual")
        _drain(_hs_pipe(q))
    assert q.capture_stats()["hindsight"]["pending_over_7d"] == 1
    lines = [r for r in caplog.records if "more than 7 days" in r.getMessage()]
    assert [r.levelno for r in lines] == [logging.ERROR]
    q._hindsight()._sql("UPDATE marks SET at=at-86401")
    make("dual")
    assert len([r for r in caplog.records if "more than 7 days" in r.getMessage()]) == 2


def test_shutdown_joins_both_drains_against_one_deadline(make, monkeypatch):
    p = make("dual")
    p._get_capture_pipeline()
    clock, given = [1000.0], {}
    monkeypatch.setattr("plugins.memory.mem0.time.monotonic", lambda: clock[0])

    def stop(name, spent):
        def _stop(timeout=5.0):
            given[name] = timeout
            clock[0] += spent
        return _stop
    monkeypatch.setattr(p._capture_pipeline, "stop", stop("mem0", 4.0))
    monkeypatch.setattr(_hs_pipe(p), "stop", stop("hindsight", 1.0))
    p.shutdown()
    assert given == {"mem0": 5.0, "hindsight": 1.0}
    assert _hs_pipe(p)._worker._thread_name == "hindsight-capture-drain"
    assert p._capture_pipeline._worker._thread_name == "mem0-capture-drain"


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
    assert not [r for r in mem0.rows.values() if "hindsight_doc" in r["metadata"]]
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


def test_purge_scope_holds_forgotten_and_factless_documents(stores, make):
    _, hs, _ = stores
    for i in range(20):
        hs.retain({"document_id": f"d{i}", "content": f"fact {i}"})
    hs.retain({"document_id": "gone", "content": "the old door code"})
    hs.retain({"document_id": "bare", "content": ""})
    p = make("hindsight")
    _call(p, "mem0_forget", memory_id="gone")
    out = _call(p, "mem0_delete", filter="door code")
    assert (out["count"], out["total_in_scope"]) == (1, 22)
    assert _call(p, "mem0_delete", filter="door code", confirm_token=out["confirm_token"])["deleted"] == 1
    assert "gone" not in hs.docs and "bare" in {r["id"] for r in p._client.list_scope(100)[0]}
    assert p._client.list_scope(3)[1] is False


def test_delete_takes_the_archived_facts_too(stores, make):
    _, hs, _ = stores
    hs.retain({"document_id": "d", "content": "old value\nnew value"})
    next(iter(hs.facts.values())).update(state="invalidated", invalidation_reason="superseded_by:x")
    p = make("hindsight")
    assert _call(p, "mem0_delete", memory_id="d")["deleted"] == 1
    assert hs.docs == {} and hs.facts == {}


def test_a_missing_route_is_not_a_missing_document(stores, make):
    _, hs, _ = stores
    p = make("hindsight")
    hs.no_route = "DELETE"
    p.sync_turn(f"the token is {SECRET}", "noted", session_id="s")
    _drain(_hs_pipe(p))
    assert _hs_pipe(p)._queue.counts()["pending"] == 1  # still to be scrubbed
    hs.no_route = None
    _drain(_hs_pipe(p))
    assert hs.docs == {} and _hs_pipe(p)._queue.counts()["done"] == 1
    hs.retain({"document_id": "d", "content": "the NAS is at .10"})
    hs.no_route = "PATCH"
    assert _call(p, "mem0_forget", memory_id="d")["results"][0]["outcome"] == "fail"


def test_raw_turn_text_never_reaches_the_tool_result_or_the_ledger(stores, make):
    _, hs, home = stores
    hs.retain({"document_id": "d", "content": f"the token is {SECRET}"})
    hs.facts.clear()
    p = make("hindsight")
    reply = p.handle_tool_call("mem0_delete", {"memory_id": "d"})
    assert json.loads(reply)["deleted"] == 1 and hs.docs == {}
    assert SECRET not in reply and SECRET not in (home / "mem0-destructive-ledger.jsonl").read_text()


def test_forget_and_delete_return_no_stored_text(stores, make):
    _, hs, home = stores
    for i in range(9):
        hs.retain({"document_id": f"d{i}", "content": f"door code {i}"})
    p = make("hindsight")
    replies = [p.handle_tool_call("mem0_forget", a) for a in (
        {"memory_id": "d1"}, {"memory_id": "d1", "restore": True}, {"filter": "door code 2"})]
    dry = p.handle_tool_call("mem0_delete", {"filter": "door code 3"})
    assert json.loads(dry)["preview"] == [{"id": "d3"}]
    replies += [dry, p.handle_tool_call("mem0_delete", {
        "filter": "door code 3", "confirm_token": json.loads(dry)["confirm_token"]})]
    assert "d3" not in hs.docs and "error" not in "".join(replies)
    assert "door code" not in "".join(replies) + (home / "mem0-destructive-ledger.jsonl").read_text()


def test_dual_delete_passes_delete_linked_on(stores, make, monkeypatch):
    mem0, _, _ = stores
    mem0.seed("m-1", "the NAS is at .9")
    p, seen = make("dual"), []
    monkeypatch.setattr(_DirectRestMem0Client, "delete",
                        lambda self, mid, delete_linked=False: seen.append((mid, delete_linked)))
    _call(p, "mem0_delete", memory_id="m-1", delete_linked=True)
    assert seen == [("m-1", True)]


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
        assert _call(p, "mem0_conclude", conclusion="the office opens at nine")["queued"] is True
    hs.start()
    for p in providers:
        p._consecutive_failures = 0
        _drain(_hs_pipe(p))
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


def _outage_save(p, mem0, text):
    """mem0 down: the save is queued for both stores and its Hindsight copy lands."""
    mem0.stop()
    assert _call(p, "mem0_conclude", conclusion=text)["queued"] is True
    _drain(_hs_pipe(p))
    mem0.start()
    p._consecutive_failures = 0


def test_delete_keeps_what_the_handler_read(stores, make, monkeypatch):
    mem0, hs, _ = stores
    mem0.seed("m-1", "the NAS is at .9", capture_idem="k" * 64)
    hs.retain({"document_id": "k" * 64, "content": "the NAS is at .9"})
    p, reads, real = make("dual"), [], mem0.handle

    def handle(method, path, body, params):  # only the first read of the row succeeds
        if method == "GET":
            reads.append(path)
            if len(reads) > 1:
                return 503, {}
        return real(method, path, body, params)
    monkeypatch.setattr(mem0, "handle", handle)
    assert _call(p, "mem0_delete", memory_id="m-1")["deleted"] == 1
    _drain(_hs_pipe(p))
    assert hs.docs == {}


def test_outage_saves_of_two_agents_are_told_apart(stores, make):
    mem0, hs, _ = stores
    a, b = make("dual", "a", agent_id="a"), make("dual", "b", agent_id="b")
    for p in (a, b):
        _outage_save(p, mem0, "the NAS is at .10")
    rows = {}
    for agent in ("a", "b"):  # both became mem0 rows, with no id map in the profile that deletes
        rows[agent] = f"m-{agent}"
        mem0.seed(rows[agent], "the NAS is at .10", agent)
    docs = {next(t for t in i["tags"] if t.startswith("agent_id:"))[9:]: d for d, i in hs.docs.items()}
    c = make("dual", "c", agent_id="c")
    _call(c, "mem0_delete", memory_id=rows["a"])
    _drain(_hs_pipe(c))
    assert list(hs.docs) == [docs["b"]]


def test_an_outage_save_without_facts_is_deleted_from_another_profile(stores, make):
    mem0, hs, _ = stores
    a = make("dual", "a")
    _outage_save(a, mem0, "the NAS is at .10")
    hs.facts.clear()
    _drain(a._capture_pipeline)
    (mid,) = mem0.rows
    hs.retain({"document_id": mid, "content": "the NAS is at .10"})  # the import
    b = make("dual", "b")
    _call(b, "mem0_delete", memory_id=mid)
    _drain(_hs_pipe(b))
    assert hs.docs == {}


def test_a_failed_delete_leaves_forgotten_facts_forgotten(stores, make):
    _, hs, _ = stores
    hs.retain({"document_id": "d", "content": "the old door code"})
    p = make("hindsight")
    _call(p, "mem0_forget", memory_id="d", reason="moved")
    hs.no_route = "DELETE"
    assert _call(p, "mem0_delete", memory_id="d")["results"][0]["outcome"] == "fail"
    assert hs.live("d") == []
    assert _call(p, "mem0_forget", memory_id="d", restore=True)["result"] == "restored"  # reason kept


def test_a_settled_duplicate_is_found_by_its_mem0_id_after_the_flip(stores, make):
    mem0, hs, _ = stores
    p = make("dual")
    _outage_save(p, mem0, "the NAS is at .10")
    _drain(p._capture_pipeline)
    _drain(_hs_pipe(p))
    (mid,) = mem0.rows
    hs.retain({"document_id": mid, "content": "the NAS is at .10"})  # the import
    _outage_save(p, mem0, "the NAS is at .10")
    _drain(p._capture_pipeline)
    _drain(_hs_pipe(p))
    assert list(hs.docs) == [mid]
    assert p._hindsight()._sql("SELECT * FROM id_map") == []
    p._hindsight().map_ids([mid], "x" * 64)  # and a mapping whose document is gone does not hide it
    assert _call(make("hindsight"), "mem0_delete", memory_id=mid)["deleted"] == 1
    assert hs.docs == {}


def test_a_dual_worker_never_copies_a_mem0_only_save_into_its_bank(stores, make):
    mem0, hs, _ = stores
    a, b = make("mem0", "a"), make("dual", "b", user_id="bob")
    mem0.stop()
    assert _call(a, "mem0_conclude", conclusion="a private note")["queued"] is True
    mem0.start()
    _drain(b._get_capture_pipeline())
    _drain(_hs_pipe(b))
    assert [r["memory"] for r in mem0.rows.values()] == ["a private note"]
    assert hs.calls == [] and _hs_pipe(b)._queue.counts()["done"] == 0


@pytest.mark.parametrize("drainer", ["dual", "mem0"])
def test_an_outage_save_is_settled_in_the_profile_that_made_it(stores, make, drainer):
    mem0, hs, _ = stores
    b = make("dual", "b", pin_user_id=True, hindsight_bank="bank-b")
    _call(b, "mem0_conclude", conclusion="the NAS is at .10")
    _drain(_hs_pipe(b))
    (mid,) = mem0.rows
    _outage_save(b, mem0, "the NAS is at .10")
    assert len(hs.docs) == 2
    a = make(drainer, "a", pin_user_id=True, hindsight_bank="bank-a")
    _drain(a._get_capture_pipeline())
    if drainer == "dual":
        assert _hs_pipe(a)._queue.counts()["done"] == _hs_pipe(a)._queue.counts()["pending"] == 0
    _drain(_hs_pipe(b))
    assert list(mem0.rows) == list(hs.docs) == [mid]
    assert hs.banks == {"bank-b"}


def test_a_turn_whose_retain_is_not_authorised_is_never_given_up(stores, make, monkeypatch):
    _, hs, _ = stores
    p, real = make("dual"), hs.handle
    monkeypatch.setattr(hs, "handle", lambda method, path, *a: (
        (403, {}) if (method, path.rsplit("/", 1)[-1]) == ("POST", "memories") else real(method, path, *a)))
    p.sync_turn("my DNS is AdGuard", "noted", session_id="s")
    _drain(_hs_pipe(p))  # six attempts
    assert _hs_pipe(p)._queue.counts()["pending"] == 1
    monkeypatch.setattr(hs, "handle", real)
    _drain(_hs_pipe(p))
    assert len(hs.docs) == 1


# ---------------------------------------------------------------- maintenance window
@pytest.mark.parametrize("backend, in_mem0", [("dual", 1), ("hindsight", 0)])
def test_window_replay_follows_the_backend(stores, make, backend, in_mem0):
    mem0, hs, _ = stores
    p = make(backend)
    window.default_add_fn()({"user_id": "ace", "agent_id": "apollo", "text": "the NAS is at .10",
                             "ts": "2026-12-20T00:00:00Z", "home": str(stores[2])})
    _drain(_hs_pipe(p))
    assert len(mem0.rows) == in_mem0
    (item,) = hs.docs.values()
    assert item["content"] == "the NAS is at .10" and item["timestamp"] == "2026-12-20T00:00:00Z"


def test_window_replay_again_queues_the_mirror_it_missed(stores, make, monkeypatch):
    mem0, hs, home = stores
    p = make("dual")
    entry = {"user_id": "ace", "agent_id": "apollo", "text": "the NAS is at .10", "home": str(home)}
    with monkeypatch.context() as m:
        m.setattr(hindsight_backend.HindsightWriter, "enqueue_add",
                  lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
        with pytest.raises(OSError):
            window.default_add_fn()(entry)
    for _ in range(2):
        window.default_add_fn()(entry)
        _drain(_hs_pipe(p))
    assert len(mem0.rows) == 1 and list(hs.docs) == list(mem0.rows)


def test_window_replay_sends_each_row_to_its_own_profile(stores, make, monkeypatch):
    mem0, hs, home = stores
    monkeypatch.setattr(window, "state_dir", lambda: home / "state")
    window.write_flag(window.window_flag_path(), minutes=5, reason="t")
    for name, backend in (("a", "hindsight"), ("b", "hindsight"), ("c", "mem0")):
        d = home / name
        d.mkdir()
        monkeypatch.setenv("HERMES_HOME", str(d))
        (d / "mem0.json").write_text(json.dumps({
            "host": mem0.url, "admin_api_key": "k", "user_id": "ace", "agent_id": name, "backend": backend,
            "hindsight_host": hs.url, "hindsight_bank": f"bank-{name}", "pin_user_id": True}))
        p = Mem0MemoryProvider()
        p.initialize("session")
        assert "journaled" in _call(p, "mem0_conclude", conclusion=f"fact of {name}")["result"]
    rows = [json.loads(ln) for ln in window.journal_path().read_text().splitlines()]
    assert [r.get("home") for r in rows] == [str(home / "a"), str(home / "b"), None]
    monkeypatch.setenv("HERMES_HOME", str(home / "a"))
    assert window.close(window.default_add_fn()) == (3, 3)
    sent = {c[1].split("/")[4]: c[2]["items"][0]["content"] for c in hs.calls
            if c[0] == "POST" and c[1].endswith("/memories")}
    assert sent == {"bank-a": "fact of a", "bank-b": "fact of b"}
    assert [r["memory"] for r in mem0.rows.values()] == ["fact of c"]


def test_window_replay_does_not_overwrite_a_document_that_is_there(stores, make):
    mem0, hs, home = stores
    p = make("dual")
    p.remember("NAS is at .10", supersedes="NAS is at .9")
    _drain(_hs_pipe(p))
    (doc,) = hs.docs
    before = hs.docs[doc]
    entry = {"user_id": "ace", "agent_id": "apollo", "text": "NAS is at .10", "home": str(home)}
    window.default_add_fn()(entry)
    _drain(_hs_pipe(p))
    assert hs.docs == {doc: before} and "Supersedes" in before["content"]
    hs.docs.clear()  # missing: repaired with what mem0 has, not with the bare journal text
    hs.facts.clear()
    window.default_add_fn()(entry)
    _drain(_hs_pipe(p))
    assert hs.docs[doc]["content"] == before["content"] and hs.docs[doc]["metadata"]["supersedes"] == "NAS is at .9"


def test_window_closes_from_a_profile_without_a_host_when_no_row_needs_it(stores, make, monkeypatch):
    _, hs, home = stores
    monkeypatch.setattr(window, "state_dir", lambda: home / "state")
    make("hindsight", "a")
    other = home / "other"
    other.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(other))
    with pytest.raises(RuntimeError, match="no self-hosted host"):
        window.default_add_fn()
    row = {"user_id": "ace", "agent_id": "apollo", "text": "the NAS is at .10", "home": str(home / "a")}
    window._append_journal(window.journal_path(), row)
    assert window.close(window.default_add_fn()) == (1, 1) and len(hs.docs) == 1
    window._append_journal(window.journal_path(), row)
    window._append_journal(window.journal_path(), {**row, "home": ""})
    with pytest.raises(RuntimeError, match="no self-hosted host"):
        window.default_add_fn()
