"""Search and pulls over the central copy (card t_8c07c089): the route finds what the source store finds, a fallback
copy answers when the receiver is stopped and says how old it is, and it takes no write."""
from __future__ import annotations

import json
import socket
import sqlite3
import threading
import time
import urllib.error
from contextlib import closing, contextmanager
from pathlib import Path

import pytest
import yaml

from agent.context_engine.host import bind_engine_host
from agent.message_metadata import stamp_data_use
from fabric.contracts import wire
from fabric.receiver import CentralStore, call, service
from fabric.search import CentralReads, FallbackCopy, SearchableStore, central_reads, door, listen
from fabric.search.__main__ import check
from fabric.search.client import Answer, Found, merge
from persistence import ProfileScope
from persistence.conversation.messages import NewMessage
from persistence.conversation.search import SearchHit, SearchSort
from persistence.sqlite import SQLiteBackend
from persistence.sqlite.admin import SQLiteProfileRepairAdmin
from persistence_assembly import open_persistence, profile_scope
from plugins.context_engine.lcm import tools as lcm_tools
from plugins.context_engine.lcm.config import LCMConfig
from plugins.context_engine.lcm.engine import LCMEngine
from tests.fabric.test_receiver import KEYS, T0, Host
from tests.fixtures.storage_seed import seed_messages, seed_session
from tools import central_search
from tools.connectors.data_use import collect_data_use
from tools.session_search_tool import session_search
from hermes_constants import get_hermes_home

KEY = ("test-1", KEYS["test-1"])
CALL = json.dumps([{"id": "c1", "type": "function", "function": {"name": "terminal", "arguments": "{\"cmd\": \"zpool status\"}"}}])
SESSIONS = {
    "s-disk": ("discord", [("user", "the zebra disk on ACE-AI is full"), ("assistant", "Pruned docker images, café style")]),
    "s-tool": ("cli", [("user", "check the concatenated pool"), ("tool", "zpool reports a degraded mirror " + "x" * 9000 + " deepneedle")]),
    "s-cjk": ("telegram", [("user", "修改youer服务端的配置文件"), ("assistant", "已经完成服务端的修改")]),
    "s-cron": ("cron", [("user", "nightly concatenated zebra report 服务端的修改")]),
    "s-parts": ("cli", [("user", [{"type": "text", "text": "a giraffe picture"}, {"type": "text", "text": "chat-send v2.2"}])]),
    "s-pack": ("cli", [("user", f"step {i} of the hippo migration") for i in range(6)]),
    "s-child": ("cli", [("user", "a delegated walrusquery")]),
}
QUERIES = [
    ("zebra", {}), ("zebra disk", {}), ('"disk on ACE-AI"', {}), ("cafe", {}), ("docker OR giraffe", {}),
    ("zebra NOT nightly", {}), ("concat*", {}), ("catenate", {}), ("youer", {}), ("服务端的", {}), ("修改", {}),
    ("chat-send", {}), ("v2.2", {}), ("degraded", {}), ("deepneedle", {}), ("deepneedle", {"role_filter": ["tool"]}),
    ("hippo migration", {"sort": SearchSort.NEWEST}), ("zebra elephant", {}), ("zebra", {"exclude_sources": ["cron"]}),
    ("alrusquer", {}), ("服务端的修改", {"source_filter": ["cron"]}), ("nosuchword", {}),
]


def _push(store, source, session):
    """What a session host pushes: ``export_session_for_move`` as one whole-session batch."""
    sent = SQLiteProfileRepairAdmin(source, read_only=True).export_session_for_move(session)
    rows = [{"row_id": row["id"], "version": at, "row": wire.row_to_wire(row)}
            for at, row in enumerate(sent["messages"], start=1)]
    host = Host("gpu-box", 7, session=session)
    answer = store.push(host.batch(whole=True, rows=rows, through_version=len(rows), row_count=len(rows),
                                   session_export={name: sent[name] for name in wire.SESSION_EXPORT_KEYS}))
    assert answer["result"] == "applied", answer["reason"]


@pytest.fixture(autouse=True)
def _own_call_table(monkeypatch):
    """``listen`` adds its calls to the receiver's table for the life of the process; here, of the test."""
    monkeypatch.setattr(service, "CALLS", dict(service.CALLS))


@pytest.fixture
def source(tmp_path):
    path = tmp_path / "source" / "state.db"
    path.parent.mkdir()
    scope = ProfileScope(profile_dir=path.parent, name="default")
    backend = SQLiteBackend({scope.hermes_home_key: path})
    opened = backend.open(scope)
    for session, (origin, messages) in SESSIONS.items():
        extra = {"model_config": {"_delegate_from": "s-disk"}} if session == "s-child" else {}
        seed_session(opened, session, origin, **extra)
        seed_messages(opened, session, *({"role": role, "content": content} for role, content in messages))
    seed_messages(opened, "s-tool", {"role": "assistant", "content": "", "tool_calls": json.loads(CALL)})
    opened.messages.compact("s-pack", [NewMessage.from_live({"role": "user", "content": "summary: the hippo went well"})],
                            carried_tail_count=0)
    seed_messages(opened, "s-pack", {"role": "assistant", "content": "after the hippo compaction"})
    yield path, opened
    backend.close()


@pytest.fixture
def central(tmp_path, source):
    (tmp_path / "nas").mkdir()
    store = SearchableStore(tmp_path / "nas" / "central.db", KEYS)
    for session in SESSIONS:
        _push(store, source[0], session)
    yield store
    store.close()


@contextmanager
def _served(store):
    server = listen(store, "127.0.0.1", 0)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def _copy_of(central, folder, as_of_ms, *, now_ms=T0):
    """A page-level copy beside its as-of file, as the process that keeps a fallback leaves them."""
    folder.mkdir()
    path = folder / "central.db"
    with closing(sqlite3.connect(central.path)) as conn, closing(sqlite3.connect(path)) as target:
        conn.backup(target)
    path.chmod(0o444)
    (folder / "as-of.json").write_text(json.dumps({"as_of_ms": as_of_ms}))
    return FallbackCopy(path, KEYS, folder / "as-of.json", now_ms=lambda: now_ms)


def _now():
    return time.time_ns() // 1_000_000


def _reads(receiver, *copies, held=lambda session: False):
    return CentralReads(receiver, copies, *KEY, held)


# ---- the route finds what the source store finds

@pytest.mark.parametrize("built", ["with the pushes", "over a store that held them"])
def test_fixed_queries_find_the_source_stores_own_sessions(tmp_path, source, built):
    """The same hits in the same order, not only the same sessions; whether the index grew with each push or was
    built over a store the plain receiver had filled."""
    path = tmp_path / "central.db"
    store = (SearchableStore if built == "with the pushes" else CentralStore)(path, KEYS)
    for session in SESSIONS:
        _push(store, source[0], session)
    if built != "with the pushes":
        store.close()
        store = SearchableStore(path, KEYS)
    assert len(QUERIES) >= 20
    try:
        with _served(store) as url:
            for query, filters in QUERIES:
                own = source[1].search.search_messages(query, limit=50, **filters)
                sent = {**filters, "sort": filters.get("sort", SearchSort.RELEVANCE).value}
                found = _reads(url).search(query, (), limit=50, **sent)
                assert not found.central.copy
                assert [(hit.session_id, hit.role, hit.snippet, hit.timestamp, hit.source, hit.context)
                        for hit in found.hits] == [
                    (hit.session_id, hit.role, hit.snippet, hit.timestamp, hit.source, hit.context) for hit in own], query
    finally:
        store.close()
    misses = [query for query, filters in QUERIES if not source[1].search.search_messages(query, limit=50, **filters)]
    # past the indexed part of a tool result; in a delegate child, which the substring index leaves out; nowhere
    assert misses == ["deepneedle", "alrusquer", "nosuchword"]


def _whole(store):
    """Whether both indexes hold exactly the rows of the conversations."""
    for table in ("messages_fts", "messages_fts_trigram"):
        store._conn.execute(f"INSERT INTO {table}({table}, rank) VALUES ('integrity-check', 1)")


def test_the_index_follows_a_changed_a_dropped_and_a_replaced_row(tmp_path):
    store = SearchableStore(tmp_path / "central.db", KEYS)
    try:
        host = Host("gpu-box", 7)
        first, second = host.write("u1", "alpha rhino"), host.write("u2", "beta rhino")

        def found(word):
            _whole(store)
            return [hit["snippet"] for hit in store.search({"query": word})["hits"]]

        export = {"session": {"id": host.session, "source": "cli", "started_at": 1.0}}
        assert host.send(store, session_export=export, whole=True)["result"] == "applied"
        assert len(found("rhino")) == 2 and len(found("hin")) == 2
        host.change(first, content="gamma lion")
        host.send(store)
        assert found("alpha") == [] and found("lph") == [] and len(found("lion")) == 1
        host.change(second, active=0)       # rewound: no longer found, though its text did not change
        host.send(store)
        assert found("rhino") == []
        del host.rows[second]
        host.send(store, whole=True)
        host.write("u3", "delta rhino")
        host.send(store)
        assert len(found("rhino")) == 1

        new = Host("ci-box", 8, first_row_id=50)
        new.adopt(dict(store.export_session(host.session), messages=[]))
        new.write("u9", "epsilon lynx")
        assert new.send(store, whole=True, session_export=export)["result"] == "applied"
        assert found("lion") == [] and len(found("lynx")) == 1
        tails = store.search({"query": "rhino"})["tails"]
        assert {(tail["host"], tail["epoch"]) for tail in tails} == {("gpu-box", 7)} and "delta rhino" in str(tails)
        assert store.search({"query": "rhino", "source_filter": ["discord"]})["tails"] == []
        scope = {"source": "cli", "user_id": "someone", "chat_id": "c"}
        assert store.search({"query": "rhino", "sender_scope": scope}) == {"hits": [], "tails": []}
        store._conn.execute("VACUUM")       # an index row is found by its row's place in the store
        assert len(found("lynx")) == 1 and found("lion") == []
    finally:
        store.close()


def test_a_running_search_holds_up_no_push(central, monkeypatch):
    inside, go = threading.Event(), threading.Event()
    real = SearchableStore.search
    monkeypatch.setattr(SearchableStore, "search",
                        lambda self, args: (inside.set(), go.wait(60), real(self, args))[2])
    with _served(central) as url:
        searching = threading.Thread(target=call, args=(url, "search", {"query": "zebra"}, *KEY))
        searching.start()
        try:
            assert inside.wait(20)
            host = Host("ci-box", 1, session="s-new")
            host.write("n1", "pushed during the search")
            assert call(url, "push", host.batch(whole=True), *KEY, timeout_s=10)["result"] == "applied"
        finally:
            go.set()
            searching.join()


# ---- a fallback copy

def test_with_the_receiver_stopped_a_pull_and_a_search_come_from_the_first_reachable_copy(tmp_path, central):
    first, second = (_copy_of(central, tmp_path / name, T0 - age) for name, age in (("one", 9_000), ("two", 4_000)))
    real = _now()
    for copy, age in ((first, 9_000), (second, 4_000)):     # the door checks a call's time by the same clock
        copy._now_ms = _now
        copy._as_of.write_text(json.dumps({"as_of_ms": real - age}))
    with _served(central) as receiver, _served(first) as gone:
        whole = _reads(receiver).pull("s-pack")
        assert (whole.copy, whole.age_ms, whole.door) == (False, 0, receiver)
    with _served(second) as standing:
        reads = _reads(receiver, gone, standing)
        pulled, found = reads.pull("s-pack"), reads.search("hippo", ())
        assert pulled.value == whole.value and pulled.door == found.central.door == standing
        assert pulled.copy and 4_000 <= pulled.age_ms < 60_000
        assert found.central.copy and 4_000 <= found.central.age_ms < 60_000
        assert {hit.session_id for hit in found.hits} == {"s-pack"}
        assert reads.pull("no-such-session").value is None
        second._as_of.unlink()
        assert reads.pull("s-pack").age_ms is None          # nothing vouches for it, and the answer says so
    own = SearchHit(session_id="s-mine", snippet="hippo", timestamp=1.0)
    alone = reads.search("hippo", [own])
    assert alone.hits == (own,) and alone.central is None    # no door at all: the own store still answers
    with pytest.raises(OSError):
        reads.pull("s-pack")


def test_a_write_to_a_fallback_copy_is_refused(tmp_path, central):
    copy = _copy_of(central, tmp_path / "copy", _now(), now_ms=_now())
    before = copy.path.read_bytes()
    host = Host("gpu-box", 9, session="s-disk")
    host.write("n1", "late")
    with _served(copy) as url:
        for name, args in (("push", host.batch(whole=True)), ("keep", {"tail_id": 1}), ("purge", {"older_than_ms": 1 << 40})):
            with pytest.raises(urllib.error.HTTPError) as refused:
                call(url, name, args, *KEY)
            assert refused.value.code == 400 and b"read-only fallback copy" in refused.value.read()
        with pytest.raises(urllib.error.HTTPError) as unsigned:
            call(url, "search", {"query": "zebra"}, "test-1", b"x" * 32)
        assert unsigned.value.code == 401
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        copy._conn.execute("DELETE FROM copy_rows")
    copy.close()
    assert copy.path.read_bytes() == before


def test_a_copy_that_lacks_a_chain_head_is_reported_behind_with_the_session(tmp_path, central):
    host = Host("ci-box", 3, session="s-live")
    host.write("a", "one")
    host.send(central, whole=True)
    copy = _copy_of(central, tmp_path / "copy", T0)

    def ask(store):
        return lambda url, name, args: {"heads": store.heads, "age": copy.age,
                                        "behind": lambda: copy.behind(args["heads"])}[name]()

    later = 2 * _now()
    copy._as_of.write_text(json.dumps({"as_of_ms": later}))
    assert check(ask(central), "receiver", "copy", 0) == []
    host.write("b", "two")
    host.send(central)
    new = Host("ci-box", 1, session="s-new")
    new.write("c")
    new.send(central, whole=True)
    lines = check(ask(central), "receiver", "copy", 0)
    assert len(lines) == 2 and lines[0].startswith("behind: s-live: its chain does not hold the head " + host.head[:12])
    assert lines[1] == "behind: s-new: not in the copy"

    copy._as_of.write_text(json.dumps({"as_of_ms": T0}))        # an old copy: waited for, then said
    ticks = iter(range(100))
    lines = check(ask(central), "receiver", "copy", 3, clock=lambda: next(ticks), sleep=lambda s: None)
    assert "s before the receiver" in lines[0] and len(lines) == 3


# ---- merged with the own store

def test_a_held_session_answers_from_the_own_store_and_any_other_from_the_central_copy():
    def hits(*pairs):
        return [SearchHit(session_id=session, snippet=text, timestamp=at) for session, text, at in pairs]
    local = hits(("held", "newest row", 9.0), ("moved", "an old copy", 2.0), ("unpushed", "only here", 5.0))
    central = hits(("held", "a push ago", 8.0), ("moved", "as it went on", 7.0), ("other", "elsewhere", 6.0))

    def merged(sort, limit=10):
        return [hit.snippet for hit in merge(local, central, lambda session: session == "held",
                                             lambda hit: hit.session_id, lambda hit: hit.timestamp, sort, limit)]
    assert merged("newest") == ["newest row", "as it went on", "elsewhere", "only here"]
    assert merged("oldest") == ["only here", "elsewhere", "as it went on", "newest row"]
    assert merged("relevance", 3) == ["newest row", "as it went on", "only here"]


def _crowded(central, held_rows, far="a walnut " + "and many other words " * 40):
    """A session held here with *held_rows* hits that rank above the one hit, *far*, of a session held elsewhere."""
    for session, rows in (("s-held", [("walnut", n) for n in range(held_rows)]),
                          ("s-far", [(far, 0)])):
        host = Host("gpu-box", 7, session=session)
        for text, n in rows:
            host.write(f"{session}-{n}", text, timestamp=AT + n)
        export = {"session": {"id": session, "source": "cli", "started_at": AT}}
        assert host.send(central, session_export=export, whole=True)["result"] == "applied"


def _held_hits(count):
    return [SearchHit(session_id="s-held", snippet="walnut", timestamp=AT + n) for n in range(count)]


def test_a_page_full_of_held_sessions_hides_no_other_session(central):
    """Prism b8dda6f0d842: the door cuts its page before the hits of the sessions held here are dropped from it."""
    _crowded(central, 25)
    sent = []

    def counted(door, name, args, *key, **options):
        sent.append((name, args.get("limit"), "context" in args.get("fields", ("context",))))
        return call(door, name, args, *key, **options)
    with _served(central) as url:
        reads = CentralReads(url, (), *KEY, lambda session: session == "s-held", call=counted)
        found = reads.search("walnut", _held_hits(20))
        assert [hit.session_id for hit in found.hits[:3]] == ["s-held", "s-far", "s-held"] and len(found.hits) == 20
        assert found.central is not None and not found.cut
        assert [ask for ask in sent if ask[0] == "search"] == [("search", 20, True), ("search", door.MAX_HITS, False)]
        sent.clear()
        assert not reads.search("walnut", _held_hits(20), limit=20, sort="oldest").cut
        assert len(sent) == 2       # by time the own rows are the page's first ones: nothing to ask again


def test_a_page_still_cut_short_after_the_second_ask_says_so(central, monkeypatch):
    _crowded(central, 25)
    monkeypatch.setattr("fabric.search.client.MAX_HITS", 22)
    with _served(central) as url:
        reads = _reads(url, held=lambda session: session == "s-held")
        short = reads.search("walnut", _held_hits(20))
        assert {hit.session_id for hit in short.hits} == {"s-held"} and short.central is not None and short.cut
        real, asked = reads._call, []

        def gone(door, name, *args, **options):
            asked.append(name)
            if asked.count("search") > 1:
                raise OSError("gone")
            return real(door, name, *args, **options)
        reads._call = gone
        monkeypatch.setattr("fabric.search.client.MAX_HITS", door.MAX_HITS)
        kept = reads.search("walnut", _held_hits(20))
        assert asked.count("search") == 2 and kept.cut and kept.hits == short.hits      # the first answer stands


def test_lcm_grep_over_all_sessions_takes_the_same_route(central):
    mine = {"type": "message", "store_id": 4, "session_id": "s-mine", "timestamp": 1.0, "snippet": "hippo"}
    with _served(central) as url:
        reads = _reads(url)
        found = reads.lcm_grep_all({"query": "hippo", "limit": 50}, [mine])
        assert found.hits[-1] is mine and {row["session_id"] for row in found.hits} == {"s-mine", "s-pack"}
        assert all(row["store_id"] is None and row["type"] == "message" for row in found.hits[:-1])
        times = sorted(row["timestamp"] for row in found.hits[:-1])
        some = reads.lcm_grep_all({"query": "hippo", "limit": 50, "time_from": times[2], "time_to": times[4]}, [])
        assert sorted(row["timestamp"] for row in some.hits) == [at for at in times if times[2] <= at <= times[4]]
        with pytest.raises(ValueError, match="conversation_id"):
            reads.lcm_grep_all({"query": "hippo", "conversation_id": "c"}, [])


@pytest.mark.parametrize("config", [None, {}, {"placement": {"sessions": "local"}}, {"placement": {"sessions": "x"}}])
def test_off_makes_no_client_and_no_call(config):
    def never(*args, **options):
        pytest.fail("a call was made")
    assert central_reads(config, "http://nas", [], *KEY, lambda session: True, call=never) is None
    on = central_reads({"placement": {"sessions": "fabric"}}, "http://nas", [], *KEY, lambda session: True)
    assert isinstance(on, CentralReads)


# ---- session_search and lcm_grep on the route (card t_b3e658b5)

GOLDEN = Path(__file__).parent / "fixtures" / "search_tools_off_golden.json"
AT = 1_700_000_000.0
ROWS = {
    "own-old": ("cli", [("user", "the hippo enclosure plan"), ("assistant", "hippo plan written down")]),
    "own-chat": ("discord", [("user", "zebra stripes and the hippo"), ("tool", "hippo tool output")]),
    "own-cron": ("cron", [("user", "nightly hippo report")]),
}
SEARCHES = [
    {"query": "hippo"}, {"query": "hippo", "sort": "newest", "limit": 5}, {"query": "hippo", "detail": "full"},
    {"query": "hippo", "role_filter": "user,assistant,tool", "sort": "oldest"}, {"query": "zebra elephant"},
    {"query": "nosuchword"}, {"query": "hippo", "session_id": "own-old"}, {"query": "hippo", "after": "2024-01-01"},
    {"session_id": "own-chat"}, {"session_id": "elsewhere"}, {},
]
GREPS = [
    {"query": "hippo", "session_scope": "all"}, {"query": "hippo", "session_scope": "all", "sort": "relevance", "limit": 2},
    {"query": "hippo zebra", "session_scope": "all", "match": "any"}, {"query": "hippo"},
    {"query": "hippo", "session_scope": "session", "session_id": "own-chat"},
    {"query": "hippo", "session_scope": "session", "session_id": "elsewhere"},
    {"query": "hippo", "session_scope": "all", "mode": "hybrid"}, {"query": "hippo", "session_scope": "all", "mode": "x"},
    {"query": "", "session_scope": "all"}, {"query": "hippo", "session_scope": "all", "time_from": AT + 100},
]


@pytest.fixture
def own(monkeypatch):
    """This computer's own state.db, in the test's home, its sessions begun at ``AT``."""
    with open_persistence(profile_scope(home=get_hermes_home()), eager=True) as handle:
        for n, (session, (origin, rows)) in enumerate(ROWS.items()):
            with monkeypatch.context() as then:
                then.setattr(time, "time", lambda n=n: AT + 100 * n)
                seed_session(handle, session, origin)
            seed_messages(handle, session, *({"role": role, "content": text, "timestamp": AT + 100 * n + i}
                                             for i, (role, text) in enumerate(rows)))
        yield handle


class _Agent:
    """What ``bind_engine_host`` holds weakly; nothing here reads the owner."""


@pytest.fixture
def engine():
    home = get_hermes_home()
    made = LCMEngine(config=LCMConfig(database_path=str(home / "lcm.db")), hermes_home=str(home))
    for n, (session, (_, rows)) in enumerate(ROWS.items()):
        made._store.append_batch(session, [{"role": role, "content": text, "timestamp": AT + 100 * n + i}
                                           for i, (role, text) in enumerate(rows)])
    made._session_id = "own-old"
    agent = _Agent()
    agent.context_compressor = made
    bind_engine_host(agent, lambda owner: pytest.fail("no compressor is asked for"))     # as every agent does
    yield made
    made.shutdown()


def _config(*doors, mode="fabric", **more):
    home = get_hermes_home()
    (home / "keys.json").write_text(json.dumps({KEY[0]: KEY[1].hex()}))
    copy = {"receiver": doors[0], "copies": list(doors[1:]), "keys": str(home / "keys.json")} if doors else None
    (home / "config.yaml").write_text(yaml.safe_dump(
        {"placement": {"sessions": mode}, "fabric": {"central_copy": copy}, **more}))


def _search(own, **args):
    return json.loads(session_search(persistence=own, **args))


def _grep(engine, **args):
    return json.loads(lcm_tools.lcm_grep({"query": "hippo", "session_scope": "all", **args}, engine=engine))


def _sessions(answer):
    return {row["session_id"] for row in answer["results"]}


def _dead():
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{closed.getsockname()[1]}"


# ---- off

def _outputs(own, engine):
    return {"session_search": [session_search(persistence=own, current_session_id="now", **args) for args in SEARCHES],
            "lcm_grep": [lcm_tools.lcm_grep(dict(args), engine=engine) for args in GREPS]}


@pytest.mark.parametrize("tool", ["session_search", "lcm_grep"])
@pytest.mark.parametrize("mode", [None, "local", "Fabric "])
def test_off_answers_are_those_of_the_base_commit_and_nothing_is_sent(own, engine, monkeypatch, tool, mode):
    """The golden file holds ``_outputs`` as the commit before the central route (864f5a3cdb0) gave them."""
    monkeypatch.setattr(service, "call", lambda *a, **k: pytest.fail("a call was made"))
    if mode is not None:
        _config("http://nas", mode=mode)
    assert _outputs(own, engine)[tool] == json.loads(GOLDEN.read_text(encoding="utf-8"))[tool]


# ---- on

def test_both_tools_find_another_computers_sessions_beside_the_own_ones(own, engine, central):
    with _served(central) as url:
        _config(url)
        found, rows = _search(own, query="hippo", limit=10), _grep(engine, limit=50)
        assert "s-parts" in _sessions(_grep(engine, query="giraffe zebra", match="any", limit=50))
        tool = _search(own, query="degraded", role_filter="user,tool", sort="newest")
    assert _sessions(found) == {"own-old", "own-chat", "own-cron", "s-pack"}
    theirs = next(row for row in found["results"] if row["session_id"] == "s-pack")
    assert "hippo" in theirs["snippet"] and theirs["detail"] == "central_copy" and theirs["match_message_id"] is None
    assert "link" not in theirs and "another computer holds" in found["central_copy"]
    assert all(row["link"] for row in found["results"] if row is not theirs)
    assert _sessions(rows) == {"own-old", "own-chat", "own-cron", "s-pack"} and "central_copy" not in rows
    assert all((row["store_id"] is None) == (row["session_id"] == "s-pack") for row in rows["results"])
    assert rows["total_results"] == len(rows["results"])
    assert _sessions(tool) == {"s-tool"}


def test_only_the_own_rows_of_a_session_held_here_count_until_it_went_on_elsewhere(own, engine, central, source):
    seed_session(source[1], "own-chat", "discord")
    seed_messages(source[1], "own-chat", {"role": "user", "content": "hippo as the copy has it", "timestamp": AT + 50})
    _push(central, source[0], "own-chat")
    with _served(central) as url:
        _config(url)
        here = [row for row in _grep(engine, limit=50)["results"] if row["session_id"] == "own-chat"]
        assert here and all(row["store_id"] is not None for row in here)
        entry = next(row for row in _search(own, query="hippo", limit=10)["results"] if row["session_id"] == "own-chat")
        assert entry["match_message_id"] is not None

        seed_session(own, "moved", "cli")
        seed_messages(own, "moved", {"role": "user", "content": "hippo before the move", "timestamp": AT})
        seed_session(source[1], "moved", "cli")
        seed_messages(source[1], "moved", {"role": "user", "content": "hippo before the move", "timestamp": AT},
                      {"role": "user", "content": "hippo after the move", "timestamp": time.time() + 60})
        _push(central, source[0], "moved")
        entry = next(row for row in _search(own, query="hippo", limit=10, sort="newest")["results"]
                     if row["session_id"] == "moved")
        assert "after the move" in entry["snippet"]


def test_lcm_grep_in_one_session_asks_only_for_one_that_is_not_here(own, engine, central, monkeypatch):
    with _served(central) as url:
        _config(url)
        there = _grep(engine, session_scope="session", session_id="s-pack", limit=50)
        assert there["results"] and _sessions(there) == {"s-pack"}
        monkeypatch.setattr(service, "call", lambda *a, **k: pytest.fail("a call was made"))
        assert _sessions(_grep(engine, session_scope="session", session_id="own-chat")) == {"own-chat"}
        assert _sessions(_grep(engine, session_scope="current")) == {"own-old"}


def test_a_fallback_copys_age_is_in_the_answer(own, engine, central, tmp_path):
    copy = _copy_of(central, tmp_path / "copy", T0)
    copy._now_ms = _now
    copy._as_of.write_text(json.dumps({"as_of_ms": _now() - 40_000}))
    with _served(copy) as url:
        _config(_dead(), url)
        for answer in (_search(own, query="hippo", limit=10), _grep(engine, limit=50)):
            assert "s-pack" in _sessions(answer)
            assert "fallback copy that is 4" in answer["central_copy"] and "s old" in answer["central_copy"]
        copy._as_of.unlink()
        assert "of unknown age" in _grep(engine)["central_copy"]


LOCAL_ONLY = "from this computer's own store only"


def test_with_no_door_the_answer_is_the_own_stores_and_says_so(own, engine):
    _config(_dead(), _dead())
    found, nothing, rows = _search(own, query="hippo", limit=10), _search(own, query="nosuchword"), _grep(engine)
    assert _sessions(found) == _sessions(rows) == set(ROWS)
    assert all(LOCAL_ONLY in answer["central_copy"] for answer in (found, nothing, rows))
    _config()
    assert "fabric.central_copy is not set" in _grep(engine)["central_copy"]


def test_a_refused_call_is_the_own_stores_answer_too(own, engine, central):
    with _served(central) as url:
        _config(url)
        (get_hermes_home() / "keys.json").write_text(json.dumps({KEY[0]: "00" * 32}))
        answer = _search(own, query="hippo", limit=10)
    assert _sessions(answer) == set(ROWS) and "401" in answer["central_copy"] and LOCAL_ONLY in answer["central_copy"]


@pytest.mark.parametrize("hangs_at", ["age", "search"])
def test_a_door_that_hangs_costs_one_wait_for_the_whole_call(own, engine, monkeypatch, hangs_at):
    assert central_search.WAIT_S == 10.0
    monkeypatch.setattr(central_search, "WAIT_S", 0.5)

    over = threading.Event()

    def slow(door, name, args, key_id, key, *, timeout_s):
        if name == hangs_at:
            over.wait(30)       # does not heed its timeout, as a slow name lookup would not
        return {"copy": False, "age_ms": 0}
    monkeypatch.setattr(service, "call", slow)
    _config("http://nas", "http://one", "http://two")
    for ask in (lambda: _search(own, query="hippo", limit=10, role_filter="user,assistant,tool"), lambda: _grep(engine)):
        started = time.monotonic()
        answer = ask()
        assert time.monotonic() - started < 3
        assert _sessions(answer) == set(ROWS) and "within 0.5 s" in answer["central_copy"]
    over.set()


def _there(central, source, session, *rows, origin="cli"):
    """A session another computer holds and has pushed; each row is (role, text) or a whole message."""
    seed_session(source[1], session, origin)
    seed_messages(source[1], session, *(row if isinstance(row, dict) else {"role": row[0], "content": row[1]}
                                        for row in rows))
    _push(central, source[0], session)


def test_a_central_hit_binds_the_turn_to_its_stored_data_use_or_is_left_out(own, engine, central, source, monkeypatch):
    invoice = {"role": "tool", "tool_call_id": "c1", "content": "walnut invoice from Acme"}
    stamp_data_use(invoice, ["no_training"])
    _there(central, source, "s-mail", ("user", "find the walnut bill"), invoice)
    _there(central, source, "s-plain", ("user", "a walnut table"))
    asks = [lambda: _search(own, query="walnut invoice", role_filter="tool"), lambda: _grep(engine, query="walnut invoice")]
    real = service.call

    def no_pull(door, name, *args, **options):
        if name == "session":
            raise OSError("gone")
        return real(door, name, *args, **options)
    with _served(central) as url:
        _config(url)
        for ask in asks:
            with collect_data_use() as sink:
                answer = ask()
            assert _sessions(answer) == {"s-mail"} and sink == {"no_training"} and "data_use" not in json.dumps(answer)
        with collect_data_use() as sink:
            assert _sessions(_search(own, query="walnut table")) == {"s-plain"}
            assert _sessions(_grep(engine, query="walnut table")) == {"s-plain"}
        assert sink == set()
        monkeypatch.setattr(service, "call", no_pull)
        for ask in asks:
            with collect_data_use() as sink:
                answer = ask()
            assert answer["results"] == [] and sink == set() and "1 matching message" in answer["central_copy"]
            assert LOCAL_ONLY not in answer["central_copy"]


def test_a_carried_copy_of_a_row_binds_the_turn_too(central):
    """A hit carries the time of its message's first copy; the requirement can be on a later one."""
    host = Host("ci-box", 1, session="s-carried")
    host.write("m1", "walnut", timestamp=5.0, active=0, compacted=1)
    host.write("m1", "walnut", timestamp=9.0, display_metadata=json.dumps({"data_use": ["zero_retention"]}))
    host.write("m2", "other", timestamp=6.0, display_metadata=json.dumps({"data_use": ["no_training"]}))
    host.send(central, whole=True)
    with _served(central) as url:
        _config(url)
        asked = central_search.central_search({"placement": {"sessions": "fabric"}, "fabric": {"central_copy": {
            "receiver": url, "keys": str(get_hermes_home() / "keys.json")}}}, lambda session: None)
        asked.ask(lambda reads: [reads.search("walnut", ())])
        assert central_search.data_use(asked.stored_rows("s-carried", 5.0, ">>>walnut<<<")) == {"zero_retention"}
        assert asked.stored_rows("s-carried", 7.0, "walnut") == [] and "1 matching message" in asked.line
        assert asked.stored_rows("s-carried", 5.0, "the row's earlier text") == [] and "2 matching message" in asked.line


def test_a_hit_is_left_out_when_another_door_gave_its_row(tmp_path, own, engine, central, source, monkeypatch):
    """That door's row can be an older one, from before the row said what its text may be used for."""
    _there(central, source, "s-mail", ("user", "the walnut bill"))
    copy = _copy_of(central, tmp_path / "copy", T0)
    copy._now_ms = _now
    real = service.call
    with _served(central) as receiver, _served(copy) as fallback:
        _config(receiver, fallback)

        def gone_after_the_search(door, name, *args, **options):
            if name == "session" and door == receiver:
                raise OSError("gone")
            return real(door, name, *args, **options)
        monkeypatch.setattr(service, "call", gone_after_the_search)
        for answer in (_search(own, query="walnut"), _grep(engine, query="walnut")):
            assert answer["results"] == [] and "1 matching message" in answer["central_copy"]


def test_lcm_grep_for_all_words_is_never_widened_to_any(own, engine, central, source, monkeypatch):
    engine._store.append_batch("own-old", [{"role": "user", "content": "walnut lantern", "timestamp": AT + 9}])
    _there(central, source, "s-part", ("user", "a walnut table"), ("tool", "a walnut stool"))
    with _served(central) as url:
        _config(url)
        for query in ("walnut lantern", "walnut-lantern", "walnut AND lantern", "walnut/lantern"):
            assert "s-part" not in _sessions(_grep(engine, query=query, limit=50)), query
        assert _sessions(_grep(engine, query="walnut OR lantern")) == set()     # its own store reads OR as a word
        assert _sessions(_grep(engine, query="walnut OR lantern", role="tool")) == set()      # the tool route too
        assert _sessions(_grep(engine, query="walnut lantern", match="any", limit=50)) == {"own-old", "s-part"}
        assert _sessions(_grep(engine, query="walnut NOT table", match="any", limit=50)) == {"own-old", "s-part"}
        _there(central, source, "s-both", ("user", "the lantern on the walnut table"))
        assert _sessions(_grep(engine, query="walnut lantern", limit=50)) == {"own-old", "s-both"}
        assert "s-cjk" in _sessions(_grep(engine, query="修改"))
        monkeypatch.setattr(service, "call", lambda *a, **k: pytest.fail("a call was made"))
        for query, why in (("修改 配置", "Chinese"), ("walnut " * 400, "too long")):
            answer = _grep(engine, query=query)
            assert LOCAL_ONLY in answer["central_copy"] and why in answer["central_copy"]


def test_an_exact_match_elsewhere_is_not_crowded_out_by_own_rows_with_one_of_the_words(own, central, source):
    for n in range(4):
        seed_session(own, f"own-{n}", "cli")
        seed_messages(own, f"own-{n}", {"role": "user", "content": f"walnut note {n}"})
    with _served(central) as url:
        _config(url)
        partial = _search(own, query="walnut lantern")
        assert len(partial["results"]) == 3 and "s-both" not in _sessions(partial)      # nobody holds both words
        _there(central, source, "s-both", ("user", "the lantern on the walnut table"))
        assert _sessions(_search(own, query="walnut lantern")) == {"s-both"}
        _there(central, source, "s-tooled", ("tool", "lantern and walnut, both on the bill"))
        assert _sessions(_search(own, query="walnut lantern", role_filter="user,tool")) == {"s-both", "s-tooled"}
    _config(_dead())
    offline = _search(own, query="walnut lantern")
    assert offline["results"] == partial["results"] and LOCAL_ONLY in offline["central_copy"]


def test_what_any_role_shows_of_a_session_decides_who_holds_it_for_all_of_them(own, central, source):
    seed_session(own, "moved", "cli")
    seed_messages(own, "moved", {"role": "user", "content": "walnut before", "timestamp": AT})
    _there(central, source, "moved", {"role": "user", "content": "walnut before", "timestamp": AT},
           {"role": "tool", "tool_call_id": "c1", "content": "walnut after", "timestamp": time.time() + 60})
    with _served(central) as url:
        _config(url)
        entry, = _search(own, query="walnut", role_filter="user,tool")["results"]
    assert entry["detail"] == "central_copy"        # not the own store's old row, which the user search met first


def test_an_earlier_search_on_another_computer_is_no_result(own, central, source):
    def called(name, arguments):
        return {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}]}
    _there(central, source, "s-asked", called("session_search", {"query": "walnut"}))
    _there(central, source, "s-did", called("write_file", {"path": "walnut.md"}))
    with _served(central) as url:
        _config(url)
        answer = _search(own, query="walnut")
    assert _sessions(answer) == {"s-did"} and "left out" not in answer["central_copy"]


def test_lcm_grep_asks_for_a_session_its_own_archive_lacks(own, engine, central):
    seed_session(own, "s-pack", "cli")      # in this computer's state.db, never taken into its lcm.db
    seed_messages(own, "s-pack", {"role": "user", "content": "hippo", "timestamp": time.time() + 60})
    with _served(central) as url:
        _config(url)
        assert _sessions(_grep(engine, session_scope="session", session_id="s-pack")) == {"s-pack"}
        assert "s-pack" in _sessions(_grep(engine, limit=50))


def test_lcm_grep_counts_and_reaches_what_lies_past_the_limit(own, engine, central, source):
    for n in range(3):
        engine._store.append_batch("held", [{"role": "user", "content": "walnut", "timestamp": AT + n}])
    _there(central, source, "held", *({"role": "user", "content": "walnut", "timestamp": AT + n} for n in range(3)))
    _there(central, source, "far", ("user", "a walnut " + "and many other words " * 40))
    with _served(central) as url:
        _config(url)
        answer = _grep(engine, query="walnut", sort="relevance", limit=2)
        assert [row["session_id"] for row in answer["results"]] == ["held", "far"] and answer["total_results"] == 4
        assert _grep(engine, query="walnut", sort="relevance", limit=1)["total_results"] == 4


def _asks_of_a_crowded_store(own, engine, central, **crowded):
    _crowded(central, 400, **crowded)
    seed_session(own, "s-held", "cli")
    rows = [{"role": "user", "content": "walnut", "timestamp": AT + n} for n in range(400)]
    seed_messages(own, "s-held", *rows)
    engine._store.append_batch("s-held", rows)
    return [lambda: _search(own, query="walnut"), lambda: _grep(engine, query="walnut", sort="relevance")]


def test_both_tools_say_when_own_sessions_crowd_the_central_answer(own, engine, central, monkeypatch):
    """Own sessions with more hits than the central copy gives in one answer: the tools find what lies behind them, or
    say that something may."""
    asks = _asks_of_a_crowded_store(own, engine, central)
    with _served(central) as url:
        _config(url)
        for ask in asks:
            answer = ask()
            assert _sessions(answer) == {"s-held", "s-far"} and "may be missing" not in answer.get("central_copy", "")
        monkeypatch.setattr("fabric.search.client.MAX_HITS", 350)
        for ask in asks:
            answer = ask()
            assert _sessions(answer) == {"s-held"} and "may be missing" in answer["central_copy"]


@pytest.mark.parametrize("second_ask", ["hangs", "is refused", "is dropped"])
def test_a_failed_second_ask_costs_no_hit_of_the_first(tmp_path, own, engine, central, monkeypatch, second_ask):
    """Prism 08daa1ecdbbb: the first page's hit is still shown, which takes a pull of its session in the same time and
    from the same door."""
    asks = _asks_of_a_crowded_store(own, engine, central, far="walnut walnut walnut")
    copy = _copy_of(central, tmp_path / "copy", T0)
    real, over, failed = service.call, threading.Event(), []
    if second_ask == "hangs":
        monkeypatch.setattr(central_search, "WAIT_S", 4.0)
    with _served(central) as receiver, _served(copy) as fallback:
        _config(receiver, fallback)

        def failing(at, name, args, *key, **options):
            if name == "search" and args["limit"] == door.MAX_HITS and at == receiver:
                failed.append(name)
                if second_ask == "hangs":
                    over.wait(30)
                raise urllib.error.HTTPError(at, 400, "fields: unknown argument", None, None) \
                    if second_ask == "is refused" else OSError("gone")
            return real(at, name, args, *key, **options)
        monkeypatch.setattr(service, "call", failing)
        try:
            for n, ask in enumerate(asks, start=1):
                answer = ask()
                assert len(failed) == n and _sessions(answer) == {"s-held", "s-far"}
                assert "may be missing" in answer["central_copy"] and "left out" not in answer["central_copy"]
        finally:
            over.set()


def test_a_later_search_of_the_same_call_does_not_unsay_that_hits_may_be_missing(own, central):
    with _served(central) as url:
        _config(url)
        asked = central_search.central_search({"placement": {"sessions": "fabric"}, "fabric": {"central_copy": {
            "receiver": url, "keys": str(get_hermes_home() / "keys.json")}}}, lambda session: None)
        for cut in (True, False):       # all of the words, then any of them
            asked.ask(lambda reads: [Found((), (), Answer({}, url, False, 0), cut)])
            assert "may be missing" in asked.line


def test_an_own_row_past_the_limit_takes_the_place_of_a_session_that_moved(own, engine, central, source):
    rows = [{"role": "user", "content": f"walnut {n}", "timestamp": AT + 10 + n} for n in range(2)]
    engine._store.append_batch("moved", rows)
    engine._store.append_batch("stayed", [{"role": "user", "content": "walnut", "timestamp": AT}])
    _there(central, source, "moved", {"role": "user", "content": "walnut elsewhere", "timestamp": AT + 50})
    with _served(central) as url:
        _config(url)
        answer = _grep(engine, query="walnut", limit=2)
    assert [row["session_id"] for row in answer["results"]] == ["moved", "stayed"] and answer["total_results"] == 2


# ---- who may ask

def test_lcm_grep_asks_nothing_when_the_profiles_config_cannot_be_read(own, engine, monkeypatch, tmp_path):
    """The file may limit recall to the sender; what an administrator's file says of the fabric does not lift that."""
    managed = tmp_path / "managed"
    managed.mkdir()
    _config("http://nas")
    (managed / "config.yaml").write_text((get_hermes_home() / "config.yaml").read_text())
    (get_hermes_home() / "config.yaml").write_text("group_sessions: {recall_scope: sender\n")
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    monkeypatch.setattr(service, "call", lambda *a, **k: pytest.fail("a call was made"))
    assert _sessions(_grep(engine)) == set(ROWS)


def test_a_caller_limited_to_less_than_every_session_does_not_get_more(own, engine, central, monkeypatch):
    with _served(central) as url:
        _config(url)
        assert LOCAL_ONLY in _search(own, query="hippo", profile="default")["central_copy"]
        with monkeypatch.context() as confined:
            confined.setattr("tools.session_search_tool._cross_profile_reads_confined", lambda *policy: True)
            for answer in (_search(own, query="hippo", limit=10), _grep(engine)):
                assert "s-pack" not in _sessions(answer) and LOCAL_ONLY in answer["central_copy"]
        _config(url, group_sessions={"recall_scope": "sender"})
        assert "s-pack" not in _sessions(_grep(engine)) and "s-pack" in _sessions(_search(own, query="hippo", limit=10))
        monkeypatch.setenv("HERMES_SESSION_PLATFORM", "telegram")
        monkeypatch.setenv("HERMES_SESSION_CHAT_TYPE", "group")
        monkeypatch.setenv("HERMES_SESSION_CHAT_ID", "-1")
        monkeypatch.setenv("HERMES_SESSION_ACTOR_ID", "7")
        assert _sessions(_search(own, query="hippo", limit=10)) == set()


@pytest.mark.parametrize("role, text, secret", [
    ("tool", "DB_PASSWORD=" + " " * 45 + "VioletCabin73! walnut", "VioletCabin73"),
    ("user", "walnut token ghp_" + "A1b2C3d4" * 5 + " end", "A1b2C3d4"),
])
def test_a_central_snippet_is_cut_from_the_masked_row(own, engine, central, source, role, text, secret):
    """The store cuts its snippet from the row as it is, so a cut can take the label off a key."""
    _there(central, source, "s-key", {"role": role, "content": text, **({"tool_call_id": "c1"} if role == "tool" else {})})
    with _served(central) as url:
        _config(url)
        for answer in (_search(own, query="walnut", role_filter=role), _grep(engine, query="walnut", role=role)):
            assert _sessions(answer) == {"s-key"} and "walnut" in answer["results"][0]["snippet"]
            assert secret not in json.dumps(answer)
