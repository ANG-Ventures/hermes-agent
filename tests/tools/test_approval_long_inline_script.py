"""The pre-exec scan stays fast on a long inline script, with the verdicts it always gave (t_c8c14453, t_b9613dde).

A 7,173-character script took 26 CPU seconds and the time grew with the square of the length, so a command could
pass its own timeout before it started. What still takes too long is refused or asked about, never allowed.
"""

import random
import re
import time

import pytest

from tools import approval, approval_context
from tools import approval_detection as detection
from tools import approval_floors as floors


def _inline_script(lines: int) -> str:
    """The shape of the 26 s one: a python heredoc that rewrites a file, so its body stays visible to the scan,
    with a table of rows that hold backticked names and parentheses. Every backtick is a command position."""
    rows = "".join(f"(\"row-{i:03}\",\"`area/skill-{i}`, `area/other-{i}` (its tables; what the commands do)\"),\n"
                   for i in range(lines))
    return ("cd repo && python3 - <<'E'\nfrom pathlib import Path\np=Path('a.md'); s=p.read_text()\n"
            f"T=[{rows}]\ns=s.replace('it\\'s','is'); p.write_text(s)\nE\ngit diff a.md\n")


# Limits are about ten times what the scan needs on a busy host. Before t_b9613dde every one after the first
# took over 10 CPU seconds.
@pytest.mark.parametrize("command, limit", [
    pytest.param(_inline_script(80), 4, id="table-7k"),
    pytest.param(_inline_script(340), 14, id="table-29k"),
    pytest.param("echo a\n" + "\n" * 1000 + "echo b", 4, id="blank-lines"),
    pytest.param("`" * 4000 + "\n", 6, id="backticks"),
    pytest.param("echo x > .env" + ".a" * 40 + "/b", 2, id="dotted-env-name"),  # doubled with each part
    pytest.param("kill -a " * 12_000 + "\n", 14, id="kills"),
])
def test_long_command_is_scanned_quickly(command, limit, monkeypatch):
    monkeypatch.setattr(detection, "_SCAN_TIME_LIMIT_S", float("inf"))
    detection.detect_hardline_command("true"), detection.detect_dangerous_command("true")  # first-use set-up
    start = time.thread_time()
    hardline = detection.detect_hardline_command(command)
    detection.detect_dangerous_command(command)
    spent = time.thread_time() - start
    assert hardline == (False, None)
    assert spent < limit, f"scan took {spent:.1f} CPU seconds"


def test_reading_single_words_does_not_search_the_whole_text():
    """self_repo_guard asks for up to 64 words per command start; at 100,000 characters that took 60 CPU seconds."""
    command = "echo aaaa bbbb cccc\n" * 2500
    start = time.thread_time()
    for pos in range(0, len(command), 5):
        detection._read_shell_word(command, pos)
    spent = time.thread_time() - start
    assert spent < 1.5, f"reading took {spent:.1f} CPU seconds"


# --- a scan that runs out of time -------------------------------------------------------------------------

@pytest.fixture
def no_time(monkeypatch):
    monkeypatch.setattr(detection, "_SCAN_TIME_LIMIT_S", -1.0)


def test_unfinished_scan_is_never_an_allow(no_time):
    assert detection.detect_hardline_command("ls") == (True, detection._SCAN_TIME_DESCRIPTION)
    flagged, key, description = detection.detect_dangerous_command("ls")
    assert flagged and description == detection._SCAN_TIME_DESCRIPTION
    # Approving this one "always" must not approve the next command nobody could scan.
    assert key != detection.detect_dangerous_command("ls -l")[1]


def test_unfinished_scan_is_refused_even_with_approvals_off(no_time, monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(approval, "is_approval_bypass_active", lambda: True)
    result = approval.check_all_command_guards("ls", "local")
    assert result["approved"] is False and result["hardline"] is True
    # Nobody checked this text, so the refusal must not hand back a file to run in its place.
    assert "Split it" in result["message"] and "bash " not in result["message"]
    assert not (tmp_path / "cache" / "blocked-scripts").exists()


@pytest.mark.parametrize("tirith", ["allow", "warn"])
def test_unfinished_scan_asks_a_person_not_the_guardian(tirith, monkeypatch):
    """The guardian would only read "ran out of time", so its approval cannot stand in for the scan."""
    command = "npm uninstall -g left-pad"
    guardian, asked = [], []
    monkeypatch.setattr(approval, "_floor_block", lambda *_, **__: None)  # the hardline floor finished in time
    monkeypatch.setattr(approval, "_get_approval_mode", lambda: "smart")
    monkeypatch.setattr(approval, "is_approval_bypass_active", lambda: False)
    monkeypatch.setattr(approval, "_presence", lambda callback: (callback, True, False, False))
    monkeypatch.setattr(approval, "_tirith_scan", lambda _: {"action": tirith, "findings": [], "summary": "odd url"})
    monkeypatch.setattr(approval, "_smart_verdict", lambda *a: guardian.append(a) or "approve")

    def person(*args, **kwargs):
        asked.append(args)
        return "deny"

    monkeypatch.setattr(detection, "_SCAN_TIME_LIMIT_S", -1.0)
    result = approval.check_all_command_guards(command, "local", approval_callback=person)
    assert result["approved"] is False
    assert (len(guardian), len(asked)) == (0, 1)

    # A finished scan still goes to the guardian.
    monkeypatch.setattr(detection, "_SCAN_TIME_LIMIT_S", float("inf"))
    monkeypatch.setattr(approval, "_tirith_scan", lambda _: {"action": "warn", "findings": [], "summary": "odd url"})
    assert approval.check_all_command_guards(command, "local", approval_callback=person)["approved"] is True
    assert (len(guardian), len(asked)) == (1, 1)


def test_unfinished_deny_rule_check_is_refused(no_time, monkeypatch):
    monkeypatch.setattr(approval_context, "_get_approval_config", lambda: {"deny": ["git push*"]})
    assert floors._match_user_deny_rule("ls") == detection._SCAN_TIME_DESCRIPTION
    result = floors._user_deny_block_result(detection._SCAN_TIME_DESCRIPTION)
    assert result["approved"] is False and "write_file" not in result["message"]


def test_time_limit_does_not_leak_into_the_next_scan(monkeypatch):
    monkeypatch.setattr(detection, "_SCAN_TIME_LIMIT_S", -1.0)
    detection.detect_hardline_command("ls")
    monkeypatch.undo()
    assert detection.detect_hardline_command("ls") == (False, None)


# --- the shortcuts against the plain search they replaced -------------------------------------------------

_RULE_TABLES = [(detection.HARDLINE_PATTERNS, detection._HARDLINE_TABLE),
                (detection.DANGEROUS_PATTERNS, detection._DANGEROUS_TABLE)]
_RULE_WORDS = """rm -rf / ~ -r -- mkfs dd of=/dev/xda if= kill -9 -1 reboot init 0 systemctl stop sudo -S -u env A=b exec time cmd /c
 del /s powershell -enc curl | sh bash <( base64 -d xxd echo tr openssl enc tee .env config.yaml > >> ~/.ssh/x ~/.bashrc /etc/x
 xargs find -exec -delete -{delete,x} rg --pre hermes -p gateway restart run & docker -H --context podman -r kill $( pgrep `pidof
 launchctl ai.hermes.gateway cp mv install sed -i -ni --in-place perl -pi ruby ~/.hermes/config.yaml git push --force -f branch -D -d
 --delete chmod +x ./a 777 -R npm uninstall ; && " ' ` ( )""".split()


def _rule_soup(rnd):
    return "".join(rnd.choice(_RULE_WORDS) + rnd.choice([" ", " ", " ", "\n", "\n\n", ""])
                   for _ in range(rnd.randint(2, 25)))


def test_rules_match_what_their_patterns_match():
    rnd = random.Random(1)
    plain = [[re.compile(pattern, detection._RE_FLAGS) for pattern, _ in patterns] for patterns, _ in _RULE_TABLES]
    for _ in range(1500):
        text = _rule_soup(rnd)
        for expected, (_, table) in zip(plain, _RULE_TABLES):
            for pattern, rule in zip(expected, table.rules):
                assert bool(rule[0].search(text)) == bool(pattern.search(text)), (rule[1], text)


@pytest.mark.parametrize("pattern, text", [
    (r"\bfoo\b|\bbar\b", "a bar"),
    (r"\bfoo\b.*x|\bbar\b", "a bar"),
    (r"\ba-a\s", "a-a-a "),
    (r"\bfoo\b.*\bbar(?:s|\b)", "bar foo bar"),
])
def test_rule_shapes_not_in_the_tables_yet(pattern, text):
    assert re.search(pattern, text)
    assert detection._Rule(pattern).search(text)


def test_every_linear_form_is_in_use():
    """A form that no longer matches its table text is silently not applied, and the scan is slow again."""
    rules = [pattern for pattern, _ in detection.HARDLINE_PATTERNS + detection.DANGEROUS_PATTERNS]
    for slow, linear in detection._LINEAR_FORMS:
        assert any(slow in pattern for pattern in rules), slow
        rules = [pattern.replace(slow, linear) for pattern in rules]


def test_one_rule_cannot_outrun_the_time_limit(monkeypatch):
    monkeypatch.setattr(detection, "_SCAN_TIME_LIMIT_S", 0.1)
    for rule, description, *_ in detection.HARDLINE_PATTERNS_COMPILED + detection.DANGEROUS_PATTERNS_COMPILED:
        for text in ("rm x " * 20_000, "`sudo -" * 14_000, ">a" * 50_000, "rm" + " " * 100_000, "tee " + "a/" * 50_000 + ".env.b/"):
            start = time.thread_time()
            try:
                with detection._scan_time_limit():
                    rule.search(text)
            except detection._ScanTimeExceeded:
                pass
            assert time.thread_time() - start < 2, (description, text[:20])


def test_command_inside_another_ones_flag_is_found():
    rule = next(rule for rule, description in detection.DANGEROUS_PATTERNS_COMPILED if description == "disk copy")
    assert rule.search("sudo -`dd -if=x dd y`") and rule.search("env A=`dd B=if=x dd y`")


def test_no_matching_rule_is_skipped_across_similar_variants():
    rnd = random.Random(2)
    for _ in range(300):
        live = [detection._LiveRules(table) for _, table in _RULE_TABLES]
        text = _rule_soup(rnd)
        for _ in range(8):
            for rules, (_, table) in zip(live, _RULE_TABLES):
                offered = list(rules.for_variant(text))
                skipped = [rule for rule in table.rules if rule not in offered]
                assert not [rule[1] for rule in skipped if rule[0].search(text)], text
            at = rnd.randint(0, len(text))
            text = text[:at] + rnd.choice(["", rnd.choice(_RULE_WORDS), "'"]) + text[at + rnd.randint(0, 3):]


@pytest.mark.parametrize("tail, description", [
    ("cat img > /dev/sda", "redirect to raw block device"),
    (":(){ :|:& };:", "fork bomb"),
    ("rm -rf /", "recursive delete of root filesystem"),
    ("bash -c 'cat img > /dev/sda'", "redirect to raw block device"),
])
def test_long_inline_script_does_not_hide_what_follows(tail, description):
    assert detection.detect_hardline_command("echo \"it's `x` (y)\"\n" * 200 + tail) == (True, description)


# --- the fast readers against the one-step-per-character lexer they replaced --------------------------------

def _slow_paren_end(command, start):
    depth = 1
    for kind, i, _, quote in detection._scan_shell(command, start + 2):
        if kind == "char" and not quote:
            depth += command.startswith("$(", i) - (command[i] == ")")
            if depth == 0:
                return i + 1
    return None


def _slow_word(command, pos):
    start = end = detection._skip_shell_whitespace(command, pos)
    for kind, i, j, quote in detection._scan_shell(command, start, subst="u", brace=True):
        if kind == "char" and quote is None and (command[i].isspace() or command[i] in ";&|<>()"):
            break
        end = j
    return start, end, command[start:end]


def _slow_strip(word):
    return "".join(word[i + 1] if kind == "esc" else word[i]
                   for kind, i, _, _ in detection._scan_shell(word) if kind != "quote")


def _slow_substitutions(word):
    chars, i = [], 0
    while i < len(word):
        opener = 2 if word.startswith("$(", i) else 1 if word[i] == "`" else 0
        end = (_slow_paren_end if opener == 2 else detection._scan_backtick_end)(word, i) if opener else None
        replacement = detection._literal_command_substitution_output(word[i + opener:end - 1]) if end else None
        if replacement is None:
            replacement, end = word[i], i + 1
        chars.append(replacement)
        i = end
    return "".join(chars)


def test_fast_readers_agree_with_the_lexer():
    rnd = random.Random(20261223)
    pieces = ["'", '"', "\\", "`", "$(", ")", "${", "}", "$", "(", ";", "&", "|", "\n", " ", "\t", "<", ">", "#",
              "echo rm", "printf %s x", "e\\cho a", "e''cho b", "ECHO c", "printf", "word", "/", "\x0b", "\u00a0",
              "\u0130"]
    for _ in range(4000):
        text = "".join(rnd.choice(pieces) + rnd.choice(["", "", " "]) for _ in range(rnd.randint(1, 20)))
        assert detection._strip_shell_word_syntax(text) == _slow_strip(text), repr(text)
        assert detection._replace_simple_command_substitutions(text) == _slow_substitutions(text), repr(text)
        for pos in range(len(text)):
            assert detection._read_shell_word(text, pos) == _slow_word(text, pos), (text, pos)
            assert detection._scan_dollar_paren_end(text, pos) == _slow_paren_end(text, pos), (text, pos)
