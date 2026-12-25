"""The pre-exec scan stays fast on a long inline script, with the verdicts it always gave (t_c8c14453, t_b9613dde).

A 7,173-character script took 26 CPU seconds and the time grew with the square of the length, so a command could
pass its own timeout before it started. What still takes too long is refused or asked about, never allowed.
"""

import contextlib
import contextvars
import random
import re
import threading
import time

import pytest

from approval import context as approval_context, floors, gate, smart
from approval.detection import match_steps, parser_budget, patterns as detection, rule_search
from cron import lifecycle_guard


def _inline_script(lines: int) -> str:
    """The shape of the 26 s one: a python heredoc that rewrites a file, so its body stays visible to the scan,
    with a table of rows that hold backticked names and parentheses. Every backtick is a command position."""
    rows = "".join(f"(\"row-{i:03}\",\"`area/skill-{i}`, `area/other-{i}` (its tables; what the commands do)\"),\n"
                   for i in range(lines))
    return ("cd repo && python3 - <<'E'\nfrom pathlib import Path\np=Path('a.md'); s=p.read_text()\n"
            f"T=[{rows}]\ns=s.replace('it\\'s','is'); p.write_text(s)\nE\ngit diff a.md\n")


# Limits are about ten times what the scan needs on a busy host.
@pytest.mark.parametrize("command, limit", [
    pytest.param(_inline_script(80), 4, id="table-7k"),
    pytest.param(_inline_script(340), 14, id="table-29k"),
    pytest.param("echo a\n" + "\n" * 1000 + "echo b", 4, id="blank-lines"),
    pytest.param("`" * 4000 + "\n", 3, id="backticks"),  # each word was read again from every backtick in it: 6 s
    pytest.param("echo x > .env" + ".a" * 40 + "/b", 2, id="dotted-env-name"),  # doubled with each part
    pytest.param("kill -a " * 12_000 + "\n", 14, id="kills"),
    pytest.param("sudo " * 4000 + "ls\n", 4, id="wrappers"),  # the rest was lexed again from every word: 20 s
])
def test_long_command_is_scanned_quickly(command, limit, monkeypatch):
    monkeypatch.setattr(parser_budget, "SCAN_CPU_SECONDS", float("inf"))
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


@pytest.mark.parametrize("command", [
    pytest.param("kill hermes " * 950, id="kill-hermes"),  # 12 KB took 22 to 31 s, and was then allowed
    pytest.param("-p hermes " * 1100, id="profile-flags"),
    pytest.param("/" * 50_000, id="slashes"),
    pytest.param("curl -d @.env" + "A" * 50_000, id="upload-path"),
])
def test_one_search_does_not_read_the_same_text_again_and_again(command, monkeypatch):
    monkeypatch.setattr(parser_budget, "SCAN_CPU_SECONDS", float("inf"))
    detection.detect_dangerous_command("true")
    start = time.thread_time()
    detection.detect_dangerous_command(command + "\nls")
    spent = time.thread_time() - start
    assert spent < 4, f"scan took {spent:.1f} CPU seconds"


# --- a scan that runs out of time -------------------------------------------------------------------------

@pytest.fixture
def no_time(monkeypatch):
    """The step budget is untouched: only the CPU time is spent, as by rules that are slow on the text."""
    monkeypatch.setattr(parser_budget, "SCAN_CPU_SECONDS", -1.0)
    monkeypatch.setattr(parser_budget, "_scans", {})


def test_unfinished_scan_is_never_an_allow(no_time):
    assert detection.detect_hardline_command("ls") == (True, detection._PARSER_LIMIT_DESCRIPTION)
    assert detection.detect_dangerous_command("ls")[:2] == (True, detection._SCAN_INCOMPLETE_DESCRIPTION)


@pytest.mark.parametrize("tail", ["command shutdown -h now", "xargs reboot", "nice rm -rf '/usr'/../*"])
@pytest.mark.parametrize("seconds", [float("inf"), 10.0, 0.05, 0.0, -1.0])
def test_a_slow_host_does_not_turn_a_refusal_into_a_question(tail, seconds, monkeypatch):
    """The quick re-read cannot see through wrappers, so it must not stand in for a scan the clock cut short."""
    monkeypatch.setattr(parser_budget, "SCAN_CPU_SECONDS", seconds)
    monkeypatch.setattr(parser_budget, "_scans", {})
    for command in (tail, "sudo " * 4000 + "ls\n" + tail):
        assert detection.detect_hardline_command(command)[0] is True


def test_unfinished_sudo_check_is_refused(no_time, monkeypatch):
    from approval.detection import sudo_stdin
    monkeypatch.setattr(sudo_stdin, "_sudo_password_configured", lambda: False)
    assert sudo_stdin.check_sudo_stdin_guard("echo $x; xargs sudo -S id")[0] is True


def test_time_is_checked_while_variants_are_built(monkeypatch):
    """`$(a) ` repeated took 232 CPU seconds with a 10 s limit: no rule search ran, so nothing looked at the clock."""
    monkeypatch.setattr(parser_budget, "SCAN_CPU_SECONDS", 0.2)
    command = "bash -c a $(bash b) " * 1500 + "\n"
    start = time.thread_time()
    assert detection.detect_hardline_command(command) == (True, detection._PARSER_LIMIT_DESCRIPTION)
    assert time.thread_time() - start < 3


@pytest.mark.parametrize("command", [
    pytest.param("<<E\n" * 24_000, id="open-heredocs"),
    pytest.param("python3 - <<'E'\n" + "push\n$(\n-rf\n" * 8000, id="open-substitutions"),
    pytest.param("${" * 49_000, id="open-expansions"),
    pytest.param("curl -d @.env" + ".env.a" * 16_000, id="env-names"),
])
def test_time_is_checked_inside_the_loops_that_overran(command, monkeypatch):
    """With a 10 s limit these ran for 20 s to over a minute."""
    monkeypatch.setattr(parser_budget, "SCAN_CPU_SECONDS", 0.3)
    monkeypatch.setattr(parser_budget, "_scans", {})
    for check in (detection.detect_hardline_command, detection.detect_dangerous_command):
        start = time.thread_time()
        verdict = check(command + "\nls")
        spent = time.thread_time() - start
        assert spent < 2.5, f"{check.__name__} took {spent:.1f} CPU seconds"
    assert verdict[0] is True


@pytest.mark.parametrize("command", ["kill hermes " * 7600, "pkill a " * 12_000, "hermes -p hermes " * 5000])
def test_the_lifecycle_check_looks_at_the_clock(command, monkeypatch):
    monkeypatch.setattr(parser_budget, "SCAN_CPU_SECONDS", 0.3)
    start = time.thread_time()
    with pytest.raises(parser_budget.ScanTimeExceeded), parser_budget.parser_budget(command):
        for _ in range(20):
            lifecycle_guard.contains_gateway_lifecycle_command(command)
    assert time.thread_time() - start < 2


def test_the_lifecycle_check_out_of_time_goes_to_a_person(monkeypatch):
    """It is the last check of the dangerous scan: nothing before it finds anything in this command."""
    command = "kill hermes " * 7600 + "\nls"
    guardian, asked = [], []
    monkeypatch.setattr(parser_budget, "_scans", {})
    monkeypatch.setattr(approval_context, "_get_approval_mode", lambda: "smart")
    monkeypatch.setattr(gate, "is_approval_bypass_active", lambda: False)
    monkeypatch.setattr(gate, "_presence", lambda callback: (callback, True, False, False))
    monkeypatch.setattr(smart, "_smart_approve", lambda *a, **k: guardian.append(a) or "approve")
    lifecycle = detection._is_shell_token_spliced_gateway_lifecycle

    def out_of_time(text):
        parser_budget.active().deadline = time.thread_time()
        return lifecycle(text)

    monkeypatch.setattr(detection, "_is_shell_token_spliced_gateway_lifecycle", out_of_time)
    person = lambda *a, **k: asked.append(k) or "deny"
    assert gate.check_all_command_guards(command, "local", approval_callback=person)["approved"] is False
    assert (len(guardian), len(asked)) == (0, 1)
    assert asked[0].get("allow_session") is False


class _Clock:
    """Stands in for the thread's CPU clock."""

    def __init__(self, monkeypatch):
        self.now = 0.0
        monkeypatch.setattr(parser_budget.time, "thread_time", lambda: self.now)


def test_all_checks_of_a_command_share_one_limit(monkeypatch):
    clock, scans = _Clock(monkeypatch), []

    def slow(command, **_):
        for _ in range(9):
            clock.now += 1
            parser_budget.check_time()
        scans.append(command)
        return iter(())

    monkeypatch.setattr(parser_budget, "_scans", {})
    monkeypatch.setattr(detection, "_detect_hardline_command", lambda command: (slow(command), (False, None))[1])
    monkeypatch.setattr(detection, "_iter_dangerous_descriptions", slow)
    asked = []
    monkeypatch.setattr(approval_context, "_get_approval_mode", lambda: "manual")
    monkeypatch.setattr(gate, "is_approval_bypass_active", lambda: False)
    monkeypatch.setattr(gate, "_presence", lambda callback: (callback, True, False, False))

    def person(*args, **kwargs):
        asked.append(parser_budget._shared_deadline.get())
        return "deny"

    # Hardline 9 s, dangerous 9 s: both finish, and nothing is found.
    assert gate.check_all_command_guards("ls", "local", approval_callback=person)["approved"] is True
    assert len(scans) == 2 and not asked

    # One second less for the command and the second check no longer finishes: a person is asked, off the clock.
    monkeypatch.setattr(parser_budget, "COMMAND_CPU_SECONDS", 17.0)
    clock.now = 0.0
    assert gate.check_all_command_guards("ls", "local", approval_callback=person)["approved"] is False
    assert clock.now <= 19 and asked == [None]


def test_trailing_amp_is_not_dropped_when_neither_spelling_was_read(monkeypatch):
    """`hermes gateway run &` has a rule of its own that the command without the `&` does not match."""
    from tools import terminal_tool_guards
    assert terminal_tool_guards.trailing_amp_background_command("sleep 5 &") == "sleep 5"
    assert terminal_tool_guards.trailing_amp_background_command("hermes gateway run &") is None
    monkeypatch.setattr(parser_budget, "COMMAND_CPU_SECONDS", -1.0)
    monkeypatch.setattr(parser_budget, "_scans", {})
    assert terminal_tool_guards.trailing_amp_background_command("hermes gateway run &") is None


def test_the_quick_read_gets_no_fresh_limit(monkeypatch):
    clock = _Clock(monkeypatch)

    def out_of_steps(_command):
        clock.now += 9
        raise parser_budget.ParserBudgetExceeded

    def quick_read(_command):
        clock.now += 2
        parser_budget.check_time()

    monkeypatch.setattr(detection, "_detect_hardline_command", out_of_steps)
    monkeypatch.setattr(detection, "_hardline_fallback", quick_read)
    assert detection.detect_hardline_command("ls") == (True, detection._PARSER_LIMIT_DESCRIPTION)


def test_a_limit_from_another_thread_is_not_used():
    """Each thread has its own CPU clock."""
    with parser_budget.time_limit():
        context = contextvars.copy_context()
    seen = []

    def scan():
        with parser_budget.parser_budget("ls"):
            seen.append(parser_budget.active().deadline - time.thread_time())

    with parser_budget.time_limit():
        parser_budget._shared_deadline.set((threading.get_ident(), -1.0))
        context = contextvars.copy_context()
        thread = threading.Thread(target=context.run, args=(scan,))
        thread.start()
        thread.join()
    assert seen[0] > parser_budget.SCAN_CPU_SECONDS - 1


def test_out_of_steps_that_the_quick_read_clears_still_needs_a_person(monkeypatch):
    monkeypatch.setattr(parser_budget, "MAX_SCAN_UNITS", -1000)
    monkeypatch.setattr(parser_budget, "_scans", {})
    monkeypatch.setattr(detection, "_hardline_fallback", lambda _: None)
    assert detection.detect_hardline_command("ls") == (False, None)
    assert detection.hardline_scan_incomplete("ls")


def test_unfinished_scan_is_refused_even_with_approvals_off(no_time, monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(gate, "is_approval_bypass_active", lambda: True)
    result = gate.check_all_command_guards("ls", "local")
    assert result["approved"] is False
    assert "Do not run the payload from a file" in result["message"]


def test_unfinished_dangerous_scan_asks_a_person_not_the_guardian(monkeypatch):
    """The hardline scan finished, the dangerous one did not: the guardian cannot be told what it would have found."""
    command = "npm uninstall -g left-pad"
    guardian, asked = [], []
    monkeypatch.setattr(parser_budget, "_scans", {})
    monkeypatch.setattr(approval_context, "_get_approval_mode", lambda: "smart")
    monkeypatch.setattr(gate, "is_approval_bypass_active", lambda: False)
    monkeypatch.setattr(gate, "_presence", lambda callback: (callback, True, False, False))
    monkeypatch.setattr(smart, "_smart_approve", lambda *a, **k: guardian.append(a) or "approve")

    def person(*args, **kwargs):
        asked.append(kwargs)
        return "deny"

    assert detection.detect_hardline_command(command) == (False, None)
    monkeypatch.setattr(gate, "_floor_verdict", lambda *_: None)
    monkeypatch.setattr(parser_budget, "SCAN_CPU_SECONDS", -1.0)
    assert not detection.hardline_scan_incomplete(command)
    assert gate.check_all_command_guards(command, "local", approval_callback=person)["approved"] is False
    assert (len(guardian), len(asked)) == (0, 1)
    assert asked[0].get("allow_session") is False

    # A finished scan still goes to the guardian.
    monkeypatch.setattr(parser_budget, "SCAN_CPU_SECONDS", float("inf"))
    assert gate.check_all_command_guards(command, "local", approval_callback=person)["approved"] is True
    assert (len(guardian), len(asked)) == (1, 1)


def test_unfinished_content_scan_is_reported_when_the_hardline_scan_finished(monkeypatch):
    """Otherwise a grant for the first match would cover a credential upload nobody looked for."""
    monkeypatch.setattr(parser_budget, "_scans", {})
    detection.detect_hardline_command("rm -r build")
    monkeypatch.setattr(parser_budget, "SCAN_CPU_SECONDS", -1.0)
    assert detection.detect_content_rule_keys("rm -r build") == [detection._SCAN_INCOMPLETE_DESCRIPTION]


def test_unfinished_deny_rule_check_is_refused(no_time, monkeypatch):
    monkeypatch.setattr(approval_context, "_get_approval_config", lambda: {"deny": ["git push*"]})
    assert floors._match_user_deny_rule("ls") == detection._PARSER_LIMIT_DESCRIPTION


def test_time_limit_does_not_leak_into_the_next_scan(monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(parser_budget, "SCAN_CPU_SECONDS", -1.0)
        detection.detect_hardline_command("ls")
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
    # Hand-written matchers stand in for their pattern and have tests of their own.
    plain = [[re.compile(pattern, detection._RE_FLAGS) for pattern, _ in patterns] for patterns, _ in _RULE_TABLES]
    for _ in range(1500):
        text = _rule_soup(rnd)
        for expected, (_, table) in zip(plain, _RULE_TABLES):
            for pattern, rule in zip(expected, table.rules):
                if isinstance(rule[0], rule_search.Rule):
                    assert bool(rule[0].search(text)) == bool(pattern.search(text)), (rule[1], text)


@pytest.mark.parametrize("pattern, text", [
    (r"\bfoo\b|\bbar\b", "a bar"),
    (r"\bfoo\b.*x|\bbar\b", "a bar"),
    (r"\ba-a\s", "a-a-a "),
    (r"\bfoo\b.*\bbar(?:s|\b)", "bar foo bar"),
])
def test_rule_shapes_not_in_the_tables_yet(pattern, text):
    assert re.search(pattern, text)
    assert rule_search.Rule(pattern).search(text)


_LIFECYCLE_WORDS = ("kill pkill taskkill stop-process xkill hermes hermes hermes.exe hermes-gateway gateway gateway gateways launchctl "
                    "systemctl stop restart uninstall -p -p --profile --profile=a -x --user a ; | \n / -").split(" ")


@pytest.mark.parametrize("pattern", [lifecycle_guard._GATEWAY_LIFECYCLE_PATTERN,
                                     lifecycle_guard._PROFILE_FLAG_LIFECYCLE_PATTERN], ids=["direct", "profile-flag"])
def test_lifecycle_matches_are_those_of_the_whole_search(pattern):
    """The lookaheads only end a hopeless try early, so without them the matches are the same."""
    plain, removed = re.subn(r"\(\?=\(\?>.*?gateway\)(?=\[)|\(\?=\(\?>.*?hermes\)(?=\[)|\(\?=\(\?:\\s\+\+.*?stop\)\)",
                             "", pattern.pattern)
    assert removed == (2 if pattern is lifecycle_guard._GATEWAY_LIFECYCLE_PATTERN else 1)
    rnd, found = random.Random(4), 0
    for _ in range(20_000):
        text = "".join(rnd.choice(_LIFECYCLE_WORDS) + rnd.choice([" ", " ", "  ", ""]) for _ in range(rnd.randint(2, 12)))
        text += rnd.choice(["", " gateway restart"])
        expected = [(match.span(), match.groups()) for match in re.finditer(plain, text)]
        assert expected == [(match.span(), match.groups()) for match in match_steps.iter_matches(
            pattern, text, lifecycle_guard._LIFECYCLE_OPENING_RE)], text
        found += bool(expected)
    assert found > 100


def test_credential_rules_match_what_their_patterns_match():
    upload, pipe = ((re.compile(pattern, detection._RE_FLAGS), rule)
                    for (pattern, _), (rule, name) in zip(detection.DANGEROUS_PATTERNS, detection.DANGEROUS_PATTERNS_COMPILED)
                    if name == detection._CREDENTIAL_UPLOAD_DESCRIPTION or name.startswith("pipe a credential file"))
    pieces = [" -d ", " -T", " --data=", "@", '"', "'", "$(", ")", ")/", "a)b/", ".env", ".env.a", ".env.", ".envx", "a/", "../",
              "/", "$key", "~/.ssh/", "~/.hermes/.env", "id_rsa", "|", ";", " ", "|curl -d", "\n", "-"]
    rnd, found = random.Random(5), [0, 0]
    for _ in range(30_000):
        text = "".join(rnd.choice(pieces) for _ in range(rnd.randint(2, 10)))
        expected = [match.start() for match in upload[0].finditer(text)]
        assert expected == [match.start() for match in match_steps.iter_matches(
            upload[1], text, detection._UPLOAD_FLAG_START_RE)], text
        assert bool(pipe[0].search(text)) == bool(pipe[1].search(text)), text
        found[0] += bool(expected)
        found[1] += bool(pipe[0].search(text))
    assert min(found) > 500


def test_every_linear_form_is_in_use():
    """A form that no longer matches its table text is silently not applied, and the scan is slow again."""
    rules = [pattern for pattern, _ in detection.HARDLINE_PATTERNS + detection.DANGEROUS_PATTERNS]
    for slow, _ in rule_search.LINEAR_FORMS + detection._DIRLESS_FORMS:
        assert any(slow in pattern for pattern in rules), slow
    for begins, _ in rule_search.OPENINGS:
        assert any(pattern.startswith(begins) for pattern in rules), begins


def test_one_rule_cannot_outrun_the_time_limit(monkeypatch):
    monkeypatch.setattr(parser_budget, "SCAN_CPU_SECONDS", 0.1)
    for rule, description, *_ in detection.HARDLINE_PATTERNS_COMPILED + detection.DANGEROUS_PATTERNS_COMPILED:
        for text in ("rm x " * 20_000, "`sudo -" * 14_000, ">a" * 50_000, "rm" + " " * 100_000,
                     "tee " + "a/" * 50_000 + ".env.b/"):
            start = time.thread_time()
            with contextlib.suppress(parser_budget.ParserBudgetExceeded), parser_budget.parser_budget(text):
                rule.search(text)
            assert time.thread_time() - start < 3, (description, text[:20])


def test_command_inside_another_ones_flag_is_found():
    rule = next(rule for rule, description in detection.DANGEROUS_PATTERNS_COMPILED if description == "disk copy")
    assert rule.search("sudo -`dd -if=x dd y`") and rule.search("env A=`dd B=if=x dd y`")


def test_no_matching_rule_is_skipped_across_similar_variants():
    rnd = random.Random(2)
    for _ in range(300):
        live = [rule_search.LiveRules(table) for _, table in _RULE_TABLES]
        text = _rule_soup(rnd)
        for _ in range(8):
            for rules, (_, table) in zip(live, _RULE_TABLES):
                offered = list(rules.for_variant(text))
                skipped = [rule for rule in table.rules if rule not in offered]
                assert not [rule[1] for rule in skipped if rule[0].search(text)], text
            at = rnd.randint(0, len(text))
            text = text[:at] + rnd.choice(["", rnd.choice(_RULE_WORDS), "'"]) + text[at + rnd.randint(0, 3):]


def test_dotted_capital_i_does_not_turn_rule_skipping_off():
    """U+0130 lowercases to two characters. One of them made every rule run on every variant: a scan that finished
    on main ran out of time."""
    for _, table in _RULE_TABLES:
        plain, dotted = (len(list(rule_search.LiveRules(table).for_variant(f"echo {char}stanbul; ls -la")))
                         for char in "I\u0130")
        assert dotted == plain < len(table.rules) / 2


def test_no_matching_rule_is_skipped_next_to_a_dotted_capital_i():
    rnd = random.Random(3)
    for _ in range(300):
        live = [rule_search.LiveRules(table) for _, table in _RULE_TABLES]
        text = _rule_soup(rnd)
        for _ in range(6):
            at = rnd.randint(0, len(text))
            text = text[:at] + rnd.choice(["\u0130", "\u0130", rnd.choice(_RULE_WORDS)]) + text[at + rnd.randint(0, 1):]
            for rules, (_, table) in zip(live, _RULE_TABLES):
                offered = list(rules.for_variant(text))
                for rule in table.rules:
                    if rule not in offered:
                        read = (text.lower(), detection._lower_preserving_flags(text))
                        assert not any(rule[0].search(lowered) for lowered in read), (rule[1], text)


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


def test_a_word_read_again_from_inside_gives_the_same_word_and_costs_the_same_steps():
    """The step budget decides which commands are too complex, so the shortcut must not change what a read costs."""
    rnd = random.Random(20261224)
    pieces = ["`", "`", "`a b`", "$(", "$(a)", ")", "${x}", "${", "$", "'", '"', "\\", "word", " ", "\n", ";", "x" * 40]
    for _ in range(1500):
        text = "".join(rnd.choice(pieces) for _ in range(rnd.randint(1, 30)))
        order = rnd.choices(range(len(text)), k=2 * len(text))
        spent = []
        for shortcut in (True, False):
            with parser_budget.parser_budget(text):
                budget, words = parser_budget.active(), []
                for pos in order:
                    if not shortcut:
                        budget.memo.pop((detection._read_shell_word, text), None)
                    words.append((detection._read_shell_word(text, pos), budget.remaining))
            spent.append(words)
        assert spent[0] == spent[1], repr(text)
        assert [word for word, _ in spent[0]] == [_slow_word(text, pos) for pos in order], repr(text)
