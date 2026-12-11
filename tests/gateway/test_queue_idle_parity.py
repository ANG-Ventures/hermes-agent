"""No command enters the queue as text (t_bbc96808, ruling-bbc9-redesign, cut ruling-bbc9-888-cut).

"Idle says" comes from DRIVING runner._handle_message, the real idle entry point, up to the point a turn
would start: _handle_message_with_agent is replaced by a recorder. A row is "prompt" when that recorder
sees a turn with the SAME text, else "gateway" (a command ran, a reply came back, or the text was
rewritten). Only the leaves are stubbed (built-in handlers, the exec runner, the plugin handler, the skill
store), never a decision the dispatch makes.

"Queue says" is what the intake answers: queue_mgmt.refuse_command_prompt (/queue, /queue edit, /steer, the
steer fallback), which calls gateway.platforms.event.idle_command_word. The two silent discards (leftover steer,
drain safety net) are unchanged from main (cut ruling-bbc9-888-cut2) and are not part of this table.

The invariant is ONE-SIDED: (1) every text the idle dispatch would not start a same-text turn with is
refused on the queue side, no exceptions; (2) the texts the queue side refuses although idle would hand
them to the agent raw are an EXACT named list (QUEUE_ONLY and the skill-load failure tests), so a new one
fails here.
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
    # Prism 7bb7d5a30aad: the underscore spelling of a hyphen built-in; bare /steer (idle answers it on main)
    "/set_home check this", "/steer",
    # F156 rows 26-29 and 32: tab or newline after the word; the word then only whitespace; a leading
    # non-breaking or zero-width space; a full-width slash; "/" and "/@Bot"
    "/new\tx", "/new\nx", "/new   ", "\u00a0/new", "\u200b/new", "\uff0fnew", "/", "/@Bot",
    # t_a8df7897 step 1 rows 44-49: bare forms and status queries of the four queueable commands
    "/reasoning", "/fast", "/m", "/fast STATUS", "/reasoning status", "/model status",
)
# t_a8df7897: the rows that are a command item (queue_mgmt.is_command_item), each with the command the idle
# dispatch runs it as. Literal: a row that becomes or stops being a command item fails here.
COMMAND_ITEMS = {
    "/model x": "model", "/MODEL x": "model", " /model x": "model", "/model@Bot x": "model",
    "/model@OtherBot x": "model", "/m x": "model", "/reasoning high": "reasoning", "/fast on": "fast",
    "/fast status": "fast", "/boomerang do it": "boomerang", "/fast STATUS": "fast",
    "/reasoning status": "reasoning", "/model status": "model",
}

# Half (2): the queue side refuses these, the idle dispatch starts a turn with the same text. A literal list,
# one line of why per row; a row that appears or disappears without this list changing fails the tests below.
QUEUE_ONLY = {
    "/set_home check this": "underscore spelling of /set-home, which registers no underscore alias: "
                            "idle resolve misses it and hands it to the agent raw (as on main)",
}
# The two skill-load failure paths: the skill rewrite leaves the text unchanged, so idle starts a same-text turn.
SKILL_LOAD_FAILURES = {
    "no_prompt": "build_skill_invocation_message returns nothing: the text goes to the agent raw (as on main)",
    "raises": "the skill lookup raises; the rewrite swallows it and the text goes to the agent raw (as on main)",
}
# Hyphen built-ins without an underscore alias (each underscore spelling is a QUEUE_ONLY row). Literal.
HYPHEN_WITHOUT_UNDERSCORE_ALIAS = {"set-home"}
assert set(QUEUE_ONLY) <= set(ROWS), "every named over-refusal is a row of the table"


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
    return "gateway" if refused else "prompt"


@pytest.mark.asyncio
@pytest.mark.parametrize("wrap", ["{}", "/queue {}", "/queue edit 1 {}"])
@pytest.mark.parametrize("text", ROWS)
async def test_no_command_enters_the_queue_as_text(monkeypatch, wrap, text):
    runner, turns = _runner(monkeypatch)
    payload = text
    if wrap != "{}":   # the text the queue stores and later hands to the idle dispatch
        op = qm.classify(MessageEvent(text=wrap.format(text), source=_source()))
        assert op.kind == ("edit" if "edit" in wrap else "add"), op
        payload = op.text
    idle = await _idle_says(runner, turns, payload)
    queue = _queue_says(runner, payload)
    if idle == "gateway":   # (1) no exceptions
        assert queue == "gateway", (payload, idle, queue)
    # (2) queue refuses while idle starts a same-text turn: exactly the named list
    assert (queue == "gateway" and idle == "prompt") == (payload in QUEUE_ONLY), (payload, idle, queue)


@pytest.mark.asyncio
@pytest.mark.parametrize("wrap", ["{}", "/queue {}", "/queue edit 1 {}"])
@pytest.mark.parametrize("text", ROWS)
async def test_a_command_item_is_what_the_idle_dispatch_runs_as_that_command(monkeypatch, wrap, text):
    """t_a8df7897 step 1, one-sided: a row the queue makes a command item reaches exactly that command at idle;
    the rows that are command items are the literal COMMAND_ITEMS (a quick-command alias of /model is not)."""
    runner, turns = _runner(monkeypatch)
    payload = text if wrap == "{}" else qm.classify(MessageEvent(text=wrap.format(text), source=_source())).text
    item = qm.is_command_item(MessageEvent(text=payload, source=_source()))
    assert item == (text in COMMAND_ITEMS), (payload, item)
    if not item:
        return
    turns.clear()
    result = await runner._handle_message(MessageEvent(text=payload, source=_source(), message_id="m1"))
    if COMMAND_ITEMS[text] == "boomerang":   # the idle handler rewrites the turn to the boomerang seed
        assert len(turns) == 1 and turns[0] != payload and "delegate_task" in turns[0], turns
    else:
        assert result == f"handled:{COMMAND_ITEMS[text]}" and turns == [], (result, turns)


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


def test_the_hyphen_names_without_an_underscore_alias_are_the_literal_list():
    from hermes_cli.commands import resolve_command
    got = {n for n in _hyphen_registry_names() if resolve_command(n.replace("-", "_")) is None}
    assert got == HYPHEN_WITHOUT_UNDERSCORE_ALIAS, got
    assert {f"/{n.replace('-', '_')} check this" for n in got} <= set(QUEUE_ONLY)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", _hyphen_registry_names())
async def test_the_underscore_spelling_of_a_hyphen_command(monkeypatch, name):
    """Half (1) for a hyphen built-in that registers its underscore alias (/reload_mcp runs at idle); half (2),
    named in QUEUE_ONLY, for one that does not ("/set_home x" reaches the agent raw at idle, as on main)."""
    runner, turns = _runner(monkeypatch)
    text = f"/{name.replace('-', '_')} check this"
    expected = "prompt" if name in HYPHEN_WITHOUT_UNDERSCORE_ALIAS else "gateway"
    assert await _idle_says(runner, turns, text) == expected
    assert qm.refuse_command_prompt(text) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", sorted(SKILL_LOAD_FAILURES))
async def test_the_two_skill_load_failure_paths_are_in_the_named_list(monkeypatch, failure):
    """Half (2), named: a skill whose prompt does not build (None, or an exception the rewrite swallows)
    leaves the text unchanged, so idle starts a same-text turn (as on main); the queue side refuses it."""
    import agent.skill_commands as skill_commands
    runner, turns = _runner(monkeypatch)

    def _fail(*_a, **_k):
        if failure == "raises":
            raise RuntimeError("skill store unreadable")
        return None
    monkeypatch.setattr(skill_commands, "build_skill_invocation_message", _fail)
    text = f"/{_SKILL} do X"
    assert await _idle_says(runner, turns, text) == "prompt"
    assert qm.refuse_command_prompt(text) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["/queue /new@Bot", "/disk_cleanup quick", "exec quick command"])
async def test_the_three_main_faults_are_closed(monkeypatch, fault):
    """Main's queue side took each of these as prompt text, and the idle dispatch then ran it as a command:
    /new (a session reset), the disk-cleanup plugin's `quick` (deletes files), a config shell command."""
    import hermes_cli.plugins as plugins
    runner, turns = _runner(monkeypatch)
    monkeypatch.setattr(plugins, "get_plugin_command_handler",
                        lambda name: (lambda args: "handled:plugin") if name == "disk-cleanup" else None)
    monkeypatch.setattr(plugins, "get_plugin_commands", lambda: {"disk-cleanup": {"description": "x"}})
    wrapped = {"/queue /new@Bot": "/queue /new@Bot", "/disk_cleanup quick": "/queue /disk_cleanup quick",
               "exec quick command": f"/queue /{_EXEC}"}[fault]
    payload = qm.classify(MessageEvent(text=wrapped, source=_source())).text
    assert await _idle_says(runner, turns, payload) == "gateway", payload    # idle runs it
    assert qm.refuse_command_prompt(payload) is not None, payload           # so the queue refuses it


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["/new", "/notacommand x", f"/{_SKILL} do X"])
async def test_an_event_that_may_not_control_the_gateway_never_reaches_the_queue_side(monkeypatch, text):
    """F156 row 31: with allow_gateway_control False the idle dispatch starts a same-text turn, and "/queue X"
    from such an event is not a /queue command, so refuse_command_prompt is never asked."""
    runner, turns = _runner(monkeypatch)
    await runner._handle_message(MessageEvent(text=text, source=_source(), message_id="m1",
                                              allow_gateway_control=False))
    assert turns == [text]
    assert MessageEvent(text=f"/queue {text}", source=_source(), allow_gateway_control=False).get_command() is None
