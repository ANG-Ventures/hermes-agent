"""The direct gbrain tools give a private page only to the chats that own it (t_a20680a3).

Real provider load, real initialize() and the real tool dispatch; only the tool handlers' replies are made up.
"""
import json
import logging
from types import SimpleNamespace

import pytest

from plugins.memory import load_memory_provider
from hermes_cli.plugins import get_plugin_manager
from tools.calls import handle_function_call
from tools.registry import registry
from run_agent import AIAgent

SEARCH, THINK, FLEET = "mcp__gbrain__gbrain_search", "mcp__gbrain__gbrain_think", "gbrain_search"
KEY = {"acme/": ["111"]}
MCP_ROWS = {"result": "- **acme/x** — Private Case  [score 9.10]\n  secret text\n"
                      "- **notes/y** — Public Note  [score 8.00]\n  see acme/x\n"
                      "- **Acme/z** — Private Two  [score 7.00]"}
FLEET_ROWS = {"results": [{"slug": "acme/x", "text": "secret text"}, {"slug": "notes/y", "text": "public"},
                          {"slug": None, "text": "no slug"}]}
CITES_PRIVATE = {"result": "The case is strong.\n\n---\nSources:\n- notes/y\n- acme/x"}
CITES_PUBLIC = {"result": "Nothing private; x-acme/ and docs/acme/ are other slugs.\n\n---\nSources:\n- notes/y"}


@pytest.fixture
def tools(monkeypatch, tmp_path):
    """call(tool, session) through the real dispatch. `.reply` is what each handler returns, `.ran` what ran."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("MEM0_API_KEY", raising=False)
    manager = get_plugin_manager()
    replies = {SEARCH: MCP_ROWS, FLEET: FLEET_ROWS, THINK: CITES_PRIVATE}

    class Tools:
        reply, ran, providers = replies, [], []

        def config(self, private):
            (tmp_path / "mem0.json").write_text(private if isinstance(private, str) else json.dumps({
                "host": "http://mem0.test", "admin_api_key": "k", "user_id": "u", "capture": "off",
                "mem0_gbrain": private}), encoding="utf-8")

        def session(self, session_id, **chat):
            provider = load_memory_provider("mem0")
            assert provider is not None
            provider.initialize(session_id, **chat)
            self.providers.append(provider)
            return provider

        def call(self, tool, session_id):
            return handle_function_call(tool, {}, session_id=session_id, tool_call_id="c")

    t = Tools()

    def handler(name):
        def run(args, **kw):
            t.ran.append(name)
            return json.dumps(t.reply[name])
        return run

    for name in replies:
        registry.register(name=name, toolset="gbrain-test", handler=handler(name),
                          schema={"name": name, "description": "", "parameters": {"type": "object", "properties": {}}})
    t.config({"private_slug_prefixes": KEY})
    yield t
    for provider in t.providers:
        provider.shutdown()
    for name in replies:
        registry.deregister(name)
    manager.unload()


@pytest.mark.parametrize("chat", [{"chat_id": "222"}, {"chat_id": "222", "thread_id": "333"}, {}])
def test_other_chats_get_no_private_row_and_the_count(tools, chat):
    tools.session("s1", **chat)
    mcp = json.loads(tools.call(SEARCH, "s1"))
    assert mcp == {"result": "- **notes/y** — Public Note  [score 8.00]\n  see acme/x", "private_pages_hidden": 2}
    fleet = json.loads(tools.call(FLEET, "s1"))
    assert fleet == {"results": [{"slug": "notes/y", "text": "public"}], "private_pages_hidden": 2}


def test_a_session_without_a_provider_is_on_no_list(tools):
    """A delegated child: the process has the filter, the child has no chat of its own."""
    tools.session("s1", chat_id="111")
    for session_id in ("child", ""):
        assert "secret" not in tools.call(SEARCH, session_id)
        assert "strong" not in tools.call(THINK, session_id)


@pytest.mark.parametrize("chat", [{"chat_id": "111"}, {"chat_id": 111}, {"chat_id": "222", "thread_id": "111"}])
def test_the_listed_chat_gets_everything_unchanged(tools, chat):
    provider = tools.session("s1", **chat)
    for tool in tools.reply:
        assert tools.call(tool, "s1") == json.dumps(tools.reply[tool])
    provider.on_session_switch("s2")  # compression gives the chat a new session id
    assert tools.call(SEARCH, "s2") == json.dumps(MCP_ROWS)
    provider.shutdown()
    assert "secret" not in tools.call(SEARCH, "s2")


def test_a_session_moved_to_another_chat_loses_the_pages(tools):
    old = tools.session("s1", chat_id="111")
    assert tools.call(SEARCH, "s1") == json.dumps(MCP_ROWS)
    tools.session("s1")  # a helper agent on the same session knows no chat: that is not a move
    assert tools.call(SEARCH, "s1") == json.dumps(MCP_ROWS)
    new = tools.session("s1", chat_id="222")
    assert old._session_id == new._session_id and "secret" not in tools.call(SEARCH, "s1")


def test_think_is_refused_only_when_it_names_a_private_page(tools):
    tools.session("s1", chat_id="222")
    refused = tools.call(THINK, "s1")
    assert "strong" not in refused and "withheld" in json.loads(refused)["error"]
    tools.reply[THINK] = CITES_PUBLIC
    assert tools.call(THINK, "s1") == json.dumps(CITES_PUBLIC)


@pytest.mark.parametrize("answer", [
    "strong\nacme/x", "strong\r\n\tacme/x", "strong, see _acme/x_",
    json.dumps({"gaps": "strong\nacme/x"}),  # the shim prints a reply without an answer as JSON inside the text
])
def test_think_is_refused_wherever_the_page_name_stands(tools, answer):
    tools.session("s1", chat_id="222")
    tools.reply[THINK] = {"result": answer}
    out = tools.call(THINK, "s1")
    assert "strong" not in out and "withheld" in json.loads(out)["error"]


def test_a_session_of_another_profile_with_the_same_id_lends_no_access(tools, monkeypatch, tmp_path):
    tools.session("s1", chat_id="111")
    other = tmp_path / "other"
    other.mkdir()
    (other / "mem0.json").write_text((tmp_path / "mem0.json").read_text(encoding="utf-8"), encoding="utf-8")
    here = get_plugin_manager()
    with monkeypatch.context() as m:
        m.setenv("HERMES_HOME", str(other))
        tools.session("s1")
        try:
            assert get_plugin_manager() is not here
            assert "secret" not in tools.call(SEARCH, "s1")
        finally:
            get_plugin_manager().unload()
    assert tools.call(SEARCH, "s1") == json.dumps(MCP_ROWS)


@pytest.mark.parametrize("reply", [
    {"result": "- **notes/y** — Public Note\n[0.91] acme/x -- secret text"},
    {"results": [{"slug": "acme/x"}], "structuredContent": {"rows": ["secret"]}},
    {"result": "[0.91] acme/x -- secret text"},                       # the rail's cold CLI format
    {"result": MCP_ROWS["result"], "structuredContent": {"rows": ["secret"]}},
    {"result": {"rows": ["secret"]}},
    ["secret"],
    {"error": "bad page acme/x: secret"},
])
def test_a_result_that_cannot_be_filtered_is_withheld(tools, reply):
    tools.session("s1", chat_id="222")
    tools.reply[SEARCH] = reply
    out = tools.call(SEARCH, "s1")
    assert "secret" not in out and json.loads(out)["error"]


@pytest.mark.parametrize("reply", [{"result": "(no results)"}, {"error": "gbrain rail timed out after 45s"}])
def test_empty_and_failed_searches_pass_through(tools, reply):
    tools.session("s1", chat_id="222")
    tools.reply[SEARCH] = reply
    assert tools.call(SEARCH, "s1") == json.dumps(reply)


@pytest.mark.parametrize("config", [{"private_slug_prefixes": None}, {"private_slug_prefixes": ["acme/"]},
                                    {"private_slug_prefixes": {"acme/": "111"}}, "{not json"])
def test_a_malformed_setting_refuses_every_chat_before_the_call(tools, caplog, config):
    tools.config(config)
    tools.session("s1", chat_id="111")
    caplog.clear()
    for tool in tools.reply:
        assert "refused" in json.loads(tools.call(tool, "s1"))["error"]
    assert tools.ran == []
    assert len([r for r in caplog.records if r.levelno >= logging.ERROR and "refused" in r.getMessage()]) == 3


@pytest.mark.parametrize("config", [{}, {"private_slug_prefixes": {}}])
def test_no_setting_changes_nothing(tools, config):
    tools.config(config)
    tools.session("s1", chat_id="222")
    for tool in tools.reply:
        assert tools.call(tool, "s1") == json.dumps(tools.reply[tool])


def test_another_plugins_note_does_not_bypass_the_filter(tools):
    """transform_tool_result keeps the first string: a hook-based filter registered second would be skipped."""
    from hermes_cli.plugins import PluginContext, PluginManifest

    manager = get_plugin_manager()
    PluginContext(PluginManifest(name="note", key="note"), manager).register_hook(
        "transform_tool_result", lambda result=None, **_: json.dumps(dict(json.loads(result), note="hi")))
    tools.session("s1", chat_id="222")
    out = json.loads(tools.call(FLEET, "s1"))
    assert out["note"] == "hi" and [r["slug"] for r in out["results"]] == ["notes/y"]


def test_repeated_loads_keep_one_filter(tools):
    for i in range(3):
        tools.session(f"s{i}", chat_id="222")
    assert len(get_plugin_manager()._middleware["tool_execution"]) == 1


def test_a_forced_plugin_reload_loses_the_filter_for_no_later_turn(tools):
    provider = tools.session("s1", chat_id="222")
    get_plugin_manager().discover_and_load(force=True)
    for turn in (2, 3):
        provider.on_turn_start(turn, "hello", session_id="s1")
        assert "secret" not in tools.call(SEARCH, "s1")
        assert len(get_plugin_manager()._middleware["tool_execution"]) == 1


@pytest.mark.parametrize("path", ["sequential", "concurrent"])
@pytest.mark.parametrize("chat, listed", [("222", False), ("111", True)])
def test_the_agent_loop_hands_the_model_the_filtered_result(tools, path, chat, listed):
    agent = AIAgent(api_key="k", base_url="https://example.invalid/v1", model="fixture/model", quiet_mode=True,
                    enabled_toolsets=["gbrain-test"], skip_context_files=True, skip_memory=True)
    tools.session(agent.session_id, chat_id=chat)
    try:
        call = SimpleNamespace(id="c1", type="function", function=SimpleNamespace(name=SEARCH, arguments="{}"))
        messages = []
        getattr(agent, f"_execute_tool_calls_{path}")(SimpleNamespace(content="", tool_calls=[call]), messages, "task")
        assert tools.ran == [SEARCH] and "Public Note" in str(messages)
        assert ("secret" in str(messages)) is listed
    finally:
        agent.close()
