"""The queue side and the idle dispatch agree on every text (t_bbc96808, ruling-bbc9-redesign).

"Idle says" comes from DRIVING runner._handle_message, the real idle entry point, up to the point a turn
would start: _handle_message_with_agent is replaced by a recorder. A row is "prompt" when that recorder
sees a turn with the SAME text, else "gateway" (a command ran, a reply came back, or the text was
rewritten). Only the leaves are stubbed (built-in handlers, the exec runner, the plugin handler, the skill
store), never a decision the dispatch makes.

"Queue says" is what the queue-side sites answer: queue_mgmt.refuse_command_prompt (/queue, /queue edit,
the steer fallback) and run_turn._held_steer_is_a_command (the leftover steer and the drain net
call the same function, gateway.platforms.event.idle_command_word).
"""
from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway import queue_mgmt as qm
from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.event import MessageEvent
from gateway.session import SessionEntry, SessionSource, build_session_key

_PLUGIN = "t-bbc9-plug"           # a plugin registered with a hyphen; Telegram autocompletes it as t_bbc9_plug
_ALIAS = "t-bbc9-alias"           # config quick command, type alias -> /model
_EXEC = "t-bbc9-exec"             # config quick command, type exec (a shell command at idle)
_SKILL = "t-bbc9-skill"           # an installed skill: idle rewrites to the skill prompt

# F154 Part A (the 23 numbered rows of the outside read on #884) plus its four findings and the skill row.
ROWS = (
    # F154 Part A
    "/model x", "/MODEL x", " /model x", "/model@Bot x", "/model@OtherBot x", "//model x", "/m x",
    "/reasoning high", "/fast on", "/fast status", "/model", "/boomerang do it", "/boomerang",
    "/new", "/new@Bot", "//new", "/stop@Bot", f"/{_PLUGIN} go", "/notacommand x",
    "/Users/x/file", "/a/b", "/quit", "plain text", f"/{_ALIAS} gpt",
    # F154 findings 1-4
    f"/{_PLUGIN.replace('-', '_')} quick", f"/{_EXEC}", f"/{_EXEC} now",
    "/clear", "/history", "/exit", "/notacommand@Bot hello",
    # skill slash and plain text with a slash later on
    f"/{_SKILL} do X", "hi /new@Bot",
    # Prism 7bb7d5a30aad: the underscore spelling of a hyphen built-in
    "/set_home check this",
)


def _source() -> SessionSource:
    return SessionSource(platform=Platform.TELEGRAM, user_id="u1", chat_id="c1", user_name="tester",
                         chat_type="dm")


def _runner(monkeypatch):
    import gateway.run as gateway_run
    import hermes_cli.plugins as plugins
    import agent.skill_commands as skill_commands
    from gateway.run import GatewayRunner

    runner = object.__new__(GatewayRunner)
    runner.config = GatewayConfig(platforms={Platform.TELEGRAM: PlatformConfig(enabled=True, token="***")})
    runner.config.quick_commands = {_ALIAS: {"type": "alias", "target": "/model"},
                                    _EXEC: {"type": "exec", "command": "true"}}
    adapter = MagicMock()
    adapter.send = AsyncMock()
    runner.adapters = {Platform.TELEGRAM: adapter}
    runner._voice_mode = {}
    runner.hooks = SimpleNamespace(emit=AsyncMock(), emit_collect=AsyncMock(return_value=[]), loaded_hooks=False)
    entry = SessionEntry(session_key=build_session_key(_source()), session_id="sess-1", created_at=datetime.now(),
                         updated_at=datetime.now(), platform=Platform.TELEGRAM, chat_type="dm")
    runner.session_store = MagicMock()
    runner.session_store.get_or_create_session.return_value = entry
    runner.session_store.load_transcript.return_value = []
    runner.session_store.has_any_sessions.return_value = True
    runner._running_agents = {}
    runner._pending_messages = {}
    runner._pending_approvals = {}
    runner._session_db = None
    runner._reasoning_config = None
    runner._provider_routing = {}
    runner._fallback_model = None
    runner._show_reasoning = False
    runner._is_user_authorized = lambda _source: True
    runner._set_session_env = lambda _context: None
    runner._should_send_voice_reply = lambda *_a, **_k: False
    runner._send_voice_reply = AsyncMock()
    runner._capture_gateway_honcho_if_configured = lambda *a, **k: None
    runner._emit_gateway_run_progress = AsyncMock()
    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", lambda: {"api_key": "***"})

    # Leaves only: the dispatch still decides which leaf, or none.
    def _leaf(name):
        async def _handler(*_a, **_k):
            return f"handled:{name}"
        return _handler
    plain, idle = runner._gateway_plain_command_handlers(), runner._gateway_idle_command_handlers()
    runner._gateway_plain_command_handlers = lambda: {k: _leaf(k) for k in plain}
    runner._gateway_idle_command_handlers = lambda: {k: _leaf(k) for k in idle}
    for name in ("new", "start", "undo", "egress"):   # canonical handlers that reply (no rewrite)
        async def _replies(*_a, _n=name, **_k):
            return True, f"handled:{_n}"
        setattr(runner, f"_hm_cmd_{name}", _replies)
    runner._hm_run_exec_quick_command = AsyncMock(return_value="handled:exec")
    monkeypatch.setattr(plugins, "get_plugin_command_handler",
                        lambda name: (lambda args: "handled:plugin") if name == _PLUGIN else None)
    monkeypatch.setattr(plugins, "get_plugin_commands", lambda: {_PLUGIN: {"description": "x"}})
    monkeypatch.setattr(skill_commands, "get_skill_commands", lambda: {f"/{_SKILL}": {"name": _SKILL}})
    monkeypatch.setattr(skill_commands, "resolve_skill_command_key",
                        lambda c: f"/{_SKILL}" if c == _SKILL else None)
    monkeypatch.setattr(skill_commands, "build_skill_invocation_message",
                        lambda key, instr, task_id=None: f"[skill {key}] {instr}")
    runner._hm_bundle_slash_rewrite = lambda *a, **k: False   # no bundles installed in this rig

    turns = []

    async def _turn(event, *_a, **_k):
        turns.append(event.text)
        return "TURN"
    runner._handle_message_with_agent = _turn
    return runner, turns


async def _idle_says(runner, turns, text):
    turns.clear()
    await runner._handle_message(MessageEvent(text=text, source=_source(), message_id="m1"))
    return "prompt" if turns == [text] else "gateway"


def _queue_says(runner, text):
    refused = qm.refuse_command_prompt(text) is not None
    assert refused == runner._held_steer_is_a_command(text), text   # one function behind both
    return "gateway" if refused else "prompt"


@pytest.mark.asyncio
@pytest.mark.parametrize("wrap", ["{}", "/queue {}", "/queue edit 1 {}"])
@pytest.mark.parametrize("text", ROWS)
async def test_queue_side_answers_as_the_idle_dispatch_does(monkeypatch, wrap, text):
    runner, turns = _runner(monkeypatch)
    payload = text
    if wrap != "{}":   # the text the queue stores and later hands to the idle dispatch
        op = qm.classify(MessageEvent(text=wrap.format(text), source=_source()))
        assert op.kind == ("edit" if "edit" in wrap else "add"), op
        payload = op.text
    idle = await _idle_says(runner, turns, payload)
    assert _queue_says(runner, payload) == idle, (payload, idle)


@pytest.mark.asyncio
async def test_the_rig_reaches_a_turn_and_a_leaf():
    """Guard on the rig itself: plain text reaches the turn recorder, a built-in reaches its leaf."""
    mp = pytest.MonkeyPatch()
    try:
        runner, turns = _runner(mp)
        assert await _idle_says(runner, turns, "plain text") == "prompt"
        assert await runner._handle_message(MessageEvent(text="/fast on", source=_source())) == "handled:fast"
        assert await runner._handle_message(MessageEvent(text=f"/{_EXEC}", source=_source())) == "handled:exec"
        await runner._handle_message(MessageEvent(text=f"/{_SKILL} do X", source=_source(), message_id="m"))
        assert turns[-1] == f"[skill /{_SKILL}] do X"   # rewritten: a turn, but not with the same text
    finally:
        mp.undo()


def _hyphen_registry_names():
    from hermes_cli.commands import GATEWAY_KNOWN_COMMANDS
    return sorted(n for n in GATEWAY_KNOWN_COMMANDS if "-" in n)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", _hyphen_registry_names())
async def test_the_underscore_spelling_of_every_hyphen_command_starts_no_same_text_turn(monkeypatch, name):
    """Prism 7bb7d5a30aad: "/set_home x" missed resolve and went to the agent as raw text. The idle path
    resolves the underscore spelling as the hyphen name (as the plugin lookup does), and a slash word that
    nothing handled or rewrote is answered, never sent as a turn with its own text."""
    runner, turns = _runner(monkeypatch)
    text = f"/{name.replace('-', '_')} check this"
    turns.clear()
    result = await runner._handle_message(MessageEvent(text=text, source=_source(), message_id="m1"))
    assert text not in turns, (text, result)
    assert qm.refuse_command_prompt(text) is not None


@pytest.mark.asyncio
async def test_a_slash_word_nothing_handled_gets_the_unknown_reply(monkeypatch):
    """The fall-through guard: a skill whose prompt fails to load leaves the text unchanged; it is answered."""
    import agent.skill_commands as skill_commands
    runner, turns = _runner(monkeypatch)
    monkeypatch.setattr(skill_commands, "build_skill_invocation_message", lambda *a, **k: None)
    text = f"/{_SKILL} do X"
    result = await runner._handle_message(MessageEvent(text=text, source=_source(), message_id="m1"))
    assert turns == [] and f"/{_SKILL}" in str(result), result
