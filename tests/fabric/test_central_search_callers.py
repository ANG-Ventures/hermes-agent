"""``session_search`` and ``lcm_grep`` over the central copy (card t_b3e658b5): what the tools answer when the profile is
on the fabric, when the receiver is gone or slow, and that nothing changes while it is not."""
from __future__ import annotations

import json
import socket
import time
from pathlib import Path

import pytest
import yaml

from hermes_constants import get_hermes_home
from fabric.receiver import service
from persistence_assembly import open_persistence, profile_scope
from plugins.context_engine.lcm import tools as lcm_tools
from plugins.context_engine.lcm.config import LCMConfig
from plugins.context_engine.lcm.engine import LCMEngine
from tests.fabric.test_central_search import (  # noqa: F401 -- fixtures
    KEY, T0, _copy_of, _now, _own_call_table, _push, _served, central, source,
)
from tests.fixtures.storage_seed import seed_messages, seed_session
from tools import central_search
from tools.session_search_tool import session_search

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


@pytest.fixture
def engine():
    home = get_hermes_home()
    made = LCMEngine(config=LCMConfig(database_path=str(home / "lcm.db")), hermes_home=str(home))
    for n, (session, (_, rows)) in enumerate(ROWS.items()):
        made._store.append_batch(session, [{"role": role, "content": text, "timestamp": AT + 100 * n + i}
                                           for i, (role, text) in enumerate(rows)])
    made._session_id = "own-old"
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

def test_both_tools_find_another_computers_sessions_beside_the_own_ones(own, engine, central):  # noqa: F811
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


def test_only_the_own_rows_of_a_session_held_here_count_until_it_went_on_elsewhere(own, engine, central, source):  # noqa: F811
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


def test_lcm_grep_in_one_session_asks_only_for_one_that_is_not_here(own, engine, central, monkeypatch):  # noqa: F811
    with _served(central) as url:
        _config(url)
        there = _grep(engine, session_scope="session", session_id="s-pack", limit=50)
        assert there["results"] and _sessions(there) == {"s-pack"}
        monkeypatch.setattr(service, "call", lambda *a, **k: pytest.fail("a call was made"))
        assert _sessions(_grep(engine, session_scope="session", session_id="own-chat")) == {"own-chat"}
        assert _sessions(_grep(engine, session_scope="current")) == {"own-old"}


def test_a_fallback_copys_age_is_in_the_answer(own, engine, central, tmp_path):  # noqa: F811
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


def test_a_refused_call_is_the_own_stores_answer_too(own, engine, central):  # noqa: F811
    with _served(central) as url:
        _config(url)
        (get_hermes_home() / "keys.json").write_text(json.dumps({KEY[0]: "00" * 32}))
        answer = _search(own, query="hippo", limit=10)
    assert _sessions(answer) == set(ROWS) and "401" in answer["central_copy"] and LOCAL_ONLY in answer["central_copy"]


@pytest.mark.parametrize("hangs_at", ["age", "search"])
def test_a_door_that_hangs_costs_one_wait_for_the_whole_call(own, engine, monkeypatch, hangs_at):
    assert central_search.WAIT_S == 10.0
    monkeypatch.setattr(central_search, "WAIT_S", 0.5)

    def slow(door, name, args, key_id, key, *, timeout_s):
        if name == hangs_at:
            time.sleep(5)       # does not heed its timeout, as a slow name lookup would not
        return {"copy": False, "age_ms": 0}
    monkeypatch.setattr(service, "call", slow)
    _config("http://nas", "http://one", "http://two")
    for ask in (lambda: _search(own, query="hippo", limit=10, role_filter="user,assistant,tool"), lambda: _grep(engine)):
        started = time.monotonic()
        answer = ask()
        assert time.monotonic() - started < 3
        assert _sessions(answer) == set(ROWS) and "within 0.5 s" in answer["central_copy"]


# ---- who may ask

def test_a_caller_limited_to_less_than_every_session_does_not_get_more(own, engine, central, monkeypatch):  # noqa: F811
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


@pytest.mark.parametrize("stored, shown", [
    ("...Zq8vN2kLmT4xWc7RbY1pHs6D is the >>>hippo<<< key...", "...... is the hippo key..."),
    (">>>hippo<<< feeding at noon", "hippo feeding at noon"),
    ("...修改>>>服务端<<<的配置...", "...修改服务端的配置..."), (None, ""),
])
def test_a_central_snippet_shows_no_piece_of_a_cut_key(stored, shown):
    assert central_search.shown_snippet(stored) == shown
    whole = "token >>>ghp<<<_" + "A1b2C3d4" * 5 + " end"
    assert "A1b2C3d4A1b2" not in central_search.shown_snippet(whole)
