"""Small fork behaviours in tools/ that the slice 3 merge ledger listed with no test of their own."""
import json
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tools import skill_manager_tool as smt
from tests.tools.test_skill_manage_library_fallback import _fleet


def test_a_watched_bot_dm_marks_its_process_completion_required(monkeypatch, tmp_path):
    """display.background_process_agent_notify is off by default; the peer's reply arrives only by that turn."""
    import tools.terminal_tool as tt
    from bots import dm_delivery

    seen = []
    monkeypatch.setattr(tt, "_check_all_guards", lambda *a, **k: {"approved": True})
    monkeypatch.setattr(tt, "spawn_background_process",
                        lambda **kw: seen.append(kw) or json.dumps({"session_id": "proc_x", "exit_code": 0}))
    for wake in ("turn", "none"):
        dm_delivery._spawn_delivery("true", "peer", dm_file=None, task_id="t", delivery_id="d1", wake=wake, agent=None)
    assert [kw.get("completion_required", False) for kw in seen] == [True, False]


def test_the_secret_script_runs_only_where_the_operation_witness_is(monkeypatch):
    from tools import browser_vault_tool as bv

    sent = []
    binding = SimpleNamespace(witness="__w_1")
    token = bv._PAGE_BINDING.set(binding)
    try:
        monkeypatch.setattr(bv, "_eval_channel", lambda task_id: (None, "S1", None))
        monkeypatch.setattr(bv, "_ensure_supervisor", lambda task_id: object())
        monkeypatch.setattr(bv, "_human_lease_refusal", lambda task_id: None)
        monkeypatch.setattr(bv, "_eval_js", lambda task_id, js: {"success": True, "result": True})
        monkeypatch.setattr(bv, "_supervisor_eval",
                            lambda sup, task_id, js, session: sent.append(js) or {"ok": True, "result": "1"})
        assert bv._eval_js_secret("t", "fill('s3cret')")["success"]
    finally:
        bv._PAGE_BINDING.reset(token)
    # The driver check just before can go stale: the script itself must look at the document it lands in.
    assert sent == [bv._witnessed(binding, "fill('s3cret')")]
    assert sent[0].startswith('window["__w_1"] === true ? (fill(')


def test_the_skills_hub_does_not_ask_a_shimmed_gh_for_its_token(monkeypatch):
    from tools.skills_hub_github import GitHubAuth

    monkeypatch.setattr("hermes_cli.git_credentials._gh_cli_token", lambda: "from-gh")
    monkeypatch.setattr("hermes_cli.gh_shim.gh_is_shim_fronted", lambda path: True)
    assert GitHubAuth()._try_gh_cli() is None
    monkeypatch.setattr("hermes_cli.gh_shim.gh_is_shim_fronted", lambda path: False)
    assert GitHubAuth()._try_gh_cli() == "from-gh"


def test_a_batch_op_that_raises_after_writing_is_rolled_back(tmp_path):
    with _fleet(tmp_path) as (_root, _local, shared):
        target = shared / "devops" / "mounted-skill" / "SKILL.md"
        before = target.read_text()

        def writes_then_raises(*_a, **_k):
            target.write_text("half written")
            raise RuntimeError("disk went away")

        with patch.object(smt, "_skill_manage_from", side_effect=writes_then_raises):
            out = json.loads(smt.skill_manage(action="", name="", operations=[
                {"action": "patch", "name": "mounted-skill", "old_string": "a", "new_string": "b"},
                {"action": "patch", "name": "mounted-skill", "old_string": "c", "new_string": "d"}]))
        assert out["success"] is False and "disk went away" in json.dumps(out), out
        assert target.read_text() == before


def test_an_unmounted_library_skill_is_locked_by_its_real_path(tmp_path):
    with _fleet(tmp_path):
        lock = smt._skill_target_lock_path("audio-cleanup-separation")
        assert lock is not None and lock.parent.name == "targets"
        assert smt._skill_target_lock_path("no-such-skill") is None


@pytest.mark.parametrize("actor, counted", [("curator", False), ("agent", True)])
def test_the_curators_own_reads_are_not_use(actor, counted, monkeypatch):
    from tools import skill_usage

    calls = []
    monkeypatch.setattr("tools.skill_ledger.derive_actor", lambda: actor)
    monkeypatch.setattr(skill_usage, "_mutate", lambda *a, **k: calls.append("view"))
    monkeypatch.setattr(skill_usage, "_mutate_and_emit", lambda *a, **k: calls.append("use"))
    skill_usage.bump_view("s")
    skill_usage.bump_use("s")
    assert calls == (["view", "use"] if counted else [])


def test_the_stamp_cleanup_goes_to_the_pinned_session_not_the_navigation_driver(monkeypatch):
    from tools import browser_vault_tool as bv

    sent = []
    supervisor = SimpleNamespace(evaluate_runtime=lambda js, session_id, await_promise: sent.append((session_id, js)))
    monkeypatch.setattr(bv, "_ensure_supervisor", lambda task_id: supervisor)
    monkeypatch.setattr(bv, "_eval_js", lambda task_id, js: sent.append(("driver", js)))
    binding = SimpleNamespace(witness="__w_1")
    bound, pinned = bv._PAGE_BINDING.set(binding), bv._fill_pin.set(SimpleNamespace(session="S1"))
    try:
        bv._unstamp("t", "clean()")
    finally:
        bv._PAGE_BINDING.reset(bound)
        bv._fill_pin.reset(pinned)
    assert sent == [("S1", bv._witnessed(binding, "clean()"))]


def test_video_analysis_picks_a_video_capable_route(monkeypatch):
    from tools import vision_tools as vt

    config = {}
    monkeypatch.setattr(vt, "_cfg_get_safe", lambda *keys: config.get(keys))
    tried = []

    def resolve(provider, model):
        tried.append(provider)
        client = object() if provider == vt._VIDEO_CAPABLE_PROVIDER_ORDER[-1] else None
        return provider, client, model
    monkeypatch.setattr("agent.auxiliary_client.resolve_vision_provider_client", resolve)

    last = vt._VIDEO_CAPABLE_PROVIDER_ORDER[-1]
    config[("model", "provider")] = "anthropic"  # a main model that cannot watch video is not asked
    assert vt._resolve_video_provider_model("m") == (last, "m")
    assert tried == list(vt._VIDEO_CAPABLE_PROVIDER_ORDER)

    main = min(vt._VIDEO_CAPABLE_MAIN_PROVIDERS)
    config.update({("model", "provider"): main, ("model", "default"): f"{main}/some-model"})
    assert vt._resolve_video_provider_model() == (main, "some-model")
    config.update({("auxiliary", "vision", "video_provider"): "mine", ("auxiliary", "vision", "video_model"): "v1"})
    assert vt._resolve_video_provider_model() == ("mine", "v1")


def test_fork_openrouter_defaults_are_on_the_curated_list():
    """google/gemini-2.5-pro was a default after OpenRouter dropped it (404 on every call)."""
    from hermes_cli.models_catalog_static import OPENROUTER_MODELS
    from tools import mixture_of_agents_tool as moa
    from tools import vision_tools as vt

    listed = {mid for mid, _ in OPENROUTER_MODELS} | {"deepseek/deepseek-v3.2"}  # still served, not curated
    sent = {*moa.REFERENCE_MODELS, moa.AGGREGATOR_MODEL, vt._VIDEO_PROVIDER_DEFAULT_MODELS["openrouter"]}
    assert sent <= listed
    defaults = vt._VIDEO_PROVIDER_DEFAULT_MODELS
    assert {m.rsplit("/", 1)[-1] for m in defaults.values()} == {defaults["gemini"]}  # one model, two spellings


@pytest.mark.parametrize("safe", [True, False])
def test_a_video_page_url_goes_to_yt_dlp_only_when_its_address_is_public(safe, monkeypatch, tmp_path):
    import asyncio

    from tools import vision_tools as vt

    async def is_safe(url):
        return safe

    async def fetch(url, temp_dir):
        return tmp_path / "v.mp4"
    monkeypatch.setattr("utils.url_safety.async_is_safe_url", is_safe)
    monkeypatch.setattr("tools.website_policy.check_website_access", lambda url: None)
    monkeypatch.setattr(vt, "_ytdlp_available", lambda: True)
    monkeypatch.setattr(vt, "_download_video_via_ytdlp", fetch)
    call = vt._materialize_video("https://videos.example/watch?v=1", None, [])
    if safe:
        assert asyncio.run(call) == tmp_path / "v.mp4"
    else:
        with pytest.raises(PermissionError, match="private/internal"):
            asyncio.run(call)


@pytest.mark.platforms("posix")
def test_the_voice_scratch_dir_is_per_user(monkeypatch, tmp_path):
    import os

    from tools import tts_tool

    monkeypatch.setattr(tts_tool.tempfile, "gettempdir", lambda: str(tmp_path))
    mine = tts_tool.voice_temp_dir()
    monkeypatch.setattr(os, "getuid", lambda: 424242)
    assert tts_tool.voice_temp_dir() != mine and tts_tool.voice_temp_dir().endswith("-424242")


def test_the_speech_and_video_schemas_name_no_vendor():
    from tools.registry import discover_builtin_tools, registry

    discover_builtin_tools()
    for tool in ("text_to_speech", "video_generate"):
        text = json.dumps(registry.get_entry(tool).schema).lower()
        named = [v for v in ("openai", "xai ", "minimax", "elevenlabs", "hermes_home") if v in text]
        assert not named, (tool, named)


def test_a_pruned_process_takes_its_log_and_exit_files_with_it(tmp_path):
    from terminal_backends.process_registry import FINISHED_TTL_SECONDS, ProcessRegistry, ProcessSession

    registry = ProcessRegistry()
    log, exit_path, worker_log = tmp_path / "p.log", tmp_path / "p.exit", tmp_path / "worker.log"
    for path in (log, exit_path, worker_log):
        path.write_text("x")
    old = dict(command="c", task_id="t", started_at=time.time() - FINISHED_TTL_SECONDS - 60, exited=True)
    registry._finished = {
        "a": ProcessSession(id="a", output_log=str(log), exit_path=str(exit_path), **old),
        "b": ProcessSession(id="b", output_log=str(worker_log), **old)}  # no exit file: that log has its own retention
    with registry._lock:
        registry._prune_if_needed()
    assert registry._finished == {}
    assert (log.exists(), exit_path.exists(), worker_log.exists()) == (False, False, True)


@pytest.mark.parametrize("promised", [True, False])
def test_a_promised_completion_notice_is_always_delivered(promised, monkeypatch):
    from tools import process_manage_tool as pm

    required = []
    monkeypatch.setattr("tools.process_registry_access.resolve_actionable", lambda sid, task_id: (True, sid))
    monkeypatch.setitem(pm._SESSION_ACTIONS, "poll", (lambda sid, a: {"status": "running"}, False))
    monkeypatch.setattr("tools.process_registry_wait_policy.apply_wait_poll_policy",
                        lambda action, sid, result, task_id: {**result, "notify_on_complete": promised})
    monkeypatch.setattr(pm.process_registry, "require_completion", required.append)
    pm._handle_process({"action": "poll", "session_id": "proc_1"}, task_id="t")
    assert required == (["proc_1"] if promised else [])


def test_a_handoff_without_a_gateway_route_is_refused(monkeypatch):
    import sys

    from agent.subagents.spawn import _register_subagent, _unregister_subagent
    from tools.process_registry_handoff import handoff_process

    parent = SimpleNamespace(session_id="p1", _current_task_id="turn")
    child = SimpleNamespace(_delegate_parent_ref=lambda: parent)
    runner = SimpleNamespace(session_store=SimpleNamespace(lookup_by_session_id=lambda sid: None))
    monkeypatch.setitem(sys.modules, "gateway.run", SimpleNamespace(_gateway_runner_ref=lambda: runner))
    _register_subagent({"subagent_id": "sa-0-noroute", "agent": child})
    try:
        out = handoff_process("proc_1", {"data": "collect it"}, "sa-0-noroute")
    finally:
        _unregister_subagent("sa-0-noroute")
    assert "no active gateway route" in out["error"]


def test_the_terminal_deadline_never_passes_the_sessions_foreground_cap(monkeypatch):
    import tools.terminal_tool as tt

    monkeypatch.setattr(tt, "_effective_foreground_max_timeout", lambda: (100, "messaging"))
    monkeypatch.setenv("TERMINAL_TIMEOUT", "900")
    default, asked = tt._terminal_deadline_floor({}), tt._terminal_deadline_floor({"timeout": 60})
    assert asked < default < 900  # the configured 900 s default is held to the cap
    assert tt._terminal_deadline_floor({"timeout": 101}) is None  # promoted to the background


def test_a_remote_kernel_cell_carries_this_turns_session_identity(monkeypatch):
    from tools import code_kernel_remote as remote

    sent = []
    monkeypatch.setattr("tools.code_execution_env._session_identity_env", lambda: {"HERMES_SESSION_ID": "s1"})
    monkeypatch.setattr(remote, "_remote_write", lambda env, path, text, **kw: sent.append(json.loads(text)))
    kernel = SimpleNamespace(cell_seq=0, kernel_dir="/k", env=None, sh=lambda *a, **k: '{"status": "success"}')
    remote._run_remote_cell(kernel, "1", 5)
    assert sent == [{"id": "000001", "code": "1", "env": {"HERMES_SESSION_ID": "s1"}}]
