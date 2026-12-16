"""api_server turns never wait on a cold skill index for optional hints (t_df34ea05).

The per-turn optional hint lookup joined the background index builder for up to
HINT_INDEX_WAIT_SECONDS (5 s) before the first token of a hermes.ace reply. On the
api_server platform it now consumes a ready, valid index or returns no hint that turn;
the single-flight background build keeps going. Production wait defaults are untouched.
"""

import threading
import time
from types import SimpleNamespace

import tools.skill_search as ss
from agent.turn_context import _merge_skill_hints
from tests.tools.test_skill_search import (  # noqa: F401  (fixture)
    _ORCHARD_Q, _orchard, _set_config, _use_home, _write_skill, home)


def _agent(platform):
    return SimpleNamespace(valid_tool_names={"skills_list", "skill_view"}, platform=platform,
                           session_id="s1")


def _turn():
    return [{"role": "user", "content": _ORCHARD_Q}]


def _blocked_builder(monkeypatch):
    """Every index build parks until released; counts builds."""
    gate, builds = threading.Event(), []
    real = ss._build_index

    def build(*a):
        builds.append(threading.current_thread())
        assert gate.wait(30), "test never released the builder"
        return real(*a)
    monkeypatch.setattr(ss, "_build_index", build)
    return gate, builds


def _hint(agent):
    msgs = _turn()
    t0 = time.perf_counter()
    out = _merge_skill_hints(agent, msgs, 0, _ORCHARD_Q, "")
    return out, time.perf_counter() - t0


def test_api_turn_does_not_join_blocked_builder(home, monkeypatch, capsys):
    _orchard(home)
    _set_config(home, suggestions=True)
    assert ss.HINT_INDEX_WAIT_SECONDS == 5.0  # production default, not patched
    gate, builds = _blocked_builder(monkeypatch)
    try:
        cold, cold_s = _hint(_agent("api_server"))
        assert cold == ""  # no index ready: no optional hint this turn, never a stale one
        assert cold_s < 0.5, f"api turn waited {cold_s:.3f}s on the index builder"
        again, _ = _hint(_agent("api_server"))
        assert again == "" and len(builds) == 1  # single-flight: the running build is reused
        assert all(t is not threading.current_thread() for t in builds)
    finally:
        gate.set()
    ss.wait_for_background_builds()
    warm, warm_s = _hint(_agent("api_server"))
    assert "- orchard-ledger:" in warm and len(builds) == 1  # warm: ready index used at once
    with capsys.disabled():
        print(f"\n[api skill hint] blocked-builder cold {cold_s * 1000:.1f} ms, warm {warm_s * 1000:.1f} ms"
              f" (HINT_INDEX_WAIT_SECONDS={ss.HINT_INDEX_WAIT_SECONDS})")


from tests.agent.test_api_content_sidecar import (  # noqa: E402
    _chat_requests, _text_resp, _user_messages, wire_env)  # noqa: F401


def test_real_api_server_turn_skips_cold_hint_then_uses_warm(wire_env, monkeypatch):
    import os
    from pathlib import Path
    import tools.skills_tool as st
    make_agent, handler, _db, _sid = wire_env
    h = Path(os.environ["HERMES_HOME"])
    monkeypatch.setattr("agent.skill_utils.get_external_skills_dirs", lambda: [])
    monkeypatch.setattr("agent.skill_utils.get_project_skills_dirs", lambda: [])
    ss.clear_cache()
    st._SKILLS_CACHE.clear()
    _orchard(h)
    _set_config(h, suggestions=True)
    gate, builds = _blocked_builder(monkeypatch)
    try:
        agent = make_agent()  # construction prewarms: the build starts and parks
        agent.platform = "api_server"
        agent.valid_tool_names = {"read_file", "skill_view"}
        handler.response_queue.append(_text_resp("done"))
        agent.run_conversation(_ORCHARD_Q, conversation_history=[], task_id="t1")
        sent = _user_messages(_chat_requests(handler)[0])[-1]["content"]
        assert ss.HINT_HEADER not in sent and agent._skill_hint_usage["skill_hints"] == 0
        # The turn's own hint-stage clock (whole-turn wall time carries unrelated harness cost).
        assert agent._skill_hint_usage["skill_hint_ms"] < 500, agent._skill_hint_usage
    finally:
        gate.set()
    ss.wait_for_background_builds()
    assert len(builds) == 1
    handler.captured_requests = []
    agent2 = make_agent()
    agent2.platform = "api_server"
    agent2.valid_tool_names = {"read_file", "skill_view"}
    handler.response_queue.append(_text_resp("done"))
    agent2.run_conversation(_ORCHARD_Q, conversation_history=[], task_id="t2")
    sent = _user_messages(_chat_requests(handler)[0])[-1]["content"]
    assert "- orchard-ledger:" in sent and len(builds) == 1
    ss.clear_cache()


def test_cli_and_unset_platform_still_wait_for_cold_index(home, monkeypatch):
    _orchard(home)
    _set_config(home, suggestions=True)
    for platform in ("cli", None):
        ss.clear_cache()
        gate, builds = _blocked_builder(monkeypatch)
        threading.Timer(0.3, gate.set).start()
        hint, waited = _hint(_agent(platform))
        assert "- orchard-ledger:" in hint, platform  # unchanged bounded wait delivers the hint
        assert 0.25 <= waited < ss.HINT_INDEX_WAIT_SECONDS, (platform, waited)
        assert len(builds) == 1


def test_explicit_skill_search_unchanged_while_api_hint_is_cold(home, monkeypatch):
    _orchard(home)
    _set_config(home, suggestions=True, search=True)
    gate, builds = _blocked_builder(monkeypatch)
    assert _hint(_agent("api_server"))[0] == ""
    threading.Timer(0.3, gate.set).start()
    import json
    payload = json.loads(ss.skill_search("orchard ledger"))  # the tool still builds and answers
    assert payload["success"] is True and payload["results"][0]["name"] == "orchard-ledger"
    ss.wait_for_background_builds()


def test_api_hint_never_serves_disabled_or_other_profile_index(home, tmp_path, monkeypatch):
    _orchard(home)
    _set_config(home, suggestions=True)
    ss.wait_for_background_builds()
    _hint(_agent("api_server"))
    ss.wait_for_background_builds()
    assert "- orchard-ledger:" in _hint(_agent("api_server"))[0]  # warm and correct

    _set_config(home, suggestions=True, disabled=["orchard-ledger"])
    gate, _builds = _blocked_builder(monkeypatch)
    assert "orchard-ledger" not in _hint(_agent("api_server"))[0]  # old validity never served
    gate.set()
    ss.wait_for_background_builds()
    assert "orchard-ledger" not in _hint(_agent("api_server"))[0]

    other = tmp_path / "other"
    (other / "skills").mkdir(parents=True)
    _write_skill(other / "skills", "misc", "unrelated-zz", "generic helper", body="nothing here")
    _use_home(monkeypatch, other)
    _set_config(other, suggestions=True)
    assert "orchard-ledger" not in _hint(_agent("api_server"))[0]  # profile A's index never leaks
    ss.wait_for_background_builds()
    assert "orchard-ledger" not in _hint(_agent("api_server"))[0]
