"""Two named provider entries on one base URL, told apart only by a header (two lanes of one relay, often one
key): every request of a lane carries that lane's ``extra_headers`` and never the sibling's."""

from __future__ import annotations

import json

import pytest

URL = "http://127.0.0.1:9/v1"
KEY = "relay-key-AAAA1111"
LANES = ("tui-lane", "sdk-lane")
pytestmark = pytest.mark.parametrize("first", LANES)


@pytest.fixture
def lanes(tmp_path, monkeypatch, first):
    """``write(main, mode)`` a config listing *first* first, so address matching picks the sibling half the time."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    for var in ("OPENAI_API_KEY", "OPENROUTER_API_KEY", "OPENAI_BASE_URL", "CUSTOM_BASE_URL", "OPENROUTER_BASE_URL"):
        monkeypatch.delenv(var, raising=False)
    from agent import auxiliary_client as aux, model_metadata_auth
    aux.clear_runtime_main()
    monkeypatch.setattr(aux, "_client_cache", {})
    monkeypatch.setattr(model_metadata_auth, "_resolved", {})

    def write(main="tui-lane", mode="chat_completions", **extra):
        order = (first, *(lane for lane in LANES if lane != first))
        entries = {lane: {"base_url": URL, "api_key": KEY, "api_mode": mode, "default_model": "m",
                          "extra_headers": {"X-Lane": lane, "anthropic-beta": f"beta-{lane}"}} for lane in order}
        (home / "config.yaml").write_text(json.dumps(
            {"model": {"provider": main, "default": "m"}, "providers": {**entries, **extra}}), encoding="utf-8")
    write()
    yield write
    aux.clear_runtime_main()


def _runtime(lane):
    from hermes_cli.runtime_provider import resolve_runtime_provider
    return {**resolve_runtime_provider(requested=lane), "model": "m"}


def _agent(lane):
    from run_agent import AIAgent
    rt = _runtime(lane)
    return AIAgent(model="m", provider=rt["provider"], base_url=rt["base_url"], api_key=rt["api_key"],
                   api_mode=rt["api_mode"], requested_provider=rt["requested_provider"],
                   credential_pool=rt.get("credential_pool"), quiet_mode=True, skip_context_files=True, skip_memory=True)


def _lane(client):
    return dict(client.default_headers).get("X-Lane")


@pytest.mark.parametrize("lane", LANES)
def test_main_and_auxiliary_clients_send_their_own_lanes_header(lanes, lane):
    from agent import auxiliary_client as aux

    assert _agent(lane)._client_kwargs["default_headers"]["X-Lane"] == lane
    runtime = _runtime(lane)
    assert (runtime["provider"], runtime["requested_provider"]) == ("custom", lane)  # the name is only here
    assert _lane(aux.resolve_provider_client(lane, "m")[0]) == lane
    assert _lane(aux.resolve_provider_client("auto", "m", main_runtime=runtime)[0]) == lane
    rung = aux.resolve_auto_chain_entry({"provider": "auto"}, runtime)
    assert _lane(aux._resolve_fallback_entry(rung)[0]) == lane


@pytest.mark.parametrize("provider", ["auto", "custom", "main"])
def test_two_sessions_on_sibling_lanes_do_not_share_a_cached_auxiliary_client(lanes, provider):
    from agent import auxiliary_client as aux

    for lane in (*LANES, *LANES):
        rt = _runtime(lane)
        aux.set_runtime_main(rt["provider"], "m", requested_provider=lane, base_url=URL, api_key=KEY, api_mode=rt["api_mode"])
        endpoint = {"base_url": URL, "api_key": KEY} if provider == "custom" else {}
        assert _lane(aux._get_cached_client(provider, "m", main_runtime=rt, **endpoint)[0]) == lane


@pytest.mark.parametrize("lane", LANES)
def test_per_request_anthropic_beta_keeps_only_the_own_lanes_beta(lanes, lane, monkeypatch):
    pytest.importorskip("anthropic")
    import agent.preserved_thinking as preserved

    lanes(mode="anthropic_messages")
    monkeypatch.setattr(preserved, "resolve_preserve_thinking", lambda *route: (True, "latest", None))
    agent = _agent(lane)
    assert agent._anthropic_client._custom_headers["X-Lane"] == lane
    agent.model, agent.reasoning_config = "claude-opus-4-8", {"enabled": True, "effort": "high"}
    betas = agent._build_api_kwargs([{"role": "user", "content": "hi"}])["extra_headers"]["anthropic-beta"].split(",")
    assert [b for b in betas if b.startswith("beta-")] == [f"beta-{lane}"]


@pytest.mark.parametrize("lane", LANES)
def test_metadata_probe_of_the_main_endpoint_uses_the_main_lanes_entry(lanes, lane):
    from agent.model_metadata_auth import probe_headers

    lanes(main=lane)
    assert probe_headers("", URL)["X-Lane"] == lane


def test_a_name_without_an_entry_at_the_url_gets_no_siblings_headers(lanes, first):
    """An unnamed custom endpoint still matches by address."""
    from hermes_cli.config import get_custom_provider_extra_headers as headers

    lanes(far={"base_url": "http://127.0.0.1:1/v1", "api_key": "far-key-CCCC3333"})
    assert headers(URL, provider_name="far") == {}
    assert headers(URL, provider_name="custom:removed") == {}
    assert headers(URL)["X-Lane"] == headers(URL, provider_name="custom")["X-Lane"] == first
