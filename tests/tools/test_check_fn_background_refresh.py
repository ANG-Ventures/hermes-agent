"""A turn answers tool availability from the last verdict; the refresh runs in the background (t_f9e847ec)."""

import threading

import pytest

from tests.waiting import wait_until
from tools import registry as registry_module
from tools.registry import _check_fn_cached, invalidate_check_fn_cache


@pytest.fixture(autouse=True)
def _fast_clock(monkeypatch):
    """The real background thread, with its 30 s / 60 s / 5 s windows shrunk."""
    monkeypatch.setattr(registry_module, "_CHECK_FN_TTL_SECONDS", 0.05)
    monkeypatch.setattr(registry_module, "_CHECK_FN_FAILURE_GRACE_SECONDS", 0.2)
    monkeypatch.setattr(registry_module, "_CHECK_FN_GRACE_REUSE_SECONDS", 0.02)
    invalidate_check_fn_cache()
    yield
    invalidate_check_fn_cache()


def test_readers_never_probe_again_and_a_tool_that_goes_down_drops_out():
    up = [True]

    def probe():
        return up[0]

    callers = []
    real_call = registry_module._call_check_fn

    def recording_call(fn, **kwargs):
        callers.append(threading.current_thread())
        return real_call(fn, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(registry_module, "_call_check_fn", recording_call)
        assert _check_fn_cached(probe) is True
        assert callers == [threading.current_thread()]  # never checked: asked once, by its reader

        # Refreshed repeatedly although nobody reads it, and a read past the TTL does not ask itself.
        assert wait_until(lambda: len(callers) >= 4, timeout=10.0)
        assert _check_fn_cached(probe) is True

        up[0] = False
        assert wait_until(lambda: _check_fn_cached(probe) is False, timeout=10.0)
        up[0] = True
        assert wait_until(lambda: _check_fn_cached(probe) is True, timeout=10.0)
        assert callers.count(threading.current_thread()) == 1


def test_a_read_during_a_slow_refresh_answers_at_once_from_the_last_verdict():
    entered, release, calls = threading.Event(), threading.Event(), []

    def slow_after_the_first():
        calls.append(1)
        if len(calls) > 1:
            entered.set()
            assert release.wait(30)
        return True

    assert _check_fn_cached(slow_after_the_first) is True
    assert entered.wait(10)  # the refresh is running and stuck
    answers = []
    reader = threading.Thread(target=lambda: answers.append(_check_fn_cached(slow_after_the_first)), daemon=True)
    reader.start()
    reader.join(5)
    try:
        assert answers == [True]
    finally:
        release.set()


def test_an_edited_env_file_is_asked_by_the_next_reader(tmp_path, monkeypatch):
    """The refresher only holds the last reader's secrets, so after a ``.env`` edit its answer would be
    stale; a new session would pin tools[] without the tool the user just configured. The refresher is
    kept idle here: the reader itself notices the edit."""
    monkeypatch.setattr(registry_module, "_CHECK_FN_TTL_SECONDS", 3600.0)
    from agent.secret_scope import get_secret, reset_secret_scope, set_secret_scope

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / ".env").write_text("")

    def keyed():
        return bool(get_secret("REFRESH_PROBE_KEY"))

    def read(secrets):
        token = set_secret_scope(secrets)
        try:
            return _check_fn_cached(keyed)
        finally:
            reset_secret_scope(token)

    assert read({}) is False
    (tmp_path / ".env").write_text("REFRESH_PROBE_KEY=k\n")
    assert registry_module.get_cached_check_fn_result(keyed) is None
    assert read({"REFRESH_PROBE_KEY": "k"}) is True


@pytest.fixture
def two_turns(tmp_path, monkeypatch):
    """``read(turn)`` asks under the secrets that turn loaded at its start; ``edit(text)`` changes the ``.env``."""
    from agent.secret_scope import build_profile_secret_scope, get_secret, reset_secret_scope, set_secret_scope

    monkeypatch.setattr(registry_module, "_CHECK_FN_TTL_SECONDS", 3600.0)  # the refresher stays idle
    monkeypatch.setattr(registry_module, "_CHECK_FN_FAILURE_GRACE_SECONDS", 0.0)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("REFRESH_PROBE_KEY", raising=False)

    class Turns:
        probes = []
        start = staticmethod(lambda: build_profile_secret_scope(tmp_path))
        edit = staticmethod((tmp_path / ".env").write_text)

        def keyed(self):
            self.probes.append(bool(get_secret("REFRESH_PROBE_KEY")))
            return self.probes[-1]

        def read(self, secrets):
            token = set_secret_scope(secrets)
            try:
                return _check_fn_cached(self.check)
            finally:
                reset_secret_scope(token)

    turns = Turns()
    turns.probes, turns.check = [], turns.keyed
    turns.edit("OTHER=1\n")
    return turns


def test_a_turn_from_before_an_edit_does_not_answer_for_a_new_session(two_turns):
    """Prism aa1aba4c0f94 / b5ea2a7213d6, red on base: the old turn's False was stored as the edited file's answer."""
    old = two_turns.start()
    two_turns.edit("REFRESH_PROBE_KEY=k\n")
    assert [two_turns.read(old), two_turns.read(old)] == [False, False]
    assert two_turns.probes == [False], "the old turn keeps its own answer"
    new = two_turns.start()
    assert two_turns.read(new) is True

    # Read by the old turn again: the verdict and the secrets the refresher asks with stay the new session's.
    two_turns.read(old)
    (entry,) = registry_module._check_fn_cache.values()
    entry.due = 0.0
    registry_module._refresh_check_fns()
    assert two_turns.probes == [False, True, True]
    assert two_turns.read(new) is True


def test_an_old_turns_slow_probe_neither_serves_nor_replaces_a_new_sessions(two_turns, monkeypatch):
    entered, release, keyed = threading.Event(), threading.Event(), two_turns.keyed

    def slow_with_the_old_secrets():
        answer = keyed()
        if not answer:
            entered.set()
            assert release.wait(30)
        return answer

    two_turns.check = slow_with_the_old_secrets
    old, answers = two_turns.start(), []
    two_turns.edit("REFRESH_PROBE_KEY=k\n")
    turn = threading.Thread(target=lambda: answers.append(two_turns.read(old)), daemon=True)
    turn.start()
    assert entered.wait(10)
    try:
        assert two_turns.read(two_turns.start()) is True  # its own probe, not the one already running
    finally:
        release.set()
    turn.join(10)
    assert answers and two_turns.read(two_turns.start()) is True
    assert two_turns.probes == [False, True], "the late old answer left the new session's verdict in place"


def test_a_removed_key_gets_no_grace_from_an_old_turn(two_turns, monkeypatch):
    two_turns.edit("REFRESH_PROBE_KEY=k\n")
    old = two_turns.start()
    two_turns.edit("")
    monkeypatch.setattr(registry_module, "_CHECK_FN_FAILURE_GRACE_SECONDS", 3600.0)
    assert two_turns.read(old) is True
    assert two_turns.read(two_turns.start()) is False


def test_a_failing_check_after_an_edit_is_asked_once_not_by_every_reader(tmp_path, monkeypatch):
    """Prism 52d33e9ff1ba, red on base: inside the grace window nothing was stored, so each reader waited for the probe."""
    monkeypatch.setattr(registry_module, "_CHECK_FN_FAILURE_GRACE_SECONDS", 3600.0)
    monkeypatch.setattr(registry_module, "_ensure_check_fn_refresher", lambda: True)  # and it never asks here
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    up, probes = [True], []

    def check():
        probes.append(1)
        return up[0]

    assert _check_fn_cached(check) is True
    up[0] = False
    (tmp_path / ".env").write_text("EDITED=1\n")
    assert [_check_fn_cached(check) for _ in range(5)] == [True] * 5
    assert len(probes) == 2

    # Where no refresher can start, the reader after the retry time asks.
    monkeypatch.setattr(registry_module, "_ensure_check_fn_refresher", lambda: False)
    (entry,) = registry_module._check_fn_cache.values()
    entry.at -= 3600.0
    assert _check_fn_cached(check) is True
    assert len(probes) == 3


def test_a_verdict_nobody_reads_is_dropped_and_the_thread_ends(monkeypatch):
    monkeypatch.setattr(registry_module, "_CHECK_FN_IDLE_SECONDS", 0.0)
    assert _check_fn_cached(lambda: True) is True
    assert wait_until(lambda: registry_module._check_fn_refresher is None, timeout=10.0)
    assert not registry_module._check_fn_cache


def test_the_browser_tools_that_ask_the_same_question_share_one_check():
    from tools import browser_tool

    gates = {name: registry_module.registry.get_entry(name).check_fn for name, *_ in browser_tool._BROWSER_TOOL_TABLE}
    assert len({fn for name, fn in gates.items() if name != "browser_vision"}) == 1


def test_a_delegated_child_does_not_get_its_parents_lease_verdict(monkeypatch):
    from tools import rail_preflight
    from tools.browser_tool import check_browser_lease_release_requirements as gate

    monkeypatch.setattr(rail_preflight, "_owned_task", lambda: "t_1")
    assert _check_fn_cached(gate) is True
    monkeypatch.setattr(rail_preflight, "_owned_task", lambda: "")
    assert _check_fn_cached(gate) is False
