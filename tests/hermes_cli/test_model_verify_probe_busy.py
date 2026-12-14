"""/model verifier: a 429/5xx listing answer is "busy", not "no listing" (t_e8a346b6).

Regression for 2026-12-13 18:45:04 PT: "could not verify claude-opus-5-5 against Claude ALR ...
That endpoint speaks the Anthropic Messages API and does not appear to expose GET /v1/models".
The relay does serve /anthropic/v1/models; at 18:45:03 every seat answered it 429 (a weekly-cap
window) and the relay passed the 429 on. The verifier classed every HTTP error as "no listing".

  B-1  429 and 5xx are retried once and worded as busy, naming the URL; never "does not expose"
  B-2  control: a 404 on both URLs keeps the "does not appear to expose" wording, no retry
  B-3  a 429 then a good listing on the retry verifies the model with no warning
"""

from __future__ import annotations

import email.message
import io
import json
import urllib.error
from unittest.mock import patch

import pytest

import hermes_cli.models as models
from hermes_cli.models import validate_requested_model

BASE = "http://127.0.0.1:18818/anthropic"
LISTING = json.dumps({"object": "list", "data": [{"id": "claude-opus-5-5", "object": "model"}]})


@pytest.fixture(autouse=True)
def _no_neg_cache():
    models._probe_neg_cache.clear()
    yield
    models._probe_neg_cache.clear()


def _err(url, code):
    return urllib.error.HTTPError(url, code, "x", email.message.Message(), io.BytesIO(b"{}"))


class _Resp(io.BytesIO):
    status = 200
    headers = email.message.Message()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _validate(answer):
    seen = []

    def _fake_urlopen(req, timeout, **_kw):
        seen.append(req.full_url)
        a = answer(req.full_url, len(seen))
        if isinstance(a, Exception):
            raise a
        return _Resp(a.encode())

    with patch("hermes_cli.models._urlopen_model_catalog_request", side_effect=_fake_urlopen):
        result = validate_requested_model("claude-opus-5-5", "claude-alr", api_key="k",
                                          base_url=BASE, api_mode="anthropic_messages")
    return result, seen


@pytest.mark.parametrize("code", [429, 500, 502, 503])
def test_b1_rate_limit_or_server_error_is_busy_not_missing(code):
    result, seen = _validate(lambda url, n: _err(url, code))
    msg = result["message"]
    assert result["accepted"] is True
    assert "does not appear to expose" not in msg
    assert "busy" in msg and f"{BASE}/v1/models" in msg
    assert seen.count(f"{BASE}/v1/models") == 2      # retried once


def test_b2_control_404_keeps_the_no_listing_wording():
    result, seen = _validate(lambda url, n: _err(url, 404))
    assert "does not appear to expose GET /v1/models" in result["message"]
    assert seen.count(f"{BASE}/v1/models") == 1      # deterministic: never retried


def test_b3_busy_then_listing_on_retry_verifies_cleanly():
    def answer(url, n):
        if url.endswith("/v1/models") and not any(u.endswith("/v1/models") for u in answer.seen):
            answer.seen.append(url)
            return _err(url, 429)
        return LISTING if url.endswith("/v1/models") else _err(url, 404)
    answer.seen = []
    result, _seen = _validate(answer)
    assert result["accepted"] is True and not result.get("message")
