"""``group_sessions.recall_scope: sender`` holds for the ``lcm_*`` tools as it does for ``session_search``.

One agent, invented people: Kim and Dana each have a staff chat on a group platform, the owner a private chat.
"""
import gc
import json
import os
from functools import partial
from types import SimpleNamespace

import pytest

from agent.context_engine.contract import EngineHost
from agent.context_engine.host import bind_engine_host
from persistence_assembly import open_persistence, profile_scope
from plugins.context_engine.lcm import _pre_llm_context, schemas, tools as lcm_tools
from plugins.context_engine.lcm.config import LCMConfig
from plugins.context_engine.lcm.dag import SummaryNode
from plugins.context_engine.lcm.engine import LCMEngine
from plugins.context_engine.lcm.vector_store import EmbeddingIdentity, VectorStore
from tests.fixtures.storage_seed import seed_messages, seed_session
from tools.session_search_tool import session_search
from hermes_constants import get_hermes_home

KIM = {"user_id": "u-kim", "chat_id": "room-kim", "chat_type": "group"}
DANA = {"user_id": "u-dana", "chat_id": "room-dana", "chat_type": "group"}
OWNER = {"user_id": "u-owner", "chat_id": "u-owner", "chat_type": "dm"}
SESSIONS = {"kim-old": KIM, "dana-old": DANA, "owner-old": OWNER, "unknown-old": {}}
CALLERS = {"kim-now": KIM, "dana-now": DANA, "owner-now": OWNER}
EVERYONE = set(SESSIONS)
SENDER = "group_sessions:\n  recall_scope: sender\n"


@pytest.fixture(autouse=True)
def _no_ambient_turn(monkeypatch):
    for name in [n for n in os.environ if n.startswith("HERMES_SESSION_")]:
        monkeypatch.delenv(name)


@pytest.fixture
def db(tmp_path):
    with open_persistence(profile_scope(home=tmp_path), eager=True) as handle:
        for session, origin in (SESSIONS | CALLERS).items():
            seed_session(handle, session, "slack", **origin)
            if session in SESSIONS:
                seed_messages(handle, session, {"role": "user", "content": f"the parrot secret of {session}"})
        yield handle


@pytest.fixture
def engine(db):
    home = get_hermes_home()
    made = LCMEngine(config=LCMConfig(database_path=str(home / "lcm.db")), hermes_home=str(home))
    for session in SESSIONS:
        made._store.append_batch(session, [{"role": "user", "content": f"the parrot secret of {session}"}])
    agent = SimpleAgent(context_compressor=made, persistence=db, session_id="")
    bind_engine_host(agent, lambda owner: pytest.fail("no compressor is asked for"))
    made.ask_as = partial(_ask_as, made, agent)
    yield made
    made.shutdown()


class SimpleAgent(SimpleNamespace):
    """What ``bind_engine_host`` holds weakly."""


def _ask_as(engine, agent, caller):
    agent.session_id = engine._session_id = caller
    return lambda tool, **args: json.loads(engine.handle_tool_call(tool, args))


def _config(text):
    (get_hermes_home() / "config.yaml").write_text(text, encoding="utf-8")


def _store_id(engine, session):
    return engine._store.get_session_messages(session)[0]["store_id"]


def _reach(engine, caller):
    """The old chats *caller* reaches, by each tool."""
    ask = engine.ask_as(caller)
    grep = {"query": "parrot", "session_scope": "all", "limit": 20}
    return {
        "grep": {hit["session_id"] for hit in ask("lcm_grep", **grep)["results"]},
        "grep any": {hit["session_id"] for hit in ask("lcm_grep", match="any", **grep)["results"]},
        "grep like": {hit["session_id"] for hit in ask("lcm_grep", **grep | {"query": "parrot \U0001f99c"})["results"]},
        "grep hybrid": {hit["session_id"] for hit in ask("lcm_grep", mode="hybrid", **grep)["results"]},
        "grep one": {s for s in SESSIONS if ask("lcm_grep", query="parrot", session_scope="session", session_id=s)["results"]},
        "load": {s for s in SESSIONS if ask("lcm_load_session", session_id=s)["messages"]},
        "expand": {s for s in SESSIONS if "content" in ask("lcm_expand", store_id=_store_id(engine, s))},
        "recall": {hit["session_id"] for hit in ask("lcm_recall", query="parrot", limit=20)["hits"]},
        "recall quotes": {hit["session_id"] for hit in ask("lcm_recall", query="parrot", limit=20, detail="answer_ready")["hits"]},
    }


@pytest.mark.parametrize("config, caller, expected", [
    ("", "kim-now", EVERYONE),  # default `shared`: today's behaviour
    (SENDER, "kim-now", {"kim-old"}),
    (SENDER, "dana-now", {"dana-old"}),
    (SENDER, "owner-now", EVERYONE),  # `sender` limits group chats only, in session_search too
    (SENDER + "  recall_operators: [unterminated\n", "kim-now", {"kim-old"}),  # unreadable config
])
def test_every_lcm_tool_reaches_what_session_search_reaches(engine, db, config, caller, expected):
    _config(config)
    reached = _reach(engine, caller)
    assert reached == dict.fromkeys(reached, expected)
    found = json.loads(session_search(query="parrot", limit=10, persistence=db, current_session_id=caller))
    assert {hit["session_id"] for hit in found["results"]} == expected


def test_no_lcm_tool_names_another_chat_to_a_limited_caller(engine):
    _config(SENDER)
    node = engine._dag.add_node(SummaryNode(session_id="dana-old", summary="the parrot secret of dana-old",
                                            source_ids=[_store_id(engine, "dana-old")]))
    ask = engine.ask_as("kim-now")
    asked = {"query": "parrot", "question": "parrot secret", "prompt": "parrot secret", "period": "all",
             "node_id": node, "session_scope": "all", "scope": "all", "session_id": "dana-old"}
    named = {}
    offered = [value for value in vars(schemas).values() if isinstance(value, dict) and "parameters" in value]
    for schema in offered:  # every tool the engine answers, advertised or not
        takes = schema["parameters"]["properties"]
        answer = json.dumps(ask(schema["name"], **{name: value for name, value in asked.items() if name in takes}))
        named[schema["name"]] = "secret of dana-old" in answer
    assert {"lcm_grep", "lcm_recall", "lcm_expand", "lcm_describe"} <= set(named)
    assert not any(named.values()), named


def test_the_chat_being_answered_stays_readable(engine):
    # A thread several people share is stored under whoever began it; its own compacted history is still its context.
    _config(SENDER)
    assert "content" in engine.ask_as("unknown-old")("lcm_expand", store_id=_store_id(engine, "unknown-old"))


def test_without_a_session_store_no_other_chat_opens(engine):
    _config(SENDER)
    agent = SimpleAgent(context_compressor=engine, persistence=None, session_id="owner-now")
    bind_engine_host(agent, lambda owner: None)
    assert engine.ask_as("owner-now")("lcm_load_session", session_id="dana-old")["messages"] == []


def test_an_isolated_engine_is_refused_an_answer():
    with pytest.raises(RuntimeError):
        EngineHost(lambda: None, None, object()).recall_filter()


def test_a_limited_search_leaves_the_engines_connection_open(engine):
    _config(SENDER)
    engine.ask_as("kim-now")("lcm_grep", query="parrot", session_scope="all")
    gc.collect()
    assert engine._store.get_session_count("dana-old") == 1


class _Vectors:
    """Every text has the same vector, so only the scope can leave a chat out."""

    provider_id, model_id, dim = "fake", "fake-model", 2

    def embed_query(self, text):
        return [1.0, 0.0]


def _embed(engine):
    """A summary node and a chunk vector for each old chat."""
    vectors = VectorStore(engine._store.db_path, config=engine._config)
    kinds = {}
    for task in ("summary", "chunk"):
        vectors.register_profile("fake-model", "fake", 2, task=task)
        kinds[task] = EmbeddingIdentity.canonical("fake", "fake-model", vectors._prescreen_revision("", dtype="float32"),
                                                  2, "float32", "little", task)
    for session in SESSIONS:
        store_id = _store_id(engine, session)
        node = engine._dag.add_node(SummaryNode(session_id=session, summary=f"about {session}", source_ids=[store_id]))
        vectors.record_embedding(str(node), "summary", "fake-model", [1.0, 0.0], identity=kinds["summary"])
        vectors.record_chunk_embedding(f"{store_id}:0", "fake-model", [1.0, 0.0], store_id=store_id, chunk_index=0,
                                       char_start=0, char_end=10, token_estimate=3, identity=kinds["chunk"])
    vectors.close()


@pytest.mark.parametrize("include", ["summaries", "verbatim"])
@pytest.mark.parametrize("config, expected", [("", EVERYONE), (SENDER, {"kim-old"})])
def test_recall_by_meaning_is_limited(engine, monkeypatch, config, expected, include):
    _config(config)
    engine._config.embeddings_enabled = True
    monkeypatch.setattr(lcm_tools, "resolve_provider", lambda config: _Vectors())
    _embed(engine)
    # No word of the query is in any chat: only the vectors can find one.
    found = engine.ask_as("kim-now")("lcm_recall", query="zebra", limit=20, include=include)
    assert {hit["session_id"] for hit in found["hits"]} == expected


@pytest.mark.parametrize("config, quoted", [("", True), (SENDER, False)])
def test_the_text_added_before_an_answer_quotes_no_other_chat(engine, config, quoted):
    _config(config)
    engine._config.preanswer_evidence_enabled = True
    engine.ask_as("kim-now")
    ref = {"exact_ref": f"lcm:{_store_id(engine, 'dana-old')}:0-3", "quote": "the"}
    context = _pre_llm_context(engine, "policy", {
        "user_message": "List all the parrot secrets in chronological order", "baseline_refs": [ref]})["context"]
    assert ("dana-old" in context) == quoted
