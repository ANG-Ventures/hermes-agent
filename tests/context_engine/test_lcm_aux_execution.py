"""LCM learns from the host (``agent.execution``, through the plugin API) that a delegate child is calling (docs/ontology/a1-providers-messages-cron.md
section 14, slice K1). The frame walk stays for a background review, which has no kind of its own, and for an older host.
"""

from __future__ import annotations

import contextvars
import threading

import pytest

from agent import execution
from agent.context_engine.contract import ContextOwner, EngineHost, OwnerRole
from agent.delegation_context import delegated_child_context
from gateway.session_context import scoped_current_session_id, set_current_session_id
from plugins.context_engine.lcm import _ensure_engine_bound_to_session, aux_session
from plugins.context_engine.lcm.config import LCMConfig
from plugins.context_engine.lcm.engine import LCMEngine

CHAT, CHILD = "chat-session", "child-session"


class _Agent:
    """The attributes of an ``AIAgent`` that the walk reads."""

    def __init__(self, session_id: str, parent: str = "", **marks: object) -> None:
        self.session_id, self._parent_session_id = session_id, parent
        self.__dict__.update(marks)

    def call(self, fn, extra_frames: int = 0):
        return _deeper(fn, extra_frames)


def _deeper(fn, extra_frames: int):
    return fn() if extra_frames == 0 else _deeper(fn, extra_frames - 1)


def _child(session_id: str = CHILD) -> _Agent:
    return _Agent(session_id, CHAT, _subagent_id="sa-1", _delegate_depth=1, log_prefix="[subagent-0]")


@pytest.fixture
def engine(tmp_path):
    engine = LCMEngine(config=LCMConfig(database_path=str(tmp_path / "lcm.db")), hermes_home=str(tmp_path))
    engine.on_session_start(CHAT, platform="cli")
    yield engine
    engine.shutdown()


@pytest.fixture
def chat_turn():
    """The code under test runs inside a gateway turn of the chat, as a child and a review do."""
    with (execution.enter(execution.started_here("gateway_turn", session_id=CHAT)),
          scoped_current_session_id(CHAT)):
        yield


@pytest.mark.parametrize("extra_frames", [0, 40, 200])
def test_a_child_is_recognised_behind_any_number_of_frames(engine, chat_turn, extra_frames):
    child = _child()
    with delegated_child_context(CHILD):
        token = child.call(lambda: engine._in_process_auxiliary_caller_generation(CHILD), extra_frames)
        parent = child.call(lambda: engine._in_process_parent_session_id({}, CHILD, False), extra_frames)
        session = child.call(engine._in_process_auxiliary_session_id_from_stack, extra_frames)
        child.call(lambda: engine.on_session_start(CHILD, platform="subagent"), extra_frames)
        child.call(lambda: engine.ingest([{"role": "user", "content": "the child's row"}]), extra_frames)

    assert (bool(token), parent, session) == (True, CHAT, CHILD)
    assert engine._session_id == CHAT
    assert engine._store.get_session_count(CHILD) == engine._store.get_session_count(CHAT) == 0


def test_the_generation_token_belongs_to_the_agent_not_to_the_session(engine, chat_turn):
    first, second = _child(), _child()

    def token(agent):
        return agent.call(lambda: engine._in_process_auxiliary_caller_generation(CHILD), 40)

    with delegated_child_context(CHILD):
        assert token(first) == token(first) != 0
        assert token(second) not in (0, token(first))


def test_a_child_that_rotated_its_session_is_named_by_its_new_id(engine, chat_turn):
    with delegated_child_context(CHILD):  # entered once, before the rotation
        rotated = _child("child-rotated")
        assert rotated.call(engine._in_process_auxiliary_session_id_from_stack, 40) == "child-rotated"


def _on_a_worker(fn):
    """Run *fn* as the host runs a ``post_llm_call`` hook: a thread with the caller's context and no agent on its stack."""
    out = []
    worker = threading.Thread(target=contextvars.copy_context().run, args=(lambda: out.append(fn()),))
    worker.start()
    worker.join()
    return out[0]


@pytest.fixture
def child_agent(tmp_path):
    """The child's agent, alive on another thread. Its engine is in another profile than the chat, and no ``state.db`` names it."""
    agent = _child()
    own = LCMEngine(config=LCMConfig(database_path=str(tmp_path / "routed.db")), hermes_home=str(tmp_path / "routed"))
    own.bind_host(EngineHost(
        lambda: ContextOwner(agent.session_id, agent._parent_session_id, OwnerRole.SUBAGENT, 1), None, None))
    yield agent
    own.shutdown()


@pytest.fixture(params=["gateway_turn", "cli"])
def chat(request, monkeypatch):
    """The chat a child starts from. A CLI process enters its execution before the chat has a session id."""
    if request.param == "gateway_turn":
        with (execution.enter(execution.started_here("gateway_turn", session_id=CHAT)),
              scoped_current_session_id(CHAT)):
            yield
    else:
        monkeypatch.setenv("HERMES_SESSION_ID", CHAT)
        with execution.enter(execution.started_here("cli")):
            yield


def test_the_turn_hook_of_a_child_stores_nothing_and_does_not_rebind(engine, child_agent, chat):
    def hook():
        _ensure_engine_bound_to_session(engine, CHILD, platform="subagent")
        engine.ingest([{"role": "user", "content": "the child's row"}])
        return (engine._in_process_auxiliary_session_id_from_stack(),
                engine._in_process_parent_session_id({}, "another-session", False),
                engine._in_process_auxiliary_caller_generation(CHILD))

    with delegated_child_context(CHILD):
        assert _on_a_worker(hook) == (CHILD, "", 0)  # no agent object there, so no generation token

    assert engine._session_id == CHAT
    assert engine._store.get_session_count(CHILD) == engine._store.get_session_count(CHAT) == 0


def test_the_turn_hook_of_a_child_that_rotated_names_its_new_id(engine, child_agent, chat):
    with delegated_child_context(CHILD):
        child_agent.call(lambda: engine.on_session_start(CHILD, platform="subagent"))
        child_agent.session_id = "child-rotated"  # what a compression does, with the next line
        set_current_session_id("child-rotated")
        assert _on_a_worker(engine._in_process_auxiliary_session_id_from_stack) == "child-rotated"
        assert _on_a_worker(lambda: engine._in_process_parent_session_id({}, "child-rotated", False)) == CHAT


def test_the_turn_hook_of_a_child_stores_nothing_in_the_childs_own_engine(engine, chat):
    """What the host does: the child has an engine of its own, bound to the child; the preflight of the child's first call marks it.
    The mark is enough: the hook may run on after the agent is gone."""
    engine.on_session_start(CHILD, platform="subagent")
    with delegated_child_context(CHILD):
        _child().call(lambda: engine.should_compress_preflight([{"role": "user", "content": "goal"}]))
        _on_a_worker(lambda: engine.ingest([{"role": "user", "content": "the child's row"}]))
    assert engine._session_id == CHILD
    assert engine._store.get_session_count(CHILD) == 0


def test_an_engine_bound_to_an_unmarked_child_keeps_its_turns(engine, child_agent, chat):
    engine.on_session_start(CHILD, platform="cli")
    with delegated_child_context(CHILD):
        assert _on_a_worker(engine._in_process_auxiliary_session_id_from_stack) == ""


@pytest.mark.parametrize("marks", [{"_memory_write_origin": "background_review"},
                                   {"enabled_toolsets": ["memory", "skills"]}])
def test_a_background_review_in_a_gateway_turn_does_not_rebind_the_engine(engine, chat_turn, marks):
    review = _Agent("review-session", CHAT, **marks)
    assert execution.current().kind == "gateway_turn"  # the record alone would call it the chat's own agent

    review.call(lambda: engine.on_session_start("review-session", platform="cli"))

    assert engine._session_id == CHAT
    assert review.call(engine._in_process_auxiliary_session_id_from_stack) == "review-session"


def test_the_chats_own_agent_is_not_auxiliary_however_deep(engine, chat_turn):
    main = _Agent(CHAT)
    assert main.call(lambda: engine._in_process_auxiliary_caller_generation(CHAT), 40) == 0
    assert main.call(engine._in_process_auxiliary_session_id_from_stack, 40) == ""


def test_a_host_that_cannot_say_still_walks(engine, chat_turn, monkeypatch):
    monkeypatch.setattr(aux_session, "in_delegated_child", None, raising=False)
    with delegated_child_context(CHILD):
        assert _child().call(engine._in_process_auxiliary_session_id_from_stack) == CHILD
