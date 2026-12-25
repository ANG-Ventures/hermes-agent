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
