"""capture_source: the raw turn behind each auto-captured fact, stored server-side and shown at recall.

Off (the default) leaves every write and every recall surface exactly as before. `write` makes the
drain send a scrubbed, size-capped copy of the turn as metadata ``source_text`` next to
``capture_idem`` (the mem0 server copies add metadata onto each extracted fact). `recall` attaches
an excerpt of it, centred on the query, under one character budget per query, once per source turn.

The provider runs the REAL ``_DirectRestMem0Client`` against a local HTTP stub of the mem0 REST
API, so what is asserted is the JSON that would reach the server and what the model would see.
No production store.
"""

import json

import pytest

from plugins.memory.mem0 import Mem0MemoryProvider
from plugins.memory.mem0 import capture_pipeline as cp
from plugins.memory.mem0 import capture_source as cs
from plugins.memory.mem0.capture_drain import CaptureDrainWorker

from tests.plugins.memory.test_mem0_conclude_queue import _Server, _Store, _free_port

USER = "Which PR fixed the NAS fan curve?"
ASSISTANT = (
    "Investigated the fan controller.\n"
    "export GITHUB_TOKEN=ghp_abcdefghijklmnopqrstuvwxyz0123456789\n"
    "Merged as ANG-Ventures/fleet-nas#4471 at 8f415da2076c526003ff20437058a843576ff39f; "
    "the NAS fan curve now holds 45C."
)


class _SearchStore(_Store):
    """The conclude-queue stub, plus a recall /search (no capture_idem filter) that returns every
    row with a score, the way the real server returns metadata alongside each hit."""

    def handle(self, method, path, body):
        if method == "POST" and path == "/search" and "capture_idem" not in (body.get("filters") or {}):
            return 200, {"results": [dict(r, score=0.9) for r in self.rows][: int(body.get("top_k") or 10)]}
        return super().handle(method, path, body)


def _provider(monkeypatch, tmp_path, **cfg):
    port = _free_port()
    store = _SearchStore()
    server = _Server(store, port)
    monkeypatch.setattr(cp, "_DEFAULT_QUEUE_PATH", str(tmp_path / "state" / "capture_queue.db"))
    monkeypatch.setattr(CaptureDrainWorker, "start", lambda self: None)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("MEM0_HOST", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("MEM0_ADMIN_API_KEY", "admin-key")
    monkeypatch.setenv("MEM0_USER_ID", "ace")
    monkeypatch.setenv("MEM0_AGENT_ID", "daedalus")
    monkeypatch.setenv("MEM0_CAPTURE", "auto")
    monkeypatch.delenv("MEM0_API_KEY", raising=False)
    base = {"rerank": "false"}
    base.update(cfg)
    (tmp_path / "mem0.json").write_text(json.dumps(base))
    provider = Mem0MemoryProvider()
    provider.initialize("sess-init")
    server.start()
    return provider, store, server


@pytest.fixture
def make(monkeypatch, tmp_path):
    servers = []

    def _make(**cfg):
        provider, store, server = _provider(monkeypatch, tmp_path, **cfg)
        servers.append(server)
        return provider, store

    yield _make
    for s in servers:
        s.stop()


def _capture(provider, user=USER, assistant=ASSISTANT):
    provider.sync_turn(user, assistant, session_id="sess-1")
    worker = provider._capture_pipeline._worker
    while worker.drain_once():
        pass


def _auto_posts(store):
    return [p for p in store.posts if (p.get("metadata") or {}).get("write_kind") == "auto"]


def _search(provider, query):
    return json.loads(provider.handle_tool_call("mem0_search", {"query": query}))


# ------------------------------------------------------------------ switch off: nothing changes
def test_off_by_default_writes_and_recalls_exactly_as_before(make):
    provider, store = make()
    _capture(provider)
    (post,) = _auto_posts(store)
    assert "source_text" not in post["metadata"]
    assert sorted(post["metadata"]) == ["capture_idem", "write_kind"]
    out = _search(provider, "NAS fan curve PR")
    assert out["results"] == [{"memory": USER, "score": 0.9}]


def test_recall_off_never_shows_a_stored_source(make):
    provider, store = make(capture_source={"write": True})
    _capture(provider)
    assert "source_text" in _auto_posts(store)[0]["metadata"]
    out = _search(provider, "NAS fan curve PR")
    assert "source_turn" not in out["results"][0]


# ------------------------------------------------------------------ write
def test_write_stores_the_turn_scrubbed_on_the_fact(make):
    provider, store = make(capture_source={"write": True})
    _capture(provider)
    (post,) = _auto_posts(store)
    src = post["metadata"]["source_text"]
    assert post["metadata"]["capture_idem"]
    assert src.startswith("user: Which PR fixed the NAS fan curve?\nassistant: Investigated")
    # the identifiers the gate drops survive in the source
    assert "fleet-nas#4471" in src and "8f415da2076c526003ff20437058a843576ff39f" in src
    # the secret-bearing line is replaced, never stored
    assert "ghp_" not in src
    assert "[redacted: github_token" in src


def test_a_source_that_cannot_be_built_still_captures_the_turn(make, monkeypatch):
    provider, store = make(capture_source={"write": True})

    def boom(*a, **k):
        raise RuntimeError("source builder bug")

    monkeypatch.setattr(cs, "build_source", boom)
    _capture(provider)
    (post,) = _auto_posts(store)
    assert "source_text" not in post["metadata"]
    assert post["messages"][0]["content"] == USER


# ------------------------------------------------------------------ recall
def test_recall_shows_the_source_turn_under_the_fact(make):
    provider, store = make(capture_source=True)
    _capture(provider)
    (item,) = _search(provider, "which PR fixed the NAS fan curve")["results"]
    assert item["memory"] == USER
    assert "fleet-nas#4471" in item["source_turn"]
    assert "ghp_" not in item["source_turn"]


def test_recall_shows_each_source_once_and_keeps_to_the_budget(make):
    provider, store = make(capture_source={"write": True, "recall": True,
                                           "recall_budget_chars": 300, "excerpt_chars": 200})
    _capture(provider)
    # a second fact from the same turn (the server extracts several facts per add)
    store.rows.append(dict(store.rows[0], id="m2", memory="The NAS fan curve holds 45C."))
    # another turn with a long source
    _capture(provider, "Where does the reflector run?", "On ACE-AI. " + "filler " * 200)
    items = _search(provider, "NAS fan curve reflector")["results"]
    shown = [i for i in items if "source_turn" in i]
    assert [i["memory"] for i in shown] == [USER, "Where does the reflector run?"]
    assert len(shown[0]["source_turn"]) <= 200
    assert sum(len(i["source_turn"]) for i in shown) <= 300


def test_rows_written_before_the_switch_carry_no_source(make):
    provider, store = make()
    _capture(provider)
    provider._source_cfg = cs.resolve(True)
    out = _search(provider, "NAS fan curve PR")
    assert "source_turn" not in out["results"][0]


def test_prefetch_block_carries_the_source_turn(make):
    provider, store = make(capture_source=True)
    _capture(provider)
    provider.queue_prefetch("which PR fixed the NAS fan curve on the fleet NAS")
    block = provider.prefetch("which PR fixed the NAS fan curve on the fleet NAS")
    assert block.startswith("## Mem0 Memory\n- Which PR fixed the NAS fan curve?\n  source turn: ")
    assert "fleet-nas#4471" in block


def test_prefetch_block_is_unchanged_when_off(make):
    provider, store = make(capture_source={"write": True})
    _capture(provider)
    provider.queue_prefetch("which PR fixed the NAS fan curve on the fleet NAS")
    block = provider.prefetch("which PR fixed the NAS fan curve on the fleet NAS")
    assert block == "## Mem0 Memory\n- Which PR fixed the NAS fan curve?"


# ------------------------------------------------------------------ unit: capture_source
def test_resolve_defaults_off_and_reads_keys():
    assert cs.resolve(None)["write"] is False and cs.resolve(None)["recall"] is False
    assert cs.resolve("garbage")["write"] is False
    on = cs.resolve(True)
    assert on["write"] and on["recall"]
    d = cs.resolve({"recall": "yes", "excerpt_chars": 50, "max_chars": -1})
    assert d["recall"] and not d["write"] and d["excerpt_chars"] == 50
    assert d["max_chars"] == cs.DEFAULTS["max_chars"]


def test_build_source_keeps_head_and_tail_of_a_long_reply():
    reply = "start " + "x" * 9000 + " merged as abc1234def"
    src = cs.build_source("q", reply, max_chars=1000, max_json_bytes=100000)
    assert len(src) <= 1000
    assert src.startswith("user: q\nassistant: start")
    assert src.endswith("merged as abc1234def")


def test_build_source_fits_the_metadata_byte_cap_for_non_ascii_text():
    src = cs.build_source("😀" * 5000, "ok", max_chars=6000, max_json_bytes=24000)
    assert src and len(json.dumps(src).encode("utf-8")) <= 24000


def test_build_source_drops_a_private_key_body():
    # Prism c0cb628bb94d: the body lines of a PEM block match no pattern on their own
    body = "MIIEowIBAAKCAQEAs3cr3tK3yB0dyL1n3\nQwErTyUiOpAsDfGhJkLzXcVbNm1234567"
    pem = f"-----BEGIN RSA PRIVATE KEY-----\n{body}\n-----END RSA PRIVATE KEY-----"
    src = cs.build_source("key?", f"here it is\n{pem}\ndone", max_chars=6000, max_json_bytes=24000)
    assert "MIIEow" not in src and "Nm1234567" not in src and "PRIVATE KEY" not in src
    assert src.endswith("[redacted: pem_private_key]\ndone")
    # no END line: everything after BEGIN goes
    src = cs.build_source("key?", f"-----BEGIN PRIVATE KEY-----\n{body}", max_chars=6000, max_json_bytes=24000)
    assert "MIIEow" not in src


def test_build_source_scrubs_before_the_cap_cuts_a_label_away():
    # Prism f946e9805f4d: clipping first kept the token and dropped "Bearer"
    reply = "x" * 3700 + "\nAuthorization: Bearer " + "A" * 24 + " " + "y" * 2370
    src = cs.build_source("q", reply, max_chars=6000, max_json_bytes=24000)
    assert "A" * 24 not in src


def test_source_bytes_are_clamped_below_the_server_metadata_limit():
    # Prism d08f47823802 / 64551dd68588: configured caps above the 64 KiB limit cannot make a 413
    st = cs.resolve({"write": True, "max_chars": 100000, "max_json_bytes": 100000})
    assert st["max_json_bytes"] == cs.MAX_JSON_BYTES
    src = cs.build_source("q", "word " * 14000, max_chars=100000, max_json_bytes=100000)
    assert len(json.dumps(src).encode("utf-8")) <= cs.MAX_JSON_BYTES


def test_excerpt_matches_identifiers_on_boundaries():
    # Prism b53815cfe1e1: "PR 73" must not be found inside "PR 736"
    text = "PR 736" + " x" * 500 + " PR 73 merged"
    ex = cs.excerpt(text, "PR 73", 800)
    assert "PR 73 merged" in ex


def test_excerpt_centres_on_the_query_terms():
    text = "a" * 2000 + " deploy failed on build 9137 " + "b" * 2000
    ex = cs.excerpt(text, "which build failed the deploy", 120)
    assert "build 9137" in ex and len(ex) <= 120
    assert ex.startswith("…") and ex.endswith("…")
    assert cs.excerpt(text, "zzz nothing", 50) == text[:49] + "…"
