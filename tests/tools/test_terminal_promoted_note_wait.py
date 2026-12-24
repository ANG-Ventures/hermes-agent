"""The poll-only promotion note points the model at process(action="wait"), not a poll loop.

A session that cannot receive completion notifications gets a promoted background process; the
note must name the blocking wait action (process_registry exposes it) instead of telling the model
to burn a request per poll.
"""
import json

from tools.terminal_tool import _with_promoted_note


def _note(notify: bool) -> str:
    spawn = json.dumps({"output": "Background process started", "session_id": "proc_x",
                        "notify_on_complete": notify})
    return json.loads(_with_promoted_note(spawn, 9999))["promoted_from_foreground"]


def test_poll_only_note_names_the_wait_action():
    note = _note(notify=False)
    assert 'process_manage(action="wait", session_id=...)' in note
    assert "poll it" not in note
    assert "9999" in note


def test_poll_only_note_states_the_real_wait_bound(monkeypatch):
    """Prism 1d24e0010cc1: one wait call returns after TERMINAL_TIMEOUT, not at process exit."""
    monkeypatch.setenv("TERMINAL_TIMEOUT", "77")
    note = _note(notify=False)
    assert "block until it exits" not in note
    assert "at most 77s" in note
    assert "again" in note and "exited" in note


def test_notify_note_unchanged():
    note = _note(notify=True)
    assert "notify_on_complete=true" in note


def test_promotion_notes_name_a_tool_the_model_can_call():
    """Prism 3f8304288ade: the schema name is process_manage; a bare `process` call is an unknown tool
    at turn validation (the legacy alias applies only later, and fuzzy repair does not reach it)."""
    import re

    import tools.process_manage_tool  # noqa: F401  registers process_manage
    from tools.registry import registry

    for notify in (True, False):
        names = set(re.findall(r"\b(\w+)\(action=", _note(notify=notify)))
        assert names == {"process_manage"}, names
    assert "process_manage" in registry.get_all_tool_names()


def test_wait_bound_follows_the_bound_terminal_scope(monkeypatch):
    """Prism 1100dde88cc1: a multiplexed process serving another profile states and uses that profile's
    terminal.timeout, not the launch process's TERMINAL_TIMEOUT."""
    from terminal_backends.process_registry import wait_max_timeout
    from terminal_backends.terminal_scope import TerminalPolicyRefusal, reset_terminal_scope, set_terminal_scope

    monkeypatch.setenv("TERMINAL_TIMEOUT", "180")
    token = set_terminal_scope({"TERMINAL_TIMEOUT": "5"})
    try:
        assert wait_max_timeout() == 5
        assert "at most 5s" in _note(notify=False)
    finally:
        reset_terminal_scope(token)
    assert wait_max_timeout() == 180
    token = set_terminal_scope(TerminalPolicyRefusal("unreadable"))
    try:
        assert wait_max_timeout() == 180  # refusal scope: the default, never the ambient env
    finally:
        reset_terminal_scope(token)


def _called_tools(text: str) -> set:
    import re

    return set(re.findall(r"\b(\w+)\(action=", text))


def test_notify_unsupported_text_names_process_manage(monkeypatch):
    """Prism aee0e16b54cc: a promotion in a one-shot session also returns notify_unsupported; the
    full spawn response must point only at process_manage."""
    from types import SimpleNamespace

    from tools.terminal_tool_background import _apply_async_support

    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_test")  # async delivery unsupported
    result = {"output": "Background process started", "session_id": "proc_x", "notify_on_complete": True}
    notify, _ = _apply_async_support(SimpleNamespace(id="proc_x"), result, True, None)
    assert notify is False
    promoted = json.loads(_with_promoted_note(json.dumps(result), 9999))
    texts = " ".join(v for v in promoted.values() if isinstance(v, str))
    assert _called_tools(promoted["notify_unsupported"]) == {"process_manage"}
    assert _called_tools(texts) == {"process_manage"}


def _running(sid, notify):
    import time

    from terminal_backends.process_registry import ProcessSession

    s = ProcessSession(id=sid, command="sleep 999", task_id="t1", started_at=time.time())
    s.notify_on_complete = notify
    return s


def test_wait_timeout_note_names_process_manage(monkeypatch):
    """Prism aee0e16b54cc: a wait that outlasts its window tells the model to call process_manage."""
    from terminal_backends.process_registry import ProcessRegistry

    monkeypatch.setenv("TERMINAL_TIMEOUT", "1")
    reg = ProcessRegistry()
    for notify in (True, False):
        sess = _running(f"proc_w{int(notify)}", notify)
        reg._running[sess.id] = sess
        out = reg.wait(sess.id, timeout=1)
        assert out["status"] == "timeout", out
        assert _called_tools(out["timeout_note"]) == {"process_manage"}, out["timeout_note"]


def test_nonpositive_wait_limit_falls_back_to_default(monkeypatch):
    """Prism 701caa8b6c05: terminal.timeout 0 in the bound scope must not clamp every wait to 0 s."""
    import time

    from terminal_backends.process_registry import ProcessRegistry, ProcessSession, wait_max_timeout
    from terminal_backends.terminal_scope import reset_terminal_scope, set_terminal_scope

    monkeypatch.setenv("TERMINAL_TIMEOUT", "180")
    reg = ProcessRegistry()
    done = ProcessSession(id="proc_done", command="true", task_id="t1", started_at=time.time(),
                          exited=True, exit_code=0)
    reg._finished[done.id] = done
    for raw in ("0", "-5"):
        token = set_terminal_scope({"TERMINAL_TIMEOUT": raw})
        try:
            assert wait_max_timeout() == 180
            assert "at most 180s" in _note(notify=False)
            assert reg.wait("proc_done", timeout=5)["status"] == "exited"
        finally:
            reset_terminal_scope(token)
