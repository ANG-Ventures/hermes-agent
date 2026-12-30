"""The relay's seat binding goes back as a hint (t_eaf51086): per conversation and lane, to our pool relays only."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import agent.chat_completion_helpers as cch
import agent.fork_ext.relay_headers as rh
from agent.fork_ext import seat_hint

HINT = "x-hermes-seat-hint"
_URLS = {
    "claude-apr": "http://127.0.0.1:18810/anthropic",
    "claude-alr": "http://127.0.0.1:18818/anthropic",
    "claude-btpr": "http://127.0.0.1:18811/v1",
    "claude-dtlr": "http://127.0.0.1:18816/v1",
}


@pytest.fixture(autouse=True)
def relays(monkeypatch):
    monkeypatch.setattr(rh, "_provider_base_url", _URLS.get)
    rh.reset_affinity_relay_origins()
    seat_hint._bindings.clear()
    yield
    rh.reset_affinity_relay_origins()
    seat_hint._bindings.clear()


@pytest.fixture
def config(monkeypatch):
    import hermes_cli.config as cfg

    section: dict = {}
    monkeypatch.setattr(cfg, "load_config_readonly", lambda *a, **k: {"prompt_caching": section})
    return section


def _agent(provider="claude-alr", sid="chat", url=None, **extra):
    url = url or _URLS.get(provider, "https://api.example.com/v1")
    mode = "anthropic_messages" if url.endswith("/anthropic") else "chat_completions"
    return SimpleNamespace(provider=provider, base_url=url, _anthropic_base_url=url, api_mode=mode, session_id=sid,
                           model="m", platform="discord", **extra)


def _serve(agent, binding):
    """One served response as the recorder sees it: the relay's headers through the real snapshot."""
    headers = cch._snapshot_pool_headers(SimpleNamespace(headers={"x-pool-binding": binding} if binding else {}))
    seat_hint.note_seat_binding(agent, agent.provider, headers)


def _sent(agent):
    return (seat_hint.merge_seat_hint(agent, {}).get("extra_headers") or {}).get(HINT)


@pytest.mark.parametrize("lane", _URLS)
def test_the_last_binding_goes_back_on_the_next_request(lane):
    agent = _agent(lane)
    assert _sent(agent) is None
    _serve(agent, "fable=sub-vps-3")
    _serve(agent, "fable=sub-vps-9")
    _serve(agent, None)                       # an answer that names no seat keeps the last one
    assert _sent(agent) == "fable=sub-vps-9"
    assert _sent(_agent(lane)) == "fable=sub-vps-9"   # the gateway rebuilt the chat's agent
    assert _sent(_agent(lane, sid="other-chat")) is None


def test_the_openai_wire_call_site_sends_it():
    agent = _agent("claude-dtlr")
    _serve(agent, "tui=sub-vps-2")
    assert cch._merge_pool_affinity_headers(agent, {})["extra_headers"][HINT] == "tui=sub-vps-2"


def test_another_lane_does_not_get_it():
    _serve(_agent("claude-alr"), "=sub-vps-3")
    assert _sent(_agent("claude-apr")) is None


@pytest.mark.parametrize("provider,url", [
    ("claude-alr", "https://api.example.com/anthropic"),    # the lane's name, another endpoint
    ("anthropic", "https://api.anthropic.com/anthropic"),
    ("openrouter", "https://openrouter.ai/api/v1"),
    ("claude-alx-3", _URLS["claude-alr"]),                  # a pin names its own seat
])
def test_only_our_pool_relay_is_told_and_heard(provider, url):
    agent = _agent(provider, url=url)
    seat_hint._store("chat", provider, "=sub-vps-3")
    assert _sent(agent) is None
    seat_hint._bindings.clear()
    _serve(agent, "=sub-vps-3")
    assert not seat_hint._bindings


@pytest.mark.parametrize("value", ["=a,=b", "=sub vps", "sub-vps-3", "=x\r\ny: z", "=" + "a" * 65])
def test_a_malformed_binding_is_not_kept(value):
    agent = _agent()
    _serve(agent, value)
    assert _sent(agent) is None


@pytest.mark.parametrize("off", [False, "off"])
def test_the_config_switch_stops_it(config, off):
    agent = _agent()
    _serve(agent, "=sub-vps-3")
    assert _sent(agent) == "=sub-vps-3"
    config["relay_seat_hint"] = off
    assert _sent(agent) is None


def test_a_compaction_keeps_the_seat_and_a_new_chat_does_not():
    agent = _agent(sid="before")
    _serve(agent, "=sub-vps-3")
    agent.session_id, agent._compaction_parent = "after", ("after", "before")
    assert _sent(agent) == "=sub-vps-3"
    _serve(agent, "fable=sub-vps-9")          # the first answer after it must not hide the old id's other seats
    assert _sent(agent) == "=sub-vps-3, fable=sub-vps-9"
    agent.session_id = "new-chat"
    assert _sent(agent) is None


def test_a_fork_child_starts_with_the_parents_seat_then_keeps_its_own():
    parent, child = _agent(sid="parent"), _agent(sid="child")
    _serve(parent, "=sub-vps-3")
    seat_hint.inherit_seat_binding(child, parent)
    assert _sent(child) == "=sub-vps-3"
    _serve(child, "=sub-vps-8")
    assert (_sent(child), _sent(parent)) == ("=sub-vps-8", "=sub-vps-3")


def test_a_side_fork_on_another_model_keeps_the_main_seat():
    """A background review shares the chat's session id; the relay picks the entry whose suffix is the request's."""
    main, review = _agent(), _agent()
    _serve(main, "fable=sub-vps-3")
    _serve(review, "=sub-vps-8")
    assert _sent(main) == "fable=sub-vps-3, =sub-vps-8"
    _serve(main, "fable=sub-vps-4")
    assert sorted(_sent(main).split(", ")) == ["=sub-vps-8", "fable=sub-vps-4"]


def test_a_keep_alive_names_the_seat_that_served_the_replayed_request():
    from agent.prompt_cache_lifecycle.warmer import PromptCacheWarmer

    agent, sent = _agent(log_prefix=""), []
    _serve(agent, "=sub-vps-9")
    client = SimpleNamespace(messages=SimpleNamespace(create=lambda **kw: sent.append(kw) or SimpleNamespace(content=[], usage=None)))
    replayed = {"model": "m", "messages": [], "extra_headers": {HINT: "=sub-vps-3"}}
    run = SimpleNamespace(api_kwargs=replayed, api_mode="anthropic_messages", model="m",
                          billing={"provider": "claude-alr", "api_mode": "anthropic_messages"})
    PromptCacheWarmer(agent)._send_with(run, client)
    assert sent[0]["extra_headers"][HINT] == "=sub-vps-9"
    assert replayed["extra_headers"][HINT] == "=sub-vps-3"


def test_the_map_is_bounded(monkeypatch):
    monkeypatch.setattr(seat_hint, "_MAX_CONVERSATIONS", 2)
    for sid in ("a", "b", "c"):
        _serve(_agent(sid=sid), "=sub-vps-3")
    assert [sid for sid, _lane in seat_hint._bindings] == ["b", "c"]
