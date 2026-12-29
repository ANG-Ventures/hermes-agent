from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from agent import chat_completion_helpers as cch
from agent.dispatch_route import live_route


def _agent(turn_id: str, provider: str = "claude-apr", *, subagent: bool = False):
    return SimpleNamespace(
        _current_turn_id=turn_id,
        provider=provider,
        model="claude-opus-4-8",
        api_mode="anthropic_messages",
        is_subagent=subagent,
    )


def _usage(input_tokens: int, output_tokens: int):
    return SimpleNamespace(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_input_tokens=input_tokens // 2,
        cache_creation_input_tokens=input_tokens // 4,
    )


def _response(sub_key: str | None, input_tokens: int, output_tokens: int, **headers):
    pool_headers = dict(headers)
    if sub_key is not None:
        pool_headers["x-pool-served-by"] = sub_key
    return SimpleNamespace(
        usage=_usage(input_tokens, output_tokens),
        pool_headers=pool_headers,
    )


@pytest.fixture
def recorded(monkeypatch):
    rows = []
    monkeypatch.setattr("plugins.blackbox.record_api_call", lambda **row: rows.append(row))
    return rows


def _assert_pairing(rows, expected):
    observed = {
        row["sub_key"]: row["usage"].input_tokens
        for row in rows
        if row["usage"] is not None
    }
    assert observed == expected


def test_mid_turn_failover_records_asymmetric_values_per_served_sub(recorded):
    agent = _agent("turn-parent")

    cch._record_successful_api_call(agent, _response("sub-vps-7", 1000, 50))
    cch._record_successful_api_call(agent, _response("sub-vps-2", 10, 7))

    assert [(r["seq"], r["sub_key"], r["http_status"]) for r in recorded] == [
        (0, "sub-vps-7", 200),
        (1, "sub-vps-2", 200),
    ]
    _assert_pairing(recorded, {"sub-vps-7": 1000, "sub-vps-2": 10})
    assert sum(r["usage"].input_tokens for r in recorded) == 1010

    # Mutation control: I4's sum stays green when identities are transposed,
    # but the value-pairing oracle must go red.
    transposed = [dict(recorded[0]), dict(recorded[1])]
    transposed[0]["sub_key"], transposed[1]["sub_key"] = (
        transposed[1]["sub_key"],
        transposed[0]["sub_key"],
    )
    assert sum(r["usage"].input_tokens for r in transposed) == 1010
    with pytest.raises(AssertionError):
        _assert_pairing(transposed, {"sub-vps-7": 1000, "sub-vps-2": 10})


def test_429_then_200_records_zero_token_error_then_success(recorded):
    agent = _agent("turn-retry")
    response = SimpleNamespace(
        status_code=429,
        headers={
            "x-pool-served-by": "sub-vps-7",
            "x-pool-route-id": "route-429",
            "x-pool-unreachable": "1",
        },
    )
    class FakeStatusError(RuntimeError):
        def __init__(self):
            super().__init__("rate limited")
            self.status_code = 429
            self.response = response

    error = FakeStatusError()

    cch._record_failed_api_call(agent, error)
    cch._record_successful_api_call(agent, _response("sub-vps-2", 10, 7))

    first, second = recorded
    assert (first["seq"], first["usage"], first["http_status"]) == (0, None, 429)
    assert first["sub_key"] == "sub-vps-7"
    assert first["relay_synthetic"] is True
    assert first["route_id"] == "route-429"
    assert (second["seq"], second["sub_key"], second["usage"].input_tokens) == (
        1,
        "sub-vps-2",
        10,
    )


@pytest.mark.parametrize(
    ("provider", "sub_key"),
    [
        ("claude-apx-7", "claude-apx-7"),
        ("claude-bpx-12", "claude-bpx-12"),
        ("claude-dtlx-19", "claude-dtlx-19"),
        ("claude-dtlxf-4", "claude-dtlxf-4"),
        ("gemini-bridge", "gemini"),
        ("openrouter", "openrouter"),
    ],
)
def test_pinned_provider_records_constant_identity(recorded, provider, sub_key):
    agent = _agent("turn-pinned", provider)
    response = SimpleNamespace(usage=_usage(1000, 50))

    cch._record_successful_api_call(agent, response)

    assert recorded[0]["sub_key"] == sub_key
    assert recorded[0]["attribution"] == "pinned"
    assert recorded[0]["usage"].input_tokens == 1000


def test_headerless_200_records_null_sub_key(recorded):
    agent = _agent("turn-headerless", "anthropic")

    cch._record_successful_api_call(agent, SimpleNamespace(usage=_usage(1000, 50)))

    assert recorded[0]["sub_key"] is None
    assert recorded[0]["attribution"] == "wire"
    assert recorded[0]["http_status"] == 200
    assert recorded[0]["usage"].input_tokens == 1000


def test_openai_codex_pool_uses_wire_attribution(recorded, monkeypatch):
    entry = SimpleNamespace(access_token="opaque-test-token")
    pool = SimpleNamespace(current=lambda: entry)
    agent = _agent("turn-codex", "openai-codex")
    agent._credential_pool = pool
    monkeypatch.setattr("hermes_cli.auth.get_codex_account_id", lambda _token: "97ff9716abcdef")

    cch._record_successful_api_call(agent, SimpleNamespace(usage=_usage(1000, 50)))

    assert recorded[0]["sub_key"] == "codex:97ff9716"
    assert recorded[0]["attribution"] == "wire"


def _codex_jwt(account_id: str) -> str:
    import base64
    import json

    def seg(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    claims = {"https://api.openai.com/auth": {"chatgpt_account_id": account_id}}
    return f"{seg({'alg': 'none'})}.{seg(claims)}.sig"


class _FreshPool:
    """A just-loaded pool (``load_pool()``): entries exist, no selection yet."""

    def __init__(self, *tokens):
        self.entries = [SimpleNamespace(access_token=t) for t in tokens]

    def current(self):
        return None


def test_openai_codex_fallback_pool_without_cursor_stamps_wire_token(recorded):
    # t_6144ccf0: fallback activation attaches load_pool(fb_provider) and sets
    # agent.api_key from the fallback client; the pool cursor is never set, so
    # current() is None. The call was sent with agent.api_key: stamp that.
    agent = _agent("turn-fallback", "openai-codex")
    agent._credential_pool = _FreshPool(_codex_jwt("d425ab44-aaaa"), _codex_jwt("97ff9716-bbbb"))
    agent.api_key = _codex_jwt("50031da6-cccc")

    cch._record_successful_api_call(agent, SimpleNamespace(usage=_usage(1000, 50)))

    assert recorded[0]["sub_key"] == "codex:50031da6"
    assert recorded[0]["attribution"] == "wire"


def test_openai_codex_without_pool_stamps_agent_key(recorded):
    agent = _agent("turn-nopool", "openai-codex")
    agent.api_key = _codex_jwt("97ff9716-bbbb")

    cch._record_successful_api_call(agent, SimpleNamespace(usage=_usage(10, 5)))

    assert recorded[0]["sub_key"] == "codex:97ff9716"


def test_openai_codex_agent_key_wins_over_stale_pool_cursor(recorded):
    # The client is built from agent.api_key; a pool cursor that disagrees is
    # not the account the request was sent with.
    agent = _agent("turn-disagree", "openai-codex")
    agent._credential_pool = SimpleNamespace(
        current=lambda: SimpleNamespace(access_token=_codex_jwt("d425ab44-aaaa"))
    )
    agent.api_key = _codex_jwt("97ff9716-bbbb")

    cch._record_successful_api_call(agent, SimpleNamespace(usage=_usage(10, 5)))

    assert recorded[0]["sub_key"] == "codex:97ff9716"


def test_openai_codex_opaque_key_and_no_selection_records_null(recorded):
    # Never guess: no account claim anywhere -> NULL, even with pool entries.
    agent = _agent("turn-opaque", "openai-codex")
    agent._credential_pool = _FreshPool(_codex_jwt("d425ab44-aaaa"))
    agent.api_key = "opaque-test-token"

    cch._record_successful_api_call(agent, SimpleNamespace(usage=_usage(10, 5)))

    assert recorded[0]["sub_key"] is None
    assert recorded[0]["attribution"] == "wire"



def _xai_jwt(sub: str) -> str:
    import base64
    import json

    def seg(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    return f"{seg({'alg': 'none'})}.{seg({'sub': sub, 'tier': 'x'})}.sig"


_XAI_HEAVY = "F797A9F4-0000-4000-8000-000000000001"
_XAI_LITE = "1C74FA86-0000-4000-8000-000000000002"


def test_xai_oauth_pooled_lite_call_stamps_lite_account(recorded):
    # t_59a605d1: the pin stamped every xai-oauth call 'supergrok', a bucket
    # retired when xAI went per-account. The call was sent with the Lite
    # credential (agent.api_key), so it belongs to the Lite meter sub[:8].
    agent = _agent("turn-xai", "xai-oauth")
    agent._credential_pool = SimpleNamespace(
        current=lambda: SimpleNamespace(access_token=_xai_jwt(_XAI_HEAVY))
    )
    agent.api_key = _xai_jwt(_XAI_LITE)

    cch._record_successful_api_call(agent, SimpleNamespace(usage=_usage(1000, 50)))

    assert recorded[0]["sub_key"] == "1c74fa86"
    assert recorded[0]["attribution"] == "wire"


def test_xai_oauth_pool_cursor_used_when_agent_key_has_no_sub(recorded):
    agent = _agent("turn-xai-cursor", "xai-oauth")
    agent._credential_pool = SimpleNamespace(
        current=lambda: SimpleNamespace(access_token=_xai_jwt(_XAI_HEAVY))
    )
    agent.api_key = "opaque-test-token"

    cch._record_successful_api_call(agent, SimpleNamespace(usage=_usage(10, 5)))

    assert recorded[0]["sub_key"] == "f797a9f4"


def test_xai_oauth_without_sub_records_null_never_supergrok(recorded):
    agent = _agent("turn-xai-opaque", "xai-oauth")
    agent._credential_pool = _FreshPool(_xai_jwt(_XAI_HEAVY))
    agent.api_key = "opaque-test-token"

    cch._record_successful_api_call(agent, SimpleNamespace(usage=_usage(10, 5)))

    assert recorded[0]["sub_key"] is None
    assert recorded[0]["attribution"] == "wire"


def test_xai_oauth_account_pinned_at_dispatch_edge(recorded):
    # Rotation between dispatch and completion must not re-attribute the call.
    agent = _agent("turn-xai-rotate", "xai-oauth")
    agent.api_key = _xai_jwt(_XAI_LITE)
    agent._inflight_request_route = cch._dispatch_route_snapshot(
        agent, {"provider": "xai-oauth", "model": "grok", "base_url": "", "api_mode": "chat_completions"}
    )
    agent.api_key = _xai_jwt(_XAI_HEAVY)  # pool rotated while the call was on the wire

    cch._record_successful_api_call(agent, SimpleNamespace(usage=_usage(10, 5)))

    assert recorded[0]["sub_key"] == "1c74fa86"
    assert "wire_sub_key" not in cch._serving_route(agent)


def test_delegated_subagent_stamps_own_turn_id(recorded):
    parent = _agent("turn-parent")
    child = _agent("turn-child", subagent=True)

    cch._record_successful_api_call(child, _response("sub-vps-7", 1000, 50))

    assert recorded[0]["turn_id"] == "turn-child"
    assert recorded[0]["sub_key"] == "sub-vps-7"
    assert recorded[0]["usage"].input_tokens == 1000
    assert parent._current_turn_id == "turn-parent"


def test_concurrent_parent_and_subagent_keep_turn_and_identity_paired(recorded):
    parent = _agent("turn-parent")
    child = _agent("turn-child", subagent=True)
    barrier = threading.Barrier(3)

    def record(agent, response):
        barrier.wait()
        cch._record_successful_api_call(agent, response)

    threads = [
        threading.Thread(target=record, args=(parent, _response("sub-vps-7", 1000, 50))),
        threading.Thread(target=record, args=(child, _response("sub-vps-2", 10, 7))),
    ]
    for thread in threads:
        thread.start()
    barrier.wait()
    for thread in threads:
        thread.join()

    by_turn = {row["turn_id"]: row for row in recorded}
    assert (by_turn["turn-parent"]["sub_key"], by_turn["turn-parent"]["usage"].input_tokens) == (
        "sub-vps-7",
        1000,
    )
    assert (by_turn["turn-child"]["sub_key"], by_turn["turn-child"]["usage"].input_tokens) == (
        "sub-vps-2",
        10,
    )
    assert by_turn["turn-parent"]["seq"] == 0
    assert by_turn["turn-child"]["seq"] == 0


def test_seq_counters_are_partitioned_by_turn_on_one_agent(recorded):
    """seq is per-TURN, not per-agent or per-process.

    The fixture above uses two distinct agent objects, so their counter dicts
    are independent and a global-counter regression stays invisible there. A
    single agent serving two turn ids concurrently is what actually gates the
    partition: each turn must start its own sequence at 0.
    """
    agent = _agent("turn-a")
    barrier = threading.Barrier(3)

    def record(turn_id, response):
        scoped = _agent(turn_id)
        # Share the ONE allocator under test across both threads.
        scoped._api_call_seq_lock = getattr(agent, "_api_call_seq_lock", None)
        scoped.__dict__["_api_call_seq_by_turn"] = agent.__dict__.setdefault(
            "_api_call_seq_by_turn", {}
        )
        barrier.wait()
        # Two distinct calls (recording is idempotent per response object).
        for one in response():
            cch._record_successful_api_call(scoped, one)

    threads = [
        threading.Thread(target=record, args=(
            "turn-a", lambda: (_response("sub-vps-7", 1000, 50), _response("sub-vps-7", 1000, 50)))),
        threading.Thread(target=record, args=(
            "turn-b", lambda: (_response("sub-vps-2", 10, 7), _response("sub-vps-2", 10, 7)))),
    ]
    for thread in threads:
        thread.start()
    barrier.wait()
    for thread in threads:
        thread.join()

    seqs = {}
    for row in recorded:
        seqs.setdefault(row["turn_id"], []).append(row["seq"])
    # Each turn owns a private 0,1 sequence. A process-global counter would
    # hand out 0,1,2,3 across the two turns instead.
    assert sorted(seqs["turn-a"]) == [0, 1]
    assert sorted(seqs["turn-b"]) == [0, 1]


def test_pooled_provider_requires_transport_stamp(recorded, caplog):
    agent = _agent("turn-missing-stamp")
    cch._record_successful_api_call(agent, SimpleNamespace(usage=_usage(10, 7)))
    assert recorded == []
    assert agent._api_call_recording_failures == 1
    assert "lost pool_headers stamp" in caplog.text


def test_partial_stub_already_recorded_as_failure_is_not_double_counted(recorded):
    agent = _agent("turn-partial", "anthropic")
    stub = SimpleNamespace(
        usage=None,
        _api_call_failure_recorded=True,
    )
    cch._record_successful_api_call(agent, stub)
    assert recorded == []



def test_interruptible_api_call_success_wires_recorder(recorded, monkeypatch):
    agent = _agent("turn-wire", "anthropic")
    response = SimpleNamespace(usage=_usage(1000, 50))
    monkeypatch.setattr(cch, "should_use_direct_api_call", lambda _agent: True)
    monkeypatch.setattr(cch, "direct_api_call", lambda _agent, _kwargs: response)

    assert cch.interruptible_api_call(agent, {"model": "test"}) is response
    assert len(recorded) == 1
    assert recorded[0]["turn_id"] == "turn-wire"
    assert recorded[0]["usage"].input_tokens == 1000



def test_interruptible_api_call_error_wires_zero_token_recorder(recorded, monkeypatch):
    agent = _agent("turn-error-wire", "anthropic")
    monkeypatch.setattr(cch, "should_use_direct_api_call", lambda _agent: True)

    def fail(_agent, _kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(cch, "direct_api_call", fail)
    with pytest.raises(RuntimeError, match="boom"):
        cch.interruptible_api_call(agent, {"model": "test"})
    assert len(recorded) == 1
    assert recorded[0]["turn_id"] == "turn-error-wire"
    assert recorded[0]["usage"] is None



def test_nonstream_transport_pairs_raw_headers_with_parsed_message(monkeypatch):
    captured = []

    class Agent:
        api_mode = "anthropic_messages"
        provider = "claude-apr"
        log_prefix = ""
        _disable_streaming = False
        _anthropic_client = object()

        def _capture_anthropic_response_headers(self, response):
            captured.append(response)

        # Mirrors AIAgent._anthropic_messages_create: the transport must reach
        # the adapter THROUGH this seam so the interrupt/stale watchdog and the
        # 413 recovery path can keep mocking it.
        def _anthropic_messages_create(self, api_kwargs, *, client=None, on_response=None):
            from agent.anthropic_adapter import create_anthropic_message

            return create_anthropic_message(
                client or self._anthropic_client,
                api_kwargs,
                log_prefix=self.log_prefix,
                prefer_stream=not self._disable_streaming,
                on_response=on_response or self._capture_anthropic_response_headers,
            )

    agent = Agent()

    def create(client, api_kwargs, **kwargs):
        assert api_kwargs == {"model": "claude-opus-4-8"}
        kwargs["on_response"](
            SimpleNamespace(
                headers={
                    "x-pool-served-by": "sub-vps-7",
                    "x-pool-route-id": "route-7",
                }
            )
        )
        return SimpleNamespace(usage=_usage(1000, 50))

    monkeypatch.setattr("agent.anthropic_adapter.create_anthropic_message", create)
    message = cch._dispatch_nonstreaming_api_request(
        agent,
        {"model": "claude-opus-4-8"},
        make_client=lambda *args, **kwargs: object(),
    )

    assert message.pool_headers == {
        "x-pool-served-by": "sub-vps-7",
        "x-pool-route-id": "route-7",
    }
    assert len(captured) == 1
    assert "_capture_anthropic_response_headers" not in vars(agent)



def test_nonstream_chat_completions_pool_captures_raw_headers():
    parsed = SimpleNamespace(usage=_usage(1000, 50))
    raw = SimpleNamespace(
        headers={"x-pool-served-by": "sub-vps-12"},
        parse=lambda: parsed,
    )
    completions = SimpleNamespace(
        with_raw_response=SimpleNamespace(create=lambda **_kwargs: raw)
    )
    client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    agent = SimpleNamespace(api_mode="chat_completions", provider="claude-bpr")

    result = cch._dispatch_nonstreaming_api_request(
        agent,
        {"model": "test"},
        make_client=lambda *_args, **_kwargs: client,
    )

    assert result is parsed
    assert result.pool_headers == {"x-pool-served-by": "sub-vps-12"}



def test_real_anthropic_message_accepts_pool_header_stamp():
    from anthropic.types import Message, TextBlock, Usage

    message = Message(
        id="msg-test",
        content=[TextBlock(type="text", text="ok", citations=None)],
        model="claude-opus-4-8",
        role="assistant",
        stop_reason="end_turn",
        stop_sequence=None,
        type="message",
        usage=Usage(input_tokens=10, output_tokens=7),
    )
    assert cch._stamp_pool_headers(
        message, {"x-pool-served-by": "sub-vps-7"}
    ).pool_headers == {"x-pool-served-by": "sub-vps-7"}



def test_response_identity_never_echoes_through_real_request_builder(recorded, monkeypatch):
    from agent.transports.anthropic import AnthropicTransport

    agent = _agent("turn-echo")
    agent.session_id = "session-echo"
    agent.platform = "cli"
    agent._delegate_depth = 0
    agent.tools = None
    agent.max_tokens = 1024
    agent.reasoning_config = None
    agent.request_overrides = {}
    agent.context_compressor = None
    agent._ephemeral_max_output_tokens = None
    agent._is_anthropic_oauth = False
    agent._anthropic_base_url = "http://127.0.0.1:18810"
    agent._oauth_1m_beta_disabled = False
    agent._get_transport = lambda: AnthropicTransport()
    agent._prepare_anthropic_messages_for_api = lambda messages: messages
    agent._anthropic_preserve_dots = lambda: False

    inbound = _response("sub-vps-7", 1000, 50, **{"x-pool-route-id": "route-7"})
    cch._record_successful_api_call(agent, inbound)
    built = cch.build_api_kwargs(agent, [{"role": "user", "content": "next"}])
    outbound = built.get("extra_headers", {})
    assert not any(name.lower().startswith("x-pool-") for name in outbound)

    # Mutation control at the production builder's routing-header source.
    monkeypatch.setattr(
        cch,
        "_pool_affinity_headers",
        lambda *_args, **_kwargs: {"x-pool-served-by": "sub-vps-7"},
    )
    mutated = cch.build_api_kwargs(agent, [{"role": "user", "content": "next"}])
    with pytest.raises(AssertionError):
        assert not any(
            name.lower().startswith("x-pool-")
            for name in mutated.get("extra_headers", {})
        )


# ---- t_f2fc31f6: aux rows carry the sub the wire named ---------------------

@pytest.mark.parametrize(
    ("provider", "headers", "sub_key"),
    [
        ("claude-alr", {"x-pool-served-by": "sub-vps-7"}, "sub-vps-7"),  # relay named the seat
        ("claude-bpr", {"x-pool-served-by": "sub-vps-2"}, "sub-vps-2"),
        ("claude-alr", {}, None),                    # no wire evidence: never a guess
        ("gemini-bridge", {}, "gemini"),             # single-account lanes: pinned key
        ("openrouter", {}, "openrouter"),
        ("openai-codex", {}, None),                  # aux does not run on the agent's credential
    ],
)
def test_aux_row_stamps_sub_key_from_wire_or_pin(recorded, provider, headers, sub_key):
    agent = SimpleNamespace(_current_turn_id="t", api_key="not-a-jwt")
    cch._emit_aux_api_call_record(agent, "t", task="compression", provider=provider, model="m",
                                  usage=None, api_mode="anthropic_messages", pool_headers=headers)
    assert recorded[0]["sub_key"] == sub_key
    assert recorded[0]["attribution"] == "aux:compression"


def test_aux_row_without_pool_headers_kwarg_stays_backward_compatible(recorded):
    agent = SimpleNamespace(_current_turn_id="t")
    cch._emit_aux_api_call_record(agent, "t", task="vision", provider="claude-alr", model="m",
                                  usage=None, api_mode="chat_completions")
    assert recorded[0]["sub_key"] is None


@pytest.mark.parametrize("provider", ["claude-alr", "claude-dtlr", "claude-cpx-3", "claude-apx", "claude-zpx-1"])
def test_pooled_or_unpinned_lane_is_never_pinned(recorded, provider):
    cch._record_successful_api_call(_agent("turn-np", provider), SimpleNamespace(usage=_usage(10, 5), pool_headers={}))
    assert recorded[0]["sub_key"] is None


def test_call_outliving_its_dispatch_keeps_its_own_route(recorded, monkeypatch):
    """Regression for t_beeca1dd: the streaming 5xx unmask probe on claude-btpr
    was still on the wire when the turn failed over to cpa; its Claude-relay
    503 (``x-pool-served-by: sub-vps-24``) was then recorded as provider=cpa.
    A physical call is ledgered on the route it was dispatched on."""
    agent = _agent("turn-orphan", "claude-btpr")
    agent._inflight_request_route = cch._dispatch_route_snapshot(agent, live_route(agent))
    relay_503 = SimpleNamespace(
        status_code=503,
        headers={"x-pool-served-by": "sub-vps-24", "x-pool-route-id": "route-503"},
    )

    class Relay503(RuntimeError):
        status_code = 503
        response = relay_503

    def _slow_btpr_call(agent_, api_kwargs):
        # The loop failed over to cpa while this request was in flight.
        agent_.provider, agent_.model = "cpa", "gpt-6.1-sol"
        agent_._inflight_request_route = cch._dispatch_route_snapshot(agent_, live_route(agent_))
        raise Relay503("upstream unreachable on every box")

    for name in ("stamp_call_id", "stamp_correlation_headers", "stamp_bridge_lane"):
        monkeypatch.setattr(cch, name, lambda *a, **k: None)
    monkeypatch.setattr(cch, "should_use_direct_api_call", lambda a: True)
    monkeypatch.setattr(cch, "direct_api_call", _slow_btpr_call)

    with pytest.raises(Relay503):
        cch.interruptible_api_call(agent, {"model": "claude-opus-4-8"})

    (row,) = recorded
    assert (row["provider"], row["sub_key"], row["http_status"]) == ("claude-btpr", "sub-vps-24", 503)
    # The invariant the card names: a non-Claude row never carries a Claude seat.
    assert not (row["provider"] == "cpa" and row["sub_key"] == "sub-vps-24")
