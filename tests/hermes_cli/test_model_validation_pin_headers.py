"""The Anthropic-Messages listing probe carries the active provider's request headers.

A pinned relay face (claude-alx-N) is minted by a plugin with ``default_headers`` holding
``x-hermes-pin-sub``; the relay answers ``/v1/models`` with that seat's own list only when the
header arrives. Without it the probe read the pooled list and ``/model`` warned "could not verify"
for a model the pinned seat serves (t_19c466c2).
"""

from types import SimpleNamespace
from unittest.mock import patch

from hermes_cli.models import validate_requested_model

PIN = "x-hermes-pin-sub"
BASE = "http://127.0.0.1:18818/anthropic"
POOLED = ["claude-fable-5"]
SEAT = ["claude-fable-5", "claude-mythos-5-2"]


def _listing_by_pin(calls):
    """Fake relay: the pinned listing names the seat's models, the unpinned one the pool's."""
    def _probe(api_key, base_url, timeout=5.0, api_mode=None, request_headers=None):
        calls.append(request_headers)
        pinned = bool(request_headers and request_headers.get(PIN))
        return {"models": SEAT if pinned else POOLED, "probed_url": f"{BASE}/v1/models",
                "resolved_base_url": f"{BASE}/v1", "suggested_base_url": None,
                "used_fallback": True, "failure": None}
    return _probe


def _validate(provider, *, headers=None, profile=None, model="claude-mythos-5-2", base_url=BASE):
    calls: list = []
    with patch("hermes_cli.models.probe_api_models", side_effect=_listing_by_pin(calls)), \
         patch("providers.get_provider_profile", return_value=profile):
        result = validate_requested_model(model, provider, api_key="k", base_url=base_url,
                                          api_mode="anthropic_messages", headers=headers)
    return result, calls


def test_caller_headers_reach_the_probe():
    result, calls = _validate("claude-alx-26", headers={PIN: "sub-vps-26"})
    assert calls == [{PIN: "sub-vps-26"}]
    assert result["accepted"] is True and result["recognized"] is True
    assert result["message"] is None


def test_minted_pin_profile_headers_reach_the_probe():
    """claude-alx-N is not in config.yaml: the caller passes no headers, the profile has them."""
    profile = SimpleNamespace(base_url=BASE, default_headers={PIN: "sub-vps-26"})
    result, calls = _validate("claude-alx-26", profile=profile)
    assert calls == [{PIN: "sub-vps-26"}]
    assert result["message"] is None
    assert result["recognized"] is True


def test_caller_header_wins_over_profile_header():
    profile = SimpleNamespace(base_url=BASE, default_headers={PIN: "sub-vps-5", "x-extra": "1"})
    _, calls = _validate("claude-alx-26", headers={PIN: "sub-vps-26"}, profile=profile)
    assert calls == [{PIN: "sub-vps-26", "x-extra": "1"}]


def test_unpinned_provider_probes_as_before():
    """No caller headers and no profile headers: request_headers stays None, as before the fix."""
    result, calls = _validate("claude-apr", profile=SimpleNamespace(base_url=BASE, default_headers={}))
    assert calls == [None]
    assert result["accepted"] is True and result["recognized"] is False
    assert "could not verify `claude-mythos-5-2`" in result["message"]

    _, calls = _validate("claude-apr", profile=None, model="claude-fable-5")
    assert calls == [None]


def test_probe_sends_pin_header_on_the_wire():
    """End to end through the real probe: the pin header is on the GET the relay receives."""
    seen: list = []

    def _get_json(url, timeout=None, headers=None, **_kw):
        seen.append(dict(headers or {}))
        return {"data": [{"id": m} for m in (SEAT if (headers or {}).get(PIN) else POOLED)]}

    profile = SimpleNamespace(base_url=BASE, default_headers={PIN: "sub-vps-26"})
    with patch("hermes_cli.models._get_json", side_effect=_get_json), \
         patch("providers.get_provider_profile", return_value=profile):
        result = validate_requested_model("claude-mythos-5-2", "claude-alx-26", api_key="k",
                                          base_url=BASE, api_mode="anthropic_messages")
    assert seen and seen[0].get(PIN) == "sub-vps-26"
    assert seen[0].get("x-api-key") == "k"
    assert result["message"] is None


def test_profile_headers_never_leave_the_profile_origin():
    """A direct alias keeps the provider name but points elsewhere: the profile's (secret-bearing)
    headers must not ride the probe to that other origin (Prism 4bc27fe313ce)."""
    profile = SimpleNamespace(base_url="https://relay.internal/anthropic",
                              default_headers={"X-Relay-Token": "relay-only", PIN: "sub-vps-26"})
    for other in ("https://attacker.example/anthropic", "http://relay.internal/anthropic",
                  "https://relay.internal:8443/anthropic"):
        _, calls = _validate("claude-alx-26", profile=profile, base_url=other)
        assert calls == [None], other
    _, calls = _validate("claude-alx-26", profile=profile, base_url="https://relay.internal:443/other")
    assert calls == [{"X-Relay-Token": "relay-only", PIN: "sub-vps-26"}]


def test_profile_without_base_url_sends_no_profile_headers():
    profile = SimpleNamespace(default_headers={PIN: "sub-vps-26"})
    _, calls = _validate("claude-alx-26", profile=profile)
    assert calls == [None]
