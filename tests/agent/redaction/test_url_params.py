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
NAMES = ["token", "key", "secret", "password", "auth", "apikey", "api_key", "access_token", "signature",
         "refresh_token", "client_secret", "sig"]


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
    "http://hub.ace/cb#token={}&state=1",
    "ws://h.example/p?v=1#access_token={}",
    "https://a.example/go#next=ws://10.0.0.5/warm#sig={}",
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
    lambda o: json.dumps(json.dumps(o).replace("/", "\\/")),  # PHP's JSON in an MCP text block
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
    f"http://hub.ace/docs#token-{FAKE} http://hub.ace/x#design={FAKE}",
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


@pytest.mark.parametrize("dump", [{}, {"indent": 2}, {"separators": (",", ":")}])
def test_an_mcp_result_keeps_every_entry_whose_keys_differ_only_in_the_credential(monkeypatch, dump):
    from agent.tool_dispatch_helpers import mask_cards_for_tool
    from tools.results import _pageable_text
    monkeypatch.setattr("agent.redact._REDACT_ENABLED", True)
    hubs = {f"ws://h/p?token={FAKE}{n}": n for n in range(3)}
    text = json.dumps({"result": "ok", "structuredContent": {**hubs, "ws://h/p?token=***#2": 1e400, "big": 3}}, **dump)
    shown = mask_cards_for_tool("mcp_hub_status", text)
    assert json.loads(shown)["structuredContent"] == {
        "ws://h/p?token=***": 0, "ws://h/p?token=***#3": 1, "ws://h/p?token=***#4": 2, "ws://h/p?token=***#2": 1e400, "big": 3}
    assert all(f"***{n}\"" in _pageable_text(shown).content for n in ("", "#2", "#3", "#4"))  # the spill file
    one = json.dumps({"a": [1.50, "\u00e9"], "u": f"ws://h/p?token={FAKE}"}, **dump)
    assert mask_cards_for_tool("mcp_hub_status", one) == one.replace(FAKE, "***")  # no equal keys: the text stays
    twice = f'{{"status":"pending","status":"done","url":"ws://h/p?token={FAKE}"}}'  # equal before the mask: as it was
    assert mask_cards_for_tool("mcp_hub_status", twice) == twice.replace(FAKE, "***")
    both = f'{{"s":1,"s":2,"ws://h/p?token={FAKE}1":3,"ws://h/p?token={FAKE}2":4}}'
    assert json.loads(mask_cards_for_tool("mcp_hub_status", both)) == {"s": 2, "ws://h/p?token=***": 3, "ws://h/p?token=***#2": 4}
    assert json.loads(mask_cards_for_tool("mcp_hub_status", "\u00a0" + both).strip()) == json.loads(mask_cards_for_tool("mcp_hub_status", both))


def test_many_json_keys_under_one_mask_are_renamed_in_linear_time():
    from agent.redact import _json_walk_redact

    def cost(n):
        start = time.process_time()
        assert len(_json_walk_redact({str(i): i for i in range(n)}, lambda _: "***", None, False)) == n
        return time.process_time() - start
    assert cost(8_000) < 10 * min(cost(2_000), cost(2_000)) + 0.05  # linear is 4 times, quadratic 16


@pytest.mark.parametrize("url", [
    f"http://10.0.0.5/p?token={FAKE}", f"http://10.0.0.5/p#token={FAKE}", f"ws://h.example/p?v=1&token={FAKE}&room=den", f"ws://admin:pw12345678@h.example/p?token={FAKE}",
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


@pytest.mark.parametrize("url", [f"ws://hub/p?token={FAKE}", f"ws://user:{FAKE}@hub/p", f"redis://:{FAKE}@hub/0"])
@pytest.mark.parametrize("before", ["ts=12:34:56,", "https://b.example,", "ws://h/p?v=1,", ""])
def test_a_tail_keeps_a_url_that_begins_at_the_cut_and_masks_one_cut_in_its_scheme(monkeypatch, before, url):
    from agent.redaction.url_params import url_masked_tail
    monkeypatch.setattr("agent.redact._REDACT_ENABLED", True)
    text = "line\n" + before + url + " end"
    for more in range(len(before)):
        assert url_masked_tail(text, len(url + " end") + more).endswith(url + " end")
    for cut in range(1, url.index(":") + 1):
        assert url_masked_tail(text, len(url + " end") - cut) == (url[cut:] + " end").replace(FAKE, "***")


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


def test_code_output_masks_a_credential_after_an_escaped_equals_sign():
    text = '{"url":"ws://10.0.0.5/warm?token\\u003d%s"}'  # no literal ``=`` in the whole output
    for text in (text, text.replace("003d", "003D")):
        assert redact_code_output(text % FAKE, force=True) == text % "***"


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
    f"https://a.example/cb#access_token={FAKE}&refresh_token={FAKE}", f"https://a.example/blob?sv=2&sig={FAKE}",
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


# A URL of a list that has no ``?`` of its own takes the parameters of the non-public URL before it.
SPLIT = ["ws://h/p?u=a,https://b.example&token={}", "ws://h/p?u=a,https://b.example/x&v=1&token={}&w=2 end",
         *(f"ws://h/p?u=a{sep}https://b.example&token={{}}" for sep in (";", "|", "'", "`", "][", "\\n")),
         "ws://h/p?u=a,https://b.example,https://c.example&token={}",
         "http://10.0.0.5/p?u=a,https://b.example&token={}",
         "https://a.example/go?next=ws://h/p?u=a,https://b.example&token={}"]


@pytest.mark.parametrize("surface, mask", SURFACES)
@pytest.mark.parametrize("text", SPLIT)
def test_a_parameter_after_a_split_off_url_belongs_to_the_url_before_it(surface, mask, text):
    assert surface(text.replace("{}", FAKE)) == text.replace("{}", mask)
    assert surface(text.replace("{}", "Zq7x?9LmP2kk")) == text.replace("{}", mask)


@pytest.mark.parametrize("surface, _mask", SURFACES)
@pytest.mark.parametrize("text", [
    f"ws://h/p?u=a,https://b.example,{PUBLIC}", f"ws://h/p?u=a,{PUBLIC}&key={FAKE}",
    f"https://a.example/x?u=a,https://b.example&token={FAKE}", f"ws://h/p?u=a https://b.example&token={FAKE}",
    f"ws://h/p?u=a,https://a.example/x?v=1,https://b.example&token={FAKE}",
    f"ws://h/p?u=a,https://b.example/cb#token={FAKE}", f"ws://h/p?u=a,https://b.example/cb#v=1&token={FAKE}"])
def test_a_public_link_after_a_non_public_url_keeps_its_own_parameters(surface, _mask, text):
    assert surface(text) == text


@pytest.mark.parametrize("text", SPLIT)
def test_a_cut_after_a_split_off_url_shows_no_part_of_the_credential(monkeypatch, text):
    from agent.redaction.url_params import url_masked_head, url_masked_tail
    monkeypatch.setattr("agent.redact._REDACT_ENABLED", True)
    text = text.replace("{}", FAKE)
    for limit in range(1, len(text)):
        for shown in (_terminal(url_masked_tail(text, limit)), _terminal(url_masked_head(text, limit))):
            assert not any(FAKE[i:i + 4] in shown for i in range(len(FAKE) - 3)), (limit, shown)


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


LOCAL = f"ws://10.0.0.5/warm?token={FAKE} or http://hub.ace/cb#sig={FAKE}"
REMOTE_TOOLS = ["mcp_hub_status", "mcp.hub.status", "browser_console", "tool_call"]


@pytest.mark.parametrize("name", REMOTE_TOOLS)
def test_an_mcp_or_browser_result_shows_the_model_no_non_public_credential(monkeypatch, name):
    from agent.tool_dispatch_helpers import make_tool_result_message
    monkeypatch.setattr("agent.redact._REDACT_ENABLED", True)
    for content in (LOCAL, json.dumps({"result": LOCAL}), [{"type": "text", "text": LOCAL}, {"type": "image_url"}]):
        shown = json.dumps(make_tool_result_message(name, content, "c1")["content"])
        assert FAKE not in shown and "ws://10.0.0.5/warm?token=*** or http://hub.ace/cb#sig=***" in shown


@pytest.mark.parametrize("value", [FAKE, "fake/" + FAKE])
@pytest.mark.parametrize("layers", [1, 2, 3])
def test_an_mcp_text_block_that_holds_slash_escaped_json_shows_no_credential(monkeypatch, layers, value):
    from agent.tool_dispatch_helpers import mask_cards_for_tool
    monkeypatch.setattr("agent.redact._REDACT_ENABLED", True)

    def block(secret):
        text = json.dumps({"url": f"ws://10.0.0.5/warm?token={secret}", "link": f"https://a.example/x?sig={FAKE}"}).replace("/", "\\/")
        for _ in range(layers):
            text = json.dumps({"result": text})
        return text
    assert mask_cards_for_tool("mcp_hub_status", block(value)) == block("***")


@pytest.mark.parametrize("value", ["ab'Cdef12345", FAKE + "'x/y", FAKE + "==", "pässwört-fake-1"])
@pytest.mark.parametrize("escaped", ["'", "&='/"])  # PHP's JSON_HEX_APOS; Gson, with PHP's slash
@pytest.mark.parametrize("layers", [0, 1, 2])
def test_a_json_escape_inside_a_credential_does_not_expose_it(monkeypatch, layers, escaped, value):
    from agent.tool_dispatch_helpers import mask_cards_for_tool
    monkeypatch.setattr("agent.redact._REDACT_ENABLED", True)

    def block(secret, text="see 'ws://10.0.0.5/warm?a=1&password={}&b=2' <ws://10.0.0.5/warm?token={}>"):
        text = json.dumps({"url": text.format(secret, secret), "link": f"https://a.example/x?sig={FAKE}"})
        for char in escaped:
            text = text.replace(char, "\\/" if char == "/" else f"\\u{ord(char):04x}")
        for _ in range(layers):
            text = json.dumps({"result": text})
        return text
    assert mask_cards_for_tool("mcp_hub_status", block(value)) == block("***")


@pytest.mark.parametrize("end", ["\\u0022,\\u0022k\\u0022", "\\u0027,", "\\u003c/a", "\\u003e", "\\u0026b=2", "\\u0023b"])
def test_a_json_escape_that_ends_the_url_or_parameter_stays(end):
    from agent.redaction.url_params import mask_url_param_secrets
    assert mask_url_param_secrets(f"ws://10.0.0.5/warm?token={FAKE}{end}", "***") == f"ws://10.0.0.5/warm?token=***{end}"


@pytest.mark.parametrize("value", ["Ab1\\u0027\\u00e9Zq7x9LmP", "Ab1'\\u00e9Zq7x9LmP", "Ab1'éZq7x9LmP", "Ab1\\u0027\\u0027Zq7x9LmP",
                                   "Ab1\\\\u0027\\\\u00e9Zq7x9LmP", "Ab1\\u0027\\u002bZq7x9LmP", FAKE + "\\u0027\\u00e9Zq7x"])
@pytest.mark.parametrize("end", ["", "\\u0027,", "\\u0027\\u003c", "\\u0027\\n", "'", "&b=2"])
def test_an_apostrophe_before_an_escaped_character_does_not_end_a_credential(value, end):
    from agent.redaction.url_params import mask_url_param_secrets
    assert mask_url_param_secrets(f"ws://10.0.0.5/warm?token={value}{end}", "***") == f"ws://10.0.0.5/warm?token=***{end}"


@pytest.mark.parametrize("escape", [str, str.upper])
@pytest.mark.parametrize("backslashes", ["\\", "\\\\", "\\\\\\\\"])
@pytest.mark.parametrize("between", ["><", ">, <", ">see:<", '","', "\0U=", "\n- "])
def test_an_escaped_bracket_quote_or_space_ends_the_url(between, backslashes, escape):
    from agent.redaction.url_params import mask_url_param_secrets
    between = "".join(c if c.isalnum() or c in ",:=-" else f"{backslashes}u{escape(f'{ord(c):04x}')}" for c in between)
    for hub in ("ws://10.0.0.5/warm?token={}", "ws://10.0.0.5/warm?v=1"):
        for link in (f"https://app.example.com/signin?token={FAKE}", f"https://b.example&token={FAKE}"):
            text = f"{hub}{between}{link}"
            assert mask_url_param_secrets(text.replace("{}", FAKE), "***") == text.replace("{}", "***")


@pytest.mark.parametrize("text", ["http://localhost:9090/g?expr=up\\u003e0\\u0026token={}", "http://10.0.0.5/\\u003cid\\u003e?token={}&v=1",
                                  "ws://h/p?q=\\u0022a\\u0020b\\u0022&v=1&sig={}", "ws://h/p?token={}\\u003e0&key={}"])
def test_an_escaped_bracket_quote_or_space_inside_a_url_exposes_no_later_credential(monkeypatch, text):
    from agent.redaction.url_params import mask_url_param_secrets, url_masked_head, url_masked_tail
    monkeypatch.setattr("agent.redact._REDACT_ENABLED", True)
    assert mask_url_param_secrets(text.replace("{}", FAKE), "***") == text.replace("{}", "***")
    text = text.replace("{}", FAKE)
    for limit in range(1, len(text)):
        for shown in (_terminal(url_masked_tail(text, limit)), _terminal(url_masked_head(text, limit))):
            assert not any(FAKE[i:i + 4] in shown for i in range(len(FAKE) - 3)), (limit, shown)


@pytest.mark.parametrize("surface, mask", SURFACES)
@pytest.mark.parametrize("between", ["),[Download the file](", "),[download](", ")[a,b](", "),![](", ");[x]("])
def test_a_public_markdown_link_after_a_non_public_one_stays(surface, mask, between):
    for hub in ("[hub](ws://hub/status?v=1", "[hub](ws://hub/p?token={}"):
        text = f"{hub}{between}https://files.example/download?sig={FAKE})"
        assert surface(text.replace("{}", FAKE)) == text.replace("{}", mask)


@pytest.mark.parametrize("text", ['{"url":"ws://h/p?token={}","note":"](https://example.com)"}', "{'url': 'ws://h/p?token={}', 'note': '](https://example.com)'}",
                                  '{\\"url\\":\\"ws://h/p?token={}\\",\\"note\\":\\"](https://example.com)\\"}',
                                  "\\u0022ws://h/p?token={}\\u0022,\\u0022](https://example.com)\\u0022"])
@pytest.mark.parametrize("value", ["a1b2c3d4,[e5f6a7b8", "a1b2c3d4[e5f6a7b8"])
def test_a_bracket_in_a_credential_and_a_link_in_the_next_string_are_no_markdown_link(text, value):
    from agent.redaction.url_params import mask_url_param_secrets
    assert mask_url_param_secrets(text.replace("{}", value), "***") == text.replace("{}", "***")


@pytest.mark.parametrize("between", ["),[file](", "),[Don't \\u0026 go](", "),![a b](", ",", "|", "\\n"])
def test_a_public_link_after_a_url_that_holds_an_escaped_bracket_stays(between):
    from agent.redaction.url_params import mask_url_param_secrets
    text = f"[hub](ws://hub/p?expr=up\\u003e0\\u0026token={{}}{between}https://files.example/download?sig={FAKE})"
    assert mask_url_param_secrets(text.replace("{}", FAKE), "***") == text.replace("{}", "***")


@pytest.mark.parametrize("name", REMOTE_TOOLS)
@pytest.mark.parametrize("text", PUBLIC_LINKS)
def test_an_mcp_or_browser_result_keeps_a_public_link(monkeypatch, name, text):
    from agent.tool_dispatch_helpers import mask_cards_for_tool
    monkeypatch.setattr("agent.redact._REDACT_ENABLED", True)
    assert mask_cards_for_tool(name, text) == text


def test_tool_results_follow_the_opt_out_and_file_reads_keep_their_own_mask(monkeypatch):
    from agent.tool_dispatch_helpers import mask_cards_for_tool
    monkeypatch.setattr("agent.redact._REDACT_ENABLED", True)
    assert mask_cards_for_tool("read_file", LOCAL) == LOCAL  # the tool has run the pass, with its own mask
    monkeypatch.setattr("agent.redact._REDACT_ENABLED", False)
    assert mask_cards_for_tool("mcp_hub_status", LOCAL) == LOCAL


def _tui_process_list(monkeypatch, registry):
    from tui_gateway import server
    monkeypatch.setattr(server, "_session_process_keys", lambda session: frozenset({"k"}))
    return server._session_processes({})


def _owner_process_list(monkeypatch, registry):
    from types import SimpleNamespace

    from gateway.session_ancillary import process_snapshot
    authority = SimpleNamespace(sessions={"s": SimpleNamespace(route="k")})
    return process_snapshot(authority, SimpleNamespace(session_id="s"), None, [], {"k"})


@pytest.mark.parametrize("view, limit", [(_tui_process_list, 4000), (_owner_process_list, 32768)])
def test_a_process_view_cut_inside_a_url_shows_no_credential(monkeypatch, view, limit):
    from terminal_backends import process_registry as module
    monkeypatch.setattr("agent.redact._REDACT_ENABLED", True)
    registry = module.ProcessRegistry()
    monkeypatch.setattr(module, "process_registry", registry)
    url = f"ws://h/p?token={FAKE}\n"
    for shown in range(2, len(url)):  # a whole URL is the owner's to see
        registry._finished["p"] = module.ProcessSession(
            id="p", command="cat notes.txt", exit_code=0, exited=True, session_key="k", owner_task_id="k",
            output_buffer="line\n" + url + "x" * (limit - shown))
        [row] = view(monkeypatch, registry)
        assert row["output_tail"].endswith("\n" + "x" * (limit - shown))
        assert not any(FAKE[i:i + 4] in row["output_tail"] for i in range(len(FAKE) - 3)), shown


@pytest.mark.parametrize("unit", ["://", "://a?token=", ":\\/\\/", "x?token=1&", "://a?" + "&token=" * 3, "://a?token=)",
                                  "https://a.example?token=1&", "https://a.example/", ",", ",ws", "\\n", ",ws://h?token=",
                                  "\\", ":\\", "://a?token=\\", "://a?token=\\u0027", "\\u0027", "'", "\\u003c", "\\u003", "[", "[a](", "[a", ",![a", "[a b", "\\u003e&token=", "\\u003e:\\", "\\u003e[a", "\\n\\"])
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


PASS = "Zq7xLm9PkVw4Jt"  # no two characters of it stand elsewhere in the texts below
USERINFO = [  # what stands before the credential, the credential, what stands after it
    ("ws://user:", PASS, "@h/p"), ("https://user:", PASS, "@a.example/x?v=1"), ("mqtt://:", PASS, "@h"),
    ("ws://user:", "Zq7x<Lm9:Pk,Vw4'Jt", "@h/p"), ("redis://:", "Zq7x/Lm9?Pk#Vw4\"Jt", "@h:6379/0"),
    ("https://", PASS, "@a.example/r.git"), ("https://b.example,ws://user:", PASS, "@h/p"),
    ("redis://:", "Zq7x\"Lm/9Pk", "@h:6379/0"), ("redis://a\"b:", "Zq7x<Lm\",9>Pk", "@h"), ("amqp://u:", "Zq7x\"}Lm/9", "@h"),
    ("ws://user:", PASS, f"@h/p?token={FAKE}&v=1"), (f"ws://h/p?token={FAKE}&next=ws://user:", PASS, "@h/p"),
]


def _shows(secret, shown):
    return any(secret[i:i + 2] in shown for i in range(len(secret) - 1))


@pytest.mark.parametrize("before, secret, after", USERINFO)
@pytest.mark.parametrize("lead, end", [("", ""), ("one two ", " end\nlast"), ("A=1\0U=", "\0B=2")])
def test_a_cut_anywhere_in_a_url_shows_no_part_of_a_userinfo_credential(monkeypatch, before, secret, after, lead, end):
    from agent.redaction.url_params import url_masked_head, url_masked_tail
    monkeypatch.setattr("agent.redact._REDACT_ENABLED", True)
    text, start = lead + before + secret + after + end, len(lead + before)
    for cut in range(1, len(text)):
        head, tail = url_masked_head(text, cut), url_masked_tail(text, len(text) - cut)
        assert len(head) <= cut and len(tail) <= len(text) - cut
        for shown in (_terminal(head), _terminal(tail)):
            assert not _shows(secret, shown) and FAKE[:4] not in shown and FAKE[-4:] not in shown, (cut, shown)
        if start < cut < start + len(secret):  # inside the credential: all of it goes, nothing else
            assert head == text[:start].replace(FAKE, "***") or (FAKE in before and head == text[:start])
            assert tail == (after + end).replace(FAKE, "***")


@pytest.mark.parametrize("surface", ["capture", "watch", "truncate"])
@pytest.mark.parametrize("before, secret, after", USERINFO[:6])
def test_a_head_cut_on_every_surface_shows_no_part_of_a_userinfo_credential(monkeypatch, surface, before, secret, after):
    monkeypatch.setattr("agent.redact._REDACT_ENABLED", True)
    cut_url, url = _head_cuts()[surface], before + secret + after + " ws:// "
    for at in range(600, 800) if surface == "capture" else range(1, len(url) + 2):
        assert not _shows(secret, shown := _terminal(cut_url(url, at))), (at, shown[-200:])


@pytest.mark.parametrize("before, secret, after", USERINFO[:6])
def test_background_and_capture_tails_show_no_part_of_a_userinfo_credential(monkeypatch, before, secret, after):
    from agent.redaction.exact_stream import ExactValueStreamScrubber
    from terminal_backends.environment_output import _BoundedOutputCollector
    from terminal_backends.process_registry import ProcessSession
    monkeypatch.setattr("agent.redact._REDACT_ENABLED", True)
    url = before + secret + after + "\n"
    for shown in range(1, len(url) + 1):
        session = ProcessSession(id="p", command="cat notes.txt", max_output_chars=1000)
        session.append_output("line\n" + url)
        session.append_output("-" * (1000 - shown))
        collector = _BoundedOutputCollector(1000, scrubber=ExactValueStreamScrubber())
        collector.append("-" * 5000 + "\n" + url)
        collector.append("-" * (1000 - 400 - shown))
        for output in (session.output_buffer, collector.render()):
            assert len(output) <= 1000 and not _shows(secret, _terminal(output)), (shown, output[:60])


def test_a_head_that_ends_at_the_cut_drops_what_may_be_a_credential(monkeypatch):
    """A capture's head can hold nothing past the cut, so the ``@`` that would settle it is not there."""
    from agent.redaction.url_params import url_masked_head
    monkeypatch.setattr("agent.redact._REDACT_ENABLED", True)
    for text, kept in [("ws://user:Zq7xLm", "ws://user:"), ("redis://:Zq7x/Lm9", "redis://:"), ("https://Zq7xLm9Pk", "https://"),
                       ("https://app.example.com", None), ("https://a.example:8443/x", None), ("ws://h/p:Zq7x", None),
                       ("redis://:Zq7x\"Lm/9", "redis://:"), ("redis://:Zq7x\"", "redis://:"), ("redis://a\"b:Zq<7\"}x", "redis://a\"b:"),
                       ('{"u":"redis://h:6379","k":"v:w', None), ('{"u":"redis://h","k":"v:w', None),
                       ('[{"u":"redis://h:6379"},{"k":"v:w', None), ('["redis://h:6379"],"k":"v:w', None),
                       ('{"redis://h:6379":{"k":"v:w', None), ('"{\\"u\\":\\"redis://h:6379\\",\\"k\\":\\"v:w', None),
                       ('["redis://cache:6379",123', None), ('{"redis://cache:6379":-1', None), ('["redis://h:6379/0"],"k":tr', None),
                       ('[\\"postgres://h:5432/app\\",1', None), ("redis://:6379x\",1", "redis://:"), ("redis://:637912\",1", "redis://:"),
                       ("note: a b:c", None)]:
        assert url_masked_head(text, len(text)) == (text if kept is None else kept)


@pytest.mark.parametrize("token", [PASS * 3, "Zq7xLm9P.kVw4Jt" * 3])
def test_a_captured_head_that_ends_at_the_at_sign_shows_no_part_of_a_bare_token(monkeypatch, token):
    """The stored head can stop right after ``TOKEN@``; the render then cuts it again, inside the token."""
    from agent.redaction.url_params import url_masked_head
    monkeypatch.setattr("agent.redact._REDACT_ENABLED", True)
    text, start = f"https://{token}@", len("https://")
    for limit in range(1, len(text) + 1):
        assert url_masked_head(text, limit) == text[:min(limit, start)]
    shown = _terminal(_head_cuts()["capture"](text + "a.example/r.git ", 601 + len(text)))  # 400 characters stored
    assert "\nhttps://\n\n... [OUTPUT TRUNCATED" in shown and not _shows(token, shown)


def test_cuts_outside_userinfo_placeholders_and_the_opt_out_are_plain_slices(monkeypatch):
    from agent.redaction.url_params import url_masked_head, url_masked_tail
    monkeypatch.setattr("agent.redact._REDACT_ENABLED", True)
    plain = ["ws://user:${HUB_PASSWORD}@h/p", "https://a.example:8443/x?mail=a@b.example", "ws://h.example:9121/p user:x@y"]
    for text in plain:
        for cut in range(1, len(text)):
            assert (url_masked_head(text, cut), url_masked_tail(text, len(text) - cut)) == (text[:cut], text[cut:])
    monkeypatch.setattr("agent.redact._REDACT_ENABLED", False)
    text = f"ws://user:{PASS}@h/p"
    assert (url_masked_head(text, 15), url_masked_tail(text, 9)) == (text[:15], text[-9:])


@pytest.mark.parametrize("unit", ["x", "://", "redis://", "redis://a:", "ws://u:p@h,", "https://aaaaaaaa", "a:b@"])
def test_cuts_in_repeated_userinfo_parts_take_linear_time(monkeypatch, unit):
    from agent.redaction.url_params import url_masked_head, url_masked_tail
    monkeypatch.setattr("agent.redact._REDACT_ENABLED", True)

    def cost(n):
        text, spent = unit * n, []
        for _ in range(3):
            start = time.process_time()
            url_masked_head(text, len(text) // 2)
            url_masked_tail(text, len(text) // 2)
            spent.append(time.process_time() - start)
        return min(spent)
    assert cost(40_000) < 8 * cost(10_000) + 0.01  # linear is 4 times, quadratic 16
