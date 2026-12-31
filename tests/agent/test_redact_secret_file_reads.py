"""Terminal reads of the Hermes home's credential files are masked locally, over one ``ssh``, and behind a
filter that matched nothing. Every value is made up."""

import json
import time

import pytest

from agent.redact import redact_sensitive_text, redact_terminal_output

ADMIN = "0f3a9c1e" * 8
SERVICE = "Zk3vQ9xLmT2bR7nWc5HjY8pD4sGfA6uEo1KiVtXqMrBw"
FIELDS = {"host": "http://memory.example:8080", "top_k": 10, "last_refresh": "2026-01-02T03:04:05Z", "scopes": ["user:profile"]}
JSON = json.dumps({**FIELDS, "admin_api_key": ADMIN, "tokens": {"access_token": SERVICE}}, indent=2) + "\n"
ENV = f"SERVICE_API_KEY={SERVICE}\nADMIN_API_KEY={ADMIN}\n"
YAML = f"memory:\n  service_api_key: {SERVICE}\n  admin_api_key: {ADMIN}\n"
# BSD sed reads ``\\|`` as a literal bar, so this filter passes every line through.
NOOP_SED = r'sed "s/\(key\|token\|secret\)\(.*\):.*/\1\2: <r>/I"'
READS = [
    ("cat ~/.hermes/mem0.json", JSON),
    ("cat ~/.hermes/auth.json", JSON),
    ("head -40 /Users/u/.hermes/profiles/work/mem0.json", JSON),
    ("cat $HERMES_HOME/mem0.json", JSON),
    ("cat ~/.hermes/mem0.json.bak-20260101", JSON),
    ("cat ~/.hermes/auth.json.bak", JSON),
    ("cat ~/.hermes/auth.json.corrupt", JSON),
    (f"cat ~/.hermes/mem0.json | {NOOP_SED}", JSON),
    (f"{NOOP_SED} ~/.hermes/mem0.json", JSON),
    ("cat ~/.hermes/config.yaml", YAML),
    ("cat ~/.hermes/.env", ENV),
]


def _assert_masked(command: str, text: str) -> None:
    out = redact_terminal_output(text, command, force=True)
    assert ADMIN not in out and SERVICE not in out, command
    assert "admin_api_key" in out.lower()  # the field name stays readable


@pytest.mark.parametrize("wrap", ["{}", "ssh -n studio '{}'", "/usr/bin/ssh -nT -p 22 -o BatchMode=yes u@studio '{}' 2>&1"])
@pytest.mark.parametrize(("command", "text"), READS)
def test_home_secret_file_read_is_masked(wrap, command, text):
    _assert_masked(wrap.format(command), text)


@pytest.mark.parametrize("command", [
    "ssh studio cat ~/.hermes/mem0.json",
    r'ssh studio "cat \"\$HERMES_HOME/mem0.json\" | head"',
    "ssh -p22 studio -n 'cat ~/.hermes/mem0.json'",
    'ssh -i "/k/my key" studio -- "cat ~/.hermes/mem0.json"',
    f"ssh -n studio 'cat ~/.hermes/mem0.json' | {NOOP_SED}",
    "cd /srv && ssh studio 'cd ~/.hermes && cat ~/.hermes/mem0.json'",
])
def test_ssh_forms_are_masked(command):
    _assert_masked(command, JSON)


@pytest.mark.parametrize("command", ["grep -n . ~/.hermes/mem0.json", "ssh studio 'grep -n . ~/.hermes/mem0.json'"])
def test_grep_n_masks_only_the_secret_fields(command):
    numbered = "".join(f"{i}:{line}\n" for i, line in enumerate(JSON.splitlines(), 1))
    out = redact_terminal_output(numbered, command, force=True)
    changed = [a for a, b in zip(numbered.splitlines(), out.splitlines(), strict=True) if a != b]
    assert len(changed) == 2 and ADMIN in changed[0] and SERVICE in changed[1]
    assert ADMIN not in out and SERVICE not in out


@pytest.mark.parametrize("command", [
    "cat mem0.json",
    "cat /srv/app/auth.json",
    "cat ~/project/config.yaml",
    "cat ~/.hermes/../project/auth.json",
    "cat ~/.hermes/cron/jobs.json",
    "ssh studio 'cat /srv/app/auth.json'",
    "ssh studio 'cat ~/.hermes/../project/auth.json'",
    "ssh studio 'ls ~/.hermes/auth.json'; cat package.json",
    "echo ssh studio 'cat ~/.hermes/auth.json'",  # ssh is an argument here, not the executable
    "ssh studio",
])
def test_reads_outside_the_home_tree_are_untouched(command):
    for text in (JSON, YAML, '{"apiKey": "test", "max_tokens": 100}\n'):
        assert redact_terminal_output(text, command, force=True) == text


def test_ordinary_fields_of_a_masked_json_read_survive():
    text = json.dumps(FIELDS, indent=2) + "\n"
    assert redact_terminal_output(text, "ssh studio 'cat ~/.hermes/mem0.json'", force=True) == text
    assert redact_sensitive_text(text, force=True, file_read=True, secret_file=True) == text


def test_pgpass_line_starting_with_a_bracket_is_masked():
    line = "[::1]:5432:app:bob:hunter2weak\n"
    for command in ("cat ~/.pgpass", "ssh studio 'cat ~/.pgpass'"):
        assert "hunter2weak" not in redact_terminal_output(line, command, force=True)


@pytest.mark.parametrize("wrap", ["{}", "ssh -n studio '{}'"])
@pytest.mark.parametrize(("command", "text"), [
    ("cat ~/.hermes/config.yaml", f"model:\n  base_url: https://api.example.com/v1\n{YAML}  other_token: '{SERVICE}'  # see https://example.com/docs\n"),
    ("grep -n . ~/.hermes/config.yaml", f"1:base_url: https://api.example.com/v1\n2:  admin_api_key: {ADMIN}\n"),
    ("cat ~/.hermes/.env", f"# https://example.com/docs\nservice_token={SERVICE}\nadmin_api_key={ADMIN}\n"),
    ("cat ~/.hermes/.env", f"app.url=https://api.example.com/v1\napp.admin_api_key={ADMIN}\nadmin_api_key = {SERVICE}\n"),
])
def test_a_web_address_in_a_secret_file_does_not_unmask_its_other_lines(wrap, command, text):
    _assert_masked(wrap.format(command), text)
    out = redact_terminal_output(text, wrap.format(command), force=True)
    assert [line for line in out.splitlines() if "url" in line] == [line for line in text.splitlines() if "url" in line]


@pytest.mark.parametrize("command", ["cat ~/.hermes/config.yaml", "ssh studio 'cat ~/.hermes/config.yaml'"])
@pytest.mark.parametrize("url", ["", "base_url: https://api.example.com/v1\n"])
@pytest.mark.parametrize(("value", "shown"), [
    ("first second third", "***"),
    ("first second third  # keep this note", "***  # keep this note"),
    ("one#two three&four", "***"),
    ("one two\tthree  \r", "***  \r"),
    ("'one two three four five'  # note", "'***'  # note"),
    ("null  # not set", "null  # not set"),
    ("red\u00a0fox", "***"),
    ("\u00a0red fox\u2003den", "***"),
])
def test_a_passphrase_with_spaces_is_masked_to_its_end(command, url, value, shown):
    text = f"{url}db_password: {{}}\nmax_tokens: 100 # cap\nnext: plain words stay\n"
    assert redact_terminal_output(text.format(value), command, force=True) == text.format(shown)


@pytest.mark.parametrize("key", ["db_password", "token"])
@pytest.mark.parametrize("value", ["{} cedar ridge", "cedar {} ridge", "{}&cedar", "{}\u00a0cedar", '"{} cedar"'])
def test_a_word_masked_earlier_does_not_leave_the_rest_of_the_passphrase(key, value):
    text = f"{key}: {value.format('ghp_' + 'Ab3Cd4Ef5Gh6' * 3)}\n"
    out = redact_sensitive_text(text, force=True, file_read=True, secret_file=True)
    assert "cedar" not in out and "ridge" not in out and out.startswith(f"{key}: ")
    assert redact_sensitive_text(out, force=True, file_read=True, secret_file=True) == out


def test_a_vendor_token_alone_keeps_its_label():
    text = f"token: {'ghp_' + 'Ab3Cd4Ef5Gh6' * 3}  # note\n"
    out = redact_sensitive_text(text, force=True, file_read=True, secret_file=True)
    assert out == "token: «redacted:ghp_…»  # note\n"


@pytest.mark.parametrize("tail", ["", "&", "&x y"])
def test_an_ampersand_after_a_token_does_not_unmask_it(tail):
    text = f"token: ajtkmrpxhzucvesidwqb{tail}\n"
    assert "ajtkmrpxhzucvesidwqb" not in redact_terminal_output(text, "cat ~/.hermes/config.yaml", force=True)


def test_a_long_run_of_spaces_in_a_secret_file_is_read_in_linear_time():
    text = "db_password: a" + " " * 200_000 + "b\n" + "db_password: a" + " " * 200_000 + "#\n"
    start = time.perf_counter()
    redact_terminal_output(text, "cat ~/.hermes/config.yaml", force=True)
    assert time.perf_counter() - start < 5.0


def test_an_address_keeps_its_query_and_an_address_under_a_secret_name_stays():
    text = ("token_url: https://auth.example.com/oauth2/token\n"
            "callback: https://app.example.com/cb?access_token=Abc123Def456Ghi789&state=x1\n"
            "open_token=https://app.example.com/start?session_key=Abc123Def456Ghi789\n")
    shown = text.replace("?access_token=Abc123Def456Ghi789", "?access_token=***")  # agent/redaction/url_params.py
    assert redact_terminal_output(text, "cat ~/.hermes/config.yaml", force=True) == shown


def test_ordinary_output_with_a_web_address_is_unchanged():
    text = f"base_url: https://api.example.com/v1\napi_key: {SERVICE}\n"
    assert redact_terminal_output(text, "cat docs/example.yaml", force=True) == text


@pytest.mark.parametrize("url", ["", "base_url: https://api.example.com/v1\n"])
@pytest.mark.parametrize("tail", ["", " note: x", ":"])
def test_a_long_line_of_key_names_is_read_in_linear_time(url, tail):
    def cost(n):
        text, spent = f"port: 8080\n{url}{'token_' * n}{tail}\n", []
        for _ in range(3):
            start = time.process_time()
            assert redact_sensitive_text(text, force=True, file_read=True, secret_file=True) == text
            spent.append(time.process_time() - start)
        return min(spent)
    assert cost(10_000) < 8 * cost(2_500)  # linear is 4 times, quadratic 16


@pytest.mark.parametrize(("value", "shown"), [
    ('"https://example.com cedar ridge"', '"«redacted-secret»"'),
    ("https://example.com cedar ridge  # note", "«redacted-secret»  # note"),
    ('"https://example.com/a?b=c"', '"https://example.com/a?b=c"'),
    ("https://example.com/a  # note", "https://example.com/a  # note"),
    (r'"https://example.com\tcedar"', '"«redacted-secret»"'),  # an escape may spell whitespace
    (r'"https://example.com\x20cedar"', '"«redacted-secret»"'),
])
def test_only_a_value_that_is_one_address_is_left_whole(value, shown):
    out = redact_sensitive_text(f"db_password: {value}\n", force=True, file_read=True, secret_file=True)
    assert out == f"db_password: {shown}\n"


@pytest.mark.parametrize(("line", "shown"), [
    ("db_password: # the old one was removed", "db_password: # the old one was removed"),
    ("db_password:  #", "db_password:  #"),
    ("db_password: '# cedar ridge'", "db_password: '«redacted-secret»'"),  # quoted: a value
    ("db_password: #cedar", "db_password: «redacted-secret»"),  # no space after the marker: may be a value
    ("db_password:# cedar ridge", "db_password:«redacted-secret»"),  # nor before it: not a comment
    ("db_password:\t# a note", "db_password:\t# a note"),
])
def test_a_comment_after_an_unset_key_stays(line, shown):
    assert redact_sensitive_text(f"{line}\n", force=True, file_read=True, secret_file=True) == f"{shown}\n"


@pytest.mark.parametrize("quote", ['"', "'"])
@pytest.mark.parametrize("space", ["  ", "\t"])
@pytest.mark.parametrize("tail", ["", " cedar"])
def test_leading_whitespace_does_not_unmask_a_quoted_token(quote, space, tail):
    text = f"token: {quote}{space}ajtkmrpxhzucvesidwqb{tail}{quote}\n"
    out = redact_sensitive_text(text, force=True, file_read=True, secret_file=True)
    assert out == f"token: {quote}«redacted-secret»{quote}\n"
