"""/model verifier: a 429/5xx is never erased or outranked by a later fault (t_e8a346b6, Prism round 1).

  O-1  429 then 404 on the retry of one URL -> still busy (Prism 6150f7ae228b)
  O-2  503 on both URLs then timeouts on the retries -> busy, and no 60 s all-timeout negative cache
  O-3  timeout on the first URL, 429 on the second -> busy, not timeout (Prism 9f8859b0de62)
  O-4  the busy wording says the listing could not be read; it never claims the route exists (7e1e697c759b)
"""

from __future__ import annotations

import email.message
import io
import socket
import urllib.error
from unittest.mock import patch

import pytest

import hermes_cli.models as models
from hermes_cli.models import validate_requested_model

BASE = "http://127.0.0.1:18818/anthropic"


@pytest.fixture(autouse=True)
def _no_neg_cache():
    models._probe_neg_cache.clear()
    yield
    models._probe_neg_cache.clear()


def _err(url, code):
    return urllib.error.HTTPError(url, code, "x", email.message.Message(), io.BytesIO(b"{}"))


def _validate(script):
    """script: {url_suffix: [exc, exc]} consumed per call to that URL."""
    plan = {k: list(v) for k, v in script.items()}

    def _fake_urlopen(req, timeout, **_kw):
        for suffix, seq in plan.items():
            if req.full_url.endswith(suffix):
                raise seq.pop(0) if len(seq) > 1 else seq[0]
        raise AssertionError(req.full_url)

    with patch("hermes_cli.models._urlopen_model_catalog_request", side_effect=_fake_urlopen):
        return validate_requested_model("claude-opus-5-5", "claude-alr", api_key="k",
                                        base_url=BASE, api_mode="anthropic_messages")


def _busy(msg):
    return "429/5xx" in msg and "does not appear to expose" not in msg


def test_o1_busy_then_404_on_retry_stays_busy():
    u = f"{BASE}/v1/models"
    r = _validate({"/anthropic/models": [_err(BASE + "/models", 404)],
                   "/v1/models": [_err(u, 429), _err(u, 404)]})
    assert _busy(r["message"])


def test_o2_busy_then_timeouts_is_busy_and_not_negative_cached():
    r = _validate({"/anthropic/models": [_err(BASE + "/models", 503), socket.timeout("t")],
                   "/v1/models": [_err(BASE + "/v1/models", 503), socket.timeout("t")]})
    assert _busy(r["message"])
    assert not models._probe_neg_cache


def test_o3_timeout_first_url_busy_second_reports_busy():
    r = _validate({"/anthropic/models": [socket.timeout("t")],
                   "/v1/models": [_err(BASE + "/v1/models", 429)]})
    assert _busy(r["message"])


def test_o4_wording_is_inconclusive_not_a_claim():
    r = _validate({"/anthropic/models": [_err(BASE + "/models", 404)],
                   "/v1/models": [_err(BASE + "/v1/models", 503)]})
    msg = r["message"]
    assert "could not be read" in msg and "serves the listing" not in msg
