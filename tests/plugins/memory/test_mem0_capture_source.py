"""capture_source: the raw turn behind each auto-captured fact, stored server-side and shown at recall.

Off (the default) leaves every write and every recall surface exactly as before. `write` makes the
drain send a size-capped copy of the turn as metadata ``source_text`` next to ``capture_idem`` (the
mem0 server copies add metadata onto each extracted fact), unless a secret detector matches the
ORIGINAL turn: then no source is stored at all (a gate, not redaction). `recall` attaches an excerpt
of it, covering the query's terms, under one character budget per query, once per source turn.

The provider runs the REAL ``_DirectRestMem0Client`` against a local HTTP stub of the mem0 REST
API, so what is asserted is the JSON that would reach the server and what the model would see.
No production store. Secret-shaped fixtures are assembled at runtime and are not real credentials.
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
    "Merged as ANG-Ventures/fleet-nas#4471 at 8f415da2076c526003ff20437058a843576ff39f; "
    "the NAS fan curve now holds 45C."
)
# fake secret shapes (assembled so no literal credential sits in the source)
GH_TOKEN = "gh" + "p_" + "Q7x" * 12
PEM_ARMOUR = "PRIVATE" + " KEY-----"
PEM_BODY = "MIIEowIBAAKCAQEAs3cr3tK3yB0dyL1n3\nQwErTyUiOpAsDfGhJkLzXcVbNm1234567"
PEM = f"-----BEGIN RSA {PEM_ARMOUR}\n{PEM_BODY}\n-----END RSA {PEM_ARMOUR}"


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


def _drain(provider):
    worker = provider._capture_pipeline._worker
    while worker.drain_once():
        pass
    return worker


def _capture(provider, user=USER, assistant=ASSISTANT):
    provider.sync_turn(user, assistant, session_id="sess-1")
    return _drain(provider)


def _auto_posts(store):
    return [p for p in store.posts if (p.get("metadata") or {}).get("write_kind") == "auto"]


def _search(provider, query):
    return json.loads(provider.handle_tool_call("mem0_search", {"query": query}))


# ------------------------------------------------------------------ switch off: nothing changes
def test_off_by_default_writes_and_recalls_exactly_as_before(make, monkeypatch):
    provider, store = make()
    calls = []
    pipe = provider._get_capture_pipeline()
    real = pipe.enqueue_turn
    monkeypatch.setattr(pipe, "enqueue_turn", lambda *a, **k: calls.append(k) or real(*a, **k))
    _capture(provider)
    assert sorted(calls[0]) == ["session_id", "turn_ordinal"]  # the call main makes
    (post,) = _auto_posts(store)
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
def test_write_stores_a_clean_turn_verbatim(make):
    provider, store = make(capture_source={"write": True})
    _capture(provider)
    (post,) = _auto_posts(store)
    assert post["metadata"]["capture_idem"]
    assert post["metadata"]["source_text"] == f"user: {USER}\nassistant: {ASSISTANT}"


def _assert_no_source(provider, store, user, assistant):
    worker = _capture(provider, user, assistant)
    (post,) = _auto_posts(store)
    assert sorted(post["metadata"]) == ["capture_idem", "write_kind"]  # the fact, exactly as off
    assert worker.stats["source_omitted_secret"] == 1


def test_a_token_anywhere_in_the_turn_stores_no_source(make):
    provider, store = make(capture_source={"write": True})
    _assert_no_source(provider, store, USER, ASSISTANT + f"\nexport GITHUB_TOKEN={GH_TOKEN}")


def test_pem_in_the_user_half_repeated_in_the_assistant_half_stores_no_source(make):
    # Prism 9a0b3f782437: the assistant repeats only the key body, which no pattern matches alone
    provider, store = make(capture_source={"write": True})
    _assert_no_source(provider, store, f"Is this key valid?\n{PEM}", f"The body is:\n{PEM_BODY}")


def test_a_multi_line_credential_stores_no_source(make):
    # Prism b92fab3bb75a: a credential whose label and value sit on different lines
    provider, store = make(capture_source={"write": True})
    reply = "Authorization: Bearer " + "A" * 24 + "; password:\n" + "b" * 24
    _assert_no_source(provider, store, "I prefer dark mode.", reply)


def test_a_secret_past_the_capture_size_cut_still_stores_no_source(make):
    # the gate reads the ORIGINAL turn: sync_turn cuts the assistant side to fit the queue row
    provider, store = make(capture_source={"write": True})
    _assert_no_source(provider, store, USER, "x " * 9000 + f"token: {GH_TOKEN}")


def test_a_secret_split_across_the_user_and_assistant_halves_is_detected():
    assert not cs.has_secret("my api_key:", "") and not cs.has_secret("", "Q7xQ7xQ7xQ7xQ7xQ7xQ7xQ7x")
    assert cs.has_secret("my api_key:", "Q7xQ7xQ7xQ7xQ7xQ7xQ7xQ7x")  # matched only when joined
    assert not cs.has_secret(USER, ASSISTANT)


def test_the_enqueuing_profile_decides_not_the_drain_owner(make):
    # Prism d08f47823802: a row queued by a profile with write off gets no source from an owner
    # with write on (the decision is stamped on the row at enqueue)
    provider, store = make(capture_source={"write": True})
    provider._get_capture_pipeline().enqueue_turn(USER, ASSISTANT, session_id="other", turn_ordinal=1)
    _drain(provider)
    (post,) = _auto_posts(store)
    assert "source_text" not in post["metadata"]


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


def test_recall_shows_each_source_once_and_keeps_to_the_budget(make, monkeypatch):
    monkeypatch.setattr(cs, "RECALL_BUDGET_CHARS", 300)
    monkeypatch.setattr(cs, "EXCERPT_CHARS", 200)
    provider, store = make(capture_source={"write": True, "recall": True})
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
    provider._source_recall = True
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


def test_config_switch_reads_true_dicts_and_strings(make):
    for raw, want in ((None, (False, False)), ("garbage", (False, False)), (True, (True, True)),
                      ("on", (True, True)), ({"recall": "yes"}, (False, True)), ({"write": True}, (True, False))):
        provider, _ = make(**({} if raw is None else {"capture_source": raw}))
        assert (provider._source_write, provider._source_recall) == want, raw


# ------------------------------------------------------------------ unit: capture_source
def test_build_source_keeps_head_and_tail_of_a_long_reply(monkeypatch):
    monkeypatch.setattr(cs, "MAX_CHARS", 1000)
    src = cs.build_source("q", "start " + "x" * 9000 + " merged as abc1234def")
    assert len(src) <= 1000
    assert src.startswith("user: q\nassistant: start")
    assert src.endswith("merged as abc1234def")


def test_build_source_fits_the_metadata_byte_cap_for_non_ascii_text():
    src = cs.build_source("😀" * 5000, "ok")
    assert src and len(json.dumps(src).encode("utf-8")) <= cs.MAX_JSON_BYTES


def test_excerpt_matches_identifiers_on_boundaries():
    # Prism b53815cfe1e1: "PR 73" must not be found inside "PR 736"
    text = "PR 736" + " x" * 500 + " PR 73 merged"
    ex = cs.excerpt(text, "PR 73", 800)
    assert "PR 73 merged" in ex


def test_excerpt_covers_every_query_term_that_fits():
    # Prism 2e710416aa79: both terms fit in one 800-char window
    text = "x " * 200 + "alpha " + "x " * 300 + "bravo " + "x " * 200
    ex = cs.excerpt(text, "alpha bravo", 800)
    assert "alpha" in ex and "bravo" in ex and len(ex) <= 800


def test_excerpt_centres_on_the_query_terms():
    text = "a" * 2000 + " deploy failed on build 9137 " + "b" * 2000
    ex = cs.excerpt(text, "which build failed the deploy", 120)
    assert "build 9137" in ex and len(ex) <= 120
    assert ex.startswith("…") and ex.endswith("…")
    assert cs.excerpt(text, "zzz nothing", 50) == text[:49] + "…"
