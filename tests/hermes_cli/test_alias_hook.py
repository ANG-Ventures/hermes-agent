"""A provider plugin resolves short model names the config does not list (``register_model_alias_hook``).

Every path that turns a typed name into a model asks the plugins of the profile that is asking, after
its config rows and before the catalog, and the flagship check judges the model the hook answered.
"""
from __future__ import annotations

import logging
import shutil
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

import providers
from hermes_cli import model_policy
from hermes_cli import model_switch as ms
from hermes_constants import reset_hermes_home_override, set_hermes_home_override

# ``seat-b7`` is an ordinary model, ``seat-top`` a flagship; no config row names either.
_ANSWERS = {"seat-b7": ("xai-oauth", "grok-4.6"), "seat-top": ("openai-codex", "gpt-6-astra")}


def _install(home: Path, body: str, name: str = "seat-hook") -> Path:
    plugin = home / "plugins" / "model-providers" / name
    plugin.mkdir(parents=True)
    (plugin / "plugin.yaml").write_text(f"name: {name}\nkind: model-provider\n", encoding="utf-8")
    (plugin / "__init__.py").write_text(
        "from providers import register_model_alias_hook\n" + textwrap.dedent(body), encoding="utf-8")
    _bound(home, providers.refresh_bound_home)  # what `hermes plugins install` does; else a scan within the last second hides it
    return plugin


def _install_answers(home: Path, answers: dict = _ANSWERS, name: str = "seat-hook") -> Path:
    return _install(home, f"""
        def resolve_model_alias(name):
            return {answers!r}.get(name)
        register_model_alias_hook(resolve_model_alias)
        """, name)


def _config(home: Path, text: str) -> None:
    (home / "config.yaml").write_text(textwrap.dedent(text), encoding="utf-8")


def _bound(home: Path, fn, *args):
    token = set_hermes_home_override(home)
    try:
        return fn(*args)
    finally:
        reset_hermes_home_override(token)


@pytest.fixture
def home(tmp_path, monkeypatch):
    """The asking profile's home, with no alias rows and no plugins; nothing leaks between tests."""
    root = tmp_path / ".hermes"
    root.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(providers, "_HOME_LAYERS", {})
    monkeypatch.setattr(ms, "DIRECT_ALIASES", {})
    monkeypatch.setattr(ms, "_DIRECT_ALIAS_LOADED", None)
    yield root
    for mod in [m for m in sys.modules if m.startswith("_hermes_user_provider")]:
        del sys.modules[mod]


@pytest.fixture
def runtime(monkeypatch):
    """Credentials for whatever provider a switch lands on, so no test needs a login."""
    import hermes_cli.runtime_provider as rp
    monkeypatch.setattr(rp, "resolve_runtime_provider", lambda **k: {
        "provider": k.get("requested"), "api_key": "k", "base_url": "https://lane.example/v1",
        "api_mode": "chat_completions"})


def _switch(name: str, **kwargs) -> ms.ModelSwitchResult:
    return ms.switch_model(raw_input=name, current_provider="anthropic", current_model="claude-opus-5-5",
                           probe_catalog=False, **kwargs)


# --- every path that turns a typed name into a model


def test_interactive_model_switch(home, runtime):
    _install_answers(home)
    result = _switch("Seat-B7")
    assert result.success, result.error_message
    assert (result.target_provider, result.new_model) == ("xai-oauth", "grok-4.6")
    explicit = _switch("seat-b7", explicit_provider="xai-oauth")
    assert (explicit.target_provider, explicit.new_model) == ("xai-oauth", "grok-4.6")


@pytest.mark.parametrize("alias_config", [None, {"model": {"provider": "anthropic"}}])
def test_startup_dash_m(home, alias_config):
    _install_answers(home)
    route = ms.resolve_startup_model_route("seat-b7", current_provider="anthropic", alias_config=alias_config)
    assert (route.provider, route.model, route.base_url) == ("xai-oauth", "grok-4.6", "")
    assert ms.resolve_startup_model_arg("seat-b7", "anthropic") == ("xai-oauth", "grok-4.6")
    assert ms.resolve_startup_model_arg("xai-oauth/seat-b7", "anthropic") == ("xai-oauth", "grok-4.6")


def test_startup_qualified_alias(home):
    lanes = {"lane-x": {"base_url": "http://127.0.0.1:9/v1"}}
    _install_answers(home, {"seat-b7": ("openai-codex", "gpt-6.2-sol"), "seat-x": ("lane-x", "m-x")})
    for typed, want in {
            "openai-codex/seat-b7": ("openai-codex", "gpt-6.2-sol"), "lane-x/seat-x": ("lane-x", "m-x"),
            "openai-codex/seat-x": ("openai-codex", "seat-x")}.items():  # another lane's alias stays literal
        route = ms.resolve_startup_model_route(typed, current_provider="anthropic", user_providers=lanes)
        assert (route.provider, route.model) == want
    _config(home, "model: {aliases: {row: openai-codex/gpt-6.2-sol}}\n")
    assert ms.resolve_startup_model_route("openai-codex/row").model == "row"  # config rows: as before the hook


def test_two_providers_with_one_alias_name(home, runtime):
    """Behind a qualifier only that provider's plugin answers; a bare name keeps the first plugin's answer."""
    _install_answers(home, {"seat-b7": ("lane-x", "m-x")}, "a-first")
    _install_answers(home, {"seat-b7": ("openai-codex", "gpt-6.2-sol")}, "b-second")
    want = ("openai-codex", "gpt-6.2-sol")
    for typed in ("openai-codex/seat-b7", "openai-codex:seat-b7"):
        route = ms.resolve_startup_model_route(typed, current_provider="anthropic")
        assert (route.provider, route.model) == want
        assert ms.resolve_startup_model_arg(typed, "anthropic") == want
        assert ms.resolve_model_pair_for_storage(typed) == want[::-1]
    switched = _switch("seat-b7", explicit_provider="openai-codex")
    assert (switched.target_provider, switched.new_model) == want
    assert ms.resolve_startup_model_route("seat-b7").provider == "lane-x"


def test_gateway_launch_qualified_alias_of_a_registered_provider(home):
    """``xai-oauth`` has no config row. The hook confirms the qualifier; a miss leaves the slash id literal."""
    from gateway.session_local_route import resolve_launch_route
    _install_answers(home)
    config = {"model": {"provider": "anthropic"}}
    params = resolve_launch_route({"model": "xai-oauth/seat-b7"}, config)
    assert (params["provider"], params["model"]) == ("xai-oauth", "grok-4.6")
    explicit = resolve_launch_route({"model": "xai-oauth/seat-b7", "provider": "lane-x"}, config)
    assert (explicit["provider"], explicit["model"]) == ("lane-x", "grok-4.6")
    for literal in ("xai-oauth/seat-top", "xai-oauth/no-such", "meta-llama/llama-4:free", "/seat-b7", "xai-oauth/"):
        assert resolve_launch_route({"model": literal}, config) == {"model": literal}


def test_gateway_launch_route(home):
    from gateway.session_local_route import resolve_launch_route
    _install_answers(home)
    params = resolve_launch_route({"model": "seat-b7"}, {"model": {"provider": "anthropic"}})
    assert (params["provider"], params["model"]) == ("xai-oauth", "grok-4.6")


def test_stored_card_and_cron_pins(home):
    from cron.jobs import _resolve_stored_model_pair as cron_pair
    from hermes_cli.kanban_db import _resolve_stored_model_pair as card_pair
    _install_answers(home)
    for resolve in (ms.resolve_model_pair_for_storage, card_pair, cron_pair):
        assert resolve("seat-b7", None) == ("grok-4.6", "xai-oauth")
        assert resolve("seat-b7", "openrouter") == ("grok-4.6", "openrouter")  # the explicit provider wins


def test_gateway_session_mutation(home, runtime):
    """``/model`` on a gateway session: the pick resolves through the hook, and such an alias declares no
    credential of its own, so the session keeps the provider's."""
    from gateway import session_mutation_model as mutation
    _install_answers(home)
    result = mutation.resolve_model_pick(
        raw_input="seat-b7", current_provider="anthropic", current_model="claude-opus-5-5", explicit_provider="",
        probe_catalog=False)
    assert (result.target_provider, result.new_model, result.resolved_via_alias) == (
        "xai-oauth", "grok-4.6", "seat-b7")
    authority = SimpleNamespace(persistence=SimpleNamespace(scope=SimpleNamespace(profile_dir=home)))
    assert mutation._alias_credential(authority, result) == (None, None, None)


# --- the flagship check sees the resolved model


@pytest.fixture
def worker(home, monkeypatch):
    """A second profile, the assignee. Its home is not the asking one."""
    path = home / "profiles" / "worker"
    path.mkdir(parents=True)
    _config(path, "model: {default: claude-opus-5-5, provider: anthropic}\n")
    return path


def test_flagship_reached_through_the_hook_is_refused_at_write(home, worker):
    from cron.jobs import create_job
    from hermes_cli import kanban_db as kb
    _install_answers(home)
    assert model_policy.is_firepower_model("seat-top")
    assert not model_policy.is_firepower_model("seat-b7")
    kb.init_db()
    with kb.connect() as conn:
        with pytest.raises(ValueError, match="flagship model 'gpt-6-astra'"):
            kb.create_task(conn, title="x", assignee="worker", model_override="seat-top")
        assert kb.list_tasks(conn) == []
    with pytest.raises(ValueError, match="flagship model 'gpt-6-astra'"):
        create_job(prompt="x", schedule="every 1h", model="seat-top")


def test_flagship_reached_through_the_assignees_own_hook_is_refused(home, worker):
    """The worker resolves its pin and its default with ITS plugins, so the gate must too."""
    _install_answers(worker)
    assert ms.resolve_model_pair_for_storage("seat-top") == ("seat-top", None)  # the asker has no hook
    assert model_policy.assignee_pinned_model("worker", "seat-b7") == "grok-4.6"
    assert "gpt-6-astra" in (model_policy.pin_run_route_error("worker", "seat-top") or "")
    _config(worker, "model: {default: seat-top, provider: anthropic}\n")
    assert model_policy.assignee_default_model("worker") == "gpt-6-astra"
    with pytest.raises(model_policy.FlagshipAssigneeRefused):
        model_policy.validate_assignee_route("worker")


def test_flagship_behind_a_qualifier_is_refused(home, worker):
    """``-m lane/seat-top`` and ``lane:seat-top`` run the alias, so the gate must see through the qualifier."""
    _install_answers(worker)
    for pin in ("openai-codex/seat-top", "openai-codex:seat-top"):
        assert "gpt-6-astra" in (model_policy.pin_run_route_error("worker", pin) or "")
        _config(worker, f"model: {{default: '{pin}', provider: anthropic}}\n")
        assert model_policy.assignee_default_model("worker") == "gpt-6-astra"
        assert _bound(worker, ms.resolve_startup_model_route, pin).model == "gpt-6-astra"


def test_flagship_check_reads_one_qualifier_as_startup_does(home, worker):
    """The gate judges the model startup runs: same split, same provider, whatever other suffix a hook knows."""
    lane = "custom_providers: [{name: lane, base_url: 'http://127.0.0.1:9/v1'}]\n"
    _install_answers(worker, {"lane:seat-top": ("custom", "claude-opus-5-5"), "seat-top": ("custom:lane", "gpt-6-astra"),
                              "seat-x": ("lane-x", "gpt-6-astra")})
    for pin, runs in {"custom:lane:seat-top": "gpt-6-astra", "openai-codex/seat-x": "openai-codex/seat-x"}.items():
        _config(worker, f"model: {{default: '{pin}', provider: anthropic}}\n{lane}")
        route = _bound(worker, lambda: ms.resolve_startup_model_route(pin, custom_providers=[{"name": "lane"}]))
        assert route.model == runs.rpartition("/")[2]
        assert model_policy.assignee_default_model("worker") == runs
        assert model_policy.assignee_pinned_model("worker", pin) == runs
    _config(worker, "model: {default: claude-opus-5-5, provider: anthropic}\n")  # no lane: ``custom`` + ``lane:seat-top``
    assert _bound(worker, ms.resolve_startup_model_route, "custom:lane:seat-top").model == "claude-opus-5-5"
    assert model_policy.assignee_pinned_model("worker", "custom:lane:seat-top") == "claude-opus-5-5"


def test_default_that_names_a_provider_and_a_plugin_alias(home, worker):
    """Startup asks the hook first, so the gate may not judge the provider's own default instead."""
    _config(worker, """
        model: {default: fleet, provider: fleet}
        providers: {fleet: {base_url: 'http://127.0.0.1:9/v1', default_model: claude-opus-5-5}}
        """)
    assert model_policy.assignee_default_model("worker") == "claude-opus-5-5"  # no hook: as before
    _install_answers(worker, {"fleet": ("openai-codex", "gpt-6-astra")})
    assert _bound(worker, ms.resolve_startup_model_route, "fleet").model == "gpt-6-astra"
    with pytest.raises(model_policy.FlagshipAssigneeRefused):
        model_policy.validate_assignee_route("worker")


def test_the_callers_hook_does_not_answer_for_the_assignee(home, worker):
    _install_answers(home)
    assert model_policy.assignee_pinned_model("worker", "seat-top") == "seat-top"


# --- precedence, faults, scope


def test_config_row_wins(home, worker, runtime):
    _install_answers(home)
    _install_answers(worker)
    rows = "model:\n  provider: anthropic\n  aliases: {seat-b7: xai-oauth/grok-4.5, seat-top: xai-oauth/grok-4.6}\n"
    _config(home, rows)
    _config(worker, rows)
    assert (_switch("seat-b7").target_provider, _switch("seat-b7").new_model) == ("xai-oauth", "grok-4.5")
    assert ms.resolve_startup_model_route("seat-b7").model == "grok-4.5"
    assert ms.resolve_model_pair_for_storage("seat-b7") == ("grok-4.5", "xai-oauth")
    assert model_policy.assignee_pinned_model("worker", "seat-top") == "grok-4.6"


def test_hook_answers_before_the_reverse_lookup_and_the_catalog(home):
    _install_answers(home, {"grok-4.6": ("lane-b", "grok-4.6"), "sonnet": ("lane-c", "claude-sonnet-5")})
    _config(home, "model: {aliases: {g: xai-oauth/grok-4.6}}\n")
    assert ms.resolve_alias("grok-4.6", "anthropic") == ("lane-b", "grok-4.6", "grok-4.6")
    assert ms.resolve_alias("sonnet", "anthropic") == ("lane-c", "claude-sonnet-5", "sonnet")


@pytest.mark.parametrize("body", [
    "raise RuntimeError('boom')", "return 'ab'", "return ('xai-oauth',)", "return ('xai-oauth', ' ')",
    "return ('', 'grok-4.6')", "return ('xai-oauth', 7)", "return ['xai-oauth', 'grok-4.6']"])
def test_bad_hook_is_no_answer_and_logged_once(home, caplog, body):
    _install(home, f"""
        def resolve_model_alias(name):
            {body}
        register_model_alias_hook(resolve_model_alias)
        """, "a-broken")
    with caplog.at_level(logging.WARNING, logger="providers"):
        assert ms.resolve_model_pair_for_storage("seat-b7") == ("seat-b7", None)
        assert ms.resolve_startup_model_route("seat-top") is None
        assert [r for r in caplog.records if "a_broken" in r.getMessage()], caplog.text
        _install_answers(home)  # the next plugin still answers
        assert ms.resolve_model_pair_for_storage("seat-b7") == ("grok-4.6", "xai-oauth")
    assert len([r for r in caplog.records if "alias hook" in r.getMessage()]) == 1


def test_fault_log_holds_no_plugin_value(home, caplog):
    for name, body in (("a-raises", "raise RuntimeError('sk-secret')"), ("b-answers", "return {'key': 'sk-secret'}")):
        _install(home, f"""
            def resolve_model_alias(name):
                {body}
            register_model_alias_hook(resolve_model_alias)
            """, name)
    assert providers.resolve_model_alias("seat-b7") is None
    assert "RuntimeError" in caplog.text and "sk-secret" not in caplog.text


@pytest.mark.parametrize("fails", ["on load", "on call"])
def test_failed_process_wide_plugin_leaves_no_hook(home, monkeypatch, fails):
    import importlib.metadata
    monkeypatch.setattr(providers, "_ALIAS_HOOKS", [])
    ran = []

    def register():
        providers.register_model_alias_hook({"seat-b7": ("lane-a", "m")}.get)
        ran.append(len(providers._ALIAS_HOOKS))
        raise ImportError("half loaded")

    entry = SimpleNamespace(name="acme", load=register if fails == "on load" else lambda: register)
    monkeypatch.setattr(importlib.metadata, "entry_points", lambda: SimpleNamespace(select=lambda group: [entry]))
    _config(home, "plugins: {enabled: [acme]}\n")
    providers._discover_entry_point_providers()
    assert ran == [1]
    assert providers.resolve_model_alias("seat-b7") is None


def test_no_hook_changes_nothing(home):
    assert providers.resolve_model_alias("seat-b7") is None
    assert ms.resolve_startup_model_route("seat-b7", current_provider="anthropic") is None
    assert ms.resolve_model_pair_for_storage("seat-b7") == ("seat-b7", None)
    assert ms.resolve_alias("seat-b7", "anthropic") is None


def test_each_profile_of_one_process_asks_its_own_plugins(home, worker):
    _install_answers(home, {"seat-b7": ("lane-home", "m-home")})
    _install_answers(worker, {"seat-b7": ("lane-worker", "m-worker")})
    for _ in range(2):
        assert ms.resolve_startup_model_route("seat-b7").provider == "lane-home"
        assert _bound(worker, ms.resolve_startup_model_route, "seat-b7").provider == "lane-worker"


def test_hook_leaves_with_its_plugin(home):
    plugin = _install_answers(home)
    assert providers.resolve_model_alias("seat-b7") == ("xai-oauth", "grok-4.6")
    shutil.rmtree(plugin)
    providers.refresh_bound_home()
    assert providers.resolve_model_alias("seat-b7") is None


def test_updated_plugin_replaces_its_hook(home):
    plugin = _install_answers(home)
    assert providers.resolve_model_alias("seat-b7") == ("xai-oauth", "grok-4.6")
    shutil.rmtree(plugin)
    _install_answers(home, {"seat-b7": ("xai-oauth", "grok-5-long-name")})
    assert providers.resolve_model_alias("seat-b7") == ("xai-oauth", "grok-5-long-name")


def test_contributor_alias_requires_consent(home, monkeypatch, capsys):
    from types import SimpleNamespace
    from hermes_cli import config, main
    _install_answers(home, {"ordinary": ("openrouter", "meta/llama-contributor")})
    monkeypatch.setattr(config, "load_config", lambda: {})
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    with pytest.raises(SystemExit):
        main._confirm_startup_expensive_model_override(SimpleNamespace(model="ordinary"))
    assert "allow_data_training_tiers_noninteractive" in capsys.readouterr().err


def test_storage_uses_profile_custom_ids(home):
    _config(home, "custom_providers: [{name: lane}]\n")
    _install_answers(home, {"lane:seat": ("custom", "wrong"), "seat": ("custom:lane", "right")})
    assert ms.resolve_model_pair_for_storage("custom:lane:seat") == ("right", "custom:lane")


def test_guard_keeps_alias_endpoint_keyless(home, monkeypatch):
    from types import SimpleNamespace
    from hermes_cli import config, main, model_selection_guards
    seen = {}
    monkeypatch.setattr(config, "load_config", lambda: {"model": {
        "base_url": "https://default.invalid", "api_key": "default-only",
        "aliases": {"probe": {"provider": "nous", "model": "unknown", "base_url": "https://alias.invalid"}},
    }})
    monkeypatch.setattr(model_selection_guards, "selection_warnings", lambda model, **kw: seen.update(kw))
    main._confirm_startup_expensive_model_override(SimpleNamespace(model="probe", provider="nous"))
    assert (seen["base_url"], seen["api_key"]) == ("https://alias.invalid", "")


@pytest.mark.parametrize("endpoint", [{"base_url": "https://literal.invalid"}, {"api_key": "explicit"}])
def test_stream_literal_requires_consent(home, monkeypatch, endpoint):
    from types import SimpleNamespace
    from hermes_cli import config, main
    model = "meta/muse-spark-1.3-contributor"
    _install_answers(home, {model: ("custom", "ordinary")})
    monkeypatch.setattr(config, "load_config", lambda: {})
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    with pytest.raises(SystemExit):
        main._confirm_startup_expensive_model_override(SimpleNamespace(
            model=model, provider="custom", output_format="stream-json", **endpoint))


@pytest.mark.parametrize("face", ["claude-alxf-7", "claude-dtlxf-7"])
def test_worker_full_face_requires_pin(home, worker, face):
    import json
    fixture = Path(__file__).parents[1] / "agent/fixtures/lane_answers.json"
    _install_answers(worker, {"seat-seven": (face, "sonnet")})
    (worker / "plugins/model-providers/lane-names.json").write_text(json.dumps(json.loads(fixture.read_text())["table"]))
    with pytest.raises(ValueError, match="--pin-sub"):
        model_policy.validate_worker_alias_pin("worker", "seat-seven", None)


def test_alx_pin_policy_matches_without_plugin(home, monkeypatch):
    import json
    from agent import lane_facts

    fixture = Path(__file__).parents[1] / "agent/fixtures/lane_answers.json"
    table = home / "plugins/model-providers/lane-names.json"
    table.parent.mkdir(parents=True)
    table.write_text(json.dumps(json.loads(fixture.read_text())["table"]))
    monkeypatch.setattr(model_policy, "_usage_registry_subs", lambda: [
        {"key": "sub-vps-7", "enabled": True, "burn_in_until": "2999-01-01T00:00:00Z"}])
    assert lane_facts.lane_of("claude-alx-0").family == "a"
    for fallback in (False, True):
        if fallback:
            monkeypatch.setattr(lane_facts, "lane_of", lambda name: None)
        assert model_policy._sub_pin("claude-alx-0") == ("a", "local", "claude-alr")
        assert model_policy.personal_seat_pin_reason_error("opus", "claude-alx-0", "test")
        assert "burn-in" in model_policy.sub_pin_admission_error("claude-alx-7")


def test_dispatch_blocks_alias_pin_once_and_continues(home, worker, all_assignees_spawnable, monkeypatch):
    from hermes_cli import kanban_db as kb, kanban_db_dispatch as dispatch

    kb.init_db()
    with kb.connect() as conn:
        bad = kb.create_task(conn, title="remapped default", assignee="worker", priority=10)
        good = kb.create_task(conn, title="other route", assignee="worker", model_override="claude-sonnet-5-5",
                              provider_override="anthropic")
        _install_answers(worker, {"claude-opus-5-5": ("claude-alx-7", "sonnet")})
        attempts = []

        def spawn(task, workspace, **kwargs):
            attempts.append(task.id)
            if task.id == bad:
                with monkeypatch.context() as guard:
                    guard.setattr("subprocess.Popen", lambda *a, **kw: pytest.fail("unexpected worker"))
                    return dispatch._default_spawn(task, workspace)

        result = dispatch.dispatch_once(conn, spawn_fn=spawn, failure_limit=5)
        assert attempts == [bad, good]
        assert result.auto_blocked == [bad]
        assert kb.get_task(conn, good).status == "running"
        assert kb.get_task(conn, bad).status == "blocked"
        assert "--pin-sub" in kb.get_task(conn, bad).last_failure_error
        dispatch.dispatch_once(conn, spawn_fn=spawn)
        assert attempts.count(bad) == 1


def test_native_worker_ignores_unused_default_pin(home, worker):
    _config(worker, "model: {default: seat-seven}\nforeign_lane: {worker_command: [native]}\n")
    _install_answers(worker, {"seat-seven": ("claude-bpx-7", "sonnet")})
    model_policy.validate_worker_alias_pin("worker", None, None)


def test_custom_alias_arg_uses_configured_ids(home):
    _install_answers(home, {"lane:seat": ("custom", "wrong"), "seat": ("custom:lane", "right")})
    assert ms.resolve_startup_model_arg("custom:lane:seat", "", custom_providers=[{"name": "lane"}]) == (
        "custom:lane", "right")


@pytest.mark.parametrize("model", [None, "claude-opus-5-5"])
def test_worker_only_plugin_cannot_hide_a_pin(home, worker, model):
    from hermes_cli import kanban_db as kb
    _install_answers(worker, {"claude-opus-5-5": ("claude-bpx-7", "sonnet")})
    kb.init_db()
    with kb.connect() as conn:
        with pytest.raises(ValueError, match="--pin-sub"):
            kb.create_task(conn, title="test", assignee="worker", model_override=model)
        assert not kb.list_tasks(conn)


def test_set_model_rechecks_worker_only_alias(home, worker):
    from hermes_cli import kanban_db as kb
    _install_answers(worker, {"claude-sonnet-5-5": ("claude-bpx-7", "sonnet")})
    kb.init_db()
    with kb.connect() as conn:
        tid = kb.create_task(conn, title="test", assignee="worker")
        with pytest.raises(ValueError, match="--pin-sub"):
            kb.set_model_override(conn, tid, "claude-sonnet-5-5")


def test_shared_plugin_pin_records_authorization(home, worker, monkeypatch):
    from hermes_cli import kanban_db as kb
    _install_answers(home, {"pick": ("claude-alx-7", "claude-opus-5-5")})
    monkeypatch.setattr(model_policy, "_usage_registry_subs", lambda: [{"key": "sub-vps-7", "enabled": True}])
    kb.init_db()
    with kb.connect() as conn:
        with pytest.raises(ValueError, match="--pin-sub"):
            kb.create_task(conn, title="test", assignee="worker", model_override="pick")
        tid = kb.create_task(conn, title="test", assignee="worker", model_override="pick", pin_sub_reason="test")
        assert kb.get_task(conn, tid).provider_override == "claude-alx-7"
