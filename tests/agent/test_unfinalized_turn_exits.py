"""A turn that ends without ``finalize_turn`` keeps an unread steer (t_1f84a824).

The finalizer takes a staged steer back before the last save and names a leftover plain one in the result. An
exit that skips it has to do both, or the steer is saved as sent, or stays in the buffer with no surface told.
``agent.turn_interrupt_exit`` owns the two halves (``save_unfinalized_turn``, ``unfinalized_result``).

The last tests read the source on purpose: they refuse the NEXT exit that skips the helpers, which no behaviour
test can name. A turn result is a dict with a ``final_response`` key. One that is not built inside the helper's
call carries ``# steer-exit: <kind> -- <reason>`` on its statement's first line: ``builder`` (every call of the
function it is in must then be inside the helper's call) or ``exempt``. The codex app-server's own results
(``agent/codex_runtime.py``) are not scanned: they all leave through ``_codex_app_server_turn``.
"""

from __future__ import annotations

import ast
import os
import re
import signal
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent.conversation_loop import _close_durable_failed_turn, _codex_app_server_turn
from agent.interrupt_control import reconcile_steer_tickets
from agent.voice_turn_route import spoken_steer_row
from tests.agent.test_run_agent import _mock_response
from tests.agent.test_steer_interrupted_tool_drain import _DURING_TOOL, _PROBE, SESSION, TRANSFER, _agent
from hermes_state import SessionDB

PLAIN = "plain correction"


def _nous_rate_limit(agent, messages):
    from agent.nous_rate_guard import NousCooldown
    from agent.turn_api_call import nous_rate_limit_guard

    agent.provider = "nous"
    with (patch("agent.nous_rate_guard.active_nous_cooldown", return_value=NousCooldown(time.time() + 600)),
          patch("hermes_cli.anon_auth.apply_model_switch"),
          patch("hermes_cli.anon_auth.is_anonymous_agent", return_value=False)):
        return nous_rate_limit_guard(
            agent, _retry=SimpleNamespace(), api_messages=[], messages=messages, conversation_history=[],
            active_system_prompt="sys", retry_count=0, compression_attempts=0, api_call_count=1).result


def _refusal_breaker(agent, messages):
    from agent import refusal_breaker
    from agent.turn_api_call import refusal_breaker_guard

    with patch.object(refusal_breaker, "check", return_value=refusal_breaker.BLOCK):
        return refusal_breaker_guard(agent, conversation_history=[], messages=messages, api_call_count=1).result


def _body_budget(agent, messages):
    from agent.turn_body_budget import body_budget_failure

    return body_budget_failure(agent, "body too large", messages=messages, conversation_history=[], api_call_count=1)


def _interpreter_shutdown(agent, messages):
    from agent.turn_api_error import handle_api_error

    with patch("agent.interpreter_shutdown.interpreter_shutting_down", return_value=True):
        return handle_api_error(
            agent, api_error=RuntimeError("cannot schedule new futures"), thinking_spinner=None, messages=messages,
            _retry=SimpleNamespace(invalid_response_retry_floor=None), api_messages=[], api_kwargs={},
            system_message="sys", active_system_prompt="sys", conversation_history=[], approx_tokens=1, retry_count=0,
            max_retries=1, compression_attempts=0, max_compression_attempts=3, api_call_count=1, api_request_id="r",
            api_start_time=time.time(), effective_task_id="t", turn_id="turn").result


EXITS = {
    "nous-rate-limit": _nous_rate_limit, "refusal-breaker": _refusal_breaker, "body-budget": _body_budget,
    "interpreter-shutdown": _interpreter_shutdown,
}


@pytest.fixture
def db(tmp_path):
    store = SessionDB(tmp_path / "state.db")
    yield store
    store.close()


@pytest.mark.parametrize("end", EXITS)
def test_an_exit_before_dispatch_hands_the_unread_steer_back(db, end):
    agent = _agent(db)
    messages = [{"role": "user", "content": "start"}]
    agent._persist_session(messages, [])  # the turn's own row is durable before the loop starts
    agent.steer(PLAIN)
    agent.steer(TRANSFER, ticket="adm-1")
    messages.append(spoken_steer_row(agent, agent._drain_pending_steer()))

    result = EXITS[end](agent, messages)
    _close_durable_failed_turn(agent, result)  # run_conversation's next save, on every failed result

    saved = [row["content"] or "" for row in db.get_messages(agent.session_id)]
    assert not any(TRANSFER in text or PLAIN in text for text in saved), saved
    assert not any(TRANSFER in m["content"] for m in result["messages"])
    assert result.get("pending_steer") == PLAIN
    assert reconcile_steer_tickets(agent) == {"adm-1": "pending"}
    assert agent.withdraw_steer("adm-1") is True


def test_a_steer_drained_before_a_blocked_second_call_survives_the_whole_turn(db):
    """The refusal breaker through ``run_conversation``: a tool runs, the user steers, the next call is refused."""
    from agent import refusal_breaker

    agent = _agent(db)
    calls = []

    def model_call(_api_kwargs):
        calls.append(1)
        call = SimpleNamespace(id="c1", type="function", function=SimpleNamespace(name=_PROBE, arguments="{}"))
        return _mock_response(content=None, finish_reason="tool_calls", tool_calls=[call])

    agent._interruptible_api_call = model_call
    _DURING_TOOL.extend([lambda: agent.steer(PLAIN), lambda: agent.steer(TRANSFER, ticket="adm-1")])
    try:
        with patch.object(refusal_breaker, "check", side_effect=[refusal_breaker.OPEN, refusal_breaker.BLOCK]):
            result = agent.run_conversation("do the task")
    finally:
        _DURING_TOOL.clear()
    assert len(calls) == 1 and result["refusal_breaker"] is True
    assert not any(TRANSFER in (row["content"] or "") for row in db.get_messages(agent.session_id))
    assert result.get("pending_steer") == PLAIN
    assert agent.withdraw_steer("adm-1") is True


def test_a_plain_steer_drained_on_its_own_is_handed_back_but_a_stop_keeps_its_row(db):
    """With no ticket in the drain. A Stop drops the buffer, so there the words stay in the transcript."""
    from agent.interrupt_control import take_back_undispatched_steers

    agent = _agent(db)
    messages = [{"role": "user", "content": "start"}]
    agent.steer(PLAIN)
    messages.append(spoken_steer_row(agent, agent._drain_pending_steer()))
    result = _body_budget(agent, messages)
    assert result["pending_steer"] == PLAIN
    assert [row["content"] for row in db.get_messages(agent.session_id)] == ["start"]

    agent._open_steer()
    agent.steer(PLAIN)
    messages.append(spoken_steer_row(agent, agent._drain_pending_steer()))
    agent.hard_interrupt()
    assert take_back_undispatched_steers(agent, messages) == 0
    assert PLAIN in messages[-1]["content"] and agent._pending_steer is None


def test_a_request_the_terminal_byte_check_refuses_was_not_dispatched(db):
    """Execution middleware grows the second request past the cap: no provider call, so the steer is unread."""
    agent = _agent(db)
    calls = []

    def model_call(_api_kwargs):
        calls.append(1)
        call = SimpleNamespace(id="c1", type="function", function=SimpleNamespace(name=_PROBE, arguments="{}"))
        return _mock_response(content=None, finish_reason="tool_calls", tool_calls=[call])

    def grow_second(request, next_call, **_context):
        if calls:
            request = {**request, "messages": [*request["messages"], {"role": "user", "content": "x" * 300_001}]}
        return next_call(request)

    agent._interruptible_api_call = model_call
    _DURING_TOOL.extend([lambda: agent.steer(PLAIN), lambda: agent.steer(TRANSFER, ticket="adm-1")])
    try:
        with (patch("agent.turn_body_budget._body_cap", return_value=300_000),
              patch("hermes_cli.middleware.run_llm_execution_middleware", side_effect=grow_second)):
            result = agent.run_conversation("do the task")
    finally:
        _DURING_TOOL.clear()
    assert len(calls) == 1 and result["body_too_large"] is True
    assert not any(TRANSFER in (row["content"] or "") for row in db.get_messages(agent.session_id))
    assert result.get("pending_steer") == PLAIN
    assert agent.withdraw_steer("adm-1") is True


def test_a_stop_that_lands_while_the_take_back_waits_for_the_lock_keeps_the_row(db):
    """Judged before the lock, the row went back to the buffer the Stop then drops: neither saved nor returned."""
    from agent.interrupt_control import take_back_undispatched_steers

    agent = _agent(db)
    messages = [{"role": "user", "content": "start"}]
    agent.steer(PLAIN)
    messages.append(spoken_steer_row(agent, agent._drain_pending_steer()))
    lock = agent._pending_steer_lock

    class StopThenLock:
        def __enter__(self):
            agent._pending_steer_lock = lock
            agent.hard_interrupt()
            return lock.__enter__()

        def __exit__(self, *exc):
            return lock.__exit__(*exc)

    agent._pending_steer_lock = StopThenLock()
    assert take_back_undispatched_steers(agent, messages) == 0
    assert PLAIN in messages[-1]["content"]


@pytest.mark.parametrize("ticket, saved", [(None, True), ("adm-1", False)], ids=["plain", "ticketed"])
def test_a_plain_redirect_after_a_plain_steer_is_saved_at_once(db, ticket, saved):
    """A ticketed steer ahead of it still holds the save back: its row must stay withdrawable."""
    from agent.turn_iteration_prep import begin_iteration

    agent = _agent(db)
    call = {"id": "c1", "type": "function", "function": {"name": _PROBE, "arguments": "{}"}}
    messages = [{"role": "user", "content": "start"}, {"role": "assistant", "content": "", "tool_calls": [call]},
                {"role": "tool", "tool_call_id": "c1", "content": "ok"}]
    agent._persist_session(messages, [])
    agent.steer(PLAIN, ticket=ticket)
    agent._model_request_active.set()
    assert agent.redirect("then redirect") is True
    begin_iteration(agent, messages=messages, conversation_history=[], original_user_message="start",
                    api_call_count=1, interrupted=False, _turn_exit_reason=None)

    rows = [row["content"] or "" for row in db.get_messages(agent.session_id)]
    assert any("then redirect" in text for text in rows) is saved, rows
    assert any(PLAIN in text for text in rows) is saved
    order = [i for i, m in enumerate(messages) if PLAIN in m["content"] or "then redirect" in m["content"]]
    assert len(order) == 2 and PLAIN in messages[order[0]]["content"]


def test_a_plain_steer_ahead_of_a_ticketed_redirect_is_handed_back_too(db):
    """Both arrive during the second request; the rebuilt one is over the byte cap. The redirect's checkpoint
    saved the steer as sent, and only the ticketed redirect came back."""
    agent = _agent(db)
    calls = []

    def model_call(_api_kwargs):
        calls.append(1)
        if len(calls) == 2:
            assert agent.steer(PLAIN) and agent.redirect("new direction", ticket="adm-1")
            raise InterruptedError("request cancelled by the redirect")
        call = SimpleNamespace(id="c1", type="function", function=SimpleNamespace(name=_PROBE, arguments="{}"))
        return _mock_response(content=None, finish_reason="tool_calls", tool_calls=[call])

    agent._interruptible_api_call = model_call
    with patch("agent.turn_body_budget._body_cap", side_effect=lambda _agent: 10 if len(calls) == 2 else None):
        result = agent.run_conversation("do the task")
    assert len(calls) == 2 and result["body_too_large"] is True
    saved = [row["content"] or "" for row in db.get_messages(agent.session_id)]
    assert not any(PLAIN in text or "new direction" in text for text in saved), saved
    assert result.get("pending_steer") == PLAIN
    assert agent.withdraw_steer("adm-1") is True


@pytest.mark.parametrize("max_iterations", [90, 1], ids=["next-request", "budget-summary"])
def test_a_dispatched_plain_steer_is_saved_before_the_provider_is_called(db, max_iterations):
    """A process killed during that request never reaches the turn's next save, and nobody else holds the text."""
    agent = _agent(db)
    agent.max_iterations = max_iterations
    saved: list = []

    def model_call(api_kwargs):
        if any(PLAIN in str(m.get("content")) for m in api_kwargs["messages"]):
            saved.append([row["content"] or "" for row in db.get_messages(agent.session_id)])
            return _mock_response(content="done", finish_reason="stop")
        call = SimpleNamespace(id="c1", type="function", function=SimpleNamespace(name=_PROBE, arguments="{}"))
        return _mock_response(content=None, finish_reason="tool_calls", tool_calls=[call])

    agent._interruptible_api_call = model_call
    _DURING_TOOL.append(lambda: agent.steer(PLAIN))
    try:
        agent.run_conversation("do the task")
    finally:
        _DURING_TOOL.clear()
    assert len(saved) == 1 and sum(PLAIN in text for text in saved[0]) == 1, saved
    assert sum(PLAIN in (row["content"] or "") for row in db.get_messages(agent.session_id)) == 1


def _turn_killed_during_the_rebuilt_request(path):
    """A process of its own, not a fork of pytest: on macOS a forked child died of SIGSEGV in the system's proxy read."""
    agent, calls = _agent(SessionDB(path)), []

    def model_call(_api_kwargs):
        calls.append(1)
        if len(calls) == 3:
            os.kill(os.getpid(), signal.SIGKILL)
        if len(calls) == 2:
            assert agent.steer(PLAIN) and agent.redirect("new direction", ticket="adm-1")
            raise InterruptedError("request cancelled by the redirect")
        call = SimpleNamespace(id="c1", type="function", function=SimpleNamespace(name=_PROBE, arguments="{}"))
        return _mock_response(content=None, finish_reason="tool_calls", tool_calls=[call])

    agent._interruptible_api_call = model_call
    agent.run_conversation("do the task")


@pytest.mark.platforms("posix")
def test_a_kill_during_the_rebuilt_request_keeps_the_plain_steer_ahead_of_a_ticketed_redirect(tmp_path):
    """The redirect's checkpoint held the steer back, and the next save came only once the call returned. The
    ticketed redirect stays out of the transcript: its owner runs it again."""
    path = tmp_path / "state.db"
    child = subprocess.run([sys.executable, "-m", __name__, str(path)], cwd=Path(__file__).parents[2],
                           capture_output=True, text=True, timeout=60)
    assert child.returncode == -signal.SIGKILL, child.stderr
    store = SessionDB(path)
    try:
        rows = [row["content"] or "" for row in store.get_messages(SESSION)]
    finally:
        store.close()
    assert sum(PLAIN in text for text in rows) == 1, rows
    assert not any("new direction" in text for text in rows), rows


def test_chat_keeps_the_steer_its_string_reply_cannot_name(db):
    agent = _agent(db)
    result = {"final_response": "too large", "pending_steer": PLAIN}
    with patch.object(agent, "run_conversation", return_value=result):
        assert agent.chat("do the task") == "too large"
    assert agent._pending_steer == PLAIN


@pytest.mark.parametrize("end", EXITS)
def test_an_exit_with_no_steer_leaves_the_interrupt_and_the_result_alone(db, end):
    agent = _agent(db)
    agent.interrupt("next message")
    result = EXITS[end](agent, [{"role": "user", "content": "start"}])
    assert "pending_steer" not in result
    assert agent._interrupt_requested is True and agent._interrupt_message == "next message"


@pytest.mark.parametrize("stop, handed_back", [
    (None, PLAIN), (lambda agent: agent.interrupt("next message"), PLAIN), (lambda agent: agent.hard_interrupt(), None),
], ids=["completed", "new-message", "user-stop"])
def test_a_codex_app_server_turn_hands_a_buffered_steer_back_unless_stopped(db, stop, handed_back):
    """That runtime has no tool tail to drain into, and clears the interrupt itself. A Stop drops the steer
    for good: left in the buffer, the next turn would hand it back."""
    from agent.codex_runtime import _consume_user_interrupt, _turn_result

    agent = _agent(db)
    agent.steer(PLAIN)
    state = SimpleNamespace(user_message="start", _spoken_reply_note=None, original_user_message="start", messages=[],
                            effective_task_id="t", _should_review_memory=False, turn_id="turn")

    def codex_turn(**_kwargs):
        if stop:
            stop(agent)
        return _turn_result(_consume_user_interrupt(agent), [], api_calls=1, completed=not stop, error=None,
                            final_response="x")

    with patch.object(agent, "_run_codex_app_server_turn", side_effect=codex_turn):
        result = _codex_app_server_turn(agent, state)
    assert result["interrupted"] is bool(stop)
    assert result.get("pending_steer") == handed_back
    assert agent._pending_steer is None


AGENT = Path(__file__).resolve().parents[2] / "agent"
_SETTLERS = {"unfinalized_result": "turn_interrupt_exit", "_settle_leftover_steer": "turn_finalizer"}  # name: its module
_SAVES = {"_persist_session", "_flush_messages_to_session_db"}
_MARK = re.compile(r"# steer-exit: (builder|exempt) -- \S.*$")


def _callee(node) -> str:
    func = node.func if isinstance(node, ast.Call) else None
    return getattr(func, "id", None) or getattr(func, "attr", "")


class _Module:
    """The turn results, saves and markers of one module's source."""

    def __init__(self, name: str, source: str):
        self.name, self.lines, tree = name, source.splitlines(), ast.parse(source)
        self.parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
        self.nodes = list(ast.walk(tree))
        # A local closure that settles the result it is given (the preflight gate's ``_done``) counts as the helper:
        # that definition, not its name.
        self.settling: set = set()
        self.settling = {
            self.owner(node) for node in self.nodes if self.settles(node) and node.args
            and isinstance(node.args[-1], ast.Name) and node.args[-1].id in self.parameters(node)
            and self.unconditional(node, node.args[-1].id)}

    def chain(self, node):
        while node := self.parents.get(node):
            yield node

    def owner(self, node):
        """The function *node* is in, None at module level."""
        return next((n for n in self.chain(node) if isinstance(n, ast.FunctionDef)), None)

    def definitions(self, call) -> list:
        """The functions of this module the plain name *call* uses can mean: those of the nearest scope with one."""
        if not isinstance(call.func, ast.Name):
            return []
        same = [n for n in self.nodes if isinstance(n, ast.FunctionDef) and n.name == call.func.id
                and not isinstance(self.parents[n], ast.ClassDef)]
        scopes = [*(n for n in self.chain(call) if isinstance(n, ast.FunctionDef)), None]
        return next((found for scope in scopes if (found := [n for n in same if self.owner(n) is scope])), [])

    def settles(self, node) -> bool:
        """*node* calls the helper, or a closure that settles."""
        name = _callee(node)
        if not name:
            return False
        if defined := self.definitions(node):
            return all(d in self.settling or (self.owner(d) is None and _SETTLERS.get(name) == self.name)
                       for d in defined)
        return name in _SETTLERS

    def parameters(self, node) -> set:
        owner = self.owner(node)
        return {a.arg for a in owner.args.args} if owner else set()

    def unconditional(self, node, result: str) -> bool:
        """Every call of the closure *node* is in reaches *node*: no return above it, and no branch around it but
        ``if <result> is not None:``."""
        for outer in self.chain(node):
            if isinstance(outer, ast.FunctionDef):
                return not any(isinstance(n, ast.Return) and n.lineno < node.lineno for n in ast.walk(outer))
            if isinstance(outer, ast.If) and ast.unparse(outer.test) == f"{result} is not None" and not outer.orelse:
                continue
            if not isinstance(outer, (ast.Expr, ast.Assign, ast.Return, ast.Call)):
                return False
        return False

    def function(self, node) -> str:
        owner = self.owner(node)
        return owner.name if owner else "<module>"

    def mark(self, node):
        """The marker kind on the first line of the statement *node* is in."""
        stmt = next(n for n in (node, *self.chain(node)) if isinstance(n, ast.stmt))
        found = _MARK.search(self.lines[stmt.lineno - 1])
        return found and found[1]

    def results(self, builders: set) -> list:
        def is_result(node) -> bool:
            if isinstance(node, ast.Dict):
                return any(isinstance(k, ast.Constant) and k.value == "final_response" for k in node.keys)
            return _callee(node) in builders or (
                _callee(node) == "dict" and any(k.arg == "final_response" for k in node.keywords))
        return [node for node in self.nodes if is_result(node)]

    def settled(self, node) -> bool:
        return any(self.settles(outer) for outer in self.chain(node))


def _check(sources: dict) -> tuple[list, Counter]:
    """``(offences, markers)`` for ``{module name: source}``."""
    modules = [_Module(name, source) for name, source in sources.items()]
    builders: set = set()
    while True:  # a builder may be built from another one
        found = {m.function(node) for m in modules for node in m.results(builders) if m.mark(node) == "builder"}
        if found <= builders:
            break
        builders |= found
    offences, marks = [], Counter()
    for m in modules:
        ends: dict = {}  # function -> line of its last turn result
        for node in m.results(builders):
            ends[m.function(node)] = max(node.lineno, ends.get(m.function(node), 0))
            if kind := m.mark(node):
                marks[m.name, m.function(node), kind] += 1
            elif not m.settled(node):
                offences.append(f"{m.name}:{node.lineno} {m.function(node)}: a turn result outside unfinalized_result()")
        offences += [f"{m.name}:{node.lineno} {m.function(node)}: saves the turn without save_unfinalized_turn()"
                     for node in m.nodes if _callee(node) in _SAVES and node.lineno < ends.get(m.function(node), 0)
                     and m.function(node) != "finalize_turn"]
        written = sum(1 for line in m.lines if "# steer-exit:" in line)
        if written != sum(n for (name, _f, _k), n in marks.items() if name == m.name):
            offences.append(f"{m.name}: a steer-exit marker with no reason, or on no turn result")
    return offences, marks


def _turn_sources() -> dict:
    paths = [*sorted(AGENT.glob("turn_*.py")), AGENT / "conversation_loop.py"]
    return {path.stem: path.read_text(encoding="utf-8") for path in paths}


def test_every_exit_that_skips_the_finalizer_settles_the_steer():
    """Adding a row to the second assertion is a claim about that exit: read its reason."""
    offences, marks = _check(_turn_sources())
    assert offences == []
    assert {where: n for where, n in marks.items() if where[2] == "exempt"} == {
        ("turn_finalizer", "finalize_turn", "exempt"): 1,
        ("turn_interrupt_exit", "abort_turn_on_interrupt", "exempt"): 1,
        ("turn_facade_lease", "admit_durable_turn_lease", "exempt"): 1,
        ("turn_facade_lease", "_lease_not_acquired_result", "exempt"): 2,
        ("turn_overflow", "fail_turn", "exempt"): 1,
        ("turn_overflow", "compress", "exempt"): 2,
    }


_EXIT = "def new_exit(agent, messages, history):\n"
_RESULT = '{"final_response": "x", "messages": messages}'
_SETTLING_DONE = ("def other_exit(agent, messages):\n    def _done(result):\n"
                  "        return unfinalized_result(agent, messages, result)\n"
                  f"    return _done({_RESULT})\n")


@pytest.mark.parametrize("planted, offence", [
    (f"    return {_RESULT}\n", "new_exit: a turn result outside"),
    ("    return dict(final_response='x', messages=messages)\n", "new_exit: a turn result outside"),
    ("    return Verdict('return', kept_unsent_result(agent, messages, 1))\n", "new_exit: a turn result outside"),
    (f"    agent._persist_session(messages, history)\n    return unfinalized_result(agent, messages, {_RESULT})\n",
     "new_exit: saves the turn without"),
    (f"    return unfinalized_result(agent, messages, {_RESULT})  # steer-exit: exempt\n", "marker with no reason"),
    ("    def _done(result):\n        if agent.stopped:\n            unfinalized_result(agent, messages, result)\n"
     f"        return result\n    return _done({_RESULT})\n", "new_exit: a turn result outside"),
    (f"    def _done(result):\n        return result\n    return _done({_RESULT})\n\n\n" + _SETTLING_DONE,
     "new_exit: a turn result outside"),
    (f"    return _done({_RESULT})\n\n\n" + _SETTLING_DONE, "new_exit: a turn result outside"),
    (f"    def unfinalized_result(agent, messages, result):\n        return result\n"
     f"    return unfinalized_result(agent, messages, {_RESULT})\n", "new_exit: a turn result outside"),
], ids=["dict", "dict-call", "builder-call", "saved-first", "no-reason", "conditional-closure",
        "closure-named-like-a-settling-one", "another-function's-closure", "closure-named-like-the-helper"])
def test_a_planted_exit_that_skips_the_helper_is_refused(planted, offence):
    offences, _marks = _check({**_turn_sources(), "turn_planted": _EXIT + planted})
    assert len(offences) == 1 and offence in offences[0], offences


if __name__ == "__main__":
    _turn_killed_during_the_rebuilt_request(Path(sys.argv[1]))
