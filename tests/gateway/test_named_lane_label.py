"""A ``providers:`` lane with a base_url keeps its configured name in the footer and in ``sessions.billing_provider``.

Such an entry dispatches as runtime provider ``custom``; the name is only in ``requested_provider``. The config is
the shape measured on a client's Mac on 2027-01-01, where the footer said ``custom/claude-fable-5-2``. Whole turns:
config.yaml -> real gateway -> real agent -> a loopback Messages endpoint -> the message sent and the stored row.
"""
from types import SimpleNamespace

import pytest
import yaml

from gateway import run as gateway_run
from tests.fakes.providers.anthropic_messages import AnthropicMessagesServer
from tests.fork_canaries._gateway_turn_rig import GatewayBoot
from tests.fixtures.storage_read import session_row

LANE, MODEL = "claude-alr", "claude-fable-5-2"


def _config(home, url, lanes=(LANE,)):
    (home / "config.yaml").write_text(yaml.safe_dump({
        "model": {"default": MODEL, "provider": LANE, "aliases": {"fable": f"{LANE}/{MODEL}"}},
        "providers": {lane: {"base_url": url, "api_mode": "anthropic", "key_env": "RELAY_KEY",
                             "extra_headers": {"x-tenant": "t"}} for lane in lanes},
        "display": {"runtime_footer": {"enabled": True, "fields": ["provider_model"]}},
        "auxiliary": {"title_generation": {"enabled": False}},
    }), encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.parametrize("lanes", [(LANE,), ("claude-elr", LANE)], ids=["one lane", "two lanes on one relay"])
async def test_a_gateway_turn_on_a_named_lane_shows_and_records_its_name(monkeypatch, tmp_path, lanes):
    monkeypatch.setenv("RELAY_KEY", "k-relay-1234")
    resolve = gateway_run._resolve_runtime_agent_kwargs
    with AnthropicMessagesServer() as relay:
        _config(tmp_path, relay.base_url, lanes)
        boot = GatewayBoot(monkeypatch, tmp_path)
        del boot.runner._run_agent  # the real agent, not the rig's stand-in
        monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", resolve)
        await boot.deliver("hi", message_id="1", timeout=60)
        store = boot.runner.persistence
        assert store.usage.flush_usage()
        entry = next(iter(boot.runner.session_store._entries.values()))
        row = session_row(store, entry.session_id)
        agent = boot.runner._cached_agent_for(entry.session_key)
    assert boot.replies[-1].rpartition("\n\n")[2] == f"{LANE}/{MODEL}", boot.replies
    assert (row["billing_provider"], row["billing_base_url"]) == (LANE, agent.base_url)
    assert agent.provider == "custom"  # the dispatch is what it was: only the label and the record changed


def test_the_desktop_footer_names_the_lane(monkeypatch, tmp_path):
    from tui_gateway import server

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    _config(tmp_path, "http://127.0.0.1:18818")
    agent = SimpleNamespace(model=MODEL, provider="custom", requested_provider=LANE, base_url="http://127.0.0.1:18818",
                            context_compressor=None, reasoning_config=None)
    monkeypatch.setattr(server, "_load_cfg", lambda: yaml.safe_load((tmp_path / "config.yaml").read_text()))
    assert server._turn_runtime_footer(agent, None) == f"{LANE}/{MODEL}"


OLD, NEW = "http://127.0.0.1:18818", "http://127.0.0.1:18999"
ENTRY = {"api_mode": "anthropic", "api_key": "k-relay-1234"}


@pytest.mark.parametrize("providers", [
    {LANE: {**ENTRY, "base_url": OLD}},
    {LANE: {**ENTRY, "base_url": NEW}},
    {"renamed": {**ENTRY, "base_url": OLD}},
    {LANE: {**ENTRY, "base_url": NEW}, "renamed": {**ENTRY, "base_url": OLD}},
    {},
], ids=["unchanged", "moved", "renamed", "name reused elsewhere", "removed"])
def test_a_recorded_name_resumes_on_the_route_custom_resumed_on(monkeypatch, tmp_path, providers):
    """The CLI and the TUI read the route of a billing-only row from ``billing_provider``."""
    from tui_gateway.server import _stored_session_runtime_overrides
    from hermes_cli.cli_model_switch_mixin import stored_session_route

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text(yaml.safe_dump({
        "model": {"default": "other-model", "provider": "openrouter"}, "providers": providers}), encoding="utf-8")

    def routes(recorded):
        row = {"model": MODEL, "model_config": None, "billing_provider": recorded, "billing_base_url": OLD}
        cli = stored_session_route(row, current_model="other-model", current_provider="openrouter")
        tui = _stored_session_runtime_overrides(row)["model_override"]
        return [(model, (provider or "").removeprefix("custom:"), url)
                for model, provider, url in (cli[:3], (tui["model"], tui["provider"], tui["base_url"]))]

    assert routes(LANE) == routes("custom")


def test_a_registered_providers_recorded_name_is_its_route(monkeypatch, tmp_path):
    """A name no ``providers:`` entry has is a registered provider's, wherever its row was billed."""
    from hermes_cli.runtime_provider_custom import resumable_billing_provider

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text("{}\n", encoding="utf-8")
    for name in ("openrouter", "anthropic", "openai", "moa", "copilot", "gemini"):
        assert resumable_billing_provider(name, OLD) == name
    monkeypatch.setattr("hermes_cli.provider_seam.refresh", lambda *_a: "no seat 7")
    assert resumable_billing_provider("claude-alx-7", OLD) == "claude-alx-7"
