"""Credential-named query parameters of non-public URLs are masked in terminal, code and file output (t_47734a2a).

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
    "https://hub.ace/x?view=1&token={}&page=2;key={}#top",
    "https://hub.ace/x?view=1&amp;token={}&amp;page=2",
    "see [the link](https://hub.ace/x?token={}).",
    "curl 'wss://a.example/x?token={}' -v",
    "s3+custom://bucket/o?signature={}",
    "curl https://hub.ace/x?token={}; echo done",
])
def test_the_value_is_masked_and_the_rest_stays(surface, mask, text):
    assert surface(text.replace("{}", FAKE)) == text.replace("{}", mask)


@pytest.mark.parametrize("scheme", ["ws", "wss", "rtsp", "git+https", "redis"])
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
    "ws://a.example/x?token=true&key=1234567",                     # under 8 characters
    f"ws://a.example/x?tokenizer={FAKE}&keyboard={FAKE}&monkey={FAKE}",
    f"http://localhost:8080/cb?code={FAKE}&state={FAKE}",              # OAuth callback: not in the list
    f"ws://a.example/token={FAKE}/x",                              # a path, not a query
    f"run --mode x?token={FAKE}",                                  # not a URL
    'f"ws://{host}/warm?token={hub_token}&v=1"',
    '"wss://a.example/x?token=${HUB_TOKEN}"',
    '"wss://a.example/x?token=$hub_token"',
    '"wss://a.example/x?token=%(hub_token)s"',
    '"wss://a.example/x?token=$(cat_the_token)"',
    "wss://a.example/x?token=<your-token-here>",
])
def test_what_is_no_credential_stays(surface, _mask, text):
    assert surface(text) == text


@pytest.mark.parametrize("value", ["aB7z;Q9x8kLmN2", "aB7zQ9x!", "aB7zQ9xkLm;", "Abc1234:"])
def test_punctuation_inside_a_credential_does_not_expose_it(value):
    assert _terminal(f"ws://h.example/p?token={value}&v=1").rstrip(":;&v=1") == "ws://h.example/p?token=***"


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
    f"http://10.0.0.5/p?token={FAKE}", f"ws://h.example/p?v=1&token={FAKE}&room=den", f"ws://admin:pw12345678@h.example/p?token={FAKE}",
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


def test_a_capture_limit_that_cuts_a_url_shows_no_credential(monkeypatch):
    from agent.redaction.exact_stream import ExactValueStreamScrubber
    from terminal_backends.environment_output import _BoundedOutputCollector
    from terminal_backends.process_registry import ProcessSession
    monkeypatch.setattr("agent.redact._REDACT_ENABLED", True)
    url = f"ws://h/p?room={'r' * 200}&token={FAKE}\n"
    for shown in range(1, len(url) + 1):  # how much of the URL is left of the cut's right side
        session = ProcessSession(id="p", command="cat notes.txt", max_output_chars=1000)
        session.append_output("line\n" + url)
        session.append_output("x" * (1000 - shown))
        collector = _BoundedOutputCollector(1000, scrubber=ExactValueStreamScrubber())  # the foreground one
        collector.append("y" * 5000 + "\n" + url)
        collector.append("x" * (1000 - 400 - shown))
        for output in (session.output_buffer, collector.render()):
            assert len(output) <= 1000
            assert not any(FAKE[i:i + 4] in _terminal(output) for i in range(len(FAKE) - 3)), (shown, output[:60])


@pytest.mark.parametrize("value", ["Abc1234", "Abc1234xyz", FAKE, "Abc1,234;xy|z[9]'q"])
def test_a_tail_cut_keeps_everything_but_the_credential(monkeypatch, value):
    from agent.redaction.url_params import url_masked_tail
    monkeypatch.setattr("agent.redact._REDACT_ENABLED", True)
    before, after = "ws://h/p?token=", "&room=den\n"
    text = before + value + after
    for cut in range(len(before) + 1, len(before + value)):  # inside the value: all of it goes, nothing else
        expected = text[cut:] if len(value) < 8 else after
        assert url_masked_tail(text, len(text) - cut) == expected, cut


def _head_cuts():
    from agent.redaction.exact_stream import ExactValueStreamScrubber
    from terminal_backends.environment_output import _BoundedOutputCollector
    from terminal_backends.process_registry import ProcessRegistry, ProcessSession
    from tools.results import truncate_head_tail

    def capture(text, at):  # the render keeps 40% of what its notice leaves
        collector = _BoundedOutputCollector(1000, scrubber=ExactValueStreamScrubber())
        collector.append("x" * (1000 - at) + "\n" + text + "y" * 3000)
        return collector.render()

    def watch(text, at):
        registry = ProcessRegistry()
        registry._check_watch_patterns(
            ProcessSession(id="p", command="cat notes.txt", watch_patterns=["ws://"]), "x" * (2000 - at) + " " + text + "y" * 3000)
        return registry.completion_queue.get_nowait()["output"]

    return {"capture": capture, "watch": watch,
            "truncate": lambda text, at: truncate_head_tail("x" * (400 - at) + "\n" + text + "y" * 3000, 1000)}


@pytest.mark.parametrize("surface", ["capture", "watch", "truncate"])
def test_a_head_cut_anywhere_in_a_url_shows_no_part_of_the_credential(monkeypatch, surface):
    monkeypatch.setattr("agent.redact._REDACT_ENABLED", True)
    cut_url, seen = _head_cuts()[surface], set()
    secret = "Qz7w,Kv9'mJ4x|Lp2s"
    url = f"ws://h/p?v=1&token={secret}&room=den "
    for at in range(1, 800 if surface == "capture" else len(url) + 2):  # one offset more each time
        shown = _terminal(cut_url(url, at))
        seen.add(shown.partition("ws://")[2].partition("\n")[0])
        assert not any(secret[i:i + 2] in shown for i in range(len(secret) - 1)), (at, shown[-200:])
    assert {"h/p?v=1&token=", "h/p?v=1&token=***&room=d"} <= seen  # cuts inside the value and after it


def test_a_head_cut_in_a_public_link_and_the_opt_out_are_plain_slices(monkeypatch):
    from agent.redaction.url_params import url_masked_head
    monkeypatch.setattr("agent.redact._REDACT_ENABLED", True)
    text = f"see https://a.example/verify?token={FAKE}"
    assert url_masked_head(text, 45) == text[:45]
    monkeypatch.setattr("agent.redact._REDACT_ENABLED", False)
    text = f"see ws://h.example/p?token={FAKE}"
    assert url_masked_head(text, 35) == text[:35]


@pytest.mark.parametrize("wide", ["", "é" * 4000], ids=["ascii", "wide"])
def test_a_recovered_log_cut_inside_a_url_shows_no_credential(monkeypatch, tmp_path, wide):
    from terminal_backends.process_registry import ProcessRegistry, ProcessSession
    monkeypatch.setattr("agent.redact._REDACT_ENABLED", True)
    log = tmp_path / "out.log"
    url = f"ws://h/p?token={FAKE}\n"
    for shown in range(1, len(url) + 1):
        log.write_text("line\n" + url + wide + "x" * (10_000 - len(wide.encode()) - shown), encoding="utf-8")
        session = ProcessSession(id="p", command="cat notes.txt", max_output_chars=10_000, output_log=str(log))
        ProcessRegistry._load_durable_output(session)
        assert not any(FAKE[i:i + 4] in _terminal(session.output_buffer) for i in range(len(FAKE) - 3)), shown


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


NON_PUBLIC_HOSTS = [
    "10.0.0.5:9121", "172.16.3.4", "192.168.1.9", "127.0.0.1:8080", "169.254.7.7", "100.76.199.16", "[::1]:9121",
    "[fd7a:115c:a1e0::1]", "[fe80::1]", "localhost:3000", "homeassistant:8123", "hub.ace", "HUB.ACE.", "nas.local",
    "nas.lan", "host.docker.internal:9000", "studio.tail1234.ts.net", "app.localhost", "admin:***@10.0.0.5"]


@pytest.mark.parametrize("surface, mask", SURFACES)
@pytest.mark.parametrize("host", NON_PUBLIC_HOSTS)
def test_http_to_a_host_that_is_no_public_name_is_masked(surface, mask, host):
    for scheme in ("http", "HTTPS"):
        assert surface(f"{scheme}://{host}/x?v=1&token={FAKE}") == f"{scheme}://{host}/x?v=1&token={mask}"


PUBLIC_LINKS = [
    f"Subject: Sign in\n\nClick to sign in:\nhttps://app.example.com/auth/magic?token={FAKE}&email=a%40b.co\n\nThanks",
    f"https://bucket.s3.us-west-2.amazonaws.com/build/app.zip?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Expires=3600"
    f"&X-Amz-SignedHeaders=host&X-Amz-Signature={'0a1b2c3d' * 8}",
    f"https://bucket.s3.amazonaws.com/app.zip?Signature={FAKE}%3D&Expires=1798760185",
    f"http://8.8.8.8/x?key={FAKE}", f"https://[2606:4700::1111]/x?auth={FAKE}",
    f"https://a.example:8443/x?password={FAKE}&secret={FAKE}&api_key={FAKE}",
    f"https://notlocalhost.example/x?token={FAKE}", f"https://hub.ace.example.com/x?token={FAKE}",
    f'<a href="https://a.example/verify?token={FAKE}&amp;v=1">Verify</a>',
    json.dumps({"body": f"Sign in:\nhttps://a.example/verify?token={FAKE}&v=1\n"}),
    json.dumps({"url": f"https://a.example/verify?token={FAKE}"}).replace("/", "\\/"),
    f"\x1b[36mhttps://a.example/verify?token={FAKE}\x1b[0m",  # a letter glued to the scheme is no other scheme
]


@pytest.mark.parametrize("surface, _mask", SURFACES)
@pytest.mark.parametrize("text", PUBLIC_LINKS)
def test_a_web_link_to_a_public_host_stays(surface, _mask, text):
    assert surface(text) == text


@pytest.mark.parametrize("text", [
    "https://a.example/go?next=ws://10.0.0.5/warm?token={}",
    "https://a.example/go?next=http://10.0.0.5/warm?v=1&token={}",
    "https://a.example/x,ws://h.example/warm?token={}",
])
def test_a_non_public_url_behind_a_public_one_is_masked(text):
    assert _terminal(text.replace("{}", FAKE)) == text.replace("{}", "***")


PUBLIC, HUB = f"https://a.example/signin?token={FAKE}", "ws://h.example/warm?v=1&token={}"


@pytest.mark.parametrize("surface, mask", SURFACES)
@pytest.mark.parametrize("text", [
    "https://a.example," + HUB,                    # a host and no path: the comma ends it
    "https://a.example, " + HUB,
    PUBLIC + "," + HUB, HUB + "," + PUBLIC, HUB + ", " + PUBLIC,
    "ws://h.example/health," + PUBLIC,
    PUBLIC + "," + HUB + "," + PUBLIC, HUB + "," + PUBLIC + "," + HUB,
    "https://a.example,https://b.example," + HUB,
    *(HUB + sep + PUBLIC + sep + HUB for sep in (";", "|", "'", "`", "][", "' '", "<", "\\n")),
    "https://a.example(" + HUB,
])
def test_every_url_in_a_list_is_judged_alone(surface, mask, text):
    assert surface(text.replace("{}", FAKE)) == text.replace("{}", mask)


@pytest.mark.parametrize("surface, mask", SURFACES)
@pytest.mark.parametrize("value", ["Zq7x,9LmP2kk", "Zq7,Lm9;Pk2|Vw4[Jx8]Rt6", "Zq7x9LmP;view=Kk4Vw8", "Zq7x'9LmP2kk"])
def test_a_separator_inside_a_credential_leaves_no_tail_of_it(surface, mask, value):
    for end in ("&v=1", " next", ""):
        assert surface(f"ws://h.example/p?token={value}{end}") == f"ws://h.example/p?token={mask}{end}"


def test_a_public_link_beside_a_non_public_one_stays():
    text = "https://a.example/x?token={} ws://h.example/warm?token={}"
    assert _terminal(text.replace("{}", FAKE)) == f"https://a.example/x?token={FAKE} ws://h.example/warm?token=***"


@pytest.mark.parametrize("text", [*PUBLIC_LINKS, f"Open http://10.0.0.5/x?token={FAKE} or ws://h.example/p?token={FAKE}"])
def test_replies_and_browser_results_keep_every_link(text):
    from gateway.run import _redact_gateway_user_facing_secrets
    from tools.browser_tool_snapshot import _redact_browser_output
    assert redact_sensitive_text(text, force=True) == text
    assert _redact_gateway_user_facing_secrets(text) == text
    assert _redact_browser_output({"result": text}) == {"result": text}


@pytest.mark.parametrize("unit", ["://", "://a?token=", ":\\/\\/", "x?token=1&", "://a?" + "&token=" * 3, "://a?token=)",
                                  "https://a.example?token=1&", "https://a.example/", ",", ",ws", "\\n", ",ws://h?token="])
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
