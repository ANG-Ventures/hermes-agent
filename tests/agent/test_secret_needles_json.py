"""t_4cf76753: a credential stored as JSON is known by its inner values, not by its keys and punctuation.

Cut at spaces, such a record made needles like ``{"access":``: ordinary JSON in a card comment then held a "known
credential" that no operator can release, and the inner secret written alone was not known. Every value is made up.
"""

import json

import pytest

from agent import secret_needles as sn
from agent import secret_served as ss
from agent.redact import known_secret_classes, redact_registered_vault_values

CFG = {
    "never_print_names": {"password": "password", "credential": "credential", "notesPlain": "notes"},
    "printable_names": ["username", "client id", "expires"],
    "label_patterns": [["secret", "credential"], ["token", "credential"], ["private", "key"], ["card", "card"]],
    "sweep_ignore_names": ["cardholder name", "type"],
}
ACCESS = "TESTONLYaccess0001/x+y=="  # made up, like every value below
REFRESH = "testonly-refresh-0002-qqzz"
PHRASE = "testonly-wordy-phrase"  # word-like, under a key that names a secret
LISTED = "TESTONLYlisted0004"
NESTED = "TESTONLYnested0005"
SECRETS = (ACCESS, REFRESH, PHRASE, LISTED, NESTED)
DOC = {
    "access": ACCESS,
    "refresh": REFRESH,
    "expiresAt": 1760000000123,
    "db_password": PHRASE,
    "type": "service_account",
    "token_type": "authorization_code",
    "subscription": "default_claude_max_20x",
    "scopes": ["user:inference", "user:sessions:claude_code"],
    "client_id": "TESTONLYclient0006",
    "cardholder_name": "Testonlyson",
    "more": {"list": [LISTED], "text": json.dumps({"value": NESTED})},
}
FORMATS = {
    "spaced": json.dumps(DOC),
    "indented": json.dumps(DOC, indent=2),
    "tabs": json.dumps(DOC, indent="\t"),
    "compact": json.dumps(DOC, separators=(",", ":")),
}
# what an agent writes about such a file: its keys, its shape, its harmless values
PROSE = (
    '{"access": "...", "refresh": "...", "expiresAt": 1760000000123, "db_password": "", "type": "service_account"}',
    '{\n  "access": null,\n  "subscription": "default_claude_max_20x",\n  "scopes": ["user:inference"]\n}',
    "a service_account with token_type authorization_code and scope user:sessions:claude_code",
    "expiresAt 1760000000123, client TESTONLYclient0006, holder Testonlyson",
)


@pytest.fixture
def store(tmp_path, monkeypatch):
    """Put one op-cache record in an empty fleet root; both readers of the needles start afresh."""
    root = tmp_path / "fleet"
    (root / "secrets" / "op-cache").mkdir(parents=True)
    (root / "config").mkdir()
    (root / "config" / "secret-classes.json").write_text(json.dumps(CFG), encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(root))
    for var in ("HERMES_SESSION_ID", "HERMES_SESSION_KEY", "OP_CACHE_DIR"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(ss, "_STORES_FILES_S", 0.0)

    def put(value, field="credential", served_as=None):
        name = "a" * 64 + ".json"
        (root / "secrets" / "op-cache" / name).write_text(
            json.dumps({"ref": f"op://v/item/{field}", "value": value}), encoding="utf-8")
        if served_as:
            (root / "state" / "secret-served").mkdir(parents=True)
            (root / "state" / "secret-served" / "s1.jsonl").write_text(
                json.dumps({"cache_file": name, "class": served_as}) + "\n", encoding="utf-8")
        ss.clear_served_values()

    yield put
    ss.clear_served_values()


@pytest.mark.parametrize("stored", FORMATS.values(), ids=FORMATS)
@pytest.mark.parametrize("field,served_as", [("credential", None), ("server", "credential")], ids=["vault", "served"])
def test_json_credential_is_known_by_its_inner_values_only(store, stored, field, served_as):
    store(stored, field, served_as)
    for text in PROSE:
        assert known_secret_classes(text) == (), text
    for secret in SECRETS:
        for text in (f"it is {secret} there", f'{{"x": "{secret}"}}', f"'{secret}',"):
            assert known_secret_classes(text) == ("credential",), text
    for text in FORMATS.values():
        assert known_secret_classes(text) == ("credential",)


@pytest.mark.parametrize("stored", FORMATS.values(), ids=FORMATS)
def test_live_mask_hides_the_inner_values_only(store, stored):
    store(stored)
    for text in PROSE:
        assert redact_registered_vault_values(text) == text
    for secret in SECRETS:
        assert secret not in redact_registered_vault_values(f"it is {secret} there")


def test_json_in_a_note_keeps_the_notes_rules_but_for_a_named_secret(store):
    store(json.dumps({"host": "Testonly7x", "blob": "TESTONLYblob000007", "password": "testonlyword"}), "notesPlain")
    assert known_secret_classes("Testonly7x") == ()  # under 12 characters, as in any note
    assert known_secret_classes("TESTONLYblob000007") == known_secret_classes("testonlyword") == ("notes",)


@pytest.mark.parametrize("value", ["TESTONLYplain0008", "testonlywordy", "TESTONLY one0009xx two0010yy", "1234567890",
                                   '"TESTONLYquoted0011"', '{"access": "TESTONLYcut0012', "{TESTONLYbrace0013}"])
@pytest.mark.parametrize("cls", ["password", "notes"])
def test_a_value_that_is_no_json_object_or_array_keeps_its_tokens(value, cls):
    old = [t for line in value.splitlines() for t in line.split() if len(t) >= 8]
    if cls == "notes":
        old = [t for t in old if not sn._noise(t) and sn._notes_needle(t, value)]
    assert list(sn.needle_tokens(value, cls, CFG)) == old


@pytest.mark.parametrize("sep", ["\n", " "])
@pytest.mark.parametrize("wrap", [str, lambda pem: json.dumps({"private_key": pem}, indent=2)], ids=["bare", "json"])
def test_pem_counts_by_its_body(sep, wrap):
    body = ["TESTONLYbody0014" * 4, "TESTONLYtail0015=="]
    edge = "-----{} ENCRYPTED PRIVATE KEY-----".format  # never a whole PEM block in this file: gitleaks reports one
    pem = sep.join([edge("BEGIN"), *body, edge("END")])
    assert sorted(sn.needle_tokens(wrap(pem), "key", CFG)) == sorted(body)


def test_a_generated_value_counts_under_any_key_and_a_repeated_key_hides_none():
    generated = ["Ab1/" + "cd2.ef", "qwErTyUiOpAs", "app://u:testonly7@db.example", "TESTONLYtwice0016", "TESTONLYtwice0017"]
    doc = "{" + ", ".join(f'"value": "{v}"' for v in generated) + "}"
    assert sorted(sn.needle_tokens(doc, "credential", CFG)) == sorted(generated)
    assert list(sn.needle_tokens('{"pin_token": 1234567890, "n": 9876543210}', "credential", CFG)) == ["1234567890"]


def test_a_note_inside_a_json_credential_keeps_the_notes_rules(store):
    note = "production credentials, renewed 2026-12-26; spare TESTONLYspare0019"
    store(json.dumps({"notesPlain": note, "card": "Testonlybank", "access": ACCESS}))
    for text in ("production is healthy", "all credentials, renewed 2026-12-26", "a Testonlybank card"):
        assert known_secret_classes(text) == (), text
    assert known_secret_classes("TESTONLYspare0019") == known_secret_classes(ACCESS) == ("credential",)


@pytest.mark.parametrize("when", ["2026-12-26T12:34:56+00:00", "2026-12-26T12:34:56.789012-0800", "2026-12-26T12:34:56Z",
                                  "2026-12-26 12:34:56", "2026-12-26 12:34:56.789+00:00"])
def test_a_timestamp_in_a_json_credential_is_no_secret(store, when):
    store(json.dumps({"access": ACCESS, "expiry": when}))
    assert known_secret_classes(f"it expires at {when}") == ()
    assert known_secret_classes(ACCESS) == ("credential",)


def test_deeply_nested_json_does_not_fail_the_load():
    deep = "[" * 3000 + '"TESTONLYdeep0018"' + "]" * 3000
    assert any("TESTONLYdeep0018" in t for t in sn.needle_tokens(deep, "credential", CFG))
