"""The pre-exec scan stays fast on a long inline script, with the verdicts it always gave (t_c8c14453).

It runs before a terminal command with no time limit of its own. A 7,173-character script took 26 CPU seconds,
so on a busy host a command could pass its own timeout before it started.
"""

import random
import time

import pytest

from approval.detection import patterns as detection


def _inline_script(lines: int) -> str:
    """The shape of the 26 s one: a python heredoc that rewrites a file, so its body stays visible to the scan,
    with a table of rows that hold backticked names and parentheses. Every backtick is a command position."""
    rows = "".join(f"(\"row-{i:03}\",\"`area/skill-{i}`, `area/other-{i}` (its tables; what the commands do)\"),\n"
                   for i in range(lines))
    return ("cd repo && python3 - <<'E'\nfrom pathlib import Path\np=Path('a.md'); s=p.read_text()\n"
            f"T=[{rows}]\ns=s.replace('it\\'s','is'); p.write_text(s)\nE\ngit diff a.md\n")


def test_long_inline_script_is_scanned_quickly():
    command = _inline_script(80)
    assert 6_000 < len(command) < 8_000
    detection.detect_hardline_command("true"), detection.detect_dangerous_command("true")  # imports
    start = time.process_time()
    hardline = detection.detect_hardline_command(command)
    detection.detect_dangerous_command(command)
    spent = time.process_time() - start
    assert hardline == (False, None)
    # About 3 s on an idle host and 6 s on a busy one: this tree reads twice main's variants with more rules.
    assert spent < 10, f"scan took {spent:.1f} CPU seconds"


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
