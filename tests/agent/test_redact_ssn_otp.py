"""SSN and authenticator-seed masking in the output redactor (t_c71c1d43).

Every SSN and seed here is a made-up or documentation sample (JBSWY3DPEHPK3PXP is the RFC/Google
Authenticator example key; 123-45-6789 is the canonical placeholder SSN).
"""
from __future__ import annotations

from unittest.mock import patch

import pytest

from agent import redact
from agent.redact import redact_sensitive_text, redact_terminal_output

SEED = "JBSWY3DPEHPK3PXPJBSWY3DP"


@pytest.fixture(autouse=True)
def _redaction_on(monkeypatch):
    monkeypatch.setattr(redact, "_REDACT_ENABLED", True)
    monkeypatch.setattr(redact, "_redact_enabled", lambda: True)


def _cfg(**security):
    return patch("hermes_cli.config.load_config_readonly", return_value={"security": security})


@pytest.mark.parametrize("raw, secret", [
    ("SSN on file: 123-45-6789.", "123-45-6789"),
    ("exported ssn_123-45-6789.pdf", "123-45-6789"),
    ("SSN 123456789", "123456789"),
    ("social security number: 123456789", "123456789"),
    (f"otpauth://totp/Example:alice@example.com?secret={SEED}&issuer=Example", SEED),
    (f"Setup key: {SEED}", SEED),
    (f"setup code {SEED}", SEED),
    (f"Your secret key is {SEED}", SEED),
    (f"authenticator key = {SEED}", SEED),
    (f"Manual entry: {SEED}", SEED),
    (f"secret={SEED}", SEED),
    ("Setup key: jbsw y3dp ehpk 3pxp", "jbsw y3dp ehpk 3pxp"),
])
def test_masked(raw, secret):
    out = redact_sensitive_text(raw)
    assert secret not in out, out


def test_otpauth_keeps_uri_shape():
    raw = f"otpauth://totp/Example:alice@example.com?secret={SEED}&issuer=Example"
    out = redact_sensitive_text(raw)
    assert out.startswith("otpauth://totp/Example:alice@example.com?secret=")
    assert out.endswith("&issuer=Example")


@pytest.mark.parametrize("raw", [
    "call 805-555-0142 tomorrow",
    "commit 2471cc88ca1f0e3b2d6a9c8b7e5f4d3c2b1a0f9e merged",
    "id 3f2b8c1e-4d5a-4b6c-9e7f-0a1b2c3d4e5f",
    "released 2026-12-09",
    "row 123456789 of the export",
    "model CLAUDEOPUSFIVEFIVEXX and constant MAX_RETRY_BUDGETSXX",
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567",
    "order 10-15541-56134 shipped",
    "v2123-45-67891",
    "Manual entry is described in the documentation below",
])
def test_not_masked(raw):
    assert redact_sensitive_text(raw) == raw


def test_terminal_and_execute_code_surfaces():
    raw = f"name: A\nssn: 123-45-6789\nSetup key: {SEED}\n"
    for out in (redact_terminal_output(raw, "cat notes.txt"), redact_sensitive_text(raw, code_file=True)):
        assert "123-45-6789" not in out and SEED not in out


def test_file_read_left_byte_identical():
    raw = "FIXTURE_SSN = '123-45-6789'\n"
    assert redact_sensitive_text(raw, file_read=True) == raw


def test_knob_turns_only_these_patterns_off():
    raw = f"SSN 123-45-6789 Setup key: {SEED} key ghp_abcdefghijklmnopqrstuvwxyz0123"
    with _cfg(redact_ssn_and_otp_seeds=False):
        out = redact_sensitive_text(raw)
    assert "123-45-6789" in out and SEED in out
    assert "ghp_abcdefghijklmnopqrstuvwxyz0123" not in out


def test_redact_secrets_off_disables(monkeypatch):
    monkeypatch.setattr(redact, "_redact_enabled", lambda: False)
    raw = f"SSN 123-45-6789 Setup key: {SEED}"
    assert redact_sensitive_text(raw) == raw


def test_uri_match_stays_inside_one_json_string():
    raw = ('["otpauth-migration://offline?data=ZXhhbXBsZQ%3D%3D",'
           '"otpauth://totp/Example?issuer=Example&secret=JBSWY3DPEHPK3PXP"]')
    out = redact_sensitive_text(raw)
    assert "ZXhhbXBsZQ" not in out and "JBSWY3DPEHPK3PXP" not in out, out
    assert out.count('"') == raw.count('"')


def test_setup_key_on_next_line():
    out = redact_terminal_output("Setup key:\n  JBSW Y3DP EHPK 3PXP", "cat enrollment.txt")
    assert "Y3DP" not in out and "JBSW" not in out, out


def test_grouped_otpauth_secret_fully_masked():
    out = redact_terminal_output("otpauth://totp/Example?secret=jbsw y3dp ehpk 3pxp&issuer=Example",
                                 "cat enrollment.txt")
    assert out == "otpauth://totp/Example?secret=***&issuer=Example", out


def test_numeric_json_ssn_stays_valid_json():
    import json
    out = redact_terminal_output('{"ssn":123456789,"status":"ok"}', "cat report.json")
    assert json.loads(out) == {"ssn": "*********", "status": "ok"}, out


def test_escaped_quote_in_json_string_is_not_a_key():
    import json
    out = redact_sensitive_text(r'{"message":"Matched \"SSN\": 123456789"}')
    assert "123456789" not in out, out
    assert json.loads(out) == {"message": 'Matched "SSN": *********'}, out


@pytest.mark.parametrize("command", ["printenv", "cat notes.txt"])
def test_grouped_seed_after_secret_assignment_fully_masked(command):
    out = redact_terminal_output("SECRET=JBSW Y3DP EHPK 3PXP\nHOME=/home/x\n", command)
    for group in ("JBSW", "Y3DP", "EHPK", "3PXP"):
        assert group not in out, out
    assert "HOME=/home/x" in out


def test_numeric_json_ssn_on_line_after_key():
    import json
    out = redact_terminal_output('{"ssn":\n  123456789}', "cat report.json")
    assert "123456789" not in out, out
    assert json.loads(out) == {"ssn": "*********"}, out


def test_prose_ssn_label_keeps_same_line_rule():
    raw = "ssn:\n123456789"
    assert redact_sensitive_text(raw) == raw


def test_password_prefix_is_not_proof_of_masking():
    # Prism 60582a6267de: masks exactly as main does.
    assert redact_sensitive_text("env DB_PASSWORD=***'demo' app") == "env DB_PASSWORD=*** app"


def test_null_ssn_leaves_next_line_id_alone():
    # Prism 55197848f23b: an unrelated nine-digit id after a null SSN is not an SSN.
    raw = '{"ssn":null,"id":\n  123456789}'
    assert redact_sensitive_text(raw) == raw


def test_uri_before_literal_backslash_at_string_end_parses():
    # Prism 5a976f423574: an even backslash run before the closing quote.
    import json
    out = redact_terminal_output(r'{"uri":"otpauth://totp/Example?secret=JBSWY3DPEHPK3PXP\\","id":1}', "cat report.json")
    assert "JBSWY3DPEHPK3PXP" not in out, out
    assert json.loads(out)["id"] == 1, out


def test_dotted_seed_assignment_keeps_rest_of_document():
    # Prism e9cfd33bd61a.
    import json
    out = redact_terminal_output('{"stdout":"mfa.SECRET=JBSW Y3DP EHPK 3PXP","id":1}', "printenv PAYLOAD")
    for group in ("JBSW", "Y3DP", "EHPK", "3PXP"):
        assert group not in out, out
    assert json.loads(out)["id"] == 1, out


def test_grouped_seed_inside_json_string_keeps_rest_of_document():
    import json
    out = redact_terminal_output('{"stdout":"SECRET=JBSW Y3DP EHPK 3PXP","id":1}', "printenv PAYLOAD")
    for group in ("JBSW", "Y3DP", "EHPK", "3PXP"):
        assert group not in out, out
    assert json.loads(out)["id"] == 1, out


def test_json_key_ending_in_backslash_gets_quoted_mask():
    import json
    out = redact_sensitive_text(r'{"SSN\\":123456789}')
    assert "123456789" not in out, out
    assert json.loads(out) == {"SSN\\": "*********"}, out


def test_uri_inside_escaped_quotes_keeps_the_escape():
    import json
    raw = r'{"message":"Open \"otpauth://totp/Example?secret=JBSWY3DPEHPK3PXP\""}'
    out = redact_terminal_output(raw, "cat report.json")
    assert "JBSWY3DPEHPK3PXP" not in out, out
    assert json.loads(out) == {"message": 'Open "otpauth://totp/Example?secret=***"'}, out


_PROPERTY_DOCS = [
    # (document, secret) -- one SSN or seed per document, each in a different position.
    ({"ssn": 123456789}, "123456789"),
    ({"ssn": "123-45-6789"}, "123-45-6789"),
    ({"note": "SSN on file: 123-45-6789"}, "123-45-6789"),
    ({"note": 'Matched "SSN": 123456789'}, "123456789"),
    ({"SSN\\": 123456789}, "123456789"),
    ({"rows": ["a", "123-45-6789", "b"]}, "123-45-6789"),
    ({"uri": f"otpauth://totp/Example?secret={SEED}&issuer=Example"}, SEED),
    ({"msg": f'Open "otpauth://totp/Example?secret={SEED}"'}, SEED),
    ({"uris": [f"otpauth://totp/A?secret={SEED}", "otpauth://totp/B?issuer=B"]}, SEED),
    ({"stdout": "SECRET=JBSW Y3DP EHPK 3PXP", "id": 1}, "Y3DP"),
    ({"stdout": "mfa.SECRET=JBSW Y3DP EHPK 3PXP", "id": 1}, "Y3DP"),
    ({"stdout": f"Setup key: {SEED}", "id": 2}, SEED),
    ({"list": [f"secret={SEED}"]}, SEED),
    ({"ssn": 111223333, "dependent": {"ssn": "123456789"}}, "123456789"),
    ({"ssn": 111223333, "dependents": [{"ssn": "123-45-6789"}]}, "123-45-6789"),
    ({"ssn": "123456789 (primary)", "dependent": {"ssn": 111223333}}, "123456789"),
    ({"ssn": "123-45-6789 x", "b": {"ssn": 111223333}}, "123-45-6789"),
]


@pytest.mark.parametrize("indent", [None, 2, 4])
@pytest.mark.parametrize("doc, secret", _PROPERTY_DOCS)
def test_redacted_json_parses_and_holds_no_secret(doc, secret, indent):
    import json
    raw = json.dumps(doc, indent=indent)
    for out in (redact_sensitive_text(raw), redact_terminal_output(raw, "cat report.json")):
        assert secret not in out, out
        parsed = json.loads(out)
        if isinstance(doc, dict) and "id" in doc:
            assert parsed["id"] == doc["id"], out


_DIFF_SECRETS = ("123456789", "111223333", "123-45-6789", SEED, "JBSW", "Y3DP", "EHPK", "3PXP")


@pytest.mark.parametrize("indent", [None, 2, 4])
@pytest.mark.parametrize("doc, secret", _PROPERTY_DOCS)
def test_guard_never_unmasks_what_the_patterns_masked(doc, secret, indent, monkeypatch):
    # Masked beats parseable: a secret the pattern-only output masked stays masked in the guard's output.
    import json
    raw = json.dumps(doc, indent=indent)
    guarded = (redact_sensitive_text(raw), redact_terminal_output(raw, "cat report.json"),
               redact_terminal_output(raw, "printenv PAYLOAD"))
    monkeypatch.setattr(redact, "_json_structural_guard", lambda raw, out, *a: out)
    plain = (redact_sensitive_text(raw), redact_terminal_output(raw, "cat report.json"),
             redact_terminal_output(raw, "printenv PAYLOAD"))
    for p, g in zip(plain, guarded):
        for s in _DIFF_SECRETS:
            if s in raw and s not in p:
                assert s not in g, (s, p, g)


def test_rebuild_never_restores_a_registered_vault_value():
    # Prism 21ae4e934ebc: a registered value spanning JSON syntax; the rebuild must not undo the scrub.
    redact.register_vault_redaction_value('{"kind":"demo"}')
    try:
        for raw in ('{"payload":{"kind":"demo"}}', '{"payload":{"kind":"demo"},"ssn":123456789}'):
            out = redact_sensitive_text(raw, force=True)
            assert '{"kind":"demo"}' not in out, out
            assert '"demo"' not in out, out
    finally:
        redact.clear_vault_redaction_values()


def test_numeric_ssn_does_not_unmask_quoted_ssn_elsewhere():
    # Prism 3dd9d9f53ba3.
    import json
    for nested in ('"987654321"', '"987-65-4321"'):
        out = redact_sensitive_text('{"ssn":123456789,"dependent":{"ssn":%s}}' % nested, force=True)
        doc = json.loads(out)
        assert doc["ssn"] == "*********" and doc["dependent"]["ssn"] in ("*********", "***-**-****"), out
    raw = '{"ssn":null,"id":\n  123456789}'
    assert redact_terminal_output(raw, "cat report.json") == raw


def test_large_json_without_secret_is_unchanged_and_cheap():
    import json
    import time
    raw = json.dumps([{"id": i, "name": f"row {i}", "tags": ["a", "b"], "note": "nothing here"} for i in range(2600)],
                     indent=2)
    assert len(raw) >= 200_000
    best = float("inf")
    for _ in range(5):
        out = redact_terminal_output(raw, "cat report.json")
        t0 = time.perf_counter()
        redact._json_structural_guard(raw, raw, str, None)
        best = min(best, time.perf_counter() - t0)
    assert out == raw
    assert best < 0.005, f"guard cost {best * 1000:.2f} ms"


def test_numeric_ssn_does_not_unmask_annotated_ssn_string():
    # Prism 041192829ba4: a bare number triggers the rebuild; a string under an ssn key with more than the SSN
    # in it must stay masked (main masks it), and every SSN run inside it is masked.
    import json
    for raw, first in (('{"ssn":"123456789 (primary)","dependent":{"ssn":111223333}}', "123456789"),
                       ('{"ssn":"123-45-6789 x","b":{"ssn":111223333}}', "123-45-6789")):
        for out in (redact_sensitive_text(raw, force=True), redact_terminal_output(raw, "cat report.json")):
            assert first not in out and "111223333" not in out, out
            json.loads(out)


# Rebuild-from-input matrix (Apollo 2026-12-09 15:10): a breaker puts the document on the rebuild-from-input path;
# a value the patterns mask only because of the key beside it must stay masked there.
_OPAQUE = "q7Xk2LmP9vR4tZ8wN3bY6cH1fJ5dS0aE"
_BREAKERS = [("stdout", "SECRET=JBSW Y3DP EHPK 3PXP"), ("message", f'Open "otpauth://totp/E?secret={SEED}"')]
_KEYED_SHAPES = [
    ("setup key", SEED),
    ("secret_key", SEED),
    ("ssn", ["123456789"]),
    ("ssn", [123456789]),
    ("ssn", {"value": "123456789"}),
    ("ssn", {"value": 123456789}),
    ("social security", {"number": "123456789"}),
    ("token", {"value": _OPAQUE}),
]
_MATRIX_SECRETS = ("123456789", SEED, _OPAQUE, "JBSW", "Y3DP", "EHPK", "3PXP")


@pytest.mark.parametrize("layout", [{"separators": (",", ":")}, {}, {"indent": 2}], ids=["compact", "default", "indent2"])
@pytest.mark.parametrize("shape", _KEYED_SHAPES, ids=lambda s: f"{s[0]}:{type(s[1]).__name__}")
@pytest.mark.parametrize("breaker", _BREAKERS, ids=["env-seed", "escaped-uri"])
def test_rebuild_from_input_keeps_key_labelled_values_masked(breaker, shape, layout, monkeypatch):
    import json
    raw = json.dumps({shape[0]: shape[1], breaker[0]: breaker[1]}, **layout)
    entries = (lambda s: redact_sensitive_text(s), lambda s: redact_terminal_output(s, "cat report.json"),
               lambda s: redact_terminal_output(s, "printenv PAYLOAD"))
    guarded = [fn(raw) for fn in entries]
    monkeypatch.setattr(redact, "_json_structural_guard", lambda raw, out, *a: out)
    plain = [fn(raw) for fn in entries]
    for p, g in zip(plain, guarded):
        for s in _MATRIX_SECRETS:
            if s in raw and s not in p:
                assert s not in g, (s, p, g)


def test_setup_key_beside_escaped_uri_stays_masked():
    # The send-back's example: main masks setup_key and breaks the document; the rebuild must keep the mask.
    import json
    raw = json.dumps({"setup_key": SEED, "message": f'Open "otpauth://totp/E?secret={SEED}"'}, separators=(",", ":"))
    out = redact_terminal_output(raw, "cat report.json")
    assert SEED not in out, out
    assert json.loads(out)["setup_key"] != SEED, out


# t_f25345a2: an SSN in a list or nested object under an ssn key, pretty-printed so the digits are off the key's
# line. The guard walks everything UNDER the key; sibling keys and documents with no SSN under such a key stay as is.
_NESTED_SSN = "1234" + "56789"
_NESTED_LAYOUTS = [{"separators": (",", ":")}, {}, {"indent": 2}]
_NESTED_SHAPES = [
    ("ssn", [_NESTED_SSN]),
    ("ssn", [int(_NESTED_SSN)]),
    ("ssn", {"value": _NESTED_SSN}),
    ("ssn", {"value": int(_NESTED_SSN)}),
    ("social security", {"number": _NESTED_SSN}),
]


@pytest.mark.parametrize("layout", _NESTED_LAYOUTS, ids=["compact", "default", "indent2"])
@pytest.mark.parametrize("shape", _NESTED_SHAPES, ids=lambda s: f"{s[0]}:{type(s[1]).__name__}")
def test_ssn_nested_under_ssn_key_is_masked(shape, layout):
    import json
    raw = json.dumps({shape[0]: shape[1], "name": "Ann", "count": 3}, **layout)
    for out in (redact_sensitive_text(raw, force=True), redact_terminal_output(raw, "cat report.json")):
        assert _NESTED_SSN not in out, out
        doc = json.loads(out)
        assert doc["name"] == "Ann" and doc["count"] == 3, out


@pytest.mark.parametrize("layout", _NESTED_LAYOUTS, ids=["compact", "default", "indent2"])
def test_ssn_deep_nesting_and_dashed_form(layout):
    import json
    dashed = "123-45-" + "6789"
    raw = json.dumps({"person": {"ssn": {"history": [{"v": int(_NESTED_SSN)}, {"v": f"old {dashed}"}]}},
                      "id": 7}, **layout)
    for out in (redact_sensitive_text(raw, force=True), redact_terminal_output(raw, "cat report.json")):
        assert _NESTED_SSN not in out and dashed not in out, out
        assert json.loads(out)["id"] == 7, out


@pytest.mark.parametrize("layout", _NESTED_LAYOUTS, ids=["compact", "default", "indent2"])
def test_ssn_count_key_leaves_sibling_ids_unchanged(layout):
    import json
    raw = json.dumps({"ssn_count": 3, "ids": [int(_NESTED_SSN)]}, **layout)
    assert redact_sensitive_text(raw, force=True) == raw
    assert redact_terminal_output(raw, "cat report.json") == raw


def test_null_ssn_beside_id_on_its_own_line_unchanged():
    # Indented, the id is off the ssn key's line: nothing under the ssn key, so the guard leaves it. (On ONE line
    # #819's label regex masks the id; that is regex behaviour, outside this guard.)
    import json
    raw = json.dumps({"ssn": None, "id": int(_NESTED_SSN)}, indent=2)
    assert redact_sensitive_text(raw, force=True) == raw
    assert redact_terminal_output(raw, "cat report.json") == raw


@pytest.mark.parametrize("layout", _NESTED_LAYOUTS, ids=["compact", "default", "indent2"])
@pytest.mark.parametrize("id_value", ["list", "scalar"])
def test_backstop_does_not_reach_across_a_masked_ssn_into_a_sibling(id_value, layout):
    # Prism 42f2bb1d2fe4: after the direct SSN is masked, the label regex's gap can span the digit-free mask into
    # the next field. The array id then broke the rebuild (nested SSN exposed); the scalar id was overwritten.
    import json
    other, nested = "9876" + "54321", "2345" + "67890"
    sid = [int(other)] if id_value == "list" else int(other)
    raw = json.dumps({"ssn": _NESTED_SSN, "id": sid, "person": {"ssn": {"history": {"value": nested}}}}, **layout)
    for out in (redact_sensitive_text(raw, force=True), redact_terminal_output(raw, "cat report.json")):
        assert _NESTED_SSN not in out and nested not in out, out
        assert json.loads(out)["id"] == sid, out


@pytest.mark.parametrize("layout", _NESTED_LAYOUTS, ids=["compact", "default", "indent2"])
@pytest.mark.parametrize("id_value", ["list", "scalar"])
def test_fallback_rebuild_does_not_reach_across_a_masked_ssn(id_value, layout):
    # Prism 136c07439e4c: a numeric SSN in an array breaks the first pass, so the guard rebuilds from the input.
    # Its backstop must not match from a masked ssn across into the id either, or the nested SSN came back.
    import json
    other, nested, backup = "9876" + "54321", "2345" + "67890", "3456" + "78901"
    sid = [int(other)] if id_value == "list" else int(other)
    raw = json.dumps({"ssn": _NESTED_SSN, "id": sid, "person": {"ssn": {"history": {"value": nested}}},
                      "backup": {"ssn": [int(backup)]}}, **layout)
    for out in (redact_sensitive_text(raw, force=True), redact_terminal_output(raw, "cat report.json")):
        assert _NESTED_SSN not in out and nested not in out and backup not in out, out
        assert json.loads(out)["id"] == sid, out


_SSN_A, _SSN_B = "1234" + "56789", "9876" + "54321"
# Raw documents for the guard-vs-pattern-only differential (Prism d83577b018b3: a literal "SSN*" string beside a
# second number; the pattern pass masks both, the rebuild must not hand either back).
_DIFF_RAW_DOCS = [
    '{"ssn":[%s],"row":["SSN*",%s]}' % (_SSN_A, _SSN_A),
    '{"ssn":[%s],"row":["SSN*",%s]}' % (_SSN_A, _SSN_B),
    '{"ssn":[%s],"row":["SSN*",%s]}' % (_SSN_B, _SSN_A),
    '{"ssn": [%s], "row": ["SSN*", %s]}' % (_SSN_A, _SSN_B),
]


@pytest.mark.parametrize("raw", _DIFF_RAW_DOCS)
def test_guard_output_never_less_masked_than_pattern_only(raw, monkeypatch):
    surfaces = (lambda t: redact_sensitive_text(t, force=True), lambda t: redact_terminal_output(t, "cat r.json"))
    guarded = [f(raw) for f in surfaces]
    monkeypatch.setattr(redact, "_json_structural_guard", lambda raw, out, *a: out)
    plain = [f(raw) for f in surfaces]
    for p, g in zip(plain, guarded):
        for s in (_SSN_A, _SSN_B):
            if s in raw and s not in p:
                assert s not in g, (s, p, g)
    assert _SSN_A not in guarded[0]
