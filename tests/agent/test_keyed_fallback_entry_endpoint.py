"""A fallback entry's own key only goes to an endpoint chosen for that key, on every path (t_20d3f1c5).

Config, auth store, resolution, client construction and the SDKs are real. The recorder sits at httpx's
transport, so each assertion is on the URL and key a request would have left with. Key values are made up.
"""

import asyncio
import hashlib
import json

import httpx
import pytest
import yaml

from agent import auxiliary_client as aux
from agent.auxiliary_chain_entry import NO_ENDPOINT_KEY
from hermes_constants import get_hermes_home

PRIMARY_URL = "https://primary.example/v1"
MOONSHOT_KEY, KIMI_CODE_KEY = "sk-made-up-moonshot-0001", "sk-kimi-made-up-code-0001"
MOONSHOT, MOONSHOT_CN = "https://api.moonshot.ai/v1", "https://api.moonshot.cn/v1"
KIMI_CODE = "https://api.kimi.com/coding"
ZAI_STORED_URL, ZAI_BACKUP_URL = "https://open.bigmodel.cn/api/paas/v4", "https://api.z.ai/api/coding/paas/v4"
MAIN_RELAY = "https://main-relay.example"
POOL_PROXY = "https://pool-proxy.example/v1"
ANTHROPIC_PROXY = "https://pool-proxy.example/anthropic"
STORED, BACKUP = "made-up-stored-key-0001", "made-up-backup-key-0001"
REVOKED = "made-up-revoked-key-0001"  # refused everywhere


def _answer(request, body):
    """A successful reply in the request's own wire format."""
    model, text = body.get("model", "m"), "ok"
    if request.url.path.endswith("/messages"):
        message = {"id": "m", "type": "message", "role": "assistant", "model": model, "stop_reason": "end_turn",
                   "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}}
        if not body.get("stream"):
            return httpx.Response(200, json={**message, "content": [{"type": "text", "text": text}]}, request=request)
        events = [{"type": "message_start", "message": {**message, "content": [], "stop_reason": None}},
                  {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
                  {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}},
                  {"type": "content_block_stop", "index": 0},
                  {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                   "usage": {"output_tokens": 1}},
                  {"type": "message_stop"}]
        sse = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)
        return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"}, request=request)
    if not body.get("stream"):
        return httpx.Response(200, request=request, json={
            "id": "c", "object": "chat.completion", "created": 1, "model": model,
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": text}}]})
    chunks = [{"id": "c", "object": "chat.completion.chunk", "created": 1, "model": model,
               "choices": [{"index": 0, "delta": d, "finish_reason": f}]}
              for d, f in (({"role": "assistant", "content": text}, None), ({}, "stop"))]
    sse = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
    return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"}, request=request)


@pytest.fixture
def wire(monkeypatch):
    """Every request that left, as ``(url, key, is_probe)``. The primary answers 503; each Z.AI key works on
    one endpoint only. No request may carry the text that stands in for a skipped block's key."""
    sent, stand_ins = [], []

    def respond(request):
        body = json.loads(request.content or b"{}") if request.method == "POST" else {}
        key = request.headers.get("x-api-key") or request.headers.get("authorization", "").removeprefix("Bearer ")
        url = str(request.url)
        if any(NO_ENDPOINT_KEY in value for value in request.headers.values()):
            stand_ins.append(url)
        probe = body.get("messages") == [{"role": "user", "content": "ping"}]
        if "messages" not in body:
            return httpx.Response(404, json={}, request=request)
        sent.append((url, key, probe))
        if url.startswith(PRIMARY_URL) or (url.startswith(MAIN_RELAY) and key != BACKUP):
            return httpx.Response(503, json={"error": {"message": "down"}}, request=request)
        if key == REVOKED:
            return httpx.Response(401, json={"error": {"message": "revoked"}}, request=request)
        own = {STORED: ZAI_STORED_URL, BACKUP: ZAI_BACKUP_URL}.get(key)
        if ("z.ai" in url or "bigmodel" in url) and own and not url.startswith(own):
            return httpx.Response(401, json={"error": {"message": "no"}}, request=request)
        return _answer(request, body)

    async def respond_async(_self, request):
        await request.aread()
        return respond(request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda _self, request: (request.read(), respond(request))[1])
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond_async)
    for var in ("KIMI_BASE_URL", "KIMI_API_KEY", "KIMI_CODING_API_KEY", "KIMI_CN_API_KEY", "GLM_BASE_URL",
                "GLM_API_KEY", "ZAI_API_KEY", "Z_AI_API_KEY", "OPENROUTER_API_KEY", "ANTHROPIC_API_KEY",
                "ANTHROPIC_TOKEN", "DEEPSEEK_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    aux._client_cache.clear()
    PAIR.clear()
    CONFIG_OVERRIDE.clear()
    yield sent
    aux._client_cache.clear()
    assert stand_ins == []


CONFIG_OVERRIDE: dict = {}  # a case's own ``model`` section


def _configure(**sections):
    base = {"model": {"provider": "custom", "default": "chat-model", "base_url": PRIMARY_URL, "api_key": "KEY-MAIN"}}
    (get_hermes_home() / "config.yaml").write_text(
        yaml.safe_dump({**base, **sections, **CONFIG_OVERRIDE}), encoding="utf-8")


def _pool(provider, url):
    return {"credential_pool": {provider: [{
        "id": "row1", "label": "row", "auth_type": "api_key", "priority": 0, "source": "manual",
        "access_token": STORED, "base_url": url}]}}


def _zai_state():
    return {"providers": {"zai": {"detected_endpoint": {
        "base_url": ZAI_STORED_URL, "endpoint_id": "cn", "key_hash": hashlib.sha256(STORED.encode()).hexdigest()[:16],
        "probe_order": "coding-first"}}}}


# id: (entry, env, auth.json, where the entry's key may go; None: skipped, no endpoint is known for the key)
CASES = {
    "kimi-code-backup": ({"provider": "kimi-coding", "model": "k3", "api_key": KIMI_CODE_KEY},
                         {"KIMI_API_KEY": MOONSHOT_KEY}, {}, KIMI_CODE),
    "moonshot-backup": ({"provider": "kimi-coding", "model": "k3", "api_key": MOONSHOT_KEY},
                        {"KIMI_API_KEY": KIMI_CODE_KEY}, {}, MOONSHOT),
    "moonshot-cn-backup": ({"provider": "kimi-coding-cn", "model": "k3", "api_key": MOONSHOT_KEY},
                           {"KIMI_CN_API_KEY": KIMI_CODE_KEY}, {}, MOONSHOT_CN),
    "zai": ({"provider": "zai", "model": "glm-5", "api_key": BACKUP}, {"GLM_API_KEY": STORED}, _zai_state(),
            None),
    "openrouter-pool-proxy": ({"provider": "openrouter", "model": "some/model", "api_key": BACKUP}, {},
                              _pool("openrouter", POOL_PROXY), "https://openrouter.ai/api/v1"),
    "anthropic-pool-proxy": ({"provider": "anthropic", "model": "claude-sonnet-4-6", "api_key": BACKUP}, {},
                             _pool("anthropic", ANTHROPIC_PROXY), "https://api.anthropic.com"),
    # The main model's relay belongs to the main model's key (last element: the ``model`` section).
    "anthropic-main-relay": ({"provider": "anthropic", "model": "claude-sonnet-4-6", "api_key": BACKUP},
                             {"ANTHROPIC_API_KEY": STORED}, {}, "https://api.anthropic.com",
                             {"provider": "anthropic", "default": "claude-opus-4-6", "base_url": MAIN_RELAY + "/anthropic",
                              "api_key": "KEY-MAIN"}),
    "openrouter-main-relay": ({"provider": "openrouter", "model": "some/model", "api_key": BACKUP},
                              {"OPENROUTER_API_KEY": STORED}, {}, "https://openrouter.ai/api/v1",
                              {"provider": "openrouter", "default": "main/model", "base_url": MAIN_RELAY + "/v1",
                               "api_key": "KEY-MAIN"}),
    # Control: a provider with one fixed endpoint.
    "deepseek": ({"provider": "deepseek", "model": "deepseek-chat", "api_key": BACKUP}, {"DEEPSEEK_API_KEY": STORED},
                 {}, "https://api.deepseek.com"),
}
TASK = "title_generation"
MESSAGES = [{"role": "user", "content": "name this chat"}]


def _agent(**kwargs):
    from run_agent import AIAgent
    return AIAgent(max_iterations=2, enabled_toolsets=[], quiet_mode=True, skip_context_files=True, skip_memory=True,
                   save_trajectories=False, platform="cli", **kwargs)


def _error_ladder(entry):
    _configure(auxiliary={TASK: {"provider": "custom", "model": "aux-model", "base_url": PRIMARY_URL,
                                 "api_key": "KEY-AUX", "fallback_chain": [entry]}})
    aux.call_llm(task=TASK, messages=MESSAGES)


def _error_ladder_async(entry):
    _configure(auxiliary={TASK: {"provider": "custom", "model": "aux-model", "base_url": PRIMARY_URL,
                                 "api_key": "KEY-AUX", "fallback_chain": [entry]}})
    asyncio.run(aux.async_call_llm(task=TASK, messages=MESSAGES))


def _primary_without_a_client(entry):
    _configure(auxiliary={TASK: {"provider": "minimax", "model": "aux-model", "fallback_chain": [entry]}})
    aux.call_llm(task=TASK, messages=MESSAGES)


def _top_level_chain_aux(entry):
    _configure(auxiliary={TASK: {"provider": "auto"}}, fallback_providers=[entry])
    aux.call_llm(task=TASK, messages=MESSAGES)


def _goal_judge_rung(entry):
    from agent.auxiliary_attempt import single_attempt
    from hermes_cli.goal_judge_chain import chain_config
    _configure(auxiliary={"goal_judge": {"provider": "custom", "model": "judge", "base_url": PRIMARY_URL,
                                         "api_key": "KEY-AUX", "fallback_chain": [entry]}})
    for rung in chain_config(30)[0][1:]:  # what the judge's child process does with a rung
        with single_attempt("goal_judge", rung):
            aux.call_llm(task="goal_judge", messages=MESSAGES)


def _summary_hop(entry):
    from plugins.context_engine.lcm import escalation
    escalation._SUMMARY_REFUSALS.clear()
    _configure(auxiliary={"compression": {"provider": "custom", "model": "aux-model", "base_url": PRIMARY_URL,
                                          "api_key": "KEY-AUX", "fallback_chain": [entry]}})
    from agent.conversation_compression import resolve_compression_fallback_route
    route = resolve_compression_fallback_route()
    if route is not None:
        from agent.auxiliary_task_config import authoritative_auxiliary_task
        aux.call_llm(task=authoritative_auxiliary_task("compression"), messages=MESSAGES,
                     **{k: route[k] for k in ("provider", "model", "base_url", "api_key")})


def _main_turn_failover(entry):
    _configure(fallback_providers=[entry])
    agent = _agent(provider="custom", model="chat-model", base_url=PRIMARY_URL, api_key="KEY-MAIN",
                   fallback_model=[entry])
    if agent._try_activate_fallback():
        agent.run_conversation("hello", conversation_history=[], task_id="t")


def _agent_init_walk(entry):
    _configure(fallback_providers=[entry])
    agent = _agent(provider="minimax", model="primary-model", fallback_model=[entry])
    agent.run_conversation("hello", conversation_history=[], task_id="t")


def _resolution_time_walk(entry):
    """The gateway's pre-agent walk, then a turn; CLI, TUI, cron and ``hermes fallback check`` share its kwargs."""
    import gateway.run
    _configure(model={"provider": "minimax", "default": "primary-model"}, fallback_providers=[entry])
    with pytest.MonkeyPatch.context() as patch:  # bound at import, so to another test's home
        patch.setattr(gateway.run, "_hermes_home", get_hermes_home())
        kwargs = gateway.run._resolve_runtime_agent_kwargs()
    assert kwargs.get("_fallback_notice"), kwargs
    PAIR.update(url=kwargs["base_url"], key=kwargs["api_key"])
    agent = _agent(**{k: kwargs[k] for k in ("provider", "requested_provider", "model", "base_url", "api_key",
                                             "api_mode", "credential_pool")})
    agent.run_conversation("hello", conversation_history=[], task_id="t")


PAIR: dict = {}  # what the resolution-time walk resolved, before any turn


# ``auxiliary.<task>`` with its own key and no URL: not a fallback entry, but the same pairing.
def _task_primary(entry):
    _configure(auxiliary={TASK: entry})
    aux.call_llm(task=TASK, messages=MESSAGES)


def _task_primary_async(entry):
    _configure(auxiliary={TASK: entry})
    asyncio.run(aux.async_call_llm(task=TASK, messages=MESSAGES))


def _task_vision(entry):
    _configure(auxiliary={"vision": entry})
    aux.call_llm(task="vision", messages=MESSAGES)


def _task_background_review(entry):
    from types import SimpleNamespace
    from agent.background_review import _resolve_review_runtime
    _configure(auxiliary={"background_review": entry})
    agent = SimpleNamespace(provider="custom", model="chat-model", _current_main_runtime=dict)
    runtime = _resolve_review_runtime(agent)
    PAIR.update(url=runtime["base_url"], key=runtime["api_key"])


def _task_curator(entry):
    from agent.curator import _resolve_review_provider
    _configure(auxiliary={"curator": entry})
    runtime = _resolve_review_provider()[0]
    PAIR.update(url=runtime.get("base_url"), key=runtime.get("api_key"))  # neither when the block was skipped


TASK_PATHS = [_task_primary, _task_primary_async, _task_vision, _task_background_review, _task_curator]
PATHS = [_error_ladder, _error_ladder_async, _primary_without_a_client, _top_level_chain_aux, _goal_judge_rung,
         _summary_hop, _main_turn_failover, _agent_init_walk, _resolution_time_walk]


# How a path ends when its only entry is skipped: the primary's own failure. A path not listed returns normally.
PRIMARY_DOWN = "InternalServerError: Error code: 503"
NO_PRIMARY_KEY = "Provider 'minimax' is set in config.yaml but no API key was found"
ENDS_WHEN_SKIPPED = {
    _error_ladder: PRIMARY_DOWN, _error_ladder_async: PRIMARY_DOWN, _top_level_chain_aux: PRIMARY_DOWN,
    _primary_without_a_client: f"AuxiliaryClientUnavailable: {NO_PRIMARY_KEY}",
    _task_primary: f"AuxiliaryClientUnavailable: auxiliary.{TASK} has its own key",
    _task_primary_async: f"AuxiliaryClientUnavailable: auxiliary.{TASK} has its own key",
    _agent_init_walk: f"ProviderNotConfiguredError: {NO_PRIMARY_KEY}",
    _resolution_time_walk: "RuntimeError: No usable credentials found for provider 'minimax'",
}


# Rows still wrong. Strict: a fix has to delete its line here.
STORED_KEY_ON_FIRST_TURN = "t_d48779d2: the first turn swaps the stored key in for the entry's"
VISION_KEY = "t_20d3f1c5 handback: the vision resolver drops a task key that has no base_url and sends the stored key"
KNOWN_WRONG = {
    (_agent_init_walk, "anthropic-main-relay"): STORED_KEY_ON_FIRST_TURN,
    **{(_task_vision, case): VISION_KEY for case in CASES},
}


def _row(path, case):
    wrong = KNOWN_WRONG.get((path, case))
    return pytest.param(path, case, id=f"{path.__name__.strip('_')}-{case}",
                        marks=[pytest.mark.xfail(strict=True, raises=AssertionError, reason=wrong)] if wrong else [])


# An OpenRouter main model ignores ``model.base_url`` in the auxiliary router, so its primary answers: no failover.
ROWS = [_row(path, case) for case in CASES for path in PATHS + TASK_PATHS
        if (path, case) != (_top_level_chain_aux, "openrouter-main-relay")]


@pytest.mark.parametrize("path, case", ROWS)
def test_an_entrys_key_only_reaches_its_own_endpoint(wire, monkeypatch, caplog, path, case):
    entry, env, auth, own, *model = CASES[case]
    if model:  # the resolution-time walk starts when the primary has no credential
        CONFIG_OVERRIDE["model"] = {k: v for k, v in model[0].items()
                                    if k != "api_key" or path is not _resolution_time_walk}
        if path is _resolution_time_walk:
            env = {}
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    (get_hermes_home() / "auth.json").write_text(json.dumps({"version": 1, **auth}), encoding="utf-8")
    skipped_end = ENDS_WHEN_SKIPPED.get(path, "") if own is None else ""
    error = ""
    try:
        path(dict(entry))
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        refused = getattr(exc, "status_code", None) in (401, 503)  # the recorder's answer: judged on the requests
        if not refused and not (skipped_end and error.startswith(skipped_end)):
            raise
    key = entry["api_key"]
    requests = [url for url, sent_key, probe in wire if sent_key == key and not probe]
    if PAIR and PAIR["key"] == key:  # judged on the resolved pair: the first turn may swap the key (see below)
        requests = [PAIR["url"] + "/"]
    if own is None:
        assert requests == []
        assert any("(zai/glm-5) skipped" in r.getMessage() and "add base_url" in r.getMessage()
                   for r in caplog.records if r.levelname == "WARNING"), (error, wire)
        assert error.startswith(skipped_end) and bool(error) == bool(skipped_end), error
        return
    assert requests, (error, wire)
    assert [url for url in requests if not url.startswith(own + "/")] == []
    assert not error


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=STORED_KEY_ON_FIRST_TURN)
def test_a_pre_agent_fallback_keeps_the_entrys_key_on_its_first_turn(wire, monkeypatch):
    """Separate fault: the ``.env`` refresh swaps the stored key in before the first request."""
    monkeypatch.setenv("DEEPSEEK_API_KEY", STORED)
    _resolution_time_walk({"provider": "deepseek", "model": "deepseek-chat", "api_key": BACKUP})
    assert {key for _url, key, _probe in wire} == {BACKUP}


@pytest.mark.parametrize("entry_key, base_url, env_url, expected", [
    (BACKUP, "", "", None),  # the saved endpoint was detected for another key
    (STORED, "", "", ZAI_STORED_URL),
    (BACKUP, "", ZAI_BACKUP_URL, ZAI_BACKUP_URL),
    (BACKUP, ZAI_BACKUP_URL, "", ZAI_BACKUP_URL),
], ids=["unknown-key", "saved-for-this-key", "GLM_BASE_URL", "own-base_url"])
def test_a_keyed_zai_entry_is_skipped_only_without_a_known_endpoint(
        wire, monkeypatch, caplog, entry_key, base_url, env_url, expected):
    from agent.auxiliary_chain_entry import pair_entry_key
    (get_hermes_home() / "auth.json").write_text(json.dumps({"version": 1, **_zai_state()}), encoding="utf-8")
    if env_url:
        monkeypatch.setenv("GLM_BASE_URL", env_url)
    paired = pair_entry_key({"provider": "zai", "model": "glm-5", "api_key": entry_key, "base_url": base_url}, "entry 2")
    assert (paired and paired["base_url"]) == expected
    assert wire == []  # never probes with the entry's key
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == (expected is None)
    if expected is None:
        assert "entry 2 (zai/glm-5) skipped" in warnings[0] and "add base_url" in warnings[0]
        assert entry_key not in warnings[0]


def test_a_keyed_judge_rung_is_still_sent_as_its_own_provider(wire, monkeypatch):
    """Its endpoint is filled in, which must not turn it into an anonymous ``custom`` endpoint: OpenRouter
    then loses its cache and attribution headers."""
    sent, recorder = [], httpx.HTTPTransport.handle_request
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request",
                        lambda self, request: (sent.append(request), recorder(self, request))[1])
    _goal_judge_rung({"provider": "openrouter", "model": "some/model", "api_key": BACKUP})
    assert [(str(r.url), r.headers.get("x-openrouter-cache")) for r in sent] == [
        ("https://openrouter.ai/api/v1/chat/completions", "true")]


def _call(wants_async, **kwargs):
    if wants_async:
        return asyncio.run(aux.async_call_llm(task=TASK, messages=MESSAGES, **kwargs))
    return aux.call_llm(task=TASK, messages=MESSAGES, **kwargs)


both_wires = pytest.mark.parametrize("wants_async", [False, True], ids=["sync", "async"])
OPENROUTER_BLOCK = {"provider": "openrouter", "model": "some/model"}
ANTHROPIC_BLOCK = {"provider": "anthropic", "model": "claude-sonnet-4-6"}
ZAI_BLOCK = {"provider": "zai", "model": "glm-5"}
RELAY_KEY = "made-up-relay-key-0001"


def _main_relay(provider, model, path):
    return {"provider": provider, "model": model, "base_url": MAIN_RELAY + path, "api_key": BACKUP}


# id: (block, env, auth.json, other config sections, call arguments, (URL, key) of the one request).
# No block here has its own key, so the pairing must not run: each row is what the router did before it existed.
NOT_THE_BLOCKS_KEY = {
    "anthropic-main-relay": ({"provider": "auto"}, {"ANTHROPIC_API_KEY": STORED}, {}, {},
                             {"main_runtime": _main_relay("anthropic", "claude-opus-4-6", "/anthropic")},
                             (MAIN_RELAY + "/anthropic", BACKUP)),
    "openrouter-main-relay": ({"provider": "auto"}, {"OPENROUTER_API_KEY": STORED}, {}, {},
                              {"main_runtime": _main_relay("openrouter", "main/model", "/v1")},
                              (MAIN_RELAY + "/v1", BACKUP)),
    "openrouter-pool-row": (OPENROUTER_BLOCK, {}, _pool("openrouter", POOL_PROXY), {}, {}, (POOL_PROXY, STORED)),
    "anthropic-pool-row": (ANTHROPIC_BLOCK, {}, _pool("anthropic", ANTHROPIC_PROXY), {}, {},
                           (ANTHROPIC_PROXY, STORED)),
    # A caller hands the pool row's key over without the row's URL.
    "openrouter-pool-key-from-the-caller": ({}, {}, _pool("openrouter", POOL_PROXY), {},
                                            {**OPENROUTER_BLOCK, "api_key": STORED}, (POOL_PROXY, STORED)),
    "anthropic-pool-key-from-the-caller": ({}, {}, _pool("anthropic", ANTHROPIC_PROXY), {},
                                           {**ANTHROPIC_BLOCK, "api_key": STORED}, (ANTHROPIC_PROXY, STORED)),
    "zai-stored-key": (ZAI_BLOCK, {"GLM_API_KEY": STORED}, _zai_state(), {}, {}, (ZAI_STORED_URL, STORED)),
    "providers-entry": ({"provider": "my-relay", "model": "some/model"}, {}, {},
                        {"providers": {"my-relay": {"base_url": POOL_PROXY, "api_key": RELAY_KEY}}}, {},
                        (POOL_PROXY, RELAY_KEY)),
    "providers-entry-named-like-a-built-in": (
        ANTHROPIC_BLOCK, {}, {}, {"providers": {"anthropic": {"base_url": POOL_PROXY, "api_key": RELAY_KEY}}}, {},
        (POOL_PROXY, RELAY_KEY)),
}


@both_wires
@pytest.mark.parametrize("case", NOT_THE_BLOCKS_KEY)
def test_a_key_that_is_not_the_blocks_own_keeps_its_route(wire, monkeypatch, case, wants_async):
    block, env, auth, sections, call, (url, key) = NOT_THE_BLOCKS_KEY[case]
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    (get_hermes_home() / "auth.json").write_text(json.dumps({"version": 1, **auth}), encoding="utf-8")
    _configure(auxiliary={TASK: block}, **sections)
    _call(wants_async, **call)
    assert len(wire) == 1 and wire[0][0].startswith(url + "/") and wire[0][1] == key, wire


@both_wires
def test_a_blocks_own_key_uses_the_url_of_its_providers_entry(wire, wants_async):
    _configure(auxiliary={TASK: {"provider": "my-relay", "model": "some/model", "api_key": BACKUP}},
               providers={"my-relay": {"base_url": POOL_PROXY, "api_key": RELAY_KEY}})
    _call(wants_async)
    assert [(url.startswith(POOL_PROXY + "/"), key) for url, key, _probe in wire] == [(True, BACKUP)]


def _skipped_block(monkeypatch, *chain):
    """A Z.AI block with its own key, no URL and no known endpoint. A stored Z.AI key and the main model could answer."""
    monkeypatch.setenv("GLM_API_KEY", STORED)
    (get_hermes_home() / "auth.json").write_text(json.dumps({"version": 1, **_zai_state()}), encoding="utf-8")
    CONFIG_OVERRIDE["model"] = {"provider": "deepseek", "default": "deepseek-chat", "api_key": "KEY-MAIN"}
    _configure(auxiliary={TASK: {**ZAI_BLOCK, "api_key": BACKUP, "fallback_chain": list(chain)}})


@both_wires
def test_a_skipped_block_without_a_chain_sends_nothing_and_names_the_fix(wire, monkeypatch, wants_async):
    _skipped_block(monkeypatch)
    with pytest.raises(aux.AuxiliaryClientUnavailable) as raised:
        _call(wants_async)
    assert "add base_url, or add a fallback_chain entry on another provider" in str(raised.value)
    assert BACKUP not in str(raised.value) and wire == []


@both_wires
def test_a_skipped_block_goes_straight_to_its_chain(wire, monkeypatch, wants_async):
    _skipped_block(monkeypatch, DEEPSEEK_ENTRY)
    _call(wants_async)
    assert [(url.startswith("https://api.deepseek.com/"), key) for url, key, _probe in wire] == [(True, "KEY-CHAIN")]


DEEPSEEK_ENTRY = {"provider": "deepseek", "model": "deepseek-chat", "api_key": "KEY-CHAIN"}


@pytest.mark.parametrize("path", ["sync", "async", "startup-check"])
def test_a_skipped_block_is_not_probed_on_a_cold_cache(wire, monkeypatch, path):
    """The block names the variable the Z.AI pool is seeded from, and no endpoint was detected yet: loading that pool
    would probe Z.AI with the very key the block must not send."""
    monkeypatch.setenv("GLM_API_KEY", BACKUP)
    _configure(auxiliary={TASK: {**ZAI_BLOCK, "key_env": "GLM_API_KEY", "fallback_chain": [DEEPSEEK_ENTRY]}})
    if path == "startup-check":
        assert aux.get_text_auxiliary_client(TASK) == (None, None)
        assert wire == []
        return
    _call(path == "async")
    assert [(url.startswith("https://api.deepseek.com/"), key) for url, key, _probe in wire] == [(True, "KEY-CHAIN")], wire


@both_wires
@pytest.mark.parametrize("unset", ["base_url", "api_key"])
def test_a_null_in_the_block_is_unset(wire, monkeypatch, unset, wants_async):
    """``base_url: null`` is how the guide writes "no URL"."""
    monkeypatch.setenv("KIMI_API_KEY", MOONSHOT_KEY)
    key = {"base_url": KIMI_CODE_KEY, "api_key": None}[unset]
    _configure(auxiliary={TASK: {"provider": "kimi-coding", "model": "k3", "api_key": key, "base_url": None}})
    _call(wants_async)
    own = {"base_url": (KIMI_CODE, KIMI_CODE_KEY), "api_key": (MOONSHOT, MOONSHOT_KEY)}[unset]
    assert [(url.startswith(own[0] + "/"), sent) for url, sent, _probe in wire] == [(True, own[1])], wire


@pytest.mark.parametrize("block, entry, providers, passed_over", [
    ("glm", "zai", {}, True),
    ("zai", "glm", {}, True),
    ("zai", "glm", {"glm": {"base_url": POOL_PROXY, "api_key": RELAY_KEY}}, False),
    ("zai", "ollama", {}, False),
], ids=["alias-block", "alias-entry", "providers-entry-named-like-the-alias", "local-server"])
def test_a_skipped_block_passes_over_its_provider_under_any_name(wire, monkeypatch, block, entry, providers, passed_over):
    _skipped_block(monkeypatch, {"provider": entry, "model": "glm-5", "base_url": POOL_PROXY, "api_key": RELAY_KEY},
                   DEEPSEEK_ENTRY)
    config = yaml.safe_load((get_hermes_home() / "config.yaml").read_text(encoding="utf-8"))
    config["auxiliary"][TASK]["provider"] = block
    _configure(auxiliary=config["auxiliary"], providers=providers)
    _call(False)
    assert [key for _url, key, _probe in wire] == ["KEY-CHAIN" if passed_over else RELAY_KEY], wire


@pytest.mark.parametrize("failed, entry, same", [("ollama", "vllm", False), ("codex", "openai-codex", True)])
def test_two_local_servers_are_not_one_unavailable_provider(failed, entry, same):
    from agent.backend_identity import FailureScope
    skip = aux._failed_backend_skip(failed, None, failure_scope=FailureScope.NO_CLIENT)
    assert skip(entry, "m") is same


@both_wires
def test_a_nous_chain_entry_refreshes_as_after_a_missing_credential(wire, monkeypatch, wants_async):
    """The refresh after the entry's 401 is told the task's key is stale: a skipped block has none to tell, or the
    revoked login would look already replaced and be used again."""
    portal, told = "https://inference-api.nousresearch.com/v1", []

    def login(*_args, force_refresh=False, stale_access_token=None, **_kwargs):
        if force_refresh:
            told.append(stale_access_token)
        return (STORED if force_refresh else REVOKED), portal

    monkeypatch.setattr(aux, "_resolve_nous_runtime_api", login)
    _skipped_block(monkeypatch, {"provider": "nous", "model": "some/model"})
    _call(wants_async)
    assert [(url.startswith(portal + "/"), key) for url, key, _probe in wire] == [(True, REVOKED), (True, STORED)]
    assert told == [None]


def test_a_skipped_block_gives_the_startup_checks_no_client(wire, monkeypatch):
    """``get_text_auxiliary_client`` builds without the client cache."""
    _skipped_block(monkeypatch)
    assert aux.get_text_auxiliary_client(TASK) == (None, None)
    _configure(auxiliary={TASK: {**OPENROUTER_BLOCK, "api_key": BACKUP}})
    client, _model = aux.get_text_auxiliary_client(TASK)
    assert (str(client.base_url).rstrip("/"), client.api_key) == ("https://openrouter.ai/api/v1", BACKUP)
