"""/model verifier: 501 Not Implemented means "no listing", not "busy" (t_e8a346b6, independent read)."""

from __future__ import annotations

import email.message
import io
import urllib.error
from unittest.mock import patch

import hermes_cli.models as models
from hermes_cli.models import validate_requested_model

BASE = "http://127.0.0.1:18818/anthropic"


def test_501_keeps_the_no_listing_wording_without_retry():
    models._probe_neg_cache.clear()
    seen = []

    def _fake_urlopen(req, timeout, **_kw):
        seen.append(req.full_url)
        raise urllib.error.HTTPError(req.full_url, 501, "x", email.message.Message(), io.BytesIO(b"{}"))

    with patch("hermes_cli.models._urlopen_model_catalog_request", side_effect=_fake_urlopen):
        result = validate_requested_model("claude-opus-5-5", "claude-alr", api_key="k",
                                          base_url=BASE, api_mode="anthropic_messages")
    models._probe_neg_cache.clear()
    assert "does not appear to expose GET /v1/models" in result["message"]
    assert seen.count(f"{BASE}/v1/models") == 1
