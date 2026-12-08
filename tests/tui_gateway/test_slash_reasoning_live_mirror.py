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
