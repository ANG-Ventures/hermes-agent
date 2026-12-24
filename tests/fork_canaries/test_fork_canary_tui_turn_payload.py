"""Fork canary: a desktop turn ends with the runtime footer (audit U01).

Surface: ``tui_gateway/server.py::_run_prompt_submit`` (upstream's file) attaching the footer to
``message.complete``. The older test greps the source for that assignment; this one runs a turn and reads the
frame the client gets. The other U01 consumers, the disconnect interrupts, are held by
``tests/tui_gateway/test_tui_gateway_server.py`` and ``test_ws_orphan_races.py``.
"""

from __future__ import annotations

import types

# Bind the state-lock watchdog's real Thread before ``turn_env`` swaps in an inline one, or its endless loop runs
# on the test thread (tests/tui_gateway/conftest.py does the same).
import persistence.sqlite._state.lockowners  # noqa: F401
from tests.tui_gateway.test_turn_system_context import _recording_agent, _session, turn_env  # noqa: F401
from tui_gateway import server


def _run_turn(monkeypatch, cfg):
    frames = []
    monkeypatch.setattr(server, "_emit", lambda event, sid, payload=None, *a, **k: frames.append((event, payload)))
    monkeypatch.setattr(server, "_load_cfg", lambda: cfg)
    agent, _seen = _recording_agent(None)
    agent.model, agent.provider, agent.reasoning_config = "claude-opus-4-8", "claude-apr", None
    agent.context_compressor = types.SimpleNamespace(last_prompt_tokens=50_000, context_length=200_000)
    server._run_prompt_submit("rid", "ui-sid", _session(agent=agent, running=True), "ping")
    (done,) = [payload for event, payload in frames if event == "message.complete"]
    return done


def test_the_footer_rides_the_final_message_as_metadata(turn_env, monkeypatch):  # noqa: F811
    """RED-PROVABLE: in ``_run_prompt_submit``'s ``run_body`` drop ``payload["footer"] = footer``."""
    done = _run_turn(monkeypatch, {"display": {"runtime_footer": {"enabled": True}}})
    assert "claude-opus-4-8" in done.get("footer", ""), done
    assert done["text"] == "pong", "the footer must not be baked into the reply text"


def test_no_footer_unless_it_is_switched_on(turn_env, monkeypatch):  # noqa: F811
    done = _run_turn(monkeypatch, {"display": {"runtime_footer": {"enabled": False}}})
    assert "footer" not in done
