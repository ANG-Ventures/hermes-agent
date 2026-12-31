"""Credential-named query parameters of any URL are masked in terminal, code and file output (t_47734a2a).

``CLANKER_WARM_WS_URL=ws://host/path?token=…`` has no secret word in the variable name, so every
filter that looks at names let the line through, and the redactor left web-URL queries alone.
"""

import json
import time

import pytest

from agent.redact import redact_code_output, redact_sensitive_text, redact_terminal_output

FAKE = "fake" + "Zq7x9LmP2kkVw4" * 2
SENTINEL = "«redacted-secret»"
NAMES = ["token", "key", "secret", "password", "auth", "apikey", "api_key", "access_token", "signature"]


def _read(text):
    return redact_sensitive_text(text, force=True, file_read=True)


def _terminal(text, command=None):
    return redact_terminal_output(text, command, force=True)


SURFACES = [
    pytest.param(_terminal, "***", id="terminal"),
    pytest.param(lambda t: _terminal(t, "env"), "***", id="env-dump"),
    pytest.param(lambda t: redact_code_output(t, force=True), "***", id="execute_code"),
    pytest.param(_read, SENTINEL, id="read_file"),
]


@pytest.mark.parametrize("surface, mask", SURFACES)
@pytest.mark.parametrize("text", [
    "CLANKER_WARM_WS_URL=ws://10.0.0.5:9121/warm?token={}",
    "PATH=/usr/bin\0CLANKER_WARM_WS_URL=ws://10.0.0.5:9121/warm?token={}\0LANG=C.UTF-8\0",
    "https://a.example/x?view=1&token={}&page=2;key={}#top",
    "https://a.example/x?view=1&amp;token={}&amp;page=2",
    "see [the link](https://a.example/x?token={}).",
    "curl 'wss://a.example/x?token={}' -v",
    "s3+custom://bucket/o?signature={}",
])
def test_the_value_is_masked_and_the_rest_stays(surface, mask, text):
    assert surface(text.replace("{}", FAKE)) == text.replace("{}", mask)


@pytest.mark.parametrize("scheme", ["ws", "wss", "http", "https", "rtsp"])
@pytest.mark.parametrize("name", [*NAMES, "TOKEN", "Api-Key"])
def test_every_listed_name_in_any_scheme(name, scheme):
    assert _terminal(f"{scheme}://h.example/p?a=1&{name}={FAKE}&b=2") == f"{scheme}://h.example/p?a=1&{name}=***&b=2"


@pytest.mark.parametrize("surface, mask", SURFACES)
@pytest.mark.parametrize("encode", [
    json.dumps,
    lambda o: json.dumps(json.dumps(o)),
    lambda o: json.dumps(o).replace("/", "\\/"),       # PHP
    lambda o: json.dumps(o).replace("&", "\\u0026"),   # Go
])
def test_a_json_blob_still_parses(surface, mask, encode):
    def blob(value):
        return {"hub": {"url": f"ws://h.example/warm?v=1&token={value}&room=den", "port": 9121}}
    out = json.loads(surface(encode(blob(FAKE))))
    assert (json.loads(out) if isinstance(out, str) else out) == blob(mask)


@pytest.mark.parametrize("surface, _mask", SURFACES)
def test_a_userinfo_password_is_masked(surface, _mask):
    for scheme in ("ws", "https", "rtsp", "mqtt"):
        assert surface(f"{scheme}://admin:{FAKE}@h.example/p") == f"{scheme}://admin:***@h.example/p"


@pytest.mark.parametrize("surface, _mask", SURFACES)
@pytest.mark.parametrize("text", [
    "https://a.example/x?token=true&key=1234567",                  # under 8 characters
    f"https://a.example/x?tokenizer={FAKE}&keyboard={FAKE}&monkey={FAKE}",
    f"https://a.example/cb?code={FAKE}&state={FAKE}",              # OAuth callback: not in the list
    f"https://a.example/token={FAKE}/x",                           # a path, not a query
    f"run --mode x?token={FAKE}",                                  # not a URL
    'f"ws://{host}/warm?token={hub_token}&v=1"',
    '"https://a.example/x?token=${HUB_TOKEN}"',
    '"https://a.example/x?token=$hub_token"',
    '"https://a.example/x?token=%(hub_token)s"',
    '"https://a.example/x?token=$(cat_the_token)"',
    "https://a.example/x?token=<your-token-here>",
])
def test_what_is_no_credential_stays(surface, _mask, text):
    assert surface(text) == text


def test_masking_twice_changes_nothing():
    text = f"ws://h.example/p?token={FAKE}&v=1"
    for surface in (_terminal, _read):
        assert surface(surface(text)) == surface(text)
    assert _terminal(_read(text)) == _read(text)


def test_the_opt_out_still_shows_the_raw_value(monkeypatch):
    monkeypatch.setattr("agent.redact._REDACT_ENABLED", False)
    text = f"ws://h.example/p?token={FAKE}"
    assert redact_terminal_output(text) == redact_code_output(text) == text
    assert redact_sensitive_text(text, file_read=True) == text


def test_replies_keep_a_link_the_user_must_open():
    text = f"Open https://a.example/download?signature={FAKE}"
    assert redact_sensitive_text(text, force=True) == text


@pytest.mark.parametrize("unit", ["://", "://a?token=", ":\\/\\/", "x?token=1&", "://a?" + "&token=" * 3, "://a?token=)"])
def test_repeated_url_parts_are_read_in_linear_time(unit):
    from agent.redaction.url_params import mask_url_param_secrets

    def cost(n):
        spent = []
        for _ in range(3):
            start = time.process_time()
            mask_url_param_secrets("ws://h?" + unit * n, "***")
            spent.append(time.process_time() - start)
        return min(spent)
    assert cost(40_000) < 8 * cost(10_000) + 0.01  # linear is 4 times, quadratic 16
