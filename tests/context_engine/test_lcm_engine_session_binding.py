"""An agent's LCM engine serves that agent's session and no other (t_5bf22b96), and a session that has no engine is
stored under its own id all the same (t_843e8f7c).

The turn-end hook gets no engine from the host, only a session id. When the registry had lost the session's engine, the
hook took the engine built last, which another agent was using, and bound it to the session that had just ended its
turn. The other agent's next turn was then compared with that session's rows.

Real agents, the real loader and the real hook; only the provider is absent.
"""
import contextvars
import json
import logging
import os
import sqlite3
import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from session_rules.turns import MESSAGE_UID
from hermes_constants import get_hermes_home

A, B, C = "20270101_000001_aaaaaaaa", "20270101_000002_bbbbbbbb", "20270101_000003_cccccccc"


def chat(name, n):
    return [{"role": "assistant" if i % 2 else "user", "content": f"{name} says {i}", MESSAGE_UID: f"{name}{i:031d}"}
            for i in range(n)]


@pytest.fixture(params=["shadow", "uid"])
def build(request):
    (get_hermes_home() / "config.yaml").write_text(
        f"context:\n  engine: lcm\nlcm:\n  replay_identity: {request.param}\n", encoding="utf-8")
    built = []

    def make(session_id, **kwargs):
        from run_agent import AIAgent
        with (patch.dict(os.environ, {"OPENROUTER_API_KEY": "test-key"}),
              patch("tools.schemas.get_tool_definitions", return_value=[]),
              patch("agent.process_bootstrap.OpenAI"),
              patch("agent.model_metadata.fetch_model_metadata", return_value={})):
            agent = AIAgent(api_key="test-key", base_url="https://openrouter.ai/api/v1", model="test/model",
                            quiet_mode=True, session_id=session_id, skip_context_files=True, skip_memory=True, **kwargs)
        assert agent.context_compressor.name == "lcm"
        assert agent.context_compressor._config.replay_identity == request.param
        built.append(agent)
        return agent

    yield make
    for agent in built:
        if agent.context_compressor is not None:
            agent.context_compressor.shutdown()


def start_turn(agent, messages):
    agent.context_compressor.should_compress_preflight(messages)


def fire_turn_end(session_id, messages, platform=""):
    """What ``agent/turn_finalizer.py`` fires, with the engine left out as it is there."""
    from hermes_cli.plugins import get_plugin_manager
    hook, = [h for h in get_plugin_manager()._hooks["post_llm_call"] if getattr(h, "_lcm_ingest_hook", False)]
    hook(session_id=session_id, platform=platform, conversation_history=list(messages))


def end_turn(agent, messages):
    fire_turn_end(agent.session_id, messages, agent.platform or "")


def stored(home=None):
    with sqlite3.connect((home or get_hermes_home()) / "lcm.db") as conn:
        rows = conn.execute("SELECT session_id, content FROM messages ORDER BY store_id").fetchall()
    return {sid: [text for s, text in rows if s == sid] for sid in {s for s, _ in rows}}


def texts(messages):
    return [m["content"] for m in messages]


def test_a_turn_end_does_not_take_the_engine_of_another_chat(build, caplog):
    """The gateway's 2027-01-01 08:08 to 08:16 order of events."""
    caplog.set_level(logging.INFO)
    a = build(A)
    start_turn(a, chat("a", 5))
    build(A).context_compressor.shutdown()  # session hygiene compacts with a second agent on the same session
    b = build(B)  # now the engine built last
    start_turn(b, chat("b", 3))
    end_turn(a, chat("a", 6))
    c = build(C)
    end_turn(b, chat("b", 4))
    start_turn(b, chat("b", 5))
    start_turn(a, chat("a", 7))
    start_turn(c, chat("c", 1))
    assert stored() == {A: texts(chat("a", 7)), B: texts(chat("b", 5)), C: texts(chat("c", 1))}
    assert [agent.context_compressor._session_id for agent in (a, b, c)] == [A, B, C]
    assert "record_mismatch name=lcm" not in caplog.text


def test_a_session_without_an_engine_is_stored_under_its_own_id(build, caplog):
    b = build(B)
    start_turn(b, chat("b", 3))
    for n in (2, 4):
        fire_turn_end(A, chat("a", n))
    start_turn(b, chat("b", 5))
    assert stored() == {A: texts(chat("a", 4)), B: texts(chat("b", 5))}
    assert b.context_compressor._session_id == B
    assert caplog.text.count(f"session={A} has no engine of its own") == 1
    start_turn(build(A), chat("a", 5))  # its engine is back
    assert stored() == {A: texts(chat("a", 5)), B: texts(chat("b", 5))}


def test_two_turn_ends_of_a_session_without_an_engine_store_each_message_once(build, monkeypatch):
    """The host leaves a turn-end hook that is too slow running and ends the session's next turn beside it. The second
    one starts here when the first knows what to store and has not stored it yet."""
    from plugins.context_engine import lcm
    from plugins.context_engine.lcm.engine import LCMEngine
    build(B)
    store, rows_to_store, second_has_no_engine = lcm._store_without_engine, LCMEngine._rows_to_store, threading.Event()
    second = threading.Thread(target=contextvars.copy_context().run, args=(fire_turn_end, A, chat("a", 4)))

    def noted(*args, **kwargs):
        if threading.current_thread() is second:  # it did not take the engine the first turn end is about to close
            second_has_no_engine.set()
        store(*args, **kwargs)

    def paused(engine, *args, **kwargs):
        rows = rows_to_store(engine, *args, **kwargs)
        if second.ident is None:
            second.start()
            assert second_has_no_engine.wait(30)
            second.join(1)
        return rows

    monkeypatch.setattr(lcm, "_store_without_engine", noted)
    monkeypatch.setattr(LCMEngine, "_rows_to_store", paused)
    fire_turn_end(A, chat("a", 2))
    second.join(30)
    assert second_has_no_engine.is_set() and not second.is_alive()
    assert stored() == {A: texts(chat("a", 4))}
    assert not lcm._TURN_END_LOCKS


def test_a_gateway_turn_without_an_engine_is_found_by_its_lane(build):
    """Through the real end of a turn: the session id alone does not say which chat of the gateway it is."""
    from agent.turn_finalizer import _apply_output_hooks
    lane = "agent:main:discord:1"
    a = build(A, gateway_session_key=lane, platform="discord")
    with sqlite3.connect(get_hermes_home() / "lcm.db") as conn:  # as if its engine had never been bound
        conn.execute("DELETE FROM lcm_lifecycle_state")
    a.context_compressor.shutdown()
    a.context_compressor = None
    _apply_output_hooks(a, "a says 1", logging.getLogger(__name__), platform="discord", effective_task_id="task",
                        turn_id="turn", original_user_message="a says 0", messages=chat("a", 2))
    found = json.loads(build(B).context_compressor.handle_tool_call(
        "lcm_grep", {"query": "says", "session_scope": "all", "conversation_id": lane}))
    assert {(hit["session_id"], hit["conversation_id"]) for hit in found["results"]} == {(A, lane)}
    assert stored() == {A: texts(chat("a", 2))}


def test_the_built_in_compressor_does_not_make_a_session_without_an_engine_store_its_history_again(build):
    build(B)
    fire_turn_end(A, chat("a", 6))
    summary = {"role": "user", "content": "a summary", MESSAGE_UID: "s" * 32}
    for n in (8, 10, 12):
        fire_turn_end(A, [summary, *chat("a", n)[4:]])
    assert sorted(stored()[A]) == sorted([*texts(chat("a", 12)), "a summary"])


@pytest.mark.parametrize("with_id", [(), ("user",)])
def test_messages_without_an_id_are_not_stored_again_every_turn(build, caplog, with_id):
    """After the built-in compressor has shortened such a history, nothing says which of it is stored."""
    def sent(messages):
        return [m if m["role"] in with_id else {k: v for k, v in m.items() if k != MESSAGE_UID} for m in messages]

    build(B)
    fire_turn_end(A, sent(chat("a", 6)))
    for n in (8, 10, 12):
        fire_turn_end(A, sent([{"role": "assistant", "content": "a summary"}, *chat("a", n)[4:]]))
    assert stored().get(A, []) == [m["content"] for m in chat("a", 12) if m["role"] in with_id]
    assert caplog.text.count("messages have no host id") == 1


def without_ids(messages):
    return [{k: v for k, v in m.items() if k != MESSAGE_UID} for m in messages]


def seed(messages):
    """Rows of A that an earlier engine stored, in a build from before the ids where a message has none."""
    from plugins.context_engine.lcm.config import LCMConfig
    from plugins.context_engine.lcm.engine import LCMEngine
    engine = LCMEngine(config=LCMConfig.from_env(), hermes_home=str(get_hermes_home()), registers=False)
    engine.on_session_start(A, platform="")
    engine.ingest(messages)
    engine.shutdown()


def test_a_message_without_an_id_does_not_hide_a_later_turn_of_the_same_text(build):
    """t_0346ac7c: with the old rows left out of the comparison, the new turn passed for them."""
    def turn(name):
        return [{**m, "content": text} for m, text in zip(chat(name, 2), ("ping", "pong"))]

    build(B)
    old = without_ids(turn("o"))
    seed(old)
    for history in ([*old, *turn("a")], [*old, *turn("a"), *turn("c")]):
        fire_turn_end(A, history)
        assert stored() == {A: texts(history)}
    with sqlite3.connect(get_hermes_home() / "lcm.db") as conn:
        uids = [uid for uid, in conn.execute("SELECT host_uid FROM messages ORDER BY store_id")]
    assert uids == [None, None, *(m[MESSAGE_UID] for m in (*turn("a"), *turn("c")))]


@pytest.mark.parametrize("old", [[], without_ids(chat("o", 2))])
def test_a_call_without_an_id_still_tells_a_summary_from_the_result(build, old):
    """t_0346ac7c: the host's one line for a cleared result replaced the note that the result is missing, for good."""
    from session_rules.recovery import DANGLING_NOTICES
    call = {"role": "assistant", "content": "", "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": "write_file", "arguments": "{}"}}]}
    full = json.dumps({"success": True, "path": "report.txt"})

    def result(text):
        return {"role": "tool", "tool_call_id": "c1", "content": text, MESSAGE_UID: "t" * 32}

    build(B)
    seed([*old, result(DANGLING_NOTICES[0])])
    for sent, kept in (("[write_file] wrote to report.txt (1 lines)", DANGLING_NOTICES[0]), (full, full)):
        fire_turn_end(A, [*old, call, result(sent)])
        assert stored() == {A: [*texts(old), kept]}


def test_a_message_with_an_id_is_stored_once_beside_old_rows_and_messages_without_one(build):
    """The text comparison finds no start here: the history has messages that the store was never given."""
    build(B)
    old, turns = without_ids(chat("o", 2)), chat("a", 8)
    seed(old)
    for n in (2, 4, 6, 8):
        fire_turn_end(A, [*old, *(m if m["role"] == "assistant" else without_ids([m])[0] for m in turns[:n])])
    assert stored() == {A: [*texts(old), *texts(turns[1::2])]}


def test_a_reply_with_another_id_than_the_stored_one_of_its_text_is_stored(build):
    """t_0346ac7c: the whole history matched the stored rows by text, and the reply passed for the older one."""
    build(B)
    ping, pong = {"role": "user", "content": "ping"}, {"role": "assistant", "content": "pong"}
    seed([ping, {**pong, MESSAGE_UID: "o" * 32}])
    for _ in range(2):
        fire_turn_end(A, [ping, {**pong, MESSAGE_UID: "n" * 32}])
        assert stored() == {A: ["ping", "pong", "pong"]}


@pytest.mark.parametrize("copies", [["before"], ["before", "after"]])
def test_an_old_row_from_another_place_does_not_pass_for_a_new_message(build, copies):
    """t_3ea05679: the ids say that the new message lies between two stored ones, and the old row of its text does not."""
    def said(text, uid=None):
        return {"role": "assistant", "content": text, **({MESSAGE_UID: uid * 32} if uid else {})}

    build(B)
    first, last = ([said("pong")] if place in copies else [] for place in ("before", "after"))
    old = [*first, said("anchor", "a"), said("pong", "o"), said("end", "e"), *last]
    seed(old)
    scaffold = {"role": "user", "content": "[Current user objective preserved from compacted history]\nping"}
    for _ in range(2):
        fire_turn_end(A, [scaffold, said("anchor", "a"), said("pong", "n"), said("end", "e"), *last])
        assert stored() == {A: [*texts(old), "pong"]}
    with sqlite3.connect(get_hermes_home() / "lcm.db") as conn:
        assert conn.execute("SELECT host_uid FROM messages ORDER BY store_id DESC").fetchone() == ("n" * 32,)


def test_an_old_row_between_the_same_two_messages_still_passes_for_the_one_it_is(build):
    """The other side of it: what an earlier engine stored without an id is not stored again under its id."""
    build(B)
    first, pong, end = chat("a", 1), {"role": "assistant", "content": "pong"}, chat("e", 1)
    seed([*first, pong, pong, *end])  # two of one text: neither is proven, so neither gets its id
    for _ in range(2):
        fire_turn_end(A, [*first, *({**pong, MESSAGE_UID: uid * 32} for uid in "xy"), *end])
        assert len(stored()[A]) == 4


def test_an_ignored_message_does_not_take_the_id_of_one_to_store(build, monkeypatch):
    # As the optional ``regex`` package compiles an ``ignore_message_patterns`` entry; it is not installed for tests.
    pattern = SimpleNamespace(pattern="^heartbeat$", search=lambda text, timeout=None: text == "heartbeat")
    monkeypatch.setattr("plugins.context_engine.lcm.engine.compile_message_patterns", lambda patterns: [pattern])
    build(B)
    seed(without_ids(chat("o", 1)))
    fire_turn_end(A, [*chat("a", 2), *({"role": "user", "content": text, MESSAGE_UID: "x" * 32}
                                       for text in ("heartbeat", "keep this"))])
    assert stored() == {A: [*texts(chat("o", 1)), *texts(chat("a", 2)), "keep this"]}


def test_a_message_that_is_only_compared_leaves_no_payload_file(build):
    build(B)
    before = {path for path in get_hermes_home().rglob("*") if path.is_file()}
    fire_turn_end(A, [*chat("a", 1), {"role": "assistant", "content": "word " * 20_000}])
    assert stored() == {A: texts(chat("a", 1))}
    new = {path for path in get_hermes_home().rglob("*") if path.is_file()} - before
    assert not [path for path in new if "word word" in path.read_text(encoding="utf-8", errors="ignore")]


def test_what_has_no_engine_on_purpose_is_not_stored(build):
    from agent.delegation_context import delegated_child_context
    build(B)
    with delegated_child_context(A):
        fire_turn_end(A, chat("a", 2))
    (get_hermes_home() / "config.yaml").write_text("context:\n  engine: compressor\n", encoding="utf-8")
    fire_turn_end(C, chat("c", 2))
    assert stored() == {}


@pytest.mark.parametrize("lane", ["", "agent:main:discord:1"])
def test_a_second_agents_close_leaves_the_first_agents_entry(build, lane):
    from plugins.context_engine.lcm.engine_registry import resolve_active_lcm_engine
    wanted = {"conversation_id": lane} if lane else {"session_id": A}
    first, second = (build(A, gateway_session_key=lane or None).context_compressor for _ in range(2))
    assert resolve_active_lcm_engine(**wanted) is second
    second.shutdown()
    assert resolve_active_lcm_engine(**wanted) is first


@pytest.mark.parametrize("has_engine", [True, False])
def test_a_turn_stays_in_its_profile_when_two_profiles_have_a_session_of_the_same_id(build, tmp_path, has_engine):
    from gateway.run import _profile_runtime_scope
    config = (get_hermes_home() / "config.yaml").read_text(encoding="utf-8")
    homes = [tmp_path / "one", tmp_path / "two"]
    agents = []
    for home in homes:
        home.mkdir()
        (home / "config.yaml").write_text(config, encoding="utf-8")
        with _profile_runtime_scope(home):
            agents.append(build(A))  # the second profile's engine is bound last
    if not has_engine:
        agents[0].context_compressor.shutdown()
    with _profile_runtime_scope(homes[0]):
        end_turn(agents[0], chat("a", 2))
    assert [stored(home) for home in homes] == [{A: texts(chat("a", 2))}, {}]


@pytest.mark.parametrize("a_has_engine", [True, False])
def test_a_compaction_of_one_chat_has_nothing_of_another(build, monkeypatch, a_has_engine):
    """The reader's leak probe on hermes-agent#3097."""
    import plugins.context_engine.lcm.engine as lcm
    from plugins.context_engine.lcm.dag import SummaryNode
    monkeypatch.setattr(lcm, "summarize_with_escalation", lambda *a, **k: ("OWN-SUMMARY", 1))
    for name, value in {"FRESH_TAIL_COUNT": "4", "LEAF_CHUNK_TOKENS": "800", "FRESH_TAIL_TOKEN_BUDGET_ENABLED": "false"}.items():
        monkeypatch.setenv(f"LCM_{name}", value)
    if a_has_engine:
        start_turn(build(A), chat("a", 1))
        build(A).context_compressor.shutdown()
    engine = build(B).context_compressor
    fire_turn_end(A, chat("a", 2))
    engine._dag.add_node(SummaryNode(session_id=A, depth=0, summary="SUMMARY-OF-A", token_count=5, source_token_count=50,
                                     source_ids=[1], earliest_at=1.0, latest_at=2.0))
    live = [{**m, "content": m["content"] + " blah" * 160} for m in chat("b", 20)]
    engine.should_compress_preflight(live)
    context = json.dumps(engine.compress([dict(m) for m in live], current_tokens=180_000, force=True))
    assert "OWN-SUMMARY" in context
    assert "SUMMARY-OF-A" not in context and "a says" not in context
    assert stored() == {A: texts(chat("a", 2)), B: texts(live)}


def test_a_rollover_moves_the_engine_before_its_agent_has_the_new_id(build):
    a = build(A)
    a.context_compressor.rollover_session(A, B, chat("a", 2))
    assert a.context_compressor._session_id == B
    assert stored() == {A: texts(chat("a", 2))}


def test_an_engine_that_was_never_bound_is_found_by_its_agent(build):
    """A delegate child whose bind was declined has no registry entry; the engine built last is another agent's."""
    a = build(A)
    a.context_compressor._reset_profile_runtime_state()
    b = build(B)
    end_turn(a, chat("a", 2))
    end_turn(b, chat("b", 2))
    assert stored() == {A: texts(chat("a", 2)), B: texts(chat("b", 2))}


def test_the_agent_itself_still_moves_its_engine(build, caplog):
    """/resume, then a compaction that rotates: the same engine follows, and nothing is reported."""
    a = build(A)
    end_turn(a, chat("a", 2))
    a.session_id = B
    a.context_compressor.on_session_start(B, platform="cli")
    end_turn(a, chat("b", 2))
    a.context_compressor.on_session_start("child", boundary_reason="compression", old_session_id=B, platform="cli")
    assert a.context_compressor._session_id == "child"
    assert stored() == {A: texts(chat("a", 2)), B: texts(chat("b", 2))}
    assert "LCM engine" not in caplog.text


def test_a_turn_on_an_engine_bound_elsewhere_warns_once(build, caplog):
    a = build(A)
    a.session_id = B  # nobody told the engine
    start_turn(a, chat("b", 2))
    start_turn(a, chat("b", 3))
    assert caplog.text.count(f"bound to session={A} while its agent runs session={B}") == 1


def test_a_failed_bind_at_agent_start_is_a_warning(build, caplog):
    from plugins.context_engine.lcm.engine import LCMEngine
    with patch.object(LCMEngine, "on_session_start", side_effect=sqlite3.OperationalError("database is locked")):
        build(A)
    assert f"Context engine was not bound to session={A}: database is locked" in caplog.text
