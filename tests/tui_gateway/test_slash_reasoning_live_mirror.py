"""slash.exec ``/reasoning`` and ``/m <effort>`` must reach the LIVE agent (Prism P1 on #746).

Before: ``_SLASH_MIRRORS`` had no ``reasoning`` entry, so Desktop/TUI slash.exec answered from the slash
worker while the live agent kept its old effort. Red if the ``reasoning`` mirror is dropped or stops
using the ``config.set reasoning`` setter.
"""

from types import SimpleNamespace

import pytest

from tui_gateway import server


@pytest.fixture
def live(monkeypatch):
    monkeypatch.setattr(server, "_persist_live_session_runtime", lambda session: None)
    monkeypatch.setattr(server, "_emit_session_info", lambda sid, session: None)
    writes = []
    monkeypatch.setattr(server, "_write_config_key", lambda k, v: writes.append((k, v)))
    agent = SimpleNamespace(reasoning_config={"enabled": True, "effort": "medium"})
    return {"agent": agent, "session_key": "s-eff"}, writes


@pytest.mark.parametrize("command, effort", [
    ("/reasoning high", "high"), ("/r low", "low"), ("/m high", "high"), ("/model med", "medium"),
])
def test_slash_reasoning_updates_live_agent_session_scoped(live, command, effort):
    session, writes = live
    assert server._mirror_slash_side_effects("sid-eff", session, command) == ""
    assert session["agent"].reasoning_config == {"enabled": True, "effort": effort}
    assert session["create_reasoning_override"] == {"enabled": True, "effort": effort}
    assert writes == []  # session scope never rewrites config.yaml


def test_global_flag_persists(live):
    session, writes = live
    server._mirror_slash_side_effects("sid-eff", session, "/m xhigh --global")
    assert session["agent"].reasoning_config == {"enabled": True, "effort": "xhigh"}
    assert writes == [("agent.reasoning_effort", "xhigh")]


def test_model_switch_is_not_a_reasoning_change(live, monkeypatch):
    session, _ = live
    calls = []
    monkeypatch.setattr(server, "_apply_model_switch", lambda sid, s, arg: calls.append(arg) or {})
    server._mirror_slash_side_effects("sid-eff", session, "/m opus")
    assert calls == ["opus"]
    assert session["agent"].reasoning_config == {"enabled": True, "effort": "medium"}


# Red if: the mirror stops following the CLI's scope-flag rule (independent read on #760).
@pytest.mark.parametrize("command, writes_expected", [
    ("/reasoning high --session", []), ("/reasoning HIGH --GLOBAL", [("agent.reasoning_effort", "high")]),
])
def test_scope_flags_match_the_cli(live, command, writes_expected):
    session, writes = live
    assert server._mirror_slash_side_effects("sid-eff", session, command) == ""
    assert session["agent"].reasoning_config == {"enabled": True, "effort": "high"}
    assert writes == writes_expected


def test_unknown_value_is_reported_once_by_the_worker_not_again_here(live):
    session, _ = live
    assert server._mirror_slash_side_effects("sid-eff", session, "/reasoning foo") == ""
    assert session["agent"].reasoning_config == {"enabled": True, "effort": "medium"}


# Red if: the mirror routes display words through _set_reasoning again (Prism e24bffbb7760 on #761).
@pytest.mark.parametrize("command", ["/reasoning full --session", "/reasoning show", "/reasoning hide"])
def test_display_words_are_left_to_the_worker(live, monkeypatch, command):
    session, writes = live
    calls = []
    monkeypatch.setattr(server, "_set_reasoning", lambda *a, **k: calls.append(a) or {})
    assert server._mirror_slash_side_effects("sid-eff", session, command) == ""
    assert calls == [] and writes == []


# Red if: the mirror gate drifts from parse_reasoning_effort (Prism 7bb4e51f2212 on #761).
@pytest.mark.parametrize("word", ["none", "false", "disabled", "DISABLED"])
def test_every_disable_spelling_reaches_the_live_agent(live, word):
    session, _ = live
    assert server._mirror_slash_side_effects("sid-eff", session, f"/reasoning {word} --session") == ""
    assert session["agent"].reasoning_config == {"enabled": False}
