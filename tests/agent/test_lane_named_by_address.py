"""A client names its Claude lanes in config.yaml by address (t_fd2e93eb).

No plugin registers them there and the runtime runs them as ``custom``, so the ``providers:`` entry is all that says
whose relay an address is. The account in a reply is recorded for the plan lane and for the credit lane alike.
"""
import json
from types import SimpleNamespace

import pytest

from agent import chat_completion_helpers as cch
from agent import lane_facts as lf
from agent.fork_ext import relay_headers as rh

PLAN = "http://localhost:18818/anthropic"
CREDIT = "http://localhost:18821/face/claude-elr/anthropic"
ROUTE = "a" * 32


@pytest.fixture
def configure(tmp_path, monkeypatch):
    """Write config.yaml's ``providers:`` of a throwaway home; no Claude lane is registered."""
    from hermes_cli import auth

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(lf, "_homes", {})
    monkeypatch.setattr(auth, "PROVIDER_REGISTRY", {
        name: row for name, row in auth.PROVIDER_REGISTRY.items() if not name.startswith("claude-")})

    def write(**providers):
        entries = {name.replace("_", "-"): {"api_mode": "anthropic", **(e if isinstance(e, dict) else {"base_url": e})}
                   for name, e in providers.items()}
        (tmp_path / "config.yaml").write_text(json.dumps({"providers": entries}), encoding="utf-8")
        rh.reset_affinity_relay_origins()

    yield write
    rh.reset_affinity_relay_origins()


def _recorded(url, seat, provider="custom"):
    """``(sub_key, route_id)`` the ledger row of a reply from ``url`` gets."""
    headers = {"x-pool-served-by": seat, "x-pool-route-id": ROUTE}
    return (cch._route_identity(provider, headers, base_url=url)[0],
            cch._receipt_route_id(headers, rh.receipt_relay_class(provider, url)))


def test_each_lane_records_its_own_account(configure):
    configure(claude_alr=PLAN, claude_elr=CREDIT)
    assert _recorded(PLAN, "local") == ("local", ROUTE)
    assert _recorded(CREDIT, "credit:local") == ("credit:local", ROUTE)
    assert rh.messages_call_keeps_receipt("custom", PLAN) and rh.messages_call_keeps_receipt("custom", CREDIT)
    # A key of the other relay's kind is no account of this one.
    assert _recorded(PLAN, "credit:local")[0] is None
    assert _recorded(CREDIT, "local")[0] is None


def test_the_plan_lane_gets_its_relay_headers_and_the_credit_lane_none(configure):
    configure(claude_alr=PLAN, claude_elr=CREDIT)

    def sent(url):
        agent = SimpleNamespace(provider="custom", requested_provider="claude-alr", base_url=url, session_id="sid",
                                api_mode="anthropic_messages", platform="discord")
        return set(rh.merge_pool_capability_headers(agent, {"extra_headers": rh._pool_affinity_headers(agent)})["extra_headers"])

    assert sent(PLAN) == {"x-hermes-session", "x-hermes-lane", "x-hermes-lane-src", "x-hermes-accepts"}
    assert sent(CREDIT) == set()


@pytest.mark.parametrize("providers,url", [
    ({"my_proxy": PLAN}, PLAN),                                              # a name that is no lane
    ({"claude_alr": "http://localhost:9999/anthropic"}, PLAN),               # the lane, at another address
    ({"claude_alr": "https://relay.example/anthropic"}, "https://relay.example/anthropic"),   # not on this machine
    ({"claude_alr": "http://localhost.:18818/anthropic"}, PLAN),             # a DNS name, not this machine
    ({"claude_alr": {"base_url": PLAN, "enabled": False}}, PLAN),
])
def test_any_other_entry_vouches_for_no_account(configure, providers, url):
    configure(**providers)
    assert _recorded(url, "local") == (None, None)


def test_a_registered_lane_keeps_its_registered_address(configure, monkeypatch):
    from hermes_cli import auth

    configure(claude_alr="http://localhost:9999/anthropic")
    monkeypatch.setitem(auth.PROVIDER_REGISTRY, "claude-alr", SimpleNamespace(inference_base_url=PLAN))
    assert rh._provider_base_url("claude-alr") == PLAN
