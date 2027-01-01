"""Tests for OpenRouter variant tag preservation in model switching.

Regression test for GitHub PR #6088 / Discord report: OpenRouter model IDs
with variant suffixes like ``:free``, ``:extended``, ``:fast`` were being
mangled by the colon-to-slash conversion in model_switch.py Step c.

The fix: Step c now skips colon→slash conversion when the model name already
contains a forward slash (i.e. is already in ``vendor/model`` format), since
the colon is a variant tag, not a vendor separator.
"""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import pytest

from hermes_cli.model_switch import switch_model


# Shared mock context — skip network calls, credential resolution, catalog lookups
_MOCK_VALIDATION = {"accepted": True, "persist": True, "recognized": True, "message": None}


def _run_switch(raw_input: str, current_provider: str = "openrouter") -> str:
    """Run switch_model with mocked dependencies, return the resolved model name."""
    with patch("hermes_cli.model_switch.resolve_alias", return_value=None), \
         patch("hermes_cli.model_switch.list_provider_models", return_value=[]), \
         patch("hermes_cli.runtime_provider.resolve_runtime_provider",
               return_value={"api_key": "test", "base_url": "", "api_mode": "chat_completions"}), \
         patch("hermes_cli.models_validate.validate_requested_model", return_value=_MOCK_VALIDATION), \
         patch("hermes_cli.model_switch.get_model_info", return_value=None), \
         patch("hermes_cli.model_switch.get_model_capabilities", return_value=None), \
         patch("hermes_cli.models.detect_provider_for_model", return_value=None):
        result = switch_model(
            raw_input=raw_input,
            current_provider=current_provider,
            current_model="anthropic/claude-sonnet-4.6",
        )
        assert result.success, f"switch_model failed: {result.error_message}"
        return result.new_model


class TestVariantTagPreservation:
    """OpenRouter variant tags (:free, :extended, :fast) must survive model switching."""

    def test_slash_format_preserves_variant_tag(self):
        """Models already in vendor/model:tag format must not have their tag mangled."""
        model = "nvidia/nemotron-3-super-120b-a12b:free"
        assert _run_switch(model) == model

    def test_legacy_colon_format_converts_to_slash(self):
        """Legacy vendor:model (no slash) should still be converted to vendor/model."""
        result = _run_switch("nvidia:nemotron-3-super-120b-a12b")
        assert result == "nvidia/nemotron-3-super-120b-a12b"




class TestColonFormOffAggregators:
    """``provider:model`` must resolve exactly like ``provider/model`` on a non-aggregator
    current provider (#9748); an Ollama-style tag whose left side is not a provider is untouched."""

    def test_known_provider_colon_matches_slash_form(self):
        with patch("hermes_cli.model_switch.resolve_provider_full", return_value=None):
            colon = _run_switch("Alibaba:qwen3.6-plus", current_provider="alibaba")
            slash = _run_switch("Alibaba/qwen3.6-plus", current_provider="alibaba")
        assert colon == slash

    def test_non_provider_left_side_keeps_colon(self):
        with patch("hermes_cli.model_switch.resolve_provider_full", return_value=None):
            assert _run_switch("qwen3.5:4b", current_provider="alibaba") == "qwen3.5:4b"


@pytest.fixture
def local_server():
    """A model server on loopback, listing ``server.listed`` the LM Studio way and the OpenAI way."""
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            body = {"/api/v1/models": {"models": [{"type": "llm", "key": m} for m in server.listed]},
                    "/v1/models": {"data": [{"id": m} for m in server.listed]}}.get(self.path)
            body = server.answer or body
            raw = json.dumps(body or {}).encode()
            self.send_response(200 if body else 404)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.answer = None  # a reply to every request instead of the list
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()
    thread.join()


@pytest.mark.parametrize("provider", ["lmstudio", "vllm"])
@pytest.mark.parametrize("listed, typed", [
    ("qwen:7b", "qwen:7b"),  # an Ollama-style tag; ``qwen`` is also a name of the provider alibaba
    ("qwen/qwen3-coder-30b", "qwen:qwen3-coder-30b"),  # vendor:model shorthand keeps working
])
def test_a_local_server_gets_the_id_it_lists(local_server, monkeypatch, provider, listed, typed):
    local_server.listed = [listed]
    url = f"http://127.0.0.1:{local_server.server_port}/v1"
    monkeypatch.setenv("LM_BASE_URL", url)
    result = switch_model(typed, provider, "other", current_base_url=url, current_api_key="test-value")
    assert (result.success, result.target_provider, result.new_model) == (True, provider, listed), result.error_message


@pytest.mark.parametrize("provider", ["lmstudio", "ollama", "local", "custom", "vllm", "box", "listed", "local-mlx"])
@pytest.mark.parametrize("typed, selects", [  # Ollama models whose first word also names a provider
    ("solar:10.7b", "upstage"), ("nemotron:70b", "nvidia"), ("mistral:7b", "mistral")])
def test_a_tag_the_local_server_lists_is_not_a_provider(local_server, monkeypatch, provider, typed, selects):
    url = f"http://127.0.0.1:{local_server.server_port}/v1"
    monkeypatch.setenv("LM_BASE_URL", url)
    monkeypatch.setenv(f"{selects.upper()}_API_KEY", "test-value")
    providers = {"box": {"base_url": url, "api_key": "test-value"},
                 "mistral": {"base_url": "http://127.0.0.1:1/v1", "api_key": "test-value"}}  # models.dev is off in tests

    def switch(raw):
        result = switch_model(raw, provider, "other", current_base_url=url, current_api_key="test-value",
                              user_providers=providers, custom_providers=[
                                  {"name": name, "base_url": url, "api_key": "test-value"} for name in ("listed", "Local MLX")])
        return result.target_provider, result.new_model, result.base_url

    local_server.listed = [typed]
    assert switch(typed) == (provider, typed, url)
    assert switch(f"{selects}:other-model")[0] == selects
    local_server.listed = ["other:1b"]
    assert switch(typed)[0] == selects  # not on the server: still provider:model


@pytest.mark.parametrize("unusable", [{"data": None}, ["solar:10.7b"]])
def test_a_server_without_a_usable_list_does_not_stop_a_switch_away(local_server, monkeypatch, unusable):
    local_server.listed, local_server.answer = [], unusable
    monkeypatch.setenv("UPSTAGE_API_KEY", "test-value")
    result = switch_model("upstage:solar-pro3", "custom", "other", current_api_key="test-value",
                          current_base_url=f"http://127.0.0.1:{local_server.server_port}/v1")
    assert (result.success, result.target_provider) == (True, "upstage"), result.error_message


def test_a_listed_tag_is_not_sent_to_another_server(local_server, monkeypatch):
    """The session's server lists the tag, but ``custom`` is configured with a different address."""
    local_server.listed = ["solar:10.7b"]
    monkeypatch.setenv("UPSTAGE_API_KEY", "test-value")
    monkeypatch.setenv("CUSTOM_BASE_URL", "http://127.0.0.1:1/v1")
    result = switch_model("solar:10.7b", "custom", "other", current_api_key="test-value",
                          current_base_url=f"http://127.0.0.1:{local_server.server_port}/v1")
    assert "127.0.0.1:1/" not in result.base_url
