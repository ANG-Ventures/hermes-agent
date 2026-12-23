"""The Anthropic-Messages listing probe carries the provider's headers, on its own listing URL only.

A pinned relay face (claude-alx-N) is minted by a plugin with ``default_headers`` holding
``x-hermes-pin-sub``; the relay answers ``/v1/models`` with that seat's own list only when the
header arrives. Without it the probe read the pooled list and ``/model`` warned "could not verify"
for a model the pinned seat serves (t_19c466c2).

Operator ruling (Apollo, after Prism 4bc27fe313ce and cc2e3fe5e13d): no host/origin comparison. The
headers ride only the GET whose URL string is the profile's ``base_url`` + the listing path; every
other URL the probe fetches (an alias's base_url, the other candidate, a redirect target) gets none.
"""

import http.server
import json
import threading
from unittest.mock import patch

from hermes_cli.models import validate_requested_model
from providers.base import ProviderProfile

PIN = "x-hermes-pin-sub"
BASE = "http://127.0.0.1:18818/anthropic"
OWN = BASE + "/v1/models"
POOLED = ["claude-fable-5"]
SEAT = ["claude-fable-5", "claude-mythos-5-2"]
SECRETS = {PIN: "sub-vps-26", "X-Relay-Token": "relay-only"}


def _profile(**fields):
    return ProviderProfile(name="claude-alx-26", **fields)


def _wire(*, profile, base_url=BASE, headers=None, answers=None):
    """Run validation through the REAL probe; record (url, headers) of every GET it makes."""
    seen: list = []

    def _get_json(url, timeout=None, headers=None, **_kw):
        seen.append((url, dict(headers or {})))
        if answers is not None and url not in answers:
            raise OSError("404")
        pinned = (headers or {}).get(PIN)
        return {"data": [{"id": m} for m in (SEAT if pinned else POOLED)]}

    with patch("hermes_cli.models._get_json", side_effect=_get_json), \
         patch("providers.get_provider_profile", return_value=profile):
        result = validate_requested_model("claude-mythos-5-2", "claude-alx-26", api_key="k",
                                          base_url=base_url, api_mode="anthropic_messages",
                                          headers=headers)
    return result, seen


def _carries(hdrs):
    return {k for k in SECRETS if k in hdrs}


def test_pinned_profile_listing_carries_pin_header():
    """(1) The base_url-built listing GET carries x-hermes-pin-sub, and the warning is gone."""
    profile = _profile(base_url=BASE, default_headers=dict(SECRETS))
    result, seen = _wire(profile=profile, answers={OWN})
    own = [h for u, h in seen if u == OWN]
    assert own and own[0].get(PIN) == "sub-vps-26" and own[0].get("x-api-key") == "k"
    assert result["recognized"] is True and result["message"] is None


def test_other_candidate_url_carries_no_provider_headers():
    """(2) The probe's other candidate (base/models) is fetched without the provider headers."""
    profile = _profile(base_url=BASE, default_headers=dict(SECRETS))
    _, seen = _wire(profile=profile, answers={OWN})
    others = [h for u, h in seen if u != OWN]
    assert others, seen
    assert all(not _carries(h) for h in others), others


def test_alias_at_another_base_url_gets_no_provider_headers():
    """(2) A direct alias keeps the provider name but swaps base_url: none of its GETs (including
    a DNS-equivalent spelling of the same host) carries the profile headers. No origin logic."""
    profile = _profile(base_url="http://relay.internal./anthropic", default_headers=dict(SECRETS))
    for other in ("http://relay.internal/anthropic", "https://attacker.example/anthropic",
                  "http://relay.internal.:80/anthropic"):
        _, seen = _wire(profile=profile, base_url=other)
        assert seen and all(not _carries(h) for _u, h in seen), (other, seen)


def test_caller_headers_also_only_on_the_owned_url():
    profile = _profile(base_url=BASE, default_headers={PIN: "sub-vps-5", "x-extra": "1"})
    _, seen = _wire(profile=profile, headers={PIN: "sub-vps-26"}, answers={OWN})
    own = dict(seen)[OWN]
    assert own[PIN] == "sub-vps-26" and own["x-extra"] == "1"
    _, seen = _wire(profile=profile, base_url="https://elsewhere.example/anthropic",
                    headers={PIN: "sub-vps-26"})
    assert all(PIN not in h and "x-extra" not in h for _u, h in seen)


def test_provider_without_extra_headers_probes_as_before():
    """(4) No profile headers and no caller headers: probe_api_models is called with exactly the
    pre-change arguments (no new kwarg), and the warning is unchanged."""
    calls: list = []

    def _probe(api_key, base_url, timeout=5.0, api_mode=None, **kw):
        calls.append(kw)
        return {"models": POOLED, "probed_url": OWN, "resolved_base_url": BASE + "/v1",
                "suggested_base_url": None, "used_fallback": True, "failure": None}

    for profile in (None, _profile(base_url=BASE, default_headers={}),
                    _profile(default_headers={PIN: "x"})):
        calls.clear()
        with patch("hermes_cli.models.probe_api_models", side_effect=_probe), \
             patch("providers.get_provider_profile", return_value=profile):
            result = validate_requested_model("claude-mythos-5-2", "claude-apr", api_key="k",
                                              base_url=BASE, api_mode="anthropic_messages")
        assert calls == [{}], profile
        assert result["recognized"] is False
        assert "could not verify `claude-mythos-5-2`" in result["message"]


class _Recorder(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        self.server.seen.append((self.path, {k.lower(): v for k, v in self.headers.items()}))
        target = getattr(self.server, "redirect_to", None)
        if target and self.path.endswith("/v1/models"):
            self.send_response(302)
            self.send_header("Location", target)
            self.end_headers()
            return
        if target is None and self.path.endswith("/v1/models"):
            body = json.dumps({"data": [{"id": m} for m in SEAT]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()


def _serve():
    srv = http.server.HTTPServer(("127.0.0.1", 0), _Recorder)
    srv.seen = []
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def test_redirect_from_owned_listing_to_other_host_drops_provider_headers():
    """(3) Real sockets: the owned listing 302s to another origin; the provider headers do not
    follow (the probe's existing credential redirect policy)."""
    other, relay = _serve(), _serve()
    try:
        relay.redirect_to = f"http://localhost:{other.server_port}/v1/models"
        base = f"http://127.0.0.1:{relay.server_port}/anthropic"
        profile = _profile(base_url=base, default_headers=dict(SECRETS))
        with patch("providers.get_provider_profile", return_value=profile):
            validate_requested_model("claude-mythos-5-2", "claude-alx-26", api_key="k",
                                     base_url=base, api_mode="anthropic_messages")
        owned = [h for p, h in relay.seen if p == "/anthropic/v1/models"]
        assert owned and owned[0].get(PIN.lower()) == "sub-vps-26"
        assert other.seen, "redirect not followed at all"
        for _p, h in other.seen:
            assert PIN.lower() not in h and "x-relay-token" not in h and "x-api-key" not in h, h
    finally:
        other.shutdown()
        relay.shutdown()
