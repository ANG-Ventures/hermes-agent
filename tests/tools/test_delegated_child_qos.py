"""Delegated-child terminal commands start under darwin background QoS (t_ba9c58b0)."""
from __future__ import annotations

import pytest

from agent.delegation_context import DELEGATED_CHILD_ENV_MARKER, delegated_child_context
from terminal_backends import delegated_child_qos as qos
from tests.agent import test_run_agent as _base
from tests.agent.test_run_agent import _mock_assistant_msg, _mock_tool_call

agent = _base.agent


@pytest.fixture
def darwin(monkeypatch, tmp_path):
    """Pretend to be macOS with taskpolicy present and the off switch under tmp_path."""
    monkeypatch.setattr(qos, "_IS_DARWIN", True)
    monkeypatch.setattr(qos.os, "access", lambda path, mode: path == qos.TASKPOLICY)
    switch = tmp_path / "state" / "spawn-guard" / qos.OFF_SWITCH_NAME
    monkeypatch.setattr(qos, "off_switch_path", lambda: switch)
    monkeypatch.delenv(DELEGATED_CHILD_ENV_MARKER, raising=False)
    return switch


def test_delegated_child_gets_background_prefix(darwin):
    with delegated_child_context():
        assert qos.background_prefix() == [qos.TASKPOLICY, "-b"]


def test_process_env_marker_also_counts(darwin, monkeypatch):
    monkeypatch.setenv(DELEGATED_CHILD_ENV_MARKER, "/tmp/root")
    assert qos.background_prefix() == [qos.TASKPOLICY, "-b"]


def test_operator_session_is_untouched(darwin):
    assert qos.background_prefix() == []


def test_off_switch_is_read_per_call(darwin):
    with delegated_child_context():
        darwin.parent.mkdir(parents=True)
        darwin.write_text("off\n")
        assert qos.background_prefix() == []
        darwin.unlink()
        assert qos.background_prefix() == [qos.TASKPOLICY, "-b"]


def test_noop_off_macos(darwin, monkeypatch):
    monkeypatch.setattr(qos, "_IS_DARWIN", False)
    with delegated_child_context():
        assert qos.background_prefix() == []


def test_noop_without_taskpolicy(darwin, monkeypatch):
    monkeypatch.setattr(qos.os, "access", lambda path, mode: False)
    with delegated_child_context():
        assert qos.background_prefix() == []


def test_default_off_switch_lives_under_the_root_spawn_guard_dir():
    path = qos.off_switch_path()
    assert path.parts[-3:] == ("state", "spawn-guard", "delegated-background.disabled")


def test_run_bash_argv_starts_with_taskpolicy(darwin, monkeypatch, tmp_path):
    from terminal_backends import local

    seen = {}

    class _Proc:
        pid = 0

    def fake_spawn(args, **kwargs):
        seen["args"] = list(args)
        return _Proc()

    monkeypatch.setattr(local, "spawn_popen", fake_spawn)
    monkeypatch.setattr(local, "_find_bash", lambda: "/bin/bash")
    monkeypatch.setattr(local.os, "getpgid", lambda pid: 0)
    env = local.LocalEnvironment.__new__(local.LocalEnvironment)
    env.env = {}
    env.cwd = str(tmp_path)
    with delegated_child_context():
        env._run_bash("echo hi")
    assert seen["args"][:2] == [qos.TASKPOLICY, "-b"]
    assert seen["args"][-2:] == ["-c", "echo hi"]
    env._run_bash("echo hi")
    assert seen["args"][0] != qos.TASKPOLICY


def test_background_process_argv_starts_with_taskpolicy(darwin, monkeypatch):
    from terminal_backends import process_registry
    from terminal_backends.process_registry import ProcessRegistry, ProcessSession

    monkeypatch.setattr(process_registry, "_find_shell", lambda: "/bin/bash")

    reg = ProcessRegistry.__new__(ProcessRegistry)
    session = ProcessSession(id="proc_x", command="sleep 1")
    with delegated_child_context():
        argv = reg._scope_argv(session, "sleep 1", "proc_x", "Local")
    assert argv[:2] == [qos.TASKPOLICY, "-b"]
    assert argv[-1] == "set +m; sleep 1"


# --- t_a915cd39: card-event helpers can leave the background tier -------------------------------------------


@pytest.fixture
def helper_key(monkeypatch):
    """``set(value)``: ``delegation.boomerang.wake_child.normal_priority`` in config.yaml (None: no such key)."""
    import json

    from hermes_constants import get_hermes_home

    path = get_hermes_home() / "config.yaml"

    def set_key(value):
        wake_child = {} if value is None else {"normal_priority": value}
        path.write_text(json.dumps({"delegation": {"boomerang": {"wake_child": wake_child}}}), encoding="utf-8")

    set_key(None)
    return set_key


def _bash_argv(monkeypatch, tmp_path):
    """The argv ``LocalEnvironment._run_bash`` starts for ``echo hi`` in the current context."""
    from terminal_backends import local

    seen = []

    class _Proc:
        pid = 0

    monkeypatch.setattr(local, "spawn_popen", lambda args, **kw: seen.append(list(args)) or _Proc())
    monkeypatch.setattr(local, "_find_bash", lambda: "/bin/bash")
    monkeypatch.setattr(local.os, "getpgid", lambda pid: 0)
    env = local.LocalEnvironment.__new__(local.LocalEnvironment)
    env.env, env.cwd = {}, str(tmp_path)
    env._run_bash("echo hi")
    return seen[0]


def _started_by(entry, probe):
    """``probe()`` inside a delegated child that the gateway's wake path starts for ``entry``."""
    import contextvars

    from gateway import kanban_wake_queue as wq

    def child():
        with delegated_child_context("child-session"):
            return probe()

    # As _run_child_watched does: a copy of the caller's context, on the child's own thread.
    return contextvars.copy_context().run(wq.unless_stopped, entry, None, child)


@pytest.fixture
def wake_path(monkeypatch):
    from gateway import kanban_wake_queue as wq

    monkeypatch.setattr(wq, "is_stopped", lambda state: False)


BACKGROUND = [qos.TASKPOLICY, "-b", "/bin/bash", "-c", "echo hi"]
NORMAL = ["/bin/bash", "-c", "echo hi"]
CARD_EVENT, SESSION_ASK = {"event_id": 7, "task_id": "t_1"}, {"asker_sid": "s1", "task_id": ""}


@pytest.mark.parametrize("value", [None, False, "off", ""])
def test_key_off_leaves_a_helpers_command_line_as_it_was(darwin, wake_path, helper_key, monkeypatch, tmp_path, value):
    helper_key(value)
    assert _started_by(CARD_EVENT, lambda: _bash_argv(monkeypatch, tmp_path)) == BACKGROUND


def test_key_on_lifts_only_the_card_event_helper(darwin, wake_path, helper_key, monkeypatch, tmp_path):
    helper_key(True)

    def argv():
        return _bash_argv(monkeypatch, tmp_path)

    def grandchild():
        with delegated_child_context("grandchild-session"):
            return argv()

    assert _started_by(CARD_EVENT, argv) == NORMAL
    assert _started_by(CARD_EVENT, grandchild) == BACKGROUND, "a helper's own subagent is an ordinary child"
    assert _started_by(SESSION_ASK, argv) == BACKGROUND, "a session ask is not a card event"
    with delegated_child_context("ordinary"):   # the same thread, after a helper ran
        assert argv() == BACKGROUND


def test_key_is_read_per_command(darwin, wake_path, helper_key):
    def flip():
        seen = [qos.background_prefix()]
        for value in (True, False):
            helper_key(value)
            seen.append(qos.background_prefix())
        return seen

    assert _started_by(CARD_EVENT, flip) == [[qos.TASKPOLICY, "-b"], [], [qos.TASKPOLICY, "-b"]]


def test_unreadable_key_keeps_the_background_tier(darwin, wake_path, helper_key):
    from hermes_constants import get_hermes_home

    (get_hermes_home() / "config.yaml").write_text("delegation: {boomerang: {wake_child: [on]}}", encoding="utf-8")
    assert _started_by(CARD_EVENT, qos.background_prefix) == [qos.TASKPOLICY, "-b"]


def test_a_config_that_stops_parsing_puts_the_helper_back_in_the_background_tier(darwin, wake_path, helper_key):
    from hermes_constants import get_hermes_home

    def break_it():
        before = qos.background_prefix()
        (get_hermes_home() / "config.yaml").write_text("delegation: [", encoding="utf-8")
        return before, qos.background_prefix(), qos.background_prefix()

    helper_key(True)
    background = [qos.TASKPOLICY, "-b"]
    assert _started_by(CARD_EVENT, break_it) == ([], background, background)


@pytest.mark.parametrize(("value", "lifted"), [
    (True, True), ("on", True), (1, True), ({"enabled": False}, False), ([True], False), (2, False)])
def test_only_a_recognised_true_scalar_lifts_the_tier(darwin, wake_path, helper_key, value, lifted):
    helper_key(value)
    assert _started_by(CARD_EVENT, qos.background_prefix) == ([] if lifted else [qos.TASKPOLICY, "-b"])


@pytest.fixture
def terminal_line(wake_path, helper_key, agent, monkeypatch, tmp_path, caplog):
    """``run(execute, entry, command)``: the tier suffix on the completion line of one real ``terminal`` call."""
    import json
    import logging

    policy = tmp_path / "taskpolicy"
    policy.write_text('#!/bin/sh\nshift\nexec "$@"\n', encoding="utf-8")
    policy.chmod(0o755)
    monkeypatch.setattr(qos, "TASKPOLICY", str(policy))
    monkeypatch.setattr(qos, "_IS_DARWIN", True)
    agent.valid_tool_names = {"terminal"}

    def run(execute, entry, command):
        caplog.clear()
        messages = []
        call = _mock_tool_call(name="terminal", arguments=json.dumps({"command": command}), call_id="c1")
        with caplog.at_level(logging.INFO, logger="agent.tool_executor"):
            _started_by(entry, lambda: getattr(agent, execute)(
                _mock_assistant_msg(content="", tool_calls=[call]), messages, "task-1"))
        [line] = [r.getMessage() for r in caplog.records if r.getMessage().startswith("tool terminal completed")]
        return line.partition(" chars)")[2]

    return run


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("execute", ["_execute_tool_calls_sequential", "_execute_tool_calls_concurrent"])
def test_a_helpers_tool_line_names_the_tier_its_command_started_in(terminal_line, helper_key, monkeypatch, execute):
    import shlex

    from hermes_constants import get_hermes_home

    path = get_hermes_home() / "config.yaml"

    def flip_to(value):  # the command itself changes the key, after its own shell has started
        helper_key(value)
        after = path.read_text(encoding="utf-8")
        helper_key(not value)
        return f"printf %s {shlex.quote(after)} > {shlex.quote(str(path))}"

    assert terminal_line(execute, CARD_EVENT, flip_to(True)) == " tier=background"
    assert terminal_line(execute, CARD_EVENT, flip_to(False)) == " tier=normal"
    assert terminal_line(execute, SESSION_ASK, "true") == ""
    # An SSH backend starts no local shell under the prefix.
    monkeypatch.setattr("tools.calls.handle_function_call", lambda *a, **kw: '{"output": "", "exit_code": 0}')
    assert terminal_line(execute, CARD_EVENT, "true") == ""
