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
    "curl https://a.example/x?token={}; echo done",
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


@pytest.mark.parametrize("value", ["aB7z;Q9x8kLmN2", "aB7zQ9x!", "aB7zQ9xkLm;"])
def test_punctuation_inside_a_credential_does_not_expose_it(value):
    assert _terminal(f"ws://h.example/p?token={value}&v=1").rstrip(";&v=1") == "ws://h.example/p?token=***"


@pytest.mark.parametrize("surface", [_terminal, lambda t: redact_code_output(t, force=True)])
def test_json_keys_that_differ_only_in_the_credential_stay_two_entries(surface):
    out = json.loads(surface(json.dumps({f"ws://h/p?token={FAKE}{n}": n for n in range(3)})))
    assert sorted(out.values()) == [0, 1, 2] and FAKE not in str(out)


def test_many_json_keys_under_one_mask_are_renamed_in_linear_time():
    from agent.redact import _json_walk_redact

    def cost(n):
        start = time.process_time()
        assert len(_json_walk_redact({str(i): i for i in range(n)}, lambda _: "***", None, False)) == n
        return time.process_time() - start
    assert cost(8_000) < 10 * min(cost(2_000), cost(2_000)) + 0.05  # linear is 4 times, quadratic 16


@pytest.mark.parametrize("url", [
    f"ws://h.example/p?v=1&token={FAKE}&room=den", f"ws://admin:pw12345678@h.example/p?token={FAKE}",
    f'{{"a":1,"u":"wss://h.example/p?token={FAKE}","b":2}}'])
@pytest.mark.parametrize("before, after", [("", ""), ("one two\n", " end\nlast line"), ('"', '"')])
def test_a_tail_cut_anywhere_in_a_url_shows_no_part_of_the_credential(url, before, after):
    from agent.redaction.url_params import url_masked_tail
    text = before + url + after
    for limit in range(1, len(text) + 5):
        tail = url_masked_tail(text, limit)
        shown = _terminal(tail)
        assert not any(FAKE[i:i + 4] in shown for i in range(len(FAKE) - 3)), (limit, shown)
        assert tail == text or (len(tail) <= limit and tail.endswith(after[-limit:]))


def test_a_tail_without_a_cut_url_and_the_opt_out_are_plain_slices(monkeypatch):
    from agent.redaction.url_params import url_masked_tail
    text = f"see ws://h.example/p?token={FAKE} and\nnine: more words"
    assert url_masked_tail(text, 12) == text[-12:]
    monkeypatch.setattr("agent.redact._REDACT_ENABLED", False)
    assert url_masked_tail(text, 40) == text[-40:]


def test_background_process_tails_mask_a_url_the_cut_lands_in(monkeypatch):
    from gateway.run_notifications import GatewayNotificationsMixin
    from terminal_backends.process_registry import ProcessRegistry, ProcessSession, _redact_process_result
    monkeypatch.setattr("agent.redact._REDACT_ENABLED", True)
    registry = ProcessRegistry()

    def session(tail_chars):  # the cut lands just before ``?token=``
        out = f"ws://h/p?token={FAKE}\n"
        out += "x" * (tail_chars - len(out) + len("ws://h/p"))
        return ProcessSession(id=f"proc_{tail_chars}", command="cat notes.txt", exit_code=0, exited=True, output_buffer=out)

    for limit in (500, 1000):
        assert GatewayNotificationsMixin._redacted_output_tail(session(limit), limit).startswith("?token=***\n")
    registry._finished["proc_200"] = session(200)
    [entry] = registry.list_sessions()
    assert _redact_process_result(entry)["output_preview"].startswith("?token=***\n")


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
