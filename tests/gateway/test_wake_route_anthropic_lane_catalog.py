"""t_6fc2d7de: a slot-name wake override on an Anthropic-wire relay lane.

claude-alr's base URL ends in ``/anthropic``; its relay lists models at ``/anthropic/v1/models`` and
answers 404 at ``/anthropic/models``. The default ``fetch_models`` asked the second, so the model
registry read every id on that lane as ``unverifiable`` and each override ran on the parent.
Real HTTP, the real registry and the real route; only the profile lookup and its key are supplied.
"""
from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

import pytest

from gateway import kanban_wake_child_route as wcr
from hermes_cli import model_registry, models
from providers.base import ProviderProfile

SLOTS = {"opus": "claude-opus-5-6", "gone": "claude-gone-1"}
LISTED = ("claude-fable-5-2", "claude-opus-5-6")


class _Relay(BaseHTTPRequestHandler):
    def do_GET(self):
        found = self.path in ("/anthropic/v1/models", "/v1/models")
        self.send_response(200 if found else 404)
        self.end_headers()
        self.wfile.write(json.dumps(
            {"data": [{"id": i} for i in LISTED]} if found else {"error": "not found"}).encode())

    def log_message(self, format, *args):
        pass


@pytest.fixture
def lane(monkeypatch):
    """``lane(name, path, api_mode)`` serves ``name`` from a relay on this machine."""
    server = HTTPServer(("127.0.0.1", 0), _Relay)
    Thread(target=server.serve_forever, daemon=True).start()
    profiles: dict[str, ProviderProfile] = {}

    def add(name, path, api_mode):
        base = f"http://127.0.0.1:{server.server_address[1]}{path}"
        profiles[name] = ProviderProfile(
            name=name, api_mode=api_mode, base_url=base, auth_type="api_key",
            fallback_models=tuple(f"{name}/{i}" for i in LISTED))

    monkeypatch.setenv("HERMES_MODEL_REGISTRY_LIVE", "1")
    monkeypatch.setattr("providers.get_provider_profile", lambda name, *a, **k: profiles.get(name))
    monkeypatch.setattr(models, "_api_key_credentials", lambda name: ("k", profiles[name].base_url))
    monkeypatch.setattr(model_registry, "slot_view", lambda: dict(SLOTS))
    monkeypatch.setattr(wcr, "read_provider_routing", lambda: None)
    model_registry.clear_catalog_memo()
    yield add
    model_registry.clear_catalog_memo()
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize("name, path, api_mode", [
    ("claude-alr", "/anthropic", "anthropic_messages"),
    ("claude-dtlr", "/v1", "chat_completions"),
])
def test_slot_override_runs_on_the_home_lane_and_an_unlisted_model_is_refused(lane, name, path, api_mode):
    lane(name, path, api_mode)

    route = wcr.resolve_route("opus", name, source="session", delegation_cfg={})
    assert (route["model"], route["provider"]) == ("claude-opus-5-6", name)

    with pytest.raises(wcr.Unusable, match=f"^unknown: claude-gone-1 on {name}$"):
        wcr.resolve_route("gone", name, source="session", delegation_cfg={})


def test_a_lane_whose_list_cannot_be_read_still_refuses_the_override(lane):
    lane("claude-alr", "/nowhere", "anthropic_messages")
    with pytest.raises(wcr.Unusable, match="^unverifiable: "):
        wcr.resolve_route("opus", "claude-alr", source="session", delegation_cfg={})
