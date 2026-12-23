"""t_9ab6df44: what the kanban egress decision (``agent.redact.egress_rules``) refuses.

A refused text holds its card in Linear until the operator releases it, so a harmless shape that recurs on the board is a
standing chore. Each such shape passes; a real-format credential does not, alone, beside a harmless shape or in its place.
The shapes are the ones refused on the real board in December 2026, with made-up values. Every credential is made up:
the vendor's format around characters derived from a counter.
"""
from __future__ import annotations

import base64
import hashlib
import string

import pytest

from agent.redact import egress_rules, redact_for_egress

ALNUM = string.ascii_letters + string.digits
HEX, B32, URL64 = "0123456789abcdef", string.ascii_uppercase + "234567", ALNUM + "-_"
_N = [0]


def _r(n: int, alphabet: str = ALNUM) -> str:
    """``n`` deterministic characters that look generated: another run at each call."""
    _N[0] += 1
    raw = b"".join(hashlib.sha256(f"{_N[0]}:{i}".encode()).digest() for i in range(n // 32 + 1))
    return "".join(alphabet[b % len(alphabet)] for b in raw[:n])


SHA = hashlib.sha256(b"a report line").hexdigest()
HARMLESS = {
    "inbox episode": f"acked to this card\n\nInbox episode: inbox-ack:8183784c2d88:1798003578:{SHA}",
    "inbox episode in a line": f"key inbox-ack:0a8699e709a9:1798008374:{SHA}, seen twice",
    "pass count": "every sim verdict PASS. SUMMARY calls=12 sim_pass=12 human/live=3/3 ivr/live=0/3",
    "pass count of": "SUMMARY calls=6 sim_pass=3/6.",
    "pass count, quoted": "the run printed `sim_pass=12` and stopped",
    "lone PASS count": "hooks suite PASS=174, nothing else ran",
    "verdict": "Rerun the 30-min read. PASS = slot was the cause, leave it at Gen4. FAIL means the riser.",
    "verdict quoted": "result lines such as 'PASS = x' and 'calls=12' (13)",
    "placeholder key": "Repro: Put `HINDSIGHT_API_TENANT_API_KEY=local-eval-key` in `hindsight/local.env`.",
    "placeholder key, url in text": "see https://example.com/a then `X_API_KEY=local-test-key`",
    "phone": "One Echo call to +14155550123 Monday 9:05 ET",
    "phone in parentheses": "ABF (+14155550123): opener spoken to the menu",
    "byte count": "0 bytes 141s after eject then +47244640256 bytes by 02:10",
    "masked header": "the docs show `Authorization: ***` in the example",
    "masked bearer": "sent `Authorization: Bearer ***`, got 401",
    "masked key": "the env holds `X_API_KEY=***`; fine",
    "placeholder bearer": "replay with `Authorization: Bearer lower-role-test-token` or `Bearer higher-role-test-token`",
    "vendor prefix only": "a synthetic value with prefix `sk-ant-api03-` followed by 30 letters",
    "vendor fixture": "pinned request with `anthropic-beta: sk-ant-fixture123456`\nand a 200",
}


def _jwt() -> str:
    part = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()   # noqa: E731
    return ".".join((part(b'{"alg":"HS256","typ":"JWT"}'), part(b'{"sub":"1234567890","iat":1516239022}'), _r(43, URL64)))


CREDENTIALS = [   # (rule, text)
    ("vendor_key", "sk-ant-api03-" + _r(93, URL64) + "AA"),
    ("vendor_key", "sk-ant-oat01-" + _r(93, URL64) + "AA"),
    ("vendor_key", "sk-proj-" + _r(74, URL64) + "T3BlbkFJ" + _r(74, URL64)),
    ("vendor_key", "sk-" + _r(48)),
    ("vendor_key", "sk-or-v1-" + _r(64, HEX)),
    ("vendor_key", "ghp_" + _r(36)),
    ("vendor_key", "gho_" + _r(36)),
    ("vendor_key", "ghs_" + _r(36)),
    ("vendor_key", "github_pat_" + _r(22) + "_" + _r(59)),
    ("vendor_key", "glpat-" + _r(20)),
    ("vendor_key", "xoxb-" + _r(12, string.digits) + "-" + _r(13, string.digits) + "-" + _r(24)),
    ("vendor_key", "xapp-1-A" + _r(10, B32) + "-" + _r(13, string.digits) + "-" + _r(64, HEX)),
    ("vendor_key", "AIza" + _r(35, URL64)),
    ("vendor_key", "AKIA" + _r(16, B32)),
    ("vendor_key", "sk_live_" + _r(24)),
    ("vendor_key", "rk_live_" + _r(24)),
    ("vendor_key", "SG." + _r(22) + "." + _r(43)),
    ("vendor_key", "hf_" + _r(34)),
    ("vendor_key", "npm_" + _r(36)),
    ("vendor_key", "pypi-AgEIcHlwaS5vcmc" + _r(120)),
    ("vendor_key", "dop_v1_" + _r(64, HEX)),
    ("vendor_key", "xai-" + _r(80)),
    ("vendor_key", "gsk_" + _r(52)),
    ("vendor_key", _r(32, HEX) + "." + _r(16)),
    ("assignment", "AWS_SECRET_ACCESS_KEY=" + _r(40, ALNUM + "/+")),
    ("assignment", "HINDSIGHT_API_TENANT_API_KEY=" + _r(32, HEX)),
    ("assignment", "LINEAR_CLIENT_SECRET = " + _r(32)),
    ("assignment", "MYSQL_PASSWORD=" + _r(16)),
    ("assignment", "DB_PASS=" + _r(12)),
    ("assignment", "smtp_pass=" + _r(16, string.ascii_lowercase)),   # an app password: letters only
    ("assignment", "PASS=" + _r(10)),
    ("assignment", "DOOR_PASS=" + _r(4, string.digits)),
    ("assignment", '{"user": "bob", "password": "' + _r(14) + '"}'),
    ("assignment", "api_key: " + _r(32)),
    ("assignment", "{'BRAVE_API_KEY': '" + _r(31) + "'}"),
    ("auth_header", "Authorization: Bearer " + _r(40)),
    ("auth_header", "Authorization: Basic " + base64.b64encode(b"bob:" + _r(12).encode()).decode()),
    ("auth_header", "Authorization: token " + _r(40, HEX)),
    ("auth_header", "x-api-key: " + _r(32)),
    ("bearer", "curl with Bearer " + _r(43, URL64)),
    ("bot_token", _r(9, "123456789") + ":AA" + _r(33, URL64)),
    ("bot_token", "https://api.telegram.org/bot" + _r(10, "123456789") + ":AA" + _r(33, URL64) + "/getMe"),
    ("url_credential", "postgres://app:" + _r(16) + "@db.internal:5432/app"),
    ("url_credential", "https://" + _r(40) + "@github.com/org/repo.git"),
    ("jwt", _jwt()),
    ("private_key", "-----BEGIN " + "PRIVATE KEY-----\n" + _r(64) + "\n-----END " + "PRIVATE KEY-----"),
    ("ssn_or_otp_seed", "otpauth://totp/x?secret=" + _r(32, B32)),
    ("form_body", "grant=x&client_secret=" + _r(24)),
]
IDS = [f"{i}-{rule}" for i, (rule, _) in enumerate(CREDENTIALS)]


@pytest.mark.parametrize("name", HARMLESS)
def test_a_harmless_shape_is_not_refused_and_other_callers_still_mask_it(name):
    text = HARMLESS[name]
    assert egress_rules(text) == ()
    assert redact_for_egress(text) != text                     # chat, telemetry, A2A: as before


@pytest.mark.parametrize("rule,text", CREDENTIALS, ids=IDS)
def test_a_real_format_credential_is_refused_alone_and_beside_every_harmless_shape(rule, text):
    assert rule in egress_rules(text)
    for name, near in HARMLESS.items():
        # form_body reads a whole text only, and a "://" anywhere switches the lowercase assignment passes off: both are
        # the redactor's own limits, the same without the harmless line.
        if rule != "form_body" and "://" not in near:
            for both in (f"{near}\n{text}", f"{text}\n{near}", f"{near}\n\n{text}\n\n{near}"):
                assert rule in egress_rules(both), name


_KEY, _WORD = _r(32), _r(11, string.ascii_lowercase)
_PREFIX, _BODY, _STARS = "sk-ant-" + "api03-", _r(93, URL64) + "AA", "*" * 3


def _pieces(*sizes: int) -> str:
    """The body of a key cut into quoted pieces of these sizes, then the rest of it."""
    out, at = [], 0
    for n in (*sizes, len(_BODY)):
        out.append(f"`{_BODY[at:at + n]}`")
        at += n
    return " ".join(out)


@pytest.mark.parametrize("text", [
    # a key cut into pieces after its prefix, the first ones short
    *(f"`{_PREFIX}` {_pieces(*sizes)}" for sizes in ((4,), (3, 5), (8, 8, 8), (4,) * 20)),
    f"`{_PREFIX}` then `abcd` then `{_BODY}`", f"{_PREFIX}\u200b {_BODY}", f"sk-ant-\u200bapi03- {_BODY}",
    # the same with pieces that could each be a word
    f"`{_PREFIX}` " + "`abcdefghijklmno` " * 6 + "`pqr` `AA`", f"`{_PREFIX}` " + "`abcdefghijk` " * 8 + "`pqr` `AA`",
    f"`{_PREFIX}` then `abcd` and `efgh`", f"{_PREFIX} abcdefghijklmno", f"{_PREFIX} abc-def_ghi-jkl",
    f"{_PREFIX} AbCd eFgH iJkL",
    # a short number or a verdict word under a key that is not a test result's, or beside a login
    "DB_PASS=123", "smtp_pass=12", "DOOR_PASS=3/3", "db_pass = 123", "SIM_PASS=12", "MY_PASS = slot",
    "login bob, PASS=123", "ssh root@box PASS=12",
    # the same behind a namespace
    "db.PASS=123", "DB-PASS=123", "db.sim_pass=12", "db-sim_pass=3/3", "db:PASS=12", "db/PASS=12", "$PASS=12",
    "db.PASS = slot", "set db.PASS=123 on it", "`DB-PASS=123`",
    "in DB-PASS-API_KEY=local-test-key", "in password-api_key=local-test-key",
    # the same with the password's word glued to a letter the rule does not take, or to another word
    "caf\u00e9password_api_key=local-test-key", "Xpassword_api_key=local-test-key",
    "password\u00e9api_key=local-test-key", "mypassword_api_key=local-test-key",
    # punctuation that is the value's own
    *(f'{{"{key}": "{_STARS}{tail}"}}' for key in ("password", "api_key") for tail in (":;)", "`", ".", ")")),
    f'DB_PASSWORD="{_STARS}:;)"', f'X_API_KEY="{_STARS})"', f"DB_PASSWORD={_STARS}:;)", f"DB_PASSWORD={_STARS})",
    f"X_API_KEY={_STARS}:;)", f"X_API_KEY={_STARS}))))", f"Authorization: Bearer {_STARS}:;)",
    '{"api_key": "local-test-key;"}', 'X_API_KEY="local-test-key)"', f"x-api-key: {_STARS}:;)",
    # a credential in the place of the harmless value
    f"inbox-ack:8183784c2d88:1798003578:AA{_r(33, URL64)}", f"inbox-ack:8183784c2d88:1798003578:{SHA}{_r(8)}",
    f"inbox-ack:8183784c2d88:bot1798003578:{SHA}", f"ack:8183784c2d88:1798003578:{SHA}", f"1798003578:{SHA}",
    f"SUMMARY calls=12 sim_pass={_KEY}", "sim_pass=1207", "calls=12 sim_pass=12abc", "PASSWORD=123", "db_password=123",
    "PASS_TOKEN=123", 'sim_pass="123"', f"PASS = {_WORD} was the cause", "PASS = slot9", "PASS=slot", "DB_PASS = slot",
    "USER = pi, PASS = berry", "ssh to the box, PASS = slot", "PASS = admin", "PASS = toor",
    f"X_API_KEY=local-{_KEY}", f"X_API_KEY=local-eval-{_WORD}", "X_API_KEY=local", "X_API_KEY=key-token-value",
    "DB_PASSWORD=local-test-key", "DB_PASS=local-test-key", f"X_API_KEY=***{_KEY}", f"X_API_KEY=***`{_KEY}",
    f"set `X_API_KEY=` to `{_KEY}`", f"`Authorization:` is `{_KEY}`",
    f"Authorization: Bearer ***{_KEY}", f"Authorization: k{_KEY} ***`", f"Authorization: Bearer lower-role-{_KEY}",
    f"Bearer lower-role-test-token%{_KEY}", f"x-api-key: ***{_KEY}",
    # the key wrapped, indented or quoted away from its prefix
    *(f"key: sk-ant-api03-{gap}{_r(93, URL64)}AA" for gap in ("\n", " ", "\n        ", "` `", "\\\n", "\" + \"")),
    f"`sk-ant-api03-` is the prefix. Later: sk-ant-api03-\n{_r(64, URL64)}\n{_r(31, URL64)}",
    f"sk-ant-api03-{_KEY}", f"sk-ant-fixture{_KEY}", "sk-ant-fixture482913", f"sk-ant-{_WORD}123456", f"sk-test-{_KEY}",
    f"API_TOKEN=+14155550123/{_KEY}", "+1234567890:AA" + _r(33, URL64)])
def test_a_shape_that_is_not_wholly_harmless_is_refused(text):
    assert egress_rules(text)
