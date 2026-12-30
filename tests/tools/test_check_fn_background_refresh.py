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

    # Prism ad147f92a9b0: read by the old turn again, it still gets the answer for the key it does not have.
    assert two_turns.read(old) is False
    assert two_turns.probes == [False, True]
    # The refresher asks for the new session only; nobody starts a turn with the old secrets any more.
    for entry in registry_module._check_fn_cache.values():
        entry.due = 0.0
    registry_module._refresh_check_fns()
    assert two_turns.probes == [False, True, True]
    assert two_turns.read(new) is True


def test_an_old_turns_slow_probe_neither_serves_nor_replaces_a_new_sessions(two_turns):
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
    assert answers == [False] and two_turns.read(two_turns.start()) is True
    assert two_turns.probes == [False, True], "the late old answer left the new session's verdict in place"


def test_a_removed_key_gets_no_grace_from_an_old_turn(two_turns, monkeypatch):
    two_turns.edit("REFRESH_PROBE_KEY=k\n")
    old = two_turns.start()
    two_turns.edit("")
    monkeypatch.setattr(registry_module, "_CHECK_FN_FAILURE_GRACE_SECONDS", 3600.0)
    assert two_turns.read(old) is True
    assert two_turns.read(two_turns.start()) is False


def test_a_removed_key_gets_no_grace_from_a_success_before_the_edit(two_turns, monkeypatch):
    """Prism 3134e6ccb079: the success was recorded per check and profile, whatever secrets it had."""
    monkeypatch.setattr(registry_module, "_CHECK_FN_FAILURE_GRACE_SECONDS", 3600.0)
    two_turns.edit("REFRESH_PROBE_KEY=k\n")
    assert two_turns.read(two_turns.start()) is True
    two_turns.edit("")
    assert two_turns.read(two_turns.start()) is False


@pytest.fixture
def names(two_turns):
    """``names(secrets)``: the tool list a session with those secrets gets, of one tool behind the turns' check."""
    from agent.secret_scope import reset_secret_scope, set_secret_scope
    from tools.schemas import get_tool_definitions

    def listed(secrets):
        token = set_secret_scope(secrets)
        try:
            return [d["function"]["name"] for d in get_tool_definitions(
                enabled_toolsets=["mcp-refresh-probe"], quiet_mode=True, skip_tool_search_assembly=True)]
        finally:
            reset_secret_scope(token)

    schema = {"name": "refresh_probe_tool", "description": "x", "parameters": {"type": "object", "properties": {}}}
    registry_module.registry.register(name="refresh_probe_tool", toolset="mcp-refresh-probe", schema=schema,
                                      handler=lambda args, **kw: "ok", check_fn=two_turns.check)
    yield listed
    registry_module.registry.deregister("refresh_probe_tool")


def test_a_new_session_does_not_reuse_the_tool_list_built_before_an_edit(two_turns, names):
    """Prism 3982923c8e6c: the list has a cache of its own, which did not look at the secrets."""
    old = two_turns.start()
    assert names(old) == []
    two_turns.edit("REFRESH_PROBE_KEY=k\n")
    assert names(two_turns.start()) == ["refresh_probe_tool"]
    assert names(old) == []


def test_a_removed_key_gets_no_grace_from_secrets_that_do_not_say_where_they_are_from(two_turns, names, monkeypatch):
    """Prism 83047da7da0c / ad147f92a9b0: a copy's grace answer was stored as that of the edited file."""
    monkeypatch.setattr(registry_module, "_CHECK_FN_FAILURE_GRACE_SECONDS", 3600.0)
    two_turns.edit("REFRESH_PROBE_KEY=k\n")
    assert two_turns.read(dict(two_turns.start())) is True
    two_turns.edit("")
    assert two_turns.read(dict(two_turns.start())) is True, "a copy keeps its grace over the edit"
    assert two_turns.read(two_turns.start()) is False
    assert names(dict(two_turns.start())) == ["refresh_probe_tool"]
    assert names(two_turns.start()) == [], "nor is the copy's tool list reused"


def test_a_scope_refreshed_in_place_is_asked_with_its_new_secrets(two_turns):
    """Prism 0f83fe5a74b3: the refresh replaced the values and kept the stamp of the old file."""
    from agent.secret_scope import refresh_installed_secret_scope, reset_secret_scope, set_secret_scope
    from hermes_constants import get_hermes_home

    token = set_secret_scope(two_turns.start())
    try:
        assert _check_fn_cached(two_turns.check) is False
        two_turns.edit("REFRESH_PROBE_KEY=k\n")
        assert refresh_installed_secret_scope(get_hermes_home())
        assert _check_fn_cached(two_turns.check) is True
    finally:
        reset_secret_scope(token)


def test_an_edit_starts_no_second_worker_for_a_hanging_uncached_check(two_turns, monkeypatch):
    """Prism 644193953df6: each version of the file would add a stuck thread and a full wait."""
    monkeypatch.setattr(registry_module, "_CHECK_FN_PROBE_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(registry_module, "_NO_CACHE_CHECK_FNS", set())
    release, calls = threading.Event(), []

    def hangs():
        calls.append(1)
        return release.wait(30)

    two_turns.check = registry_module.no_cache_check_fn(hangs)
    try:
        assert two_turns.read(two_turns.start()) is False
        two_turns.edit("EDITED=1\n")
        assert two_turns.read(two_turns.start()) is False
        assert len(calls) == 1
    finally:
        release.set()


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
    for entry in registry_module._check_fn_cache.values():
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
