"""Invariant tests for fail-closed structure-aware redaction."""
from __future__ import annotations

import json
import time

import pytest

from agent.redact import redact_sensitive_text, redact_terminal_output
from agent.redact_secret_lists import EVERYDAY_LIST_KEYS
from agent.redact_structured import redact_structured


def _settled(payload) -> bool:
    serialized = json.dumps(payload, ensure_ascii=False, default=str)
    return redact_sensitive_text(serialized, force=True) == serialized


CORRUPTING = [
    {"cmd": "psql; export DB_PASSWORD=pw1longervalue99"},
    {"backslash": "path\\to\\OPENAI_API_KEY=sk-abcdefghijklmnopqrst"},
]

SURVIVING = [
    {"password": "hunter2horse"},
    {"api_key": "abc123def456ghi"},
    {"token": "sk-proj-abc123def456ghi789jkl012"},
    {"note": "ghp_" + "A" * 40},
    {"db": "postgres://user:supersecret@localhost:5432/db"},
]

SENTINEL = "[redaction-unverified]"


@pytest.mark.parametrize("payload", CORRUPTING + SURVIVING)
def test_result_is_a_fixed_point_of_the_authoritative_redactor(payload):
    assert _settled(redact_structured(payload))


@pytest.mark.parametrize("payload", CORRUPTING)
def test_secret_is_removed_and_whole_document_redaction_keeps_json_valid(payload):
    # Fork: the JSON guard in redact_sensitive_text keeps a whole document parseable.
    whole = json.loads(redact_sensitive_text(json.dumps(payload), force=True))
    assert whole.keys() == payload.keys()
    for key, raw in payload.items():
        assert whole[key] != raw, f"{key} survived whole-document redaction"

    out = redact_structured(payload)

    for key, raw in payload.items():
        assert out[key] != raw, f"{key} survived unredacted"
    assert _settled(out)


def test_nested_dict_list_and_tuple_are_walked_without_losing_their_shapes():
    payload = {
        "deep": {"inner": {"password": "hunter2horse"}},
        "rows": [{"api_key": "abc123def456ghi"}, ["x-api-key: abc123"]],
        "pair": ("OPENAI_API_KEY=sk-abcdefghijklmnopqrst", "plain"),
    }

    out = redact_structured(payload)

    assert out["deep"]["inner"]["password"] != "hunter2horse"
    assert out["rows"][0]["api_key"] != "abc123def456ghi"
    assert out["rows"][1][0] != "x-api-key: abc123"
    assert out["pair"][0] != "OPENAI_API_KEY=sk-abcdefghijklmnopqrst"
    assert isinstance(out["rows"], list)
    assert isinstance(out["pair"], tuple)
    assert _settled(out)


def test_benign_values_pass_through_verbatim():
    payload = {
        "summary": "fixed the bug in run_agent.py",
        "changed_files": ["run_agent.py", "cli.py"],
        "nested": {"tuple": ("a", "b")},
        "number": 12,
        "ratio": 0.75,
        "ok": True,
        "nothing": None,
        "empty": "",
    }

    assert redact_structured(payload) == payload


@pytest.mark.parametrize(
    "key",
    ("password", "api_key", "bearer", "key_material", "access_token"),
)
def test_dict_key_context_is_preserved(key):
    assert redact_structured({key: "abc123def456ghi"})[key] != "abc123def456ghi"


def test_nonserializable_object_with_secret_carrying_str_fails_closed():
    class Carrier:
        def __str__(self) -> str:
            return "OPENAI_API_KEY=sk-abcdefghijklmnopqrst"

    out = redact_structured({"obj": Carrier()})

    assert "sk-abcdefghijklmnopqrst" not in json.dumps(out, default=str)
    assert _settled(out)


def test_nonserializable_benign_leaf_does_not_raise():
    out = redact_structured({"s": {"a"}})

    assert _settled(out)


def test_redactor_exception_propagates_without_returning_raw_data(monkeypatch):
    def boom(_text, *, force=False, **kwargs):
        raise RuntimeError("redactor unavailable")

    monkeypatch.setattr("agent.redact.redact_sensitive_text", boom)

    with pytest.raises(RuntimeError, match="redactor unavailable"):
        redact_structured({"tok": "sk-abcdefghijklmnopqrst"})


def test_truncating_redactor_cannot_return_raw_data(monkeypatch):
    def truncating(text, *, force=False, **kwargs):
        return text[: max(0, len(text) - 6)]

    monkeypatch.setattr("agent.redact.redact_sensitive_text", truncating)

    out = redact_structured({"tok": "sk-abcdefghijklmnopqrst"})

    assert "sk-abcdefghijklmnopqrst" not in json.dumps(out)


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"tok": "sk-abcdefghijklmnopqrst"}, {"_redaction": SENTINEL}),
        (["sk-abcdefghijklmnopqrst"], [SENTINEL]),
        (("sk-abcdefghijklmnopqrst",), [SENTINEL]),
        ("sk-abcdefghijklmnopqrst", SENTINEL),
    ],
)
def test_never_settling_redactor_returns_content_free_sentinel(
    monkeypatch, payload, expected
):
    def always_changes(text, *, force=False, **kwargs):
        return text + "!"

    monkeypatch.setattr("agent.redact.redact_sensitive_text", always_changes)

    assert redact_structured(payload) == expected


@pytest.mark.parametrize("glue", ["中", "é", "ü"])
def test_token_glued_to_non_ascii_text_is_masked_without_erasing_siblings(glue):
    token = "sk-" + "proj" + "A" * 30
    out = redact_structured({"note": glue + token, "safe": "keep", glue: glue + token})
    assert out["safe"] == "keep"
    assert token not in json.dumps(out, ensure_ascii=False)
    assert out["note"].startswith(glue + "sk-")
    assert _settled(out)


_ENV_SECRET = "DB_PASSWORD=pw1longer" + "value99"


@pytest.mark.parametrize(
    "payload, expected",
    [
        ({"env": [_ENV_SECRET], "safe": "keep"}, {"env": ["***"], "safe": "keep"}),
        ({"safe": "keep", "env": [_ENV_SECRET]}, {"safe": "keep", "env": ["***"]}),
        ({"env": [[_ENV_SECRET]], "safe": "keep"}, {"env": [["***"]], "safe": "keep"}),
        ({"env": (_ENV_SECRET,), "safe": "keep"}, {"env": ("***",), "safe": "keep"}),
        ([_ENV_SECRET, "keep"], ["***", "keep"]),
    ],
)
def test_env_secret_in_list_item_masks_only_that_item(payload, expected):
    assert redact_structured(payload) == expected


def test_export_assignment_in_list_item_keeps_siblings():
    secret = "export OPENAI_API_KEY=" + "sk-" + "a" * 30
    out = redact_structured({"commands_run": [secret, "ls"], "summary": "done"})
    assert out["summary"] == "done"
    assert out["commands_run"][1] == "ls"
    assert "a" * 30 not in json.dumps(out)
    assert _settled(out)


@pytest.mark.parametrize(
    "secret_text",
    [
        "curl -H 'Authorization: Bearer " + "abcdef0123456789abcdef" + "' https://api.example.com",
        "mysql --password=" + "Zq8xR2vT9pL4mN7kQwE" + " -h db",
        "TOKEN=" + "6f1d2a9c8b3e4f5a6d7c8b9a0e1f2d3c",
        "db.password=" + "hunter2verylongpassword",
    ],
)
def test_secret_whose_first_mask_is_masked_again_keeps_siblings(secret_text):
    # One redaction pass leaves a head/tail mask another rule masks on the next pass;
    # the leaf pass must reach that fixed point itself, or _settled fails and the hard
    # pass erases every sibling.
    out = redact_structured({"cmd": secret_text, "argv": [secret_text], "summary": "keep"})

    assert out["summary"] == "keep"
    assert out["cmd"] != secret_text
    assert out["argv"][0] != secret_text
    assert _settled(out)


def test_credential_in_mapping_key_does_not_erase_safe_siblings():
    token = "ghp_" + "A" * 40
    payload = {"counts": {token: "one call"}, "summary": "keep"}

    out = redact_structured(payload)

    assert out["summary"] == "keep"
    assert list(out["counts"].values()) == ["one call"]
    assert token not in json.dumps(out)
    assert _settled(out)


_AUTH_VALUES = [
    "Bearer " + "opaqueCred1234567890abcd",
    "Basic " + "dXNlcjpwYXNzd29yZA==",
    'Digest username="u", response="' + "6629fae49393a05397450978507c4ef1" + '"',
    "short7",
]
_AUTH_KEYS = ["Authorization", "authorization", "AUTHORIZATION", "aUtHoRiZaTiOn",
              "Proxy-Authorization", "proxy-authorization", "PROXY-AUTHORIZATION", "proxy_authorization"]
_NEIGHBOURS = {"Accept": "application/json", "User-Agent": "hermes/1.0", "X-Request-Id": "req-42",
               "authorization_endpoint": "https://idp.example/authorize", "authorized": "yes", "author": "ace"}


def _secret_part(value):
    return value.split('response="')[-1].split(" ")[-1].rstrip('"')


@pytest.mark.parametrize("value", _AUTH_VALUES)
@pytest.mark.parametrize("key", _AUTH_KEYS)
def test_authorization_header_is_masked_and_neighbours_are_untouched(key, value):
    payload = {"request": {"headers": {key: value, **_NEIGHBOURS}, "hops": [{"headers": {key: value}}]}, "status": 401}
    out = redact_structured(payload)
    assert _secret_part(value) not in json.dumps(out)
    assert out["request"]["headers"].keys() == payload["request"]["headers"].keys()
    assert {k: out["request"]["headers"][k] for k in _NEIGHBOURS} == _NEIGHBOURS
    assert out["status"] == 401
    assert _settled(out)


@pytest.mark.parametrize("value", _AUTH_VALUES)
@pytest.mark.parametrize("key", _AUTH_KEYS)
def test_sibling_key_lists_mask_authorization_too(key, value):
    from agent.redact import is_secret_field_name, redact_sensitive_json

    headers = {"headers": {key: value, **_NEIGHBOURS}}
    doc = json.dumps(headers)
    outs = {
        "leaf": json.dumps(redact_sensitive_json(headers, force=True)),
        "json": redact_sensitive_text(doc, force=True),
        "log line": redact_sensitive_text("sent " + doc, force=True),
        "json in json": redact_sensitive_text(json.dumps({"output": doc}), force=True),
        "repr": redact_sensitive_text(repr(headers), force=True),
    }
    for shape, out in outs.items():
        assert _secret_part(value) not in out, (shape, out)
        for kept in _NEIGHBOURS.values():
            assert kept in out, (shape, out)
    assert json.loads(outs["log line"].removeprefix("sent ")).keys() == headers.keys()
    assert json.loads(json.loads(outs["json in json"])["output"]).keys() == headers.keys()
    assert is_secret_field_name(key)


@pytest.mark.parametrize("value", ["Bearer ${API_TOKEN}", "Bearer $(gh auth token)", "Bearer ***"])
def test_authorization_reference_or_masked_value_is_kept(value):
    payload = {"headers": {"Authorization": value, "Proxy-Authorization": value}}
    assert redact_structured(payload) == payload


# --- t_853eb8cc: list items under a credential key, and the API-key headers in every pass ---

_OPAQUE = "opaqueCred" + "1234567890abcd"
_API_HEADERS = ["x-api-key", "X-Api-Key", "x-goog-api-key", "api-key", "apikey", "x-api-token", "x-auth-token", "x-access-token"]


def _every_pass(payload):
    """``payload`` through each redaction pass, as text."""
    from agent.redact import redact_sensitive_json

    doc = json.dumps(payload)
    outs = {
        "structured": json.dumps(redact_structured(payload)),
        "structured, json in json": json.dumps(redact_structured({"output": doc})),
        "leaf": json.dumps(redact_sensitive_json(payload, force=True)),
        "leaf, json in json": json.dumps(redact_sensitive_json({"output": doc}, force=True, json_strings=True)),
        "json": redact_sensitive_text(doc, force=True),
        "indented json": redact_sensitive_text(json.dumps(payload, indent=2), force=True),
        "json in json": redact_sensitive_text(json.dumps({"output": doc}), force=True),
        "indented json in json": redact_sensitive_text(json.dumps({"output": json.dumps(payload, indent=2)}), force=True),
        "json in json in json": redact_sensitive_text(json.dumps({"o": json.dumps({"output": doc})}), force=True),
        "secret file": redact_sensitive_text(doc, force=True, file_read=True, secret_file=True),
    }
    for shape, out in outs.items():
        value = json.loads(out)
        while isinstance(value, dict) and value.keys() <= {"o", "output"}:
            value = next(iter(value.values()))
            value = json.loads(value) if isinstance(value, str) else value
        assert value.keys() == payload.keys(), (shape, out)
    # Inside a line the structural JSON guard does not run: the pattern passes alone must hold.
    outs["log line"] = redact_sensitive_text("sent " + doc + " ok", force=True)
    assert json.loads(outs["log line"].removeprefix("sent ").removesuffix(" ok")).keys() == payload.keys()
    outs["log line, json in json"] = redact_sensitive_text("got " + json.dumps({"output": doc}), force=True)
    outs["repr"] = redact_sensitive_text(repr(payload), force=True)
    outs["exception line"] = redact_terminal_output("ValueError: " + repr(payload), "python app.py", force=True)
    return outs


@pytest.mark.parametrize("wrap", [
    lambda s: [s], lambda s: (s,), lambda s: ["", 7, None, [[s]]], lambda s: [{"name": "keep-name"}, [], s],
], ids=["list", "tuple", "nested", "after an object"])
@pytest.mark.parametrize("key", ["Authorization", "Proxy-Authorization", "api_key", "password", "client_secret",
                                 "DB_PASSWORD", "aws_secret_access_key", "token", *_API_HEADERS])
def test_string_items_of_a_list_under_a_secret_key_are_masked(key, wrap):
    secret = ("Bearer " if "uthorization" in key else "") + _OPAQUE
    payload = {"safe": ["keep-one", "keep-two"], key: wrap(secret), "max_tokens": 4096, "after": ["keep-three"]}
    for shape, out in _every_pass(payload).items():
        assert _OPAQUE not in out, (shape, out)
        for kept in ("keep-one", "keep-two", "4096", "keep-three") + (("keep-name",) if "keep-name" in repr(payload) else ()):
            assert kept in out, (shape, out)


def test_structured_masks_each_item_and_keeps_shape_and_neighbours():
    payload = {"password": ["short7"], "n": [1],
               "x-api-key": ["short7", (_OPAQUE, {"name": "prod", "tags": ["blue"]})], "tags": ["blue", ["green"]]}
    assert redact_structured(payload) == {
        "password": ["***"], "n": [1],
        "x-api-key": ["***", ("***", {"name": "prod", "tags": ["blue"]})], "tags": ["blue", ["green"]]}


@pytest.mark.parametrize("key, value", [
    ("Authorization", "Bearer ${API_TOKEN}"), ("Authorization", "Bearer ***"), ("api_key", "${API_TOKEN}"), ("api_key", "***"),
    ("password", "${DB_PASSWORD}"), ("password", "***"), ("passkey", "${PASSKEY}"), ("secrets", "${API_TOKEN}"),
    ("x-api-key", "${API_TOKEN}"), ("x-api-key", "***"), ("token", "«redacted:ghp_…»"),
])
def test_reference_or_masked_list_item_is_kept(key, value):
    for payload in ({key: [value, [value]]}, *([{key: value}] if key == "x-api-key" else [])):
        assert redact_structured(payload) == payload
        for shape, out in _every_pass(payload).items():
            plain = out.replace("\\", "")  # any escape depth
            assert value in plain or json.dumps(value)[1:-1].replace("\\", "") in plain, (shape, out)


def test_everyday_key_masks_only_items_that_look_like_a_credential():
    for shape, out in _every_pass({"secrets": [_OPAQUE, "prod"], "stop_tokens": ["END", "a" * 30]}).items():
        assert _OPAQUE not in out and "prod" in out and "a" * 30 in out, (shape, out)


@pytest.mark.parametrize("key", _API_HEADERS)
def test_api_key_headers_are_masked_in_every_pass(key):
    from agent.redact import is_secret_field_name

    payload = {key: _OPAQUE, **_NEIGHBOURS, "x-api-version": "2026-01-01"}
    for shape, out in _every_pass(payload).items():
        assert _OPAQUE not in out, (shape, out)
        for kept in (*_NEIGHBOURS.values(), "2026-01-01"):
            assert kept in out, (shape, out)
    assert is_secret_field_name(key)


@pytest.mark.parametrize("value", [
    'Digest username="u", response="' + "6629fae49393a05397450978507c4ef1" + '"', "ends in a backslash\\", "it's 'quoted'",
    "line\nbreak", "]}, not the end",
])
def test_list_item_with_quotes_escapes_or_brackets_is_masked_whole(value):
    for shape, out in _every_pass({"password": [value, _OPAQUE], "safe": "keep"}).items():
        assert _OPAQUE not in out and "keep" in out, (shape, out)
        for word in ("6629fae49393", "backslash", "quoted", "break", "not the end"):
            assert word not in out, (shape, out)


@pytest.mark.parametrize("key, item", [
    *((key, "abc") for key in _API_HEADERS), ("Authorization", "Bearer x"), ("Proxy-Authorization", "abc"),
    # A key that can only name a credential: the item's shape cannot clear it.
    *((key, "short7") for key in ("api_key", "apiKey", "API_KEY", "x_api_key", "api_keys", "secret", "client_secret",
                                  "clientSecret", "webhook_secrets", "passwd", "access_token", "refresh_token",
                                  "auth_token", "access_tokens", "bearer", "private_key", "privateKey", "signing_key",
                                  "key_material", "client-key-data", "passkey", "mam_id", "cf_clearance", "credential")),
    ("password", "hunter2-Xy9!"), ("password", "hunter2"), ("passwords", "hunter2"), ("DB_PASSWORD", "blue"),
    ("mysql_pwd", "blue"), ("torrent_pass", "blue"),
    # An everyday word: the item itself looks like a credential.
    *((key, _OPAQUE) for key in sorted(EVERYDAY_LIST_KEYS)), ("github_token", _OPAQUE),
    ("token", "9f86d081884c7d65"), ("pass", "hunter2-Xy9!"), ("secrets", "a1b2-C3d4-e5F6-g7H8"),
])
def test_list_item_that_can_be_a_credential_is_masked(key, item):
    for shape, out in _every_pass({key: [item, [item]], "safe": ["keep"]}).items():
        assert item not in out and "keep" in out, (shape, out)


@pytest.mark.parametrize("key, items", [
    ("pass", ["test_a", "tests/agent/test_redact_structured.py::TestRedact::test_masks_all[json-2]", "TestLongCamelCaseName"]),
    ("pass", ["hunter2"]),  # the accepted limit: a list under the bare word is far more often test results
    ("token", ["foo", "bar"]), ("tokens", [12, 4096]), ("eos_token", ["</s>", "END"]),
    *((key, ["name", "prod"]) for key in sorted(EVERYDAY_LIST_KEYS)),
    ("token", ["claude-opus-5-6", "llama-3.3-70b-instruct", "gpt-5.6-2026-12-01", "The quick Brown fox"]),
    ("secrets", ["prod-database-backup-name", "config/settings.local.yaml"]),
    # Not secret keys: cache, object and dedup keys are hashes and ids.
    ("keys", ["9f86d081884c7d65" * 4, "3f2b8c1e-7a4d-4e9b-b1c6-5d0e9f8a7b6c"]), ("key", ["9f86d081884c7d65" * 4]),
])
def test_list_of_plain_names_under_a_secret_key_stays_readable(key, items):
    payload = {key: [*items, items], "after": 1}
    assert redact_structured(payload) == payload
    for shape, out in _every_pass(payload).items():
        for item in items:
            assert out.count(str(item)) >= 2, (shape, out)  # the plain and the nested one


def test_text_after_a_cut_off_list_and_source_code_are_untouched():
    for text in ('{"api_key": ["***", \nthen he said "hello there" and "bye"', "see \"token\": [docs] and \"quoted words\""):
        assert redact_sensitive_text(text, force=True) == text
    source = 'HEADERS = {"api_key": ["fixture-value-one"]}'
    assert redact_sensitive_text(source, force=True, code_file=True) == source


@pytest.mark.parametrize("unit", [
    '"api_key": [', '"api_key": ["a", ', '{"api_key": [{"password": [', "'api_key': ['x\\", '"api_key": [\\', "\\", '\\"', '"', "[",
    '"api_key": ["\n', '"api_key": [' + '\\"a\\",' * 20, '"api_key": [1, 2, true, \\n ',
])
def test_secret_list_scan_is_linear(unit):
    from agent.redact import is_secret_list_key
    from agent.redact_secret_lists import secret_list_items

    def best(size):
        text = '"api_key": ["' * 3 + unit * (size // len(unit))
        times = []
        for _ in range(3):
            start = time.perf_counter()
            for _item in secret_list_items(text, lambda key, quote: is_secret_list_key(key)):
                pass
            times.append(time.perf_counter() - start)
        return min(times)

    # 4x the input: ~4x when linear, ~16x when quadratic.
    assert best(400_000) < max(10 * best(100_000), 0.5)
