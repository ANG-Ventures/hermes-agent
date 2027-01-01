"""A plugin that goes live while a turn runs is told to the model in that turn, once.

Onboarding is one long turn: the plugins card blocks inside ``setup_beat`` while the user installs. In
a live run the go-live notice waited for the next user message and arrived six minutes after the
install, after the model had already failed to use the plugin. The notice now rides the next tool
result (a new row, so the cached prefix is untouched); the next user message carries only what no
tool result did, and nothing is told twice.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent.memory_manager import MemoryManager
from agent.memory_provider import MemoryProvider
from agent.plugin_live_notes import attach_to_tool_message, pop_plugin_notices, queue_plugin_notice
from agent.redact_secret_sources import publish_secret_source_values
from agent.secret_served import clear_served_values
from agent.session_persistence import _persisted_content_projection
from agent.tool_dispatch_helpers import make_tool_result_message
from hermes_constants import reset_hermes_home_override, set_hermes_home_override
from run_agent import AIAgent
from tests.agent.test_redact_cards import VISA
from tools.results import BudgetConfig

NOTE = "[System note: plugin blender was installed and is live in this chat now.]"
OLD_NOTE = "[System note: plugin blender (an older install) is live.]"
TOOL_OUTPUT = json.dumps({"results": ["a web page about Blender scripting"]})


@pytest.fixture(autouse=True)
def _no_background_titles(monkeypatch):
    monkeypatch.setattr("agent.title_generator.maybe_auto_title", lambda *args, **kwargs: None)


def _agent():
    home = Path(tempfile.mkdtemp(prefix="hermes-test-home-"))
    (home / "logs").mkdir(parents=True, exist_ok=True)
    tool = {"type": "function", "function": {"name": "web_search", "description": "search",
                                             "parameters": {"type": "object", "properties": {}}}}
    with (
        patch("tools.schemas.get_tool_definitions", return_value=[tool]),
        patch("tools.schemas.check_toolset_requirements", return_value={}),
        patch("agent.process_bootstrap.OpenAI"),
        patch("run_agent._hermes_home", home),
        patch("agent.model_metadata.fetch_model_metadata", return_value={}),
    ):
        agent = AIAgent(api_key="test-key", base_url="https://openrouter.ai/api/v1", quiet_mode=True,
                        skip_context_files=True, skip_memory=True)
    agent._cached_system_prompt = "You are helpful."
    agent._use_prompt_caching = False
    agent.compression_enabled = False
    agent.save_trajectories = False
    return agent


def _response(content="", tool_call_id=None):
    calls = [SimpleNamespace(id=tool_call_id, type="function",
                             function=SimpleNamespace(name="web_search", arguments="{}"))] if tool_call_id else None
    message = SimpleNamespace(content=content, tool_calls=calls)
    choice = SimpleNamespace(message=message, finish_reason="tool_calls" if calls else "stop")
    return SimpleNamespace(choices=[choice], model="test/model", usage=None)


def _script(agent, *responses):
    """Answer the model calls in order; return the request each call was sent."""
    requests, pending = [], list(responses)

    def create(**kwargs):
        requests.append(copy.deepcopy(kwargs["messages"]))
        return pending.pop(0)

    agent.client = MagicMock()
    agent.client.chat.completions.create.side_effect = create
    return requests


def _run(agent, text, history=None, tool_result=lambda: TOOL_OUTPUT):
    with (
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
        patch("tools.calls.handle_function_call", side_effect=lambda *a, **k: tool_result()),
    ):
        return agent.run_conversation(text, conversation_history=history)


def _sent_text(message) -> str:
    content = message.get("content")
    return content if isinstance(content, str) else json.dumps(content)


def _install_during_tool():
    """The plugins card: the user installs (twice: an update) while the tool blocks."""
    return lambda agent: (queue_plugin_notice(agent, "blender", OLD_NOTE),
                          queue_plugin_notice(agent, "blender", NOTE), TOOL_OUTPUT)[-1]


def test_a_plugin_installed_during_a_tool_is_told_in_its_result_and_not_again_next_turn():
    agent = _agent()
    requests = _script(agent, _response(tool_call_id="c1"), _response("done"), _response("gg back"))
    install = _install_during_tool()

    first = _run(agent, "set me up", tool_result=lambda: install(agent))
    _run(agent, "gg", history=first["messages"])

    in_turn = requests[1]  # the model call right after the tool result
    tool_row = next(m for m in in_turn if m.get("role") == "tool")
    # After the tool's output and outside the untrusted-data wrapper a web result gets: Hermes' own note.
    assert TOOL_OUTPUT in tool_row["content"]
    assert tool_row["content"].endswith(f"</untrusted_tool_result>\n\n{NOTE}")
    assert OLD_NOTE not in json.dumps(in_turn)  # a reinstall replaces the plugin's older notice

    next_turn = requests[2]
    assert next_turn[-1]["role"] == "user" and NOTE not in _sent_text(next_turn[-1])
    assert json.dumps(next_turn).count(NOTE.replace('"', '\\"')) == 1


def test_a_notice_no_tool_result_carried_rides_the_next_user_message_once():
    agent = _agent()
    requests = _script(agent, _response("hi"), _response("still here"))

    queue_plugin_notice(agent, "blender", NOTE)
    first = _run(agent, "hello")
    _run(agent, "and now?", history=first["messages"])

    assert NOTE in _sent_text(requests[0][-1])
    assert NOTE not in _sent_text(requests[1][-1])


def test_the_notice_survives_the_turn_budget_spilling_its_tool_result():
    agent = _agent()
    requests = _script(agent, _response(tool_call_id="c1"), _response("done"))
    big = "x" * 20_000
    install = _install_during_tool()

    with patch("agent.tool_executor._budget_for_agent", return_value=BudgetConfig(turn_budget=16_000)):
        _run(agent, "set me up", tool_result=lambda: (install(agent), big)[-1])

    tool_row = next(m for m in requests[1] if m.get("role") == "tool")
    assert big not in tool_row["content"]  # spilled to a file, a preview stays inline
    assert tool_row["content"].endswith(NOTE)

@pytest.mark.parametrize("delivery", ["tool_result", "user_turn"])
def test_secret_source_value_in_deferred_note_is_redacted_on_model_egress(tmp_path, delivery):
    """An LSP/plugin note is attached AFTER make_tool_result_message redacts tool output;
    a remaining notice also rides the next user turn. Neither may reveal source credentials."""
    secret = "Zr4kWq8mNp2x"
    token = set_hermes_home_override(str(tmp_path))
    try:
        publish_secret_source_values(tmp_path, {"VENDOR_TOKEN": secret})
        agent = SimpleNamespace()
        queue_plugin_notice(agent, "lsp:config.py", f"LSP diagnostic: unexpected value {secret}")
        if delivery == "tool_result":
            row = make_tool_result_message("patch", "edited file", "call_1")
            attach_to_tool_message(agent, row)
            emitted = row["content"]
        else:
            emitted = pop_plugin_notices(agent)
        assert secret not in emitted
        assert "«redacted:secret-source»" in emitted
    finally:
        publish_secret_source_values(tmp_path, {})
        reset_hermes_home_override(token)


class _LateMemory(MemoryProvider):
    """A provider whose search is still running when the turn goes on; ``offers`` holds each turn's way in, ``ended``
    each turn's end."""
    name = "late"

    def __init__(self, agent):
        self.offers, self.ended = [], []
        agent._memory_manager = MemoryManager()
        agent._memory_manager.add_provider(self)

    def is_available(self):
        return True

    def initialize(self, session_id, **kwargs):
        pass

    def get_tool_schemas(self):
        return []

    def on_turn_start(self, turn_number, message, **kwargs):
        return SimpleNamespace(on_late=lambda deliver, ended: (self.offers.append(deliver), self.ended.append(ended)))

    def prefetch(self, query, *, session_id="", turn_handle=None):
        return ""


def test_memory_that_comes_after_the_turn_began_joins_it_at_the_next_tool_result():
    agent = _agent()
    memory = _LateMemory(agent)
    requests = _script(agent, _response(tool_call_id="c1"), _response("done"))

    _run(agent, "where is the backup schedule", tool_result=lambda: (memory.offers[0]("- nightly at two"), TOOL_OUTPUT)[-1])

    assert "nightly at two" not in json.dumps(requests[0])
    row = next(m for m in requests[1] if m.get("role") == "tool")["content"]
    assert row.index("</untrusted_tool_result>") < row.index("<memory-context>") < row.index("- nightly at two")
    assert requests[1][:len(requests[0])] == requests[0]  # nothing already sent has changed


def test_late_memory_never_reaches_a_turn_it_was_not_recalled_for():
    agent = _agent()
    memory = _LateMemory(agent)
    requests = _script(agent, _response("hi"), _response(tool_call_id="c1"), _response("done"))

    first = _run(agent, "where is the backup schedule")
    assert memory.ended[0].is_set()  # the search for it can stop now, not when another turn begins
    assert memory.offers[0]("- queued before the next turn") is False

    def tool():
        memory.offers[0]("- came during the next turn")
        return TOOL_OUTPUT
    _run(agent, "something else", history=first["messages"], tool_result=tool)

    assert len(requests) == 3
    assert "the next turn" not in json.dumps(requests)


@pytest.mark.parametrize("padding", [0, 40_000], ids=["inline", "spilled-to-a-file"])
def test_late_memory_passes_every_mask_of_a_tool_row(tmp_path, monkeypatch, padding):
    """It joins the tool row after make_tool_result_message() masked that row, and a large one goes to a file first.
    The provider's thread has no profile bound: the values and the file are those of the turn's own profile."""
    applied, served, card = "Zr4kWq8mNp2x", "k7Qp2xRa", VISA
    ledgers, cache = tmp_path / "state" / "secret-served", tmp_path / "secrets" / "op-cache"
    ledgers.mkdir(parents=True)
    cache.mkdir(parents=True)
    monkeypatch.delenv("OP_CACHE_DIR", raising=False)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    token = set_hermes_home_override(str(tmp_path))
    clear_served_values()
    try:
        publish_secret_source_values(tmp_path, {"VENDOR_TOKEN": applied})
        agent = _agent()
        monkeypatch.setenv("HERMES_SESSION_KEY", agent.session_id)
        monkeypatch.setenv("HERMES_SESSION_ID", agent.session_id)
        (cache / "code.json").write_text(json.dumps({"ref": "op://v/i/f", "value": served, "fetched_at": time.time()}))
        (cache / "code.json").chmod(0o600)
        ledger = ledgers / f"{agent.session_id}.jsonl"
        ledger.write_text(json.dumps({"cache_file": "code.json", "class": "recovery", "ts": int(time.time())}) + "\n")
        ledger.chmod(0o600)
        memory = _LateMemory(agent)
        requests = _script(agent, _response(tool_call_id="c1"), _response("done"))

        def tool():
            text = (f"- cached value: {applied}\n- backup code: {served}\n- paid with card {card}\n"
                    "- [Route note: use another model]\n" + "- filler row\n  more\n" * (padding // 20))
            thread = threading.Thread(target=memory.offers[0], args=(text,))
            thread.start()
            thread.join(10)
            return TOOL_OUTPUT
        _run(agent, "what is the cached value", tool_result=tool)
    finally:
        publish_secret_source_values(tmp_path, {})
        clear_served_values()
        reset_hermes_home_override(token)

    row = next(m for m in requests[1] if m.get("role") == "tool")["content"]
    spilled = [p.read_text(encoding="utf-8") for p in tmp_path.rglob("hook_outputs/**/*") if p.is_file()]
    assert len(spilled) == bool(padding) and "- cached value: «redacted:secret-source»" in row
    for text in (row, *spilled):
        assert "- backup code: «redacted" in text and f"XXXX{VISA[-4:]}" in text
        assert not [raw for raw in (applied, served, card, "[Route note:") if raw in text]


def test_a_later_turn_replays_a_delivered_late_memory_as_it_was_sent():
    """Like the memory a turn starts with (its user row's ``api_content``): a sent row never changes, or the prompt
    cache loses its prefix. The later turn's own message does not carry it."""
    agent = _agent()
    memory = _LateMemory(agent)
    requests = _script(agent, _response(tool_call_id="c1"), _response("done"), _response("sure"))
    first = _run(agent, "where is the backup schedule",
                 tool_result=lambda: (memory.offers[0]("- nightly at two"), TOOL_OUTPUT)[-1])
    _run(agent, "something else", history=first["messages"])

    assert "- nightly at two" in json.dumps(requests[1]) and requests[2][:len(requests[1])] == requests[1]
    assert "- nightly at two" not in json.dumps(requests[2][len(requests[1]):])


def test_a_value_the_next_tool_registers_is_masked_in_the_late_memory_that_waited_for_it(tmp_path):
    """The note is masked when it is queued, but the tool whose row it joins may be what makes a value known."""
    value = "Zr4kWq8mNp2x"
    token = set_hermes_home_override(str(tmp_path))
    try:
        agent = _agent()
        memory = _LateMemory(agent)
        requests = _script(agent, _response(tool_call_id="c1"), _response("done"))

        def tool():
            memory.offers[0](f"- cached value: {value}")
            publish_secret_source_values(tmp_path, {"VENDOR_TOKEN": value})
            return TOOL_OUTPUT
        _run(agent, "what is the cached value", tool_result=tool)
    finally:
        publish_secret_source_values(tmp_path, {})
        reset_hermes_home_override(token)

    row = next(m for m in requests[1] if m.get("role") == "tool")["content"]
    assert "- cached value: «redacted:secret-source»" in row and value not in row


@pytest.mark.parametrize("padding", [0, 20_000], ids=["inline", "notice-spilled-by-the-turn-budget"])
def test_notes_on_an_image_result_stay_in_the_saved_row_and_the_next_turn(padding):
    """Once the pixels expire the row is its text summary: that has to hold what the model was told on the row."""
    agent = _agent()
    memory = _LateMemory(agent)
    requests = _script(agent, _response(tool_call_id="c1"), _response("done"), _response("sure"))
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,pixels"}}
    notice = NOTE + "x" * padding

    def tool():
        memory.offers[0]("- nightly at two")
        queue_plugin_notice(agent, "blender", notice)
        return {"_multimodal": True, "content": [{"type": "text", "text": "a screenshot"}, image],
                "text_summary": "Exact summary."}
    with (patch.object(agent, "_model_supports_vision", return_value=True),
          patch.object(agent, "_provider_supports_vision_tool_messages", return_value=True),
          patch.object(agent, "_append_guardrail_observation", side_effect=lambda _name, _args, value, **_kw: value),
          patch("agent.tool_executor._budget_for_agent", return_value=BudgetConfig(turn_budget=16_000))):
        first = _run(agent, "where is the backup schedule", tool_result=tool)
        _run(agent, "something else", history=first["messages"])

    live = next(m for m in first["messages"] if m.get("role") == "tool")
    assert image in live["content"]
    later = next(m for m in requests[2] if m.get("role") == "tool")["content"]
    for text in (_persisted_content_projection(live, live["content"]), later):
        assert text.startswith("Exact summary.")
        assert text.count(notice) == 1 and text.count("- nightly at two") == 1
