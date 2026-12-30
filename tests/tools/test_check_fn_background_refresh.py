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
    assert two_turns.read(new) is True
    # The refresher asks for the new session only, once the old turn has stopped asking.
    for entries in registry_module._check_fn_cache.values():
        entries[-1].read_at -= 3600.0
        for entry in entries:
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


def test_a_copy_of_the_secrets_shares_the_verdict_and_loses_a_removed_key_at_once(two_turns, names, monkeypatch):
    """Prism 83047da7da0c / ad147f92a9b0: a copy's grace answer was stored as that of the edited file."""
    monkeypatch.setattr(registry_module, "_CHECK_FN_FAILURE_GRACE_SECONDS", 3600.0)
    two_turns.edit("REFRESH_PROBE_KEY=k\n")
    assert two_turns.read(dict(two_turns.start())) is True
    assert two_turns.read(two_turns.start()) is True
    assert two_turns.probes == [True]
    two_turns.edit("")
    assert two_turns.read(dict(two_turns.start())) is False
    assert names(dict(two_turns.start())) == names(two_turns.start()) == []


@pytest.fixture
def flaky(two_turns, monkeypatch):
    """``flaky(secrets)`` asks a check that passed just now and fails from here on, whatever it reads."""
    monkeypatch.setattr(registry_module, "_CHECK_FN_FAILURE_GRACE_SECONDS", 3600.0)
    two_turns.edit("REFRESH_PROBE_KEY=k\nOTHER=1\n")
    up, keyed = [True], two_turns.keyed
    two_turns.check = lambda: keyed() and up[0]

    def ask(secrets):
        up[0] = False
        return two_turns.read(secrets)

    return ask


@pytest.mark.parametrize("text", ["REFRESH_PROBE_KEY=k\nOTHER=1\n", "REFRESH_PROBE_KEY=k\nOTHER=2\n",
                                  "REFRESH_PROBE_KEY=k\nADDED=1\n"])
def test_a_flake_after_an_edit_of_something_else_keeps_the_tool(two_turns, flaky, text):
    """The reader's blocker: any write to ``.env`` (/sethome, a same-bytes save) dropped the grace of every check, so
    one failed probe took read_file and terminal from each new session."""
    assert two_turns.read(two_turns.start()) is True
    two_turns.edit(text)
    assert flaky(two_turns.start()) is True
    assert two_turns.probes == [True, True], "asked again, as after any edit"


def test_a_flake_in_the_first_scoped_session_keeps_the_tool(two_turns, flaky, monkeypatch):
    monkeypatch.setenv("REFRESH_PROBE_KEY", "k")
    assert _check_fn_cached(two_turns.check) is True  # the boot warm-up has no secret scope
    assert two_turns.read(two_turns.start()) is True
    assert two_turns.probes == [True], "and they share the verdict"
    two_turns.edit("REFRESH_PROBE_KEY=k\n")
    assert flaky(two_turns.start()) is True


def test_a_probe_that_fails_before_it_reads_its_key_does_not_answer_for_other_keys(two_turns, names, monkeypatch):
    """The backend is asked first, then the key: the failed probe of a turn without the key read nothing, so its False
    (and the tool list built on it) stood for every session."""
    from agent.secret_scope import get_secret

    monkeypatch.setattr(registry_module, "_CHECK_FN_FAILURE_GRACE_SECONDS", 3600.0)
    up = [True]
    two_turns.check = lambda: up[0] and bool(get_secret("REFRESH_PROBE_KEY"))
    registry_module.registry.get_entry("refresh_probe_tool").check_fn = two_turns.check
    old = two_turns.start()
    two_turns.edit("REFRESH_PROBE_KEY=k\n")
    assert names(two_turns.start()) == ["refresh_probe_tool"]
    up[0] = False
    assert names(old) == []
    assert names(two_turns.start()) == ["refresh_probe_tool"]
    assert two_turns.read(two_turns.start()) is True


def _register(monkeypatch, name, check):
    schema = {"name": name, "description": "x", "parameters": {"type": "object", "properties": {}}}
    registry_module.registry.register(name=name, toolset="mcp-refresh-probe", schema=schema,
                                      handler=lambda args, **kw: "ok", check_fn=check)
    monkeypatch.setitem(registry_module.registry._tools, name, registry_module.registry._tools[name])


def test_a_slow_list_build_takes_the_answers_that_came_meanwhile(two_turns, names, monkeypatch):
    """Session A (new key) saw the backend down and is held up by another check. Meanwhile an old turn's list, with the
    backend up, is kept. A stored its own older list over that one, and every new session got it."""
    up, held, release = [False], threading.Event(), threading.Event()

    def slow_once():
        if not held.is_set():
            assert asked, "the backend was asked before this check"
            held.set()
            assert release.wait(30)
        return True

    asked = []
    monkeypatch.setattr(registry_module, "_NO_CACHE_CHECK_FNS", {slow_once})
    _register(monkeypatch, "a_backend_tool", lambda: asked.append(1) or up[0])
    _register(monkeypatch, "b_slow_tool", slow_once)
    old, built = two_turns.start(), []
    two_turns.edit("REFRESH_PROBE_KEY=k\n")
    session_a = threading.Thread(target=lambda: built.append(names(two_turns.start())), daemon=True)
    session_a.start()
    assert held.wait(30)
    up[0] = True
    two_turns.edit("REFRESH_PROBE_KEY=k\nEDITED=1\n")
    try:
        assert "a_backend_tool" in names(old)
    finally:
        release.set()
    session_a.join(30)
    assert "a_backend_tool" in names(two_turns.start())
    assert "a_backend_tool" in built[0]


@pytest.mark.parametrize("name", ["read_file", "terminal"])
@pytest.mark.parametrize("text", ["REFRESH_PROBE_KEY=rotated\n", "REFRESH_PROBE_KEY=k\nSECOND_KEY=added\n", ""])
def test_a_changed_key_and_a_failed_probe_do_not_take_read_file_or_terminal(two_turns, monkeypatch, name, text):
    """Their check reads keys under TERMINAL_ENV=modal. Any other tool gets no grace from another key's success."""
    from agent.secret_scope import get_secret
    from tools import schemas  # noqa: F401 -- registers the tools

    monkeypatch.setattr(registry_module, "_CHECK_FN_FAILURE_GRACE_SECONDS", 3600.0)
    up = [True]

    def check():
        two_turns.probes.append((get_secret("REFRESH_PROBE_KEY"), get_secret("SECOND_KEY")))
        return up[0]

    two_turns.check = check
    two_turns.edit("REFRESH_PROBE_KEY=k\n")
    assert two_turns.read(two_turns.start()) is True
    two_turns.edit(text)
    up[0] = False
    assert two_turns.read(two_turns.start()) is False
    invalidate_check_fn_cache()

    monkeypatch.setattr(registry_module.registry.get_entry(name), "check_fn", check)
    up[0] = True
    two_turns.edit("REFRESH_PROBE_KEY=k\n")
    assert two_turns.read(two_turns.start()) is True
    two_turns.edit(text)
    up[0], probes = False, len(two_turns.probes)
    assert two_turns.read(two_turns.start()) is True
    assert len(two_turns.probes) == probes + 1, "the changed key was asked for"


def test_a_session_that_could_not_read_the_env_keeps_its_tool(two_turns, monkeypatch):
    """An unreadable file is not an empty one: what it holds is not known, so the last success counts."""
    from hermes_cli import profile_env, secret_snapshot

    monkeypatch.setattr(registry_module, "_CHECK_FN_FAILURE_GRACE_SECONDS", 3600.0)
    two_turns.edit("REFRESH_PROBE_KEY=k\n")
    assert two_turns.read(two_turns.start()) is True

    def refused(*args, **kwargs):
        raise PermissionError(13, "Permission denied")

    with monkeypatch.context() as patch:
        for reader in (profile_env, secret_snapshot):  # the build, and the cache that asks whether the file changed
            patch.setattr(reader, "open", refused, raising=False)
        secrets = two_turns.start()
    assert "REFRESH_PROBE_KEY" not in secrets
    assert two_turns.read(secrets) is True
    assert two_turns.read({"REFRESH_PROBE_KEY": ""}) is False, "a key that was read as empty is known"
    assert two_turns.read(two_turns.start()) is True
    two_turns.edit("")
    assert two_turns.read(two_turns.start()) is False, "readable again, and the key is gone"


@pytest.mark.parametrize("passed_before", [True, False])
def test_a_caller_waits_one_probe_timeout_for_a_free_place_and_is_not_answered_for(two_turns, monkeypatch, passed_before):
    """12 callers with 12 keys and a slow probe: the last one waited for all the rounds before its own."""
    from types import SimpleNamespace

    from agent.secret_scope import get_secret

    clock = [1000.0]
    monkeypatch.setattr(registry_module, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=lambda s: None))
    monkeypatch.setattr(registry_module, "_ensure_check_fn_refresher", lambda: True)
    monkeypatch.setattr(registry_module, "_CHECK_FN_FAILURE_GRACE_SECONDS", 3600.0)
    release, held, running = threading.Event(), threading.Semaphore(0), []

    def slow():
        running.append(get_secret("REFRESH_PROBE_KEY"))
        if running[-1] == "before":
            return passed_before
        held.release()
        assert release.wait(30)
        return False

    two_turns.check = slow
    assert two_turns.read({"REFRESH_PROBE_KEY": "before"}) is passed_before
    turns = [threading.Thread(target=two_turns.read, args=({"REFRESH_PROBE_KEY": str(n)},), daemon=True)
             for n in range(registry_module._CHECK_FN_VERSIONS_MAX)]
    for turn in turns:
        turn.start()
        assert held.acquire(timeout=30)
    waiting, answers, real_hold = threading.Event(), [], registry_module.secret_reads_hold
    monkeypatch.setattr(registry_module, "secret_reads_hold", lambda reads, **kw: (
        waiting.set() if threading.current_thread() is late else None) or real_hold(reads, **kw))
    late = threading.Thread(target=lambda: answers.append(two_turns.read({"REFRESH_PROBE_KEY": "late"})), daemon=True)
    late.start()
    assert waiting.wait(30)
    late.join(0.2)
    clock[0] += registry_module._CHECK_FN_PROBE_TIMEOUT_SECONDS
    release.set()
    for turn in (*turns, late):
        turn.join(30)
    assert answers == [passed_before], "the last answer of the check stands"
    assert "late" not in running
    clock[0] += registry_module._CHECK_FN_GRACE_REUSE_SECONDS
    assert two_turns.read({"REFRESH_PROBE_KEY": "late"}) is False
    assert running[-1] == "late", "it was never asked for this key, so nothing was stored for it"


def test_which_reads_make_a_secret_an_input_of_the_check(two_turns, monkeypatch):
    """A key read by another way than ``get_secret`` counts. One that config.yaml names does not: the config is parsed
    once, so only the check that happened to load it would lose its grace over an edit of a provider's key."""
    from agent import secret_scope
    from browser.session_cdp import env_cdp_url
    from hermes_cli.config import get_env_value_prefer_dotenv
    from hermes_cli.config_env_refs import _env_ref_lookup

    monkeypatch.setattr(secret_scope, "serves_routed_profile", lambda: True)
    two_turns.edit("REFRESH_PROBE_KEY=k\nBROWSER_CDP_URL=ws://x\nPROVIDER_KEY=p\n")

    def check():
        assert _env_ref_lookup("PROVIDER_KEY") == "p"
        return bool(get_env_value_prefer_dotenv("REFRESH_PROBE_KEY") and env_cdp_url())

    with secret_scope.trace_secret_reads() as reads:
        token = secret_scope.set_secret_scope(two_turns.start())
        try:
            assert registry_module._run_check_fn_uncached(check) is True
        finally:
            secret_scope.reset_secret_scope(token)
    assert set(reads) == {"REFRESH_PROBE_KEY", "BROWSER_CDP_URL"}


def test_an_env_replaced_while_it_is_read_does_not_cost_the_session_its_tool(two_turns):
    """Prism 8dfe6569b106: what the session holds decides, not the state of the file around the read."""
    assert two_turns.read(two_turns.start()) is False
    session = two_turns.start()
    session["REFRESH_PROBE_KEY"] = "k"  # what a read after the replacement holds, whatever was looked at before it
    assert two_turns.read(session) is True


def test_a_check_that_never_answers_keeps_one_worker_however_often_the_secrets_change(two_turns, monkeypatch):
    """Prism 681feca707f8: each version of the file added a stuck thread and a full wait."""
    monkeypatch.setattr(registry_module, "_CHECK_FN_PROBE_TIMEOUT_SECONDS", 0.05)
    release, keyed = threading.Event(), two_turns.keyed
    two_turns.check = lambda: keyed() or release.wait(30)
    try:
        for n in range(6):
            two_turns.edit(f"OTHER={n}\n")
            assert two_turns.read(two_turns.start()) is False
        two_turns.edit("REFRESH_PROBE_KEY=k\n")
        assert two_turns.read(two_turns.start()) is False
        assert two_turns.probes == [False]
    finally:
        release.set()


def test_workers_running_for_different_secrets_are_capped(two_turns):
    from agent.secret_scope import get_secret

    release, held, running, answers = threading.Event(), threading.Semaphore(0), [], []

    def slow():
        running.append(get_secret("REFRESH_PROBE_KEY"))
        held.release()
        assert release.wait(30)
        return True

    two_turns.check = slow
    cap = registry_module._CHECK_FN_VERSIONS_MAX
    turns = [threading.Thread(target=lambda n=n: answers.append(two_turns.read({"REFRESH_PROBE_KEY": str(n)})), daemon=True)
             for n in range(cap + 2)]
    for turn in turns[:cap]:
        turn.start()
        assert held.acquire(timeout=10)
    for turn in turns[cap:]:
        turn.start()
    try:
        assert not held.acquire(timeout=0.2)
        assert len(running) == cap
    finally:
        release.set()
    for turn in turns:
        turn.join(10)
    assert answers == [True] * (cap + 2)
    assert sorted(running) == [str(n) for n in range(cap + 2)], "each was asked under its own secrets"


def test_the_plugins_hub_sees_what_its_own_warm_up_found(two_turns, monkeypatch):
    """Prism ad147f92a9b0: the warm-up thread ran without the request's secrets, so its answer was never the hub's."""
    from agent.secret_scope import reset_secret_scope, set_secret_scope
    from hermes_cli import web_server_dashboard

    monkeypatch.setenv("REFRESH_PROBE_KEY", "")  # what a thread without the request's secrets reads
    token = set_secret_scope({"REFRESH_PROBE_KEY": "k"})
    try:
        web_server_dashboard._schedule_check_fn_probe(two_turns.check).join(10)
        assert registry_module.get_cached_check_fn_result(two_turns.check) is True
    finally:
        reset_secret_scope(token)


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
