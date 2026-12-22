"""Tests for _query_local_context_length and the local server fallback in
get_model_context_length.

All tests use synthetic inputs — no filesystem or live server required.
"""

from unittest.mock import MagicMock, patch

import pytest



@pytest.fixture(autouse=True)
def _clear_local_ctx_probe_cache():
    """Reset the in-process local-probe TTL cache around every test.

    _query_local_context_length memoizes probes per (model, base_url) for a
    short TTL to bound the probe rate on hot paths. In tests that mock httpx
    to return different responses for the same (model, base_url), a stale
    cache entry would leak across cases — clear it before and after each test.
    """
    import agent.model_metadata as _mm

    _mm._LOCAL_CTX_PROBE_CACHE.clear()
    yield
    _mm._LOCAL_CTX_PROBE_CACHE.clear()



# ---------------------------------------------------------------------------
# _query_local_context_length — unit tests with mocked httpx
# ---------------------------------------------------------------------------

class TestQueryLocalContextLengthOllama:
    """_query_local_context_length with server_type == 'ollama'."""

    def _make_resp(self, status_code, body):
        resp = MagicMock()
        resp.status_code = status_code
        resp.json.return_value = body
        return resp


    def test_ollama_parameters_num_ctx(self):
        """Falls back to num_ctx in parameters string when model_info lacks context_length."""
        from agent.model_metadata import _query_local_context_length

        show_resp = self._make_resp(200, {
            "model_info": {},
            "parameters": "num_ctx 32768\ntemperature 0.7\n"
        })
        models_resp = self._make_resp(404, {})

        client_mock = MagicMock()
        client_mock.__enter__ = lambda s: client_mock
        client_mock.__exit__ = MagicMock(return_value=False)
        client_mock.post.return_value = show_resp
        client_mock.get.return_value = models_resp

        with patch("agent.model_metadata.detect_local_server_type", return_value="ollama"), \
             patch("httpx.Client", return_value=client_mock):
            result = _query_local_context_length("some-model", "http://localhost:11434/v1")

        assert result == 32768


    def test_ollama_show_404_falls_through(self):
        """When /api/show returns 404, falls through to /v1/models/{model}."""
        from agent.model_metadata import _query_local_context_length

        show_resp = self._make_resp(404, {})
        model_detail_resp = self._make_resp(200, {"max_model_len": 65536})

        client_mock = MagicMock()
        client_mock.__enter__ = lambda s: client_mock
        client_mock.__exit__ = MagicMock(return_value=False)
        client_mock.post.return_value = show_resp
        client_mock.get.return_value = model_detail_resp

        with patch("agent.model_metadata.detect_local_server_type", return_value="ollama"), \
             patch("httpx.Client", return_value=client_mock):
            result = _query_local_context_length("some-model", "http://localhost:11434/v1")

        assert result == 65536


class TestQueryLocalContextLengthVllm:
    """_query_local_context_length with vLLM-style /v1/models/{model} response."""

    def _make_resp(self, status_code, body):
        resp = MagicMock()
        resp.status_code = status_code
        resp.json.return_value = body
        return resp

    def test_vllm_max_model_len(self):
        """Reads max_model_len from /v1/models/{model} response."""
        from agent.model_metadata import _query_local_context_length

        detail_resp = self._make_resp(200, {"id": "omnicoder-9b", "max_model_len": 100000})
        list_resp = self._make_resp(404, {})

        client_mock = MagicMock()
        client_mock.__enter__ = lambda s: client_mock
        client_mock.__exit__ = MagicMock(return_value=False)
        client_mock.post.return_value = self._make_resp(404, {})
        client_mock.get.return_value = detail_resp

        with patch("agent.model_metadata.detect_local_server_type", return_value="vllm"), \
             patch("httpx.Client", return_value=client_mock):
            result = _query_local_context_length("omnicoder-9b", "http://localhost:8000/v1")

        assert result == 100000

    def test_vllm_context_length_key(self):
        """Reads context_length from /v1/models/{model} response."""
        from agent.model_metadata import _query_local_context_length

        detail_resp = self._make_resp(200, {"id": "some-model", "context_length": 32768})

        client_mock = MagicMock()
        client_mock.__enter__ = lambda s: client_mock
        client_mock.__exit__ = MagicMock(return_value=False)
        client_mock.post.return_value = self._make_resp(404, {})
        client_mock.get.return_value = detail_resp

        with patch("agent.model_metadata.detect_local_server_type", return_value="vllm"), \
             patch("httpx.Client", return_value=client_mock):
            result = _query_local_context_length("some-model", "http://localhost:8000/v1")

        assert result == 32768

    def test_anthropic_passthrough_reads_max_input_tokens_not_max_tokens(self):
        """Regression: an Anthropic-style /v1/models/{id} passthrough returns
        `max_input_tokens` (the context window) AND `max_tokens` (the max OUTPUT
        tokens). The resolver must read max_input_tokens, never max_tokens —
        reading max_tokens collapsed a 1M-context model to its 128K output cap
        and triggered premature auto-compaction (~96K on a 1M model)."""
        from agent.model_metadata import _query_local_context_length

        # Shape mirrors the fleet's Claude proxy passthrough of GET
        # /v1/models/claude-fable-5.
        detail_resp = self._make_resp(200, {
            "type": "model",
            "id": "claude-fable-5",
            "display_name": "Claude Fable 5",
            "max_input_tokens": 1000000,   # context window
            "max_tokens": 128000,          # max OUTPUT tokens — must be ignored here
        })

        client_mock = MagicMock()
        client_mock.__enter__ = lambda s: client_mock
        client_mock.__exit__ = MagicMock(return_value=False)
        client_mock.post.return_value = self._make_resp(404, {})
        client_mock.get.return_value = detail_resp

        with patch("agent.model_metadata.detect_local_server_type", return_value="vllm"), \
             patch("httpx.Client", return_value=client_mock):
            result = _query_local_context_length("claude-fable-5", "http://localhost:18801/anthropic")

        assert result == 1000000, (
            f"must read max_input_tokens (context), not max_tokens (output); got {result}"
        )

    def test_models_list_ignores_max_tokens_output_cap(self):
        """Same guard on the /v1/models LIST branch: max_tokens (output) must
        not be mistaken for the context window."""
        from agent.model_metadata import _query_local_context_length

        detail_miss = self._make_resp(404, {})
        list_resp = self._make_resp(200, {"data": [
            {"id": "claude-fable-5", "max_input_tokens": 1000000, "max_tokens": 128000},
        ]})

        client_mock = MagicMock()
        client_mock.__enter__ = lambda s: client_mock
        client_mock.__exit__ = MagicMock(return_value=False)
        client_mock.post.return_value = self._make_resp(404, {})
        # first GET is /v1/models/{model} (miss), second is /v1/models (list)
        client_mock.get.side_effect = [detail_miss, list_resp]

        with patch("agent.model_metadata.detect_local_server_type", return_value="vllm"), \
             patch("httpx.Client", return_value=client_mock):
            result = _query_local_context_length("claude-fable-5", "http://localhost:18801/anthropic")

        assert result == 1000000, f"list branch must ignore max_tokens output cap; got {result}"

    def test_detail_branch_reads_context_window_not_output_cap(self):
        """A payload carrying BOTH a context window and an output cap must
        resolve to the context window.

        An OpenAI-compatible ``/v1/models/{id}`` passthrough (LiteLLM, an
        Anthropic-compat shim, a cloud proxy) returns ``max_input_tokens`` —
        the context window — alongside ``max_tokens``, the max *output*
        tokens.  Reading ``max_tokens`` collapses a 1M-context model to its
        128K output cap and drives premature auto-compaction.

        Contract asserted: when a describe payload contains both classes of
        key, the resolver returns the ``_CONTEXT_LENGTH_KEYS`` value, never
        the ``_MAX_COMPLETION_KEYS`` one.
        """
        from agent.model_metadata import _query_local_context_length

        detail_resp = self._make_resp(200, {
            "type": "model",
            "id": "some-model",
            "max_input_tokens": 1000000,   # context window
            "max_tokens": 128000,          # max OUTPUT tokens — not a window
        })

        client_mock = MagicMock()
        client_mock.__enter__ = lambda s: client_mock
        client_mock.__exit__ = MagicMock(return_value=False)
        client_mock.post.return_value = self._make_resp(404, {})
        client_mock.get.return_value = detail_resp

        with patch("agent.model_metadata.detect_local_server_type", return_value="vllm"), \
             patch("httpx.Client", return_value=client_mock):
            result = _query_local_context_length("some-model", "http://localhost:8000/v1")

        assert result == 1000000, (
            f"must resolve the context window, not the output cap; got {result}"
        )

    def test_list_branch_reads_context_window_not_output_cap(self):
        """Same contract on the sibling ``/v1/models`` LIST branch.

        Both probe branches must share one definition of "context window";
        fixing only the detail branch would leave the identical bug reachable
        whenever the per-model describe endpoint 404s.
        """
        from agent.model_metadata import _query_local_context_length

        detail_miss = self._make_resp(404, {})
        list_resp = self._make_resp(200, {"data": [
            {"id": "some-model", "max_input_tokens": 1000000, "max_tokens": 128000},
        ]})

        client_mock = MagicMock()
        client_mock.__enter__ = lambda s: client_mock
        client_mock.__exit__ = MagicMock(return_value=False)
        client_mock.post.return_value = self._make_resp(404, {})
        # first GET is /v1/models/{model} (miss), second is /v1/models (list)
        client_mock.get.side_effect = [detail_miss, list_resp]

        with patch("agent.model_metadata.detect_local_server_type", return_value="vllm"), \
             patch("httpx.Client", return_value=client_mock):
            result = _query_local_context_length("some-model", "http://localhost:8000/v1")

        assert result == 1000000, (
            f"list branch must resolve the context window, not the output cap; got {result}"
        )

    def test_probe_agrees_with_the_module_key_vocabulary(self):
        """Invariant: the probe's notion of a context window is the module's.

        ``_CONTEXT_LENGTH_KEYS`` / ``_MAX_COMPLETION_KEYS`` are the single
        source of truth for this distinction.  Asserting the relation (rather
        than a frozen key list) keeps the guard correct as the vocabulary
        grows, and fails if a probe branch ever re-hardcodes its own keys.
        """
        from agent import model_metadata as mm

        assert "max_tokens" in mm._MAX_COMPLETION_KEYS
        assert "max_tokens" not in mm._CONTEXT_LENGTH_KEYS
        # No key may be classified as both a window and an output cap.
        assert not (set(mm._CONTEXT_LENGTH_KEYS) & set(mm._MAX_COMPLETION_KEYS))

        # Every context key the module recognises is honoured by the flat
        # reader the probe branches use, and no completion key ever is.
        for key in mm._CONTEXT_LENGTH_KEYS:
            assert mm._extract_flat_context_length({key: 123456}) == 123456, key
        for key in mm._MAX_COMPLETION_KEYS:
            assert mm._extract_flat_context_length({key: 123456}) is None, key


class TestQueryLocalContextLengthModelsList:
    """_query_local_context_length: falls back to /v1/models list."""

    def _make_resp(self, status_code, body):
        resp = MagicMock()
        resp.status_code = status_code
        resp.json.return_value = body
        return resp

    def test_models_list_max_model_len(self):
        """Finds context length for model in /v1/models list."""
        from agent.model_metadata import _query_local_context_length

        list_resp = self._make_resp(200, {
            "data": [
                {"id": "other-model", "max_model_len": 4096},
                {"id": "omnicoder-9b", "max_model_len": 131072},
            ]
        })

        client_mock = MagicMock()
        client_mock.__enter__ = lambda s: client_mock
        client_mock.__exit__ = MagicMock(return_value=False)
        client_mock.post.return_value = self._make_resp(404, {})
        client_mock.get.return_value = list_resp

        with patch("agent.model_metadata.detect_local_server_type", return_value=None), \
             patch("httpx.Client", return_value=client_mock):
            result = _query_local_context_length("omnicoder-9b", "http://localhost:1234")

        assert result == 131072

    def test_models_list_model_not_found_returns_none(self):
        """Returns None when the model is absent from a multi-model /v1/models
        list. (Single-model servers are accepted even when the configured name
        doesn't match the reported id — see the llama.cpp tests below.)"""
        from agent.model_metadata import _query_local_context_length

        list_resp = self._make_resp(200, {
            "data": [
                {"id": "other-model", "max_model_len": 4096},
                {"id": "yet-another-model", "max_model_len": 8192},
            ]
        })

        client_mock = MagicMock()
        client_mock.__enter__ = lambda s: client_mock
        client_mock.__exit__ = MagicMock(return_value=False)
        client_mock.post.return_value = self._make_resp(404, {})
        client_mock.get.return_value = list_resp

        with patch("agent.model_metadata.detect_local_server_type", return_value=None), \
             patch("httpx.Client", return_value=client_mock):
            result = _query_local_context_length("omnicoder-9b", "http://localhost:1234")

        assert result is None

    def test_models_list_llamacpp_meta_n_ctx_sole_model(self):
        """llama.cpp nests the runtime context under meta.n_ctx and serves a
        single model whose id (a GGUF path) doesn't match the configured name.

        The sole model should be accepted and meta.n_ctx read, instead of
        returning None and falling back to a family default (e.g. qwen=131072).
        """
        from agent.model_metadata import _query_local_context_length

        detail_resp = self._make_resp(404, {})
        list_resp = self._make_resp(200, {
            "data": [
                {
                    "id": "/app/models/qwen3.6-35b.gguf",
                    "meta": {"n_ctx": 256000, "n_ctx_train": 262144},
                }
            ]
        })

        def side_effect(url, **kwargs):
            # Unrecognised server (None): the detail probe is skipped, so /v1/models
            # is the first and only GET (#25848).
            return list_resp  # /v1/models

        client_mock = MagicMock()
        client_mock.__enter__ = lambda s: client_mock
        client_mock.__exit__ = MagicMock(return_value=False)
        client_mock.post.return_value = self._make_resp(404, {})
        client_mock.get.side_effect = side_effect

        with patch("agent.model_metadata.detect_local_server_type", return_value=None), \
             patch("httpx.Client", return_value=client_mock):
            result = _query_local_context_length("qwen3.6-35b", "http://localhost:8080")

        assert result == 256000

    def test_models_list_llamacpp_prefers_runtime_n_ctx_over_train(self):
        """Runtime n_ctx (256000) is preferred over n_ctx_train (262144),
        since the server can only actually serve the runtime value."""
        from agent.model_metadata import _query_local_context_length

        detail_resp = self._make_resp(404, {})
        list_resp = self._make_resp(200, {
            "data": [
                {"id": "/app/models/m.gguf", "meta": {"n_ctx": 256000, "n_ctx_train": 262144}}
            ]
        })

        def side_effect(url, **kwargs):
            # Unrecognised server (None): the detail probe is skipped (#25848).
            return list_resp

        client_mock = MagicMock()
        client_mock.__enter__ = lambda s: client_mock
        client_mock.__exit__ = MagicMock(return_value=False)
        client_mock.post.return_value = self._make_resp(404, {})
        client_mock.get.side_effect = side_effect

        with patch("agent.model_metadata.detect_local_server_type", return_value=None), \
             patch("httpx.Client", return_value=client_mock):
            result = _query_local_context_length("m", "http://localhost:8080")

        assert result == 256000


class TestContextLengthFromModelPayload:
    """Anthropic / Anthropic-proxy model objects expose max_input_tokens
    (context window) and max_tokens (max OUTPUT). The local probe must not
    treat max_tokens as the context window."""


    def test_prefers_max_model_len_over_max_tokens(self):
        from agent.model_metadata import _context_length_from_model_payload

        payload = {"id": "local-model", "max_model_len": 131072, "max_tokens": 4096}
        assert _context_length_from_model_payload(payload) == 131072

    def test_falls_back_to_max_tokens_when_no_input_window_field(self):
        from agent.model_metadata import _context_length_from_model_payload

        # Some OpenAI-compat servers only expose max_tokens for the window.
        payload = {"id": "odd-server", "max_tokens": 65536}
        assert _context_length_from_model_payload(payload) == 65536

    def test_returns_none_for_empty_payload(self):
        from agent.model_metadata import _context_length_from_model_payload

        assert _context_length_from_model_payload({}) is None
        assert _context_length_from_model_payload(None) is None  # type: ignore[arg-type]


class TestQueryLocalContextLengthAnthropicProxy:
    """Local Anthropic-compatible reverse proxies (e.g. 127.0.0.1:47821)
    return Anthropic-shaped /v1/models entries. The probe must read
    max_input_tokens, not max_tokens."""

    def _make_resp(self, status_code, body):
        resp = MagicMock()
        resp.status_code = status_code
        resp.json.return_value = body
        return resp

    def test_models_list_prefers_max_input_tokens(self):
        from agent.model_metadata import _query_local_context_length

        detail_resp = self._make_resp(404, {})
        list_resp = self._make_resp(200, {
            "data": [
                {
                    "type": "model",
                    "id": "claude-fable-5",
                    "display_name": "Claude Fable 5",
                    "max_input_tokens": 1_000_000,
                    "max_tokens": 128_000,
                },
                {
                    "type": "model",
                    "id": "claude-haiku-4-5-20251001",
                    "max_input_tokens": 200_000,
                    "max_tokens": 64_000,
                },
            ]
        })

        def side_effect(url, **kwargs):
            # Unrecognised server (None): the detail probe is skipped (#25848).
            return list_resp  # /v1/models

        client_mock = MagicMock()
        client_mock.__enter__ = lambda s: client_mock
        client_mock.__exit__ = MagicMock(return_value=False)
        client_mock.post.return_value = self._make_resp(404, {})
        client_mock.get.side_effect = side_effect

        with patch("agent.model_metadata.detect_local_server_type", return_value=None), \
             patch("httpx.Client", return_value=client_mock):
            result = _query_local_context_length(
                "claude-fable-5", "http://127.0.0.1:47821"
            )

        assert result == 1_000_000, (
            f"Expected max_input_tokens (1M), got {result}. "
            "If Hermes uses Anthropic max_tokens (128k), compression fires ~8x early."
        )

    def test_model_detail_prefers_max_input_tokens(self):
        from agent.model_metadata import _query_local_context_length

        detail_resp = self._make_resp(200, {
            "type": "model",
            "id": "claude-fable-5",
            "max_input_tokens": 1_000_000,
            "max_tokens": 128_000,
        })

        client_mock = MagicMock()
        client_mock.__enter__ = lambda s: client_mock
        client_mock.__exit__ = MagicMock(return_value=False)
        client_mock.post.return_value = self._make_resp(404, {})
        client_mock.get.return_value = detail_resp

        with patch("agent.model_metadata.detect_local_server_type", return_value="vllm"), \
             patch("httpx.Client", return_value=client_mock):
            result = _query_local_context_length(
                "claude-fable-5", "http://127.0.0.1:47821/v1"
            )

        assert result == 1_000_000


class TestQueryLocalContextLengthLmStudio:
    """_query_local_context_length with LM Studio native /api/v1/models response."""

    def _make_resp(self, status_code, body):
        resp = MagicMock()
        resp.status_code = status_code
        resp.json.return_value = body
        return resp

    def _make_client(self, native_resp, detail_resp, list_resp):
        """Build a mock httpx.Client with sequenced GET responses."""
        client_mock = MagicMock()
        client_mock.__enter__ = lambda s: client_mock
        client_mock.__exit__ = MagicMock(return_value=False)
        client_mock.post.return_value = self._make_resp(404, {})

        responses = [native_resp, detail_resp, list_resp]
        call_idx = [0]

        def get_side_effect(url, **kwargs):
            idx = call_idx[0]
            call_idx[0] += 1
            if idx < len(responses):
                return responses[idx]
            return self._make_resp(404, {})

        client_mock.get.side_effect = get_side_effect
        return client_mock

    def test_lmstudio_exact_key_match(self):
        """Resolves loaded ctx when key matches exactly."""
        from agent.model_metadata import _query_local_context_length

        native_resp = self._make_resp(200, {
            "models": [
                {"key": "nvidia/nvidia-nemotron-super-49b-v1",
                 "id": "nvidia/nvidia-nemotron-super-49b-v1",
                 "max_context_length": 1_048_576,
                 "loaded_instances": [{"config": {"context_length": 131072}}]},
            ]
        })
        client_mock = self._make_client(
            native_resp,
            self._make_resp(404, {}),
            self._make_resp(404, {}),
        )

        with patch("agent.model_metadata.detect_local_server_type", return_value="lm-studio"), \
             patch("httpx.Client", return_value=client_mock):
            result = _query_local_context_length(
                "nvidia/nvidia-nemotron-super-49b-v1", "http://192.168.1.22:1234/v1"
            )

        assert result == 131072





    def test_lmstudio_native_api_base_url_is_not_doubled(self):
        from agent.model_metadata import _query_local_context_length

        native_resp = self._make_resp(200, {
            "models": [
                {
                    "key": "publisher/model-a",
                    "id": "publisher/model-a",
                    "loaded_instances": [{"config": {"context_length": 32768}}],
                },
            ]
        })
        client_mock = self._make_client(
            native_resp,
            self._make_resp(404, {}),
            self._make_resp(404, {}),
        )

        with patch("agent.model_metadata.detect_local_server_type", return_value="lm-studio"), \
             patch("httpx.Client", return_value=client_mock):
            result = _query_local_context_length("publisher/model-a", "http://localhost:1234/api/v1")

        assert result == 32768
        assert client_mock.get.call_args_list[0].args[0] == "http://127.0.0.1:1234/api/v1/models"


class TestDetectLocalServerTypeAuth:
    @staticmethod
    def _lmstudio_resp():
        """A 200 whose body is genuinely LM Studio-native (carries the marker
        fields detect_local_server_type now requires — a bare 200 is no longer
        sufficient, so these tests must return a real LM Studio shape)."""
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {
            "data": [{"id": "publisher/model-a", "type": "llm", "state": "loaded",
                      "max_context_length": 32768, "loaded_instances": []}]
        }
        return resp

    def test_passes_bearer_token_to_probe_requests(self):
        from agent.model_metadata import detect_local_server_type

        resp = self._lmstudio_resp()

        client_mock = MagicMock()
        client_mock.__enter__ = lambda s: client_mock
        client_mock.__exit__ = MagicMock(return_value=False)
        client_mock.get.return_value = resp

        with patch("httpx.Client", return_value=client_mock) as mock_client:
            result = detect_local_server_type("http://localhost:1234/v1", api_key="lm-token")

        assert result == "lm-studio"
        assert mock_client.call_args.kwargs["headers"] == {
            "Authorization": "Bearer lm-token"
        }

    def test_native_api_base_url_is_not_doubled(self):
        from agent.model_metadata import detect_local_server_type

        resp = self._lmstudio_resp()

        client_mock = MagicMock()
        client_mock.__enter__ = lambda s: client_mock
        client_mock.__exit__ = MagicMock(return_value=False)
        client_mock.get.return_value = resp

        result = None
        with patch("httpx.Client", return_value=client_mock):
            result = detect_local_server_type("http://localhost:1234/api/v1")

        assert result == "lm-studio"
        assert client_mock.get.call_args_list[0].args[0] == "http://127.0.0.1:1234/api/v1/models"


class TestDetectLocalServerTypeLocalhostIPv4:
    """detect_local_server_type should resolve localhost to 127.0.0.1."""

    def test_localhost_resolved_to_ipv4(self):
        """Probes should use 127.0.0.1, not localhost, to avoid IPv6 timeout."""
        from agent.model_metadata import detect_local_server_type

        resp = MagicMock()
        resp.status_code = 200

        client_mock = MagicMock()
        client_mock.__enter__ = lambda s: client_mock
        client_mock.__exit__ = MagicMock(return_value=False)
        client_mock.get.return_value = resp

        with patch("httpx.Client", return_value=client_mock):
            detect_local_server_type("http://localhost:8317/v1")

        for call in client_mock.get.call_args_list:
            url = call[0][0]
            assert "localhost" not in url, f"Probe URL still uses localhost: {url}"
            assert "127.0.0.1" in url

    def test_non_localhost_urls_unchanged(self):
        """Non-localhost URLs should not be modified."""
        from agent.model_metadata import detect_local_server_type

        client_mock = MagicMock()
        client_mock.__enter__ = lambda s: client_mock
        client_mock.__exit__ = MagicMock(return_value=False)
        resp = MagicMock()
        resp.status_code = 404
        client_mock.get.return_value = resp

        with patch("httpx.Client", return_value=client_mock):
            detect_local_server_type("http://192.168.1.100:8080")

        for call in client_mock.get.call_args_list:
            url = call[0][0]
            assert "192.168.1.100" in url



class TestFetchEndpointModelMetadataLmStudio:
    """fetch_endpoint_model_metadata should use LM Studio's native models endpoint."""

    def _make_resp(self, body):
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = body
        return resp

    def test_uses_native_models_endpoint_only(self):
        from agent.model_metadata import fetch_endpoint_model_metadata

        native_resp = self._make_resp(
            {
                "models": [
                    {
                        "key": "lmstudio-community/Qwen3.5-27B-GGUF/Qwen3.5-27B-Q8_0.gguf",
                        "id": "lmstudio-community/Qwen3.5-27B-GGUF/Qwen3.5-27B-Q8_0.gguf",
                        "max_context_length": 1_048_576,
                        "loaded_instances": [
                            {"config": {"context_length": 131072}}
                        ],
                    }
                ]
            }
        )

        with patch("agent.model_metadata.detect_local_server_type", return_value="lm-studio"), \
             patch("agent.model_metadata_http.get", return_value=native_resp) as mock_get:
            result = fetch_endpoint_model_metadata(
                "http://localhost:1234/v1",
                api_key="lm-token",
                force_refresh=True,
            )

        assert mock_get.call_count == 1
        assert mock_get.call_args[0][0] == "http://localhost:1234/api/v1/models"
        assert mock_get.call_args.kwargs["headers"] == {
            "Authorization": "Bearer lm-token"
        }
        assert result["lmstudio-community/Qwen3.5-27B-GGUF/Qwen3.5-27B-Q8_0.gguf"]["context_length"] == 131072
        assert result["Qwen3.5-27B-GGUF/Qwen3.5-27B-Q8_0.gguf"]["context_length"] == 131072

    def test_native_api_base_url_is_not_doubled(self):
        from agent.model_metadata import fetch_endpoint_model_metadata

        native_resp = self._make_resp(
            {
                "models": [
                    {
                        "key": "publisher/model-a",
                        "id": "publisher/model-a",
                        "loaded_instances": [
                            {"config": {"context_length": 65536}}
                        ],
                    }
                ]
            }
        )

        with patch("agent.model_metadata.detect_local_server_type", return_value="lm-studio"), \
             patch("agent.model_metadata_http.get", return_value=native_resp) as mock_get:
            result = fetch_endpoint_model_metadata(
                "http://localhost:1234/api/v1",
                force_refresh=True,
            )

        assert mock_get.call_args[0][0] == "http://localhost:1234/api/v1/models"
        assert result["publisher/model-a"]["context_length"] == 65536


class TestQueryLocalContextLengthNetworkError:
    """_query_local_context_length handles network failures gracefully."""

    def test_connection_error_returns_none(self):
        """Returns None when the server is unreachable."""
        from agent.model_metadata import _query_local_context_length

        client_mock = MagicMock()
        client_mock.__enter__ = lambda s: client_mock
        client_mock.__exit__ = MagicMock(return_value=False)
        client_mock.post.side_effect = Exception("Connection refused")
        client_mock.get.side_effect = Exception("Connection refused")

        with patch("agent.model_metadata.detect_local_server_type", return_value=None), \
             patch("httpx.Client", return_value=client_mock):
            result = _query_local_context_length("omnicoder-9b", "http://localhost:11434/v1")

        assert result is None


class TestQueryLocalContextLengthUnrecognisedServer:
    """_query_local_context_length skips admin-gated probe for unrecognised servers."""

    def _make_resp(self, status_code, body):
        resp = MagicMock()
        resp.status_code = status_code
        resp.json.return_value = body
        return resp

    def test_unrecognised_server_skips_single_model_probe(self):
        """When server_type is None, /v1/models/{model} is not probed.

        LiteLLM proxies gate GET /v1/models/{model} behind admin auth and log
        an ERROR even though the 401 falls through.  The function should skip
        this probe entirely and go straight to the /v1/models list endpoint.
        """
        from agent.model_metadata import _query_local_context_length

        list_resp = self._make_resp(200, {
            "data": [
                {"id": "my-model", "context_length": 32768},
            ]
        })

        client_mock = MagicMock()
        client_mock.__enter__ = lambda s: client_mock
        client_mock.__exit__ = MagicMock(return_value=False)
        client_mock.post.return_value = self._make_resp(404, {})
        client_mock.get.return_value = list_resp

        with patch("agent.model_metadata.detect_local_server_type", return_value=None), \
             patch("httpx.Client", return_value=client_mock):
            result = _query_local_context_length("my-model", "http://litellm-proxy:4000/v1")

        assert result == 32768
        # Verify only the /v1/models list was called, not /v1/models/{model}
        get_urls = [call.args[0] for call in client_mock.get.call_args_list]
        assert not any("/v1/models/my-model" in url for url in get_urls), \
            f"Should not probe /v1/models/{{model}} for unrecognised server, but got: {get_urls}"

    def test_known_server_type_probes_single_model(self):
        """When server_type is known, /v1/models/{model} IS probed."""
        from agent.model_metadata import _query_local_context_length

        detail_resp = self._make_resp(200, {"max_model_len": 65536})

        client_mock = MagicMock()
        client_mock.__enter__ = lambda s: client_mock
        client_mock.__exit__ = MagicMock(return_value=False)
        client_mock.post.return_value = self._make_resp(404, {})
        client_mock.get.return_value = detail_resp

        with patch("agent.model_metadata.detect_local_server_type", return_value="vllm"), \
             patch("httpx.Client", return_value=client_mock):
            result = _query_local_context_length("my-model", "http://vllm-server:8000/v1")

        assert result == 65536
        get_urls = [call.args[0] for call in client_mock.get.call_args_list]
        assert any("/v1/models/my-model" in url for url in get_urls), \
            f"Should probe /v1/models/{{model}} for vllm server, but got: {get_urls}"


# ---------------------------------------------------------------------------
# get_model_context_length — integration-style tests with mocked helpers
# ---------------------------------------------------------------------------

class TestGetModelContextLengthLocalFallback:
    """get_model_context_length uses local server query before falling back to 2M."""



    def test_local_endpoint_stale_cache_reconciled_from_live_probe(self):
        """Stale disk cache must yield to a live local max_model_len probe."""
        from agent.model_metadata import get_model_context_length

        model = "NousResearch/Hermes-3-Llama-3.1-70B"
        base = "http://192.168.1.50:8000/v1"

        with patch("agent.model_metadata.get_cached_context_length", return_value=131072), \
             patch("agent.model_metadata.fetch_endpoint_model_metadata", return_value={}), \
             patch("agent.model_metadata.fetch_model_metadata", return_value={}), \
             patch("agent.model_metadata._query_ollama_api_show", return_value=None), \
             patch("agent.model_metadata._is_custom_endpoint", return_value=False), \
             patch("agent.model_metadata.is_local_endpoint", return_value=True), \
             patch("agent.model_metadata._query_local_context_length", return_value=32768), \
             patch("agent.model_metadata._invalidate_cached_context_length") as mock_invalidate, \
             patch("agent.model_metadata.save_context_length") as mock_save:
            result = get_model_context_length(model, base, provider="custom")

        assert result == 32768
        mock_invalidate.assert_called_once_with(model, base)
        mock_save.assert_not_called()



    def test_local_endpoint_server_returns_none_falls_back_to_2m(self):
        """When local server returns None, still falls back to 2M probe tier."""
        from agent.model_metadata import get_model_context_length, CONTEXT_PROBE_TIERS

        with patch("agent.model_metadata.get_cached_context_length", return_value=None), \
             patch("agent.model_metadata.fetch_endpoint_model_metadata", return_value={}), \
             patch("agent.model_metadata.fetch_model_metadata", return_value={}), \
             patch("agent.model_metadata.is_local_endpoint", return_value=True), \
             patch("agent.model_metadata._query_ollama_api_show", return_value=None), \
             patch("agent.model_metadata._query_local_context_length", return_value=None):
            result = get_model_context_length("omnicoder-9b", "http://localhost:11434/v1")

        assert result == CONTEXT_PROBE_TIERS[0]


    def test_cached_result_skips_local_query(self):
        """Cached context length is returned without querying the local server."""
        from agent.model_metadata import get_model_context_length

        with patch("agent.model_metadata.get_cached_context_length", return_value=65536), \
             patch("agent.model_metadata.is_local_endpoint", return_value=False), \
             patch("agent.model_metadata._query_local_context_length") as mock_query:
            result = get_model_context_length(
                "omnicoder-9b", "https://api.example.com/v1"
            )

        assert result == 65536
        mock_query.assert_not_called()



class TestLocalContextProbeTTLCache:
    """The in-process TTL cache collapses back-to-back probes for the same
    (model, base_url) into one network round-trip (bounds probe rate on hot
    paths like banner + /model switch + compressor update within one startup),
    while a different key still probes."""

    def _make_resp(self, status_code, body):
        resp = MagicMock()
        resp.status_code = status_code
        resp.json.return_value = body
        return resp

    def test_second_call_within_ttl_does_not_reprobe(self):
        from agent.model_metadata import _query_local_context_length

        show_resp = self._make_resp(200, {"model_info": {"llama.context_length": 32768}})
        models_resp = self._make_resp(404, {})
        client_mock = MagicMock()
        client_mock.__enter__ = lambda s: client_mock
        client_mock.__exit__ = MagicMock(return_value=False)
        client_mock.post.return_value = show_resp
        client_mock.get.return_value = models_resp

        with patch("agent.model_metadata.detect_local_server_type", return_value="ollama") as detect, \
             patch("httpx.Client", return_value=client_mock):
            first = _query_local_context_length("m", "http://localhost:11434/v1")
            second = _query_local_context_length("m", "http://localhost:11434/v1")

        assert first == 32768
        assert second == 32768
        # Only the first call hits the network; the second is served from cache.
        assert detect.call_count == 1

    def test_different_key_still_probes(self):
        from agent.model_metadata import _query_local_context_length

        show_resp = self._make_resp(200, {"model_info": {"llama.context_length": 32768}})
        models_resp = self._make_resp(404, {})
        client_mock = MagicMock()
        client_mock.__enter__ = lambda s: client_mock
        client_mock.__exit__ = MagicMock(return_value=False)
        client_mock.post.return_value = show_resp
        client_mock.get.return_value = models_resp

        with patch("agent.model_metadata.detect_local_server_type", return_value="ollama") as detect, \
             patch("httpx.Client", return_value=client_mock):
            _query_local_context_length("m1", "http://localhost:11434/v1")
            _query_local_context_length("m2", "http://localhost:11434/v1")

        assert detect.call_count == 2


    def _failing_client(self):
        fail_resp = self._make_resp(404, {})
        client_mock = MagicMock()
        client_mock.__enter__ = lambda s: client_mock
        client_mock.__exit__ = MagicMock(return_value=False)
        client_mock.post.return_value = fail_resp
        client_mock.get.return_value = fail_resp
        return client_mock

    def _probe_at(self, clock, *times):
        """Run _query_local_context_length once per monotonic time in ``times``; return results."""
        from agent.model_metadata import _query_local_context_length

        results = []
        for t in times:
            clock.return_value = t
            results.append(_query_local_context_length("m", "http://localhost:11434/v1"))
        return results

    def test_failed_probe_not_repeated_within_hold(self):
        """A failed probe (None) is held for _LOCAL_CTX_PROBE_FAILURE_HOLD_SECONDS: a probe that
        waited out its 3 s timeout must not be paid again on the next build or turn preflight."""
        import agent.model_metadata as mm

        hold = mm._LOCAL_CTX_PROBE_FAILURE_HOLD_SECONDS
        assert hold == 60.0
        with patch("agent.model_metadata.detect_local_server_type", return_value=None) as detect, \
             patch("httpx.Client", return_value=self._failing_client()) as client_cls, \
             patch("agent.model_metadata.time.monotonic") as clock:
            results = self._probe_at(clock, 1000.0, 1001.0, 1000.0 + hold - 0.5)

        assert results == [None, None, None]
        assert detect.call_count == 1
        assert client_cls.call_count == 1, "a failed probe was repeated inside the hold"

    def test_failed_probe_repeated_after_hold(self):
        """After the hold ends the key is probed again, so a server that comes up later is found."""
        import agent.model_metadata as mm

        hold = mm._LOCAL_CTX_PROBE_FAILURE_HOLD_SECONDS
        up_resp = self._make_resp(200, {"model_info": {"llama.context_length": 32768}})
        up_client = MagicMock()
        up_client.__enter__ = lambda s: up_client
        up_client.__exit__ = MagicMock(return_value=False)
        up_client.post.return_value = up_resp
        up_client.get.return_value = self._make_resp(404, {})

        with patch("agent.model_metadata.detect_local_server_type", side_effect=[None, "ollama"]) as detect, \
             patch("httpx.Client", side_effect=[self._failing_client(), up_client]), \
             patch("agent.model_metadata.time.monotonic") as clock:
            results = self._probe_at(clock, 1000.0, 1000.0 + hold + 0.1)

        assert results == [None, 32768]
        assert detect.call_count == 2

    def test_successful_probe_memoized_for_ttl_then_reprobed(self):
        """A success is still reused for _LOCAL_CTX_PROBE_TTL_SECONDS and re-probed after it."""
        import agent.model_metadata as mm

        ttl = mm._LOCAL_CTX_PROBE_TTL_SECONDS
        show_resp = self._make_resp(200, {"model_info": {"llama.context_length": 32768}})
        client_mock = MagicMock()
        client_mock.__enter__ = lambda s: client_mock
        client_mock.__exit__ = MagicMock(return_value=False)
        client_mock.post.return_value = show_resp
        client_mock.get.return_value = self._make_resp(404, {})

        with patch("agent.model_metadata.detect_local_server_type", return_value="ollama") as detect, \
             patch("httpx.Client", return_value=client_mock), \
             patch("agent.model_metadata.time.monotonic") as clock:
            results = self._probe_at(clock, 1000.0, 1000.0 + ttl - 0.5, 1000.0 + ttl + 0.1)

        assert results == [32768, 32768, 32768]
        assert detect.call_count == 2


class TestRelayLaneSkipsLocalReprobe:
    """A Claude relay lane listens on loopback, so its persisted window used to be re-probed against
    the relay on every resolution (the relay's /v1/models takes 2-3 s and the probe times out at 3 s).
    The relay fronts the Anthropic API, so its persisted window is used with no HTTP call."""

    RELAY = "http://127.0.0.1:18818/anthropic"
    MODEL = "claude-opus-5-5"

    def _resolve(self, provider):
        from agent import model_metadata as mm

        no_http = MagicMock(side_effect=AssertionError("unexpected HTTP client"))
        with patch.object(mm, "get_cached_context_length", return_value=1_000_000), \
             patch.object(mm, "_query_local_context_length", wraps=lambda *a, **k: None) as probe, \
             patch("httpx.Client", no_http), \
             patch.object(mm.model_metadata_http, "get", no_http):
            ctx = mm._validate_cached_context_length(self.MODEL, self.RELAY, 1_000_000, api_key="k", provider=provider)
        return ctx, probe.call_count, no_http.call_count

    @pytest.mark.parametrize("provider", ["claude-alr", "claude-apr", "claude-apx-7"])
    def test_relay_lane_with_known_window_makes_no_http_call(self, provider):
        ctx, probes, http_calls = self._resolve(provider)
        assert ctx == 1_000_000
        assert probes == 0
        assert http_calls == 0

    def test_relay_lane_end_to_end_makes_no_http_call(self):
        """Through get_model_context_length: a persisted window for a relay lane costs no request."""
        from agent import model_metadata as mm

        no_http = MagicMock(side_effect=AssertionError("unexpected HTTP client"))
        with patch.object(mm, "get_cached_context_length", return_value=1_000_000), \
             patch.object(mm, "_query_local_context_length_uncached", no_http), \
             patch("httpx.Client", no_http), \
             patch.object(mm.model_metadata_http, "get", no_http):
            ctx = mm.get_model_context_length(self.MODEL, base_url=self.RELAY, api_key="k", provider="claude-alr")
        assert ctx == 1_000_000
        assert no_http.call_count == 0

    def test_plain_local_server_still_reconciles(self):
        """A non-relay local server keeps the live re-probe (a restarted vLLM may change its window)."""
        ctx, probes, _ = self._resolve("custom")
        assert ctx == 1_000_000
        assert probes == 1


class TestQueryLocalContextLengthMaxTokensNotContext:
    """Regression: `max_tokens` (an output-completion cap) must NOT be treated
    as a context length.

    OpenAI-compatible gateways (e.g. TokenHub serving DeepSeek V4 Flash)
    advertise a real context window via `context_size` / `max_input_tokens`
    while also carrying a smaller `max_tokens` output cap. The probe used to
    fall through to `max_tokens`, mis-detecting a 1M-window model as 393K.
    """

    def _make_resp(self, status_code, body):
        resp = MagicMock()
        resp.status_code = status_code
        resp.json.return_value = body
        return resp



    def test_models_list_max_tokens_only_falls_back(self):
        """A model that ONLY exposes `max_tokens` (no real context key) still
        resolves — max_tokens is preserved as an explicit last-resort fallback
        because some servers report nothing else. It must only ever win when
        no genuine context-window key is present."""
        from agent.model_metadata import _query_local_context_length

        detail_resp = self._make_resp(404, {})
        list_resp = self._make_resp(200, {
            "data": [
                {
                    "id": "mystery-model",
                    "max_tokens": 393216,
                }
            ]
        })

        def side_effect(url, **kwargs):
            # Unrecognised server (None): the detail probe is skipped, so /v1/models
            # is the first and only GET (#25848).
            return list_resp  # /v1/models

        client_mock = MagicMock()
        client_mock.__enter__ = lambda s: client_mock
        client_mock.__exit__ = MagicMock(return_value=False)
        client_mock.post.return_value = self._make_resp(404, {})
        client_mock.get.side_effect = side_effect

        with patch("agent.model_metadata.detect_local_server_type", return_value=None), \
             patch("httpx.Client", return_value=client_mock):
            result = _query_local_context_length("mystery-model", "http://127.0.0.1:8080/v1")

        assert result == 393216, (
            "max_tokens-only servers must still resolve via the last-resort fallback"
        )


class TestReconcileSelfHealsPoisonedCache:
    """Cache self-heal: once the probe stops misreading max_tokens, a cache
    entry poisoned by the old probe (issue #93412: 1M endpoint cached as
    393216) must be rewritten UPWARD by _reconcile_local_cached_context_length
    on the next live probe."""

    def _make_resp(self, status_code, body):
        resp = MagicMock()
        resp.status_code = status_code
        resp.json.return_value = body
        return resp

    def test_poisoned_cache_entry_rewritten_upward(self):
        from agent.model_metadata import _reconcile_local_cached_context_length

        model = "deepseek-v4-flash"
        base = "http://127.0.0.1:8080/v1"
        poisoned = 393216      # old probe read the max_tokens output cap
        real_window = 1048576  # context_size the fixed probe now reports

        with patch(
            "agent.model_metadata._query_local_context_length",
            return_value=real_window,
        ), patch(
            "agent.model_metadata._invalidate_cached_context_length"
        ) as mock_invalidate, patch(
            "agent.model_metadata.save_context_length"
        ) as mock_save:
            result = _reconcile_local_cached_context_length(model, base, poisoned)

        assert result == real_window
        mock_invalidate.assert_called_once_with(model, base)
        mock_save.assert_called_once_with(model, base, real_window)

    def test_poisoned_cache_heals_end_to_end_from_probe_payload(self):
        """Full path: live endpoint serves the issue's payload
        (context_size 1048576 + max_tokens 393216); reconcile must overwrite
        the poisoned 393216 cache entry with 1048576."""
        from agent.model_metadata import _reconcile_local_cached_context_length

        detail_resp = self._make_resp(404, {})
        list_resp = self._make_resp(200, {
            "data": [
                {
                    "id": "deepseek-v4-flash",
                    "context_size": 1048576,
                    "max_tokens": 393216,
                }
            ]
        })

        def side_effect(url, **kwargs):
            # Unrecognised server (None): the detail probe is skipped, so /v1/models
            # is the first and only GET (#25848).
            return list_resp  # /v1/models

        client_mock = MagicMock()
        client_mock.__enter__ = lambda s: client_mock
        client_mock.__exit__ = MagicMock(return_value=False)
        client_mock.post.return_value = self._make_resp(404, {})
        client_mock.get.side_effect = side_effect

        with patch("agent.model_metadata.detect_local_server_type", return_value=None), \
             patch("httpx.Client", return_value=client_mock), \
             patch("agent.model_metadata._invalidate_cached_context_length") as mock_invalidate, \
             patch("agent.model_metadata.save_context_length") as mock_save:
            result = _reconcile_local_cached_context_length(
                "deepseek-v4-flash", "http://127.0.0.1:8080/v1", 393216
            )

        assert result == 1048576
        mock_invalidate.assert_called_once()
        mock_save.assert_called_once_with(
            "deepseek-v4-flash", "http://127.0.0.1:8080/v1", 1048576
        )


class TestDetectLocalServerTypeSkipsHostedProviders:
    """Hosted provider hosts must never receive the Ollama/LM Studio/llama.cpp/vLLM discovery waterfall
    (#61421: /api/tags, /v1/props, /version 404s on api.openai.com polluted egress logs)."""

    @pytest.mark.parametrize(
        "base_url, expect_requests",
        [
            ("https://api.openai.com/v1", 0),
            ("https://api.openai.com./v1", 0),  # trailing-dot FQDN must not bypass the guard
            ("https://api.anthropic.com", 0),
            ("http://127.0.0.1:11434/v1", 5),  # control: local endpoints still get the full waterfall
            ("http://my-box:8080/v1", 5),  # unqualified LAN hostname is local by definition
        ],
    )
    def test_public_hosts_get_no_probe_local_hosts_do(self, base_url, expect_requests):
        import agent.model_metadata as mm

        calls = []

        class _Resp:
            status_code = 404
            text = ""

            def json(self):
                return {}

        class _Client:
            def __init__(self, *a, **k):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def get(self, url):
                calls.append(url)
                return _Resp()

        mm._endpoint_probe_path_cache.clear()
        with patch("httpx.Client", _Client), patch.object(mm, "_endpoint_blackholed", return_value=False), \
                patch.object(mm, "_local_probe_disk_get", return_value=None), patch.object(mm, "_local_probe_disk_put"):
            assert mm.detect_local_server_type(base_url) is None
        # Probe-count is an implementation detail; the contract is none vs some.
        assert bool(calls) == bool(expect_requests)
