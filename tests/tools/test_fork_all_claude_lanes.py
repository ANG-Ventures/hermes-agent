"""t_ffb9bf3e (owner, Discord 1580407790906908744: forks on every Claude lane; probe t_e28fcebd).

Per lane: the eligibility verdict, the seat the parent records, and what the fork child sends.
- claude-apx-N: a direct seat proxy is ONE seat (the box). It sends no x-pool-served-by, so the
  seat comes from the lane name; no pin header is ever sent (the box cannot serve another seat).
- claude-elr: the credit relay names its key ``credit:<persona>``; a fork child is HARD pinned to
  the parent's key by dialling the relay's ``/pin/<persona>/anthropic`` face (orchestrator ruling
  2026-12-09 18:33), and the relay's 503 on that face ends the fork as pin_refused.
- the bridge lanes (dlr / bpr tui: claude-dtlr, its faces, claude-dtlx-N, claude-btpr) fork through the
  bridge's per-child key (t_39f96e9c, claude-bpx#609); bridge_fork_key now means no such key can be formed
  (tests/tools/test_fork_bridge_lanes.py).
Regression arm: claude-alr, claude-apr and a pinned claude-alx face keep their verdict, seat and
headers. URLs are the live PROVIDER_REGISTRY values (as in tests/agent/test_pool_affinity_call_site.py).
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import agent.fork_ext.relay_headers as rh
from tools import delegate_tool_fork as fork

_LIVE_URLS = {
    "claude-apr": "http://127.0.0.1:18810/anthropic",
    "claude-alr": "http://127.0.0.1:18818/anthropic",
    "claude-alrs": "http://127.0.0.1:18818/anthropic",
    "claude-alrf": "http://127.0.0.1:18818/face/claude-alrf/anthropic",
    "claude-elr": "http://127.0.0.1:18821/face/claude-elr/anthropic",
    "claude-dtlr": "http://127.0.0.1:18816/v1",
    "claude-dtlrs": "http://127.0.0.1:18816/v1",
    "claude-dtlrf": "http://127.0.0.1:18816/face/claude-dtlrf/v1",
    "claude-btpr": "http://127.0.0.1:18811/v1",
    "claude-bpr-tui": "http://127.0.0.1:18811/v1",
    "claude-bpr": "http://127.0.0.1:18811/v1",
}
_APX16 = ("claude-apx-16", "http://100.122.28.39:18801/anthropic")
_APX0 = ("claude-apx-0", "http://127.0.0.1:18801/anthropic")
_ELR = ("claude-elr", _LIVE_URLS["claude-elr"])
_ALR = ("claude-alr", _LIVE_URLS["claude-alr"])
_APR = ("claude-apr", _LIVE_URLS["claude-apr"])
_ALX = ("claude-alx-0", _LIVE_URLS["claude-alr"])
_MODEL = "claude-fable-5-2"
_NOW = 1_000_000.0 + 60
_BRIDGE_LINE = ("fork refused: no per-child bridge fork key can be formed for this fork (claude-bpx reads "
                "hermes-sess:<parent>-fork-<child id>, child id [A-Za-z0-9_.]{1,64}, 96 chars in all); "
                "drop the override to fork, or report this line; a brief-only child only when the person asked for one by name")


@pytest.fixture(autouse=True)
def live_relays(monkeypatch):
    monkeypatch.setattr(rh, "_provider_base_url", _LIVE_URLS.get)
    rh.reset_affinity_relay_origins()
    yield
    rh.reset_affinity_relay_origins()


def _agent(provider, url, api_mode="anthropic_messages", seat="sub-vps-16", **kw):
    a = SimpleNamespace(
        provider=provider, base_url=url, _anthropic_base_url=url, api_mode=api_mode,
        model=_MODEL, _delegate_depth=0, side_agent=False, last_served_by=seat, last_served_at=1_000_000.0,
        _cache_ttl="1h", _last_cache_creation_split={"1h": 10, "5m": 0}, _cached_system_prompt="SYS",
        session_id="sid-parent", _session_messages=[{"role": "user", "content": "u"}, {"role": "assistant", "content": "a"}])
    for k, v in kw.items():
        setattr(a, k, v)
    return a


def _rt(provider, url, api_mode="anthropic_messages"):
    return {"provider": provider, "base_url": url, "api_mode": api_mode, "model": _MODEL}


# ── verdicts ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("lane,seat", [
    (_APX16, "sub-vps-16"), (_APX0, "local"), (_ELR, "credit:sub-vps-6"), (_ELR, "credit:local"),
    # regression arm: the lanes that forked before keep forking
    (_ALR, "sub-vps-16"), (_APR, "sub-vps-3"), (_ALX, "sub-vps-0"),
])
def test_lane_is_fork_eligible_with_its_seat(lane, seat):
    assert fork.fork_eligible(_agent(*lane, seat=seat), _rt(*lane), {}, now=_NOW) == (True, "")


@pytest.mark.parametrize("parent,rt", [
    (_APX16, ("claude-apx-16", "http://100.110.132.0:18801/anthropic")),   # another box = another seat
    (_APX16, ("claude-apx-3", _APX16[1])),                                  # another lane name
    (_ELR, ("claude-elr", "http://127.0.0.1:18829/face/claude-elr/anthropic")),  # another relay
    (("claude-elx-6", "http://127.0.0.1:18821/pin/sub-vps-6/anthropic"),) * 2,   # elx-N: not admitted here
    (("claude-apx-16", None), ("claude-apx-16", None)),                     # no origin: fails closed
])
def test_admitted_lanes_still_need_the_same_lane_and_origin(parent, rt):
    assert fork.fork_eligible(_agent(*parent), _rt(*rt), {}, now=_NOW) == (False, "same_lane")


@pytest.mark.parametrize("lane,seat", [
    (_ELR, "sub-vps-6-but:bad"), (_ELR, "credit:other-6"), (_ELR, None),
    (_ALR, "credit:sub-vps-6"), (_APX16, "credit:sub-vps-16"),   # the credit seat form is elr's only
])
def test_seat_outside_the_lane_form_is_seat_known(lane, seat):
    assert fork.fork_eligible(_agent(*lane, seat=seat), _rt(*lane), {}, now=_NOW) == (False, "seat_known")


@pytest.mark.parametrize("provider,url", [
    ("claude-dtlr", _LIVE_URLS["claude-dtlr"]), ("claude-dtlrs", _LIVE_URLS["claude-dtlrs"]),
    ("claude-dtlrf", _LIVE_URLS["claude-dtlrf"]), ("claude-dtlx-3", _LIVE_URLS["claude-dtlr"]),
    ("claude-btpr", _LIVE_URLS["claude-btpr"]),
])
def test_bridge_lane_is_fork_eligible_and_keeps_its_refusal_line(provider, url):
    """t_39f96e9c: eligible on the lane test; bridge_fork_key is decided once the child (and its key) exists."""
    two_turns = [{"role": r, "content": r[0]} for _ in range(2) for r in ("user", "assistant")]   # btpr: t_6aaf8f33
    parent = _agent(provider, url, api_mode="chat_completions", seat="sub-vps-5", _session_messages=two_turns)
    assert fork.fork_eligible(parent, _rt(provider, url, "chat_completions"), {}, now=_NOW) == (True, "")
    assert fork.refusal_line("bridge_fork_key") == _BRIDGE_LINE
    assert fork.refusal_line("bridge_fork_key", parent) == _BRIDGE_LINE + f" [lane={provider} reason=bridge_fork_key]"


def test_bpr_bridge_pool_keeps_same_lane():
    """claude-bpr keeps its own opt-in bridge lane (excluded from the lane relay): unchanged."""
    p = _agent("claude-bpr", _LIVE_URLS["claude-bpr"], api_mode="chat_completions")
    assert fork.fork_eligible(p, _rt("claude-bpr", _LIVE_URLS["claude-bpr"], "chat_completions"), {}, now=_NOW) \
        == (False, "same_lane")


# ── the seat the parent records ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("lane,headers,seat", [
    (_APX16, {}, "sub-vps-16"),                                  # apx sends no served-by: the box is the seat
    (_APX16, {"x-pool-served-by": "sub-vps-9"}, "sub-vps-16"),   # and a stray header cannot move it
    (_APX0, {}, "local"),
    (_APX16, None, "sub-vps-16"),   # t_5dc686ba: a plain response (no headers) still names the box
    (_ELR, {"x-pool-served-by": "credit:sub-vps-6"}, "credit:sub-vps-6"),
    (_ALR, {"x-pool-served-by": "sub-vps-16"}, "sub-vps-16"),    # regression arm
    (_ALX, {"x-pool-served-by": "sub-vps-0"}, "sub-vps-0"),
    (("claude-dtlr", _LIVE_URLS["claude-dtlr"]), {"x-pool-served-by": "sub-vps-5"}, "sub-vps-5"),   # t_39f96e9c
])
def test_main_turn_records_the_lane_seat(lane, headers, seat):
    agent = _agent(*lane, seat=None, last_served_at=None)
    rh.note_main_turn_served_by(agent, lane[0], headers)
    assert agent.last_served_by == seat and isinstance(agent.last_served_at, float)


@pytest.mark.parametrize("lane,headers", [
    (_ELR, {"x-pool-served-by": "sub-vps-6:x"}), (_ELR, {}),
    (("claude-dtlr", _LIVE_URLS["claude-dtlr"]), {}),   # no served-by: nothing recorded
    (("claude-dtlr", _LIVE_URLS["claude-dtlr"]), None),
])
def test_main_turn_without_a_lane_seat_records_nothing(lane, headers):
    agent = _agent(*lane, seat=None, last_served_at=None)
    rh.note_main_turn_served_by(agent, lane[0], headers)
    assert agent.last_served_by is None and agent.last_served_at is None


def test_a_call_on_another_provider_does_not_record_an_apx_seat():
    """The seat-from-name rule reads the CALL's provider and needs it to be the agent's own."""
    agent = _agent(*_ALR, seat=None, last_served_at=None)
    rh.note_main_turn_served_by(agent, "claude-apx-16", {})
    assert agent.last_served_by is None


# ── what goes on the wire ────────────────────────────────────────────────────────────────

def test_elr_fork_runtime_dials_the_parents_key_and_keeps_the_fingerprint():
    parent = _agent(*_ELR, seat="credit:sub-vps-6")
    rt = fork.build_fork_runtime(_rt(*_ELR), parent)
    assert rt["base_url"] == "http://127.0.0.1:18821/pin/sub-vps-6/anthropic"
    assert fork.fork_eligible(parent, rt, {}, now=_NOW) == (True, "")   # same origin
    child = _agent("claude-elr", rt["base_url"])
    assert fork._credit_face_url(child.base_url) == parent.base_url   # the fingerprint reads them as one endpoint
    assert rh.credit_pin_url(_ELR[1], "credit:local") == "http://127.0.0.1:18821/pin/local/anthropic"


@pytest.mark.parametrize("url", ["http://127.0.0.1:18821/pin/sub-vps-6/anthropic",   # already a pin face
                                 "http://127.0.0.1:18821/anthropic"])
def test_elr_parent_off_the_pooled_face_cannot_be_pinned(url):
    p = _agent("claude-elr", url, seat="credit:sub-vps-6")
    assert fork.fork_eligible(p, _rt("claude-elr", url), {}, now=_NOW) == (False, "seat_known")


def test_regression_pooled_fork_runtime_url_unchanged():
    for lane in (_ALR, _APR, _ALX, _APX16):
        assert fork.build_fork_runtime(_rt(*lane), _agent(*lane))["base_url"] == lane[1]


def test_elr_fork_pin_is_armed_and_rides_the_path():
    from tools import delegate_tool as dt
    parent, child = _agent(*_ELR, seat="credit:sub-vps-6"), _agent(*_ELR)
    dt._arm_first_request_pin(child, parent, "fork")
    assert rh.consume_first_request_headers(child) == {} and child._fork_pin_sent is True
    # t_855481e7: every attempt of the first call stays pinned until a response is accepted
    assert rh.consume_first_request_headers(child) == {} and child._fork_pin_sent is True
    rh.note_first_request_served(child)
    assert rh.consume_first_request_headers(child) == {} and child._fork_pin_sent is False
    assert rh._pool_affinity_headers(child) == {}   # no session header: a hard pin, not affinity


@pytest.mark.parametrize("headers,refused", [
    ({"x-pool-credit": "exhausted"}, True), ({"x-pool-credit": "off"}, True), ({"x-pool-credit": "auth"}, True),
    ({"x-pool-credit": "no_key"}, False),        # a 30 s 429 cooldown and a benched key look the same: retry
    ({"x-pool-credit": "rate_limited"}, False), ({"x-pool-credit": "egress_down"}, False),
    ({"x-pool-credit": "something_new"}, False),
    ({"retry-after": "15"}, False),   # draining-for-deploy: an ordinary retry
])
def test_elr_pinned_key_that_cannot_serve_ends_the_fork_as_pin_refused(headers, refused):
    agent = SimpleNamespace(_inherit_mode="fork", provider="claude-elr", _fork_pin_armed=True, _fork_pin_sent=True)
    error = SimpleNamespace(status_code=503, response=SimpleNamespace(headers=headers))
    if refused:
        with pytest.raises(fork.ForkPinRefused):
            fork.raise_if_fork_pin_refused(agent, error)
    else:
        fork.raise_if_fork_pin_refused(agent, error)


def test_apx_sends_no_routing_header_and_drops_the_fork_pin():
    """The box is the seat: no session header, and the one-shot pin never leaves (pooled names only)."""
    child = _agent(*_APX16, _first_request_extra_headers={rh.POOL_PIN_SUB_HEADER: "sub-vps-16"})
    assert rh._pool_affinity_headers(child) == {}
    assert rh.consume_first_request_headers(child) == {} and child._fork_pin_sent is False


def test_regression_alr_headers_and_fork_pin_unchanged():
    child = _agent(*_ALR, session_id="sid-child", _parent_session_id="sid-parent", _context_inherited="fork",
                   _first_request_extra_headers={rh.POOL_PIN_SUB_HEADER: "sub-vps-16"})
    hdr = rh._pool_affinity_headers(child)
    assert hdr["x-hermes-session"] == "sid-child" and "x-hermes-lane" in hdr
    assert rh.consume_first_request_headers(child) == {rh.POOL_PIN_SUB_HEADER: "sub-vps-16"}
    assert child._fork_pin_sent is True


def test_every_refusal_carries_the_lane_and_token_in_the_log_and_the_line(monkeypatch, caplog):
    """The pager (card t_ffc0116d) keys on ``lane=`` + ``reason=`` in both places, never on the prose."""
    import logging

    parent = _agent("claude-dtlr", _LIVE_URLS["claude-dtlr"], api_mode="chat_completions")
    monkeypatch.setattr(fork, "is_live_wake_parent", lambda p: False)
    with caplog.at_level(logging.INFO, logger="tools.delegate_tool"), pytest.raises(fork.ForkRefused) as exc:
        fork.refuse_fork("bridge_fork_key", parent, delegation_id="d1", task_index=0)
    assert str(exc.value).endswith(" [lane=claude-dtlr reason=bridge_fork_key]")
    line = next(r.getMessage() for r in caplog.records if "fork_ineligible" in r.getMessage())
    assert line == "boomerang.fork_ineligible reason=bridge_fork_key parent_session=sid-parent delegation=d1 task=0 lane=claude-dtlr"
    assert fork.refusal_line("same_request_params:base_url", "claude-alr").endswith(
        " [lane=claude-alr reason=same_request_params]")


# ── Prism round 1 (c6d2ffe197fc) ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("rt_url", ["http://127.0.0.1:18821/pin/sub-vps-7/anthropic",   # another key's pin
                                    "http://127.0.0.1:18821/pin/sub-vps-6/anthropic",
                                    _ELR[1]])
def test_elr_fork_child_is_pinned_to_the_parents_key_whatever_pin_the_runtime_carries(rt_url):
    """Prism 3c4655270f03: a runtime already on another key's /pin face must not keep that key."""
    parent = _agent(*_ELR, seat="credit:sub-vps-6")
    rt = fork.build_fork_runtime(_rt("claude-elr", rt_url), parent)
    assert rt["base_url"] == "http://127.0.0.1:18821/pin/sub-vps-6/anthropic"


def test_elr_nonstreaming_turn_records_the_seat_the_relay_named(monkeypatch):
    """Prism c0606c23f1fa: a non-streaming claude-elr turn keeps x-pool-served-by, so its seat is known."""
    import agent.chat_completion_helpers as cch

    class Agent:
        api_mode, provider, log_prefix = "anthropic_messages", "claude-elr", ""

        def _capture_anthropic_response_headers(self, response):
            pass

        def _anthropic_messages_create(self, api_kwargs, *, client=None, on_response=None):
            if on_response is not None:
                on_response(SimpleNamespace(headers={"x-pool-served-by": "credit:sub-vps-6"}))
            return SimpleNamespace(usage=None)

    message = cch._dispatch_nonstreaming_api_request(Agent(), {"model": _MODEL}, make_client=lambda *a, **k: object())
    assert message.pool_headers == {"x-pool-served-by": "credit:sub-vps-6"}
    parent = _agent(*_ELR, seat=None, last_served_at=None)
    rh.note_main_turn_served_by(parent, "claude-elr", message.pool_headers)
    assert parent.last_served_by == "credit:sub-vps-6"


def test_elr_nonstreaming_real_sdk_transport_keeps_the_seat_header():
    """Prism 9026a31451e4: model.streaming:false runs the REAL ClientLifecycleMixin seam and the REAL
    anthropic SDK messages.create() over the wire; the relay's x-pool-served-by must reach the dispatcher."""
    anthropic = pytest.importorskip("anthropic")
    httpx = pytest.importorskip("httpx")
    import agent.chat_completion_helpers as cch
    from agent.client_lifecycle import ClientLifecycleMixin

    body = {"id": "msg_1", "type": "message", "role": "assistant", "model": _MODEL,
            "content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn", "stop_sequence": None,
            "usage": {"input_tokens": 3, "output_tokens": 1}}
    seen = []

    def handler(request):
        seen.append(request.url.path)
        return httpx.Response(200, json=body, headers={"x-pool-served-by": "credit:sub-vps-6"})

    sdk = anthropic.Anthropic(api_key="sk-test", base_url="http://relay.test/face/claude-elr/anthropic",
                              http_client=httpx.Client(transport=httpx.MockTransport(handler)))

    class Agent(ClientLifecycleMixin):
        api_mode, provider, log_prefix, _disable_streaming = "anthropic_messages", "claude-elr", "", True

        def _capture_anthropic_response_headers(self, response):
            pass

    message = cch._dispatch_nonstreaming_api_request(
        Agent(), {"model": _MODEL, "max_tokens": 8, "messages": [{"role": "user", "content": "hi"}]},
        make_client=lambda *a, **k: sdk)
    assert seen == ["/face/claude-elr/anthropic/v1/messages"]
    assert message.content[0].text == "ok"
    assert message.pool_headers.get("x-pool-served-by") == "credit:sub-vps-6"
