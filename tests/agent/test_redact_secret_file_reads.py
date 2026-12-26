"""Terminal reads of Hermes secret files are masked however the command reaches the file: directly, through ``cd``,
inside a quoted ``ssh`` command, or behind a filter that matched nothing. Every value is made up."""

import pytest

from agent.redact import redact_sensitive_text, redact_terminal_output

ADMIN = "0f3a9c1e" * 8
SERVICE = "Zk3vQ9xLmT2bR7nWc5HjY8pD4sGfA6uEo1KiVtXqMrBw"
OUTPUTS = {
    "json": f'{{\n  "host": "http://memory.example:8080",\n  "admin_api_key": "{ADMIN}",\n  "service_api_key": "{SERVICE}"\n}}\n',
    "env": f"SERVICE_API_KEY={SERVICE}\nADMIN_API_KEY={ADMIN}\n",
    "yaml": f"memory:\n  service_api_key: {SERVICE}\n  admin_api_key: {ADMIN}\n",
}
HOME_READS = [
    ("cat ~/.hermes/mem0.json", "json"),
    ("cat ~/.hermes/auth.json", "json"),
    ("head -40 /Users/u/.hermes/profiles/work/mem0.json", "json"),
    ("grep -n key $HOME/.hermes/auth.json", "json"),
    ('cat "$HERMES_HOME/mem0.json"', "json"),
    ("cat ~/.hermes/mem0.json.bak-20260101", "json"),
    ("cat ~/.hermes/config.yaml", "yaml"),
    ("cat ~/.hermes/.env", "env"),
    ("cd ~/.hermes && cat mem0.json", "json"),
    ("cd ~/.hermes/profiles\ncat ../mem0.json", "json"),
    ("cd $DIR && cat .env", "env"),
    ("cd /tmp && \\\n  cat ~/.hermes/auth.json", "json"),
]
# BSD sed reads ``\|`` as a literal bar, so this filter passes every line through.
NOOP_SED = r'sed "s/\(key\|token\|secret\)\(.*\):.*/\1\2: <r>/I"'


def _assert_masked(command: str, kind: str) -> None:
    out = redact_terminal_output(OUTPUTS[kind], command, force=True)
    assert ADMIN not in out and SERVICE not in out, command
    assert "admin_api_key" in out.lower()  # the field name stays readable


@pytest.mark.parametrize(("command", "kind"), HOME_READS)
def test_home_secret_file_read_is_masked(command, kind):
    _assert_masked(command, kind)


@pytest.mark.parametrize("ssh", [
    "ssh studio", "ssh -n studio", "ssh -nT -p 22 -o BatchMode=yes u@studio", "ssh -p22 studio --",
    "timeout 20 /usr/bin/ssh -i ~/.ssh/k studio",
])
@pytest.mark.parametrize(("command", "kind"), HOME_READS[:2] + HOME_READS[6:9])
def test_ssh_wrapped_read_is_masked(ssh, command, kind):
    _assert_masked(f"{ssh} '{command}'", kind)


@pytest.mark.parametrize("command", [
    r'ssh studio "cat \"$HOME/.hermes/mem0.json\" | grep -v \"a|b\""',
    r'ssh studio "cat \$HOME/.hermes/mem0.json"',
    "ssh studio cat ~/.hermes/mem0.json",
    "ssh jump \"ssh studio 'cd ~/.hermes && cat mem0.json'\"",
    "ssh studio bash -s <<'EOF'\ncd ~/.hermes\ncat mem0.json\nEOF",
])
def test_ssh_quoting_forms_are_masked(command):
    _assert_masked(command, "json")


@pytest.mark.parametrize("command", [
    f"cat ~/.hermes/mem0.json | {NOOP_SED}",
    f"{NOOP_SED} ~/.hermes/mem0.json",
    f"ssh -n studio 'cat ~/.hermes/mem0.json | {NOOP_SED}'",
    f"ssh -n studio 'cat ~/.hermes/mem0.json' | {NOOP_SED}",
    # the leaking command of 2026-12-26
    f"ssh -n studio 'cd ~/.hermes && cat config/memory-store.json; {NOOP_SED} mem0.json; "
    "grep -nA25 \"^memory:\" config.yaml'",
])
def test_noop_filter_does_not_unmask(command):
    _assert_masked(command, "json")


@pytest.mark.parametrize("command", [
    "cat mem0.json",
    "cat /srv/app/auth.json",
    "cat ~/project/config.yaml",
    "cd ~/project && cat auth.json config.yaml",
    "cd ~/.hermes && cat ../project/auth.json",
    "cd ~/.hermes && cat /srv/app/auth.json",
    "cat ~/.hermes/cron/jobs.json",
    "ssh studio 'cat /srv/app/auth.json'",
    "ssh studio 'ls ~/.hermes/auth.json'; cat package.json",
    "ssh studio",
])
def test_reads_outside_the_home_tree_are_untouched(command):
    for text in (OUTPUTS["json"], OUTPUTS["yaml"], '{"apiKey": "test", "max_tokens": 100}\n'):
        assert redact_terminal_output(text, command, force=True) == text


def test_ssh_as_a_search_pattern_still_masks_the_searched_file():
    _assert_masked("grep ssh ~/notes ~/.bashrc", "env")


def test_ordinary_values_in_a_masked_json_read_survive():
    text = '{\n  "host": "http://memory.example:8080",\n  "top_k": 10,\n  "user_id": "ace"\n}\n'
    assert redact_terminal_output(text, "ssh studio 'cat ~/.hermes/mem0.json'", force=True) == text
    assert redact_sensitive_text(text, force=True, file_read=True, secret_file=True) == text
