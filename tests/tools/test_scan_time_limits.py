"""Every check a terminal command passes ends within its CPU limit, and out of time it refuses (t_09e5b1fc, t_42b5223e).

The limit itself is tested in ``test_approval_long_inline_script.py``. These are the checks that did not keep to it:
the sudo check's quick re-read, and the lifecycle guard as the supervised gateway, cron and execute_code run it.
Commands are only passed to the guards, never run.
"""

import json
import plistlib
import random
import re
import time

import pytest

from approval import gate
from approval.detection import parser_budget, patterns, sudo_stdin
from cron import lifecycle_guard
from tools import code_execution_lifecycle, terminal_tool_guards


@pytest.fixture(autouse=True)
def _no_sudo_password(monkeypatch):
    monkeypatch.setattr(sudo_stdin, "_sudo_password_configured", lambda: False)
    monkeypatch.setattr(parser_budget, "_scans", {})


@pytest.fixture
def short_limit(monkeypatch):
    monkeypatch.setattr(parser_budget, "SCAN_CPU_SECONDS", 0.3)


@pytest.fixture
def no_steps(monkeypatch):
    monkeypatch.setattr(parser_budget, "MAX_SCAN_UNITS", 0)
    monkeypatch.setattr(parser_budget, "SCAN_UNITS_PER_CHAR", 0)


def _timed(check, *args, **kwargs):
    start = time.thread_time()
    verdict = check(*args, **kwargs)
    return verdict, time.thread_time() - start


# --- the sudo check ---------------------------------------------------------------------------------------

def test_the_quick_sudo_reread_is_quick(no_steps):
    """99 KB of `sudo ` took 22 to 36 CPU s in one search, after the scan had already used up its steps."""
    command = "sudo " * 19_800 + "\necho $x"
    verdict, spent = _timed(sudo_stdin.check_sudo_stdin_guard, command)
    assert spent < 2, f"check took {spent:.1f} CPU seconds"
    assert verdict == (False, None)
    assert sudo_stdin.sudo_scan_incomplete(command)  # so a person is asked


def test_the_quick_sudo_reread_finds_what_one_search_found():
    whole = re.compile(r"\bsudo(?:edit)?\b[^;&|\n]*?\s['\"]*-(?:[A-Za-z]*S|-st)")
    pieces = ["sudo", "sudoedit", "sudo ", "xsudo ", "sudo-", " ", "\n", "\t", ";", "|", "&", "-S", "-ES", "-k", "--st", "--stdin",
              "--s", "'", '"', "-", "S", "a", " -u root ", " '-S'"]
    rnd, found = random.Random(9), 0
    for _ in range(60_000):
        text = "".join(rnd.choice(pieces) for _ in range(rnd.randint(2, 12)))
        expected = whole.search(text) is not None
        assert sudo_stdin._may_hold_sudo_stdin(text) is expected, text
        found += expected
    assert 5_000 < found < 55_000


def test_out_of_time_before_the_sudo_scan_starts_is_not_a_pass(monkeypatch):
    def slow(command):
        parser_budget.active().deadline = -1.0
        parser_budget.check_time()

    monkeypatch.setattr(sudo_stdin, "_normalize_command_for_detection", slow)
    assert sudo_stdin.check_sudo_stdin_guard("sudo ls")[0] is True
    assert sudo_stdin.sudo_scan_incomplete("sudo ls") is True


def test_a_stack_overflow_before_the_sudo_scan_starts_is_not_a_pass(monkeypatch):
    def deep(command):
        raise RecursionError

    monkeypatch.setattr(sudo_stdin, "_normalize_command_for_detection", deep)
    assert sudo_stdin.check_sudo_stdin_guard("sudo ls") == (False, None)
    assert sudo_stdin.sudo_scan_incomplete("sudo ls") is True  # so a person is asked


# --- the lifecycle guard of the supervised gateway --------------------------------------------------------

_SLOW = [
    pytest.param("pkill a " * 6_000, id="killers"),  # 71 CPU s
    pytest.param("echo 'hermes gateway restart'; " * 1_700, id="quoted-words"),
    pytest.param("cd a; " * 8_000, id="directories"),
]


@pytest.mark.parametrize("command", _SLOW)
def test_the_lifecycle_guard_refuses_when_out_of_time(command, short_limit):
    (unsafe, refusal, hit), spent = _timed(
        lifecycle_guard.scan_gateway_lifecycle_detail, command, cwd="/nonexistent", gateway_pid=4242)
    assert spent < 2, f"scan took {spent:.1f} CPU seconds"
    assert unsafe is True and "ran out of CPU time" in refusal and hit is None


def test_a_dropped_timeout_is_still_a_refusal(monkeypatch):
    def scan(*args):
        parser_budget.active().deadline = -1.0
        return False, None, None

    monkeypatch.setattr(lifecycle_guard, "_scan_gateway_lifecycle", scan)
    unsafe, refusal, _ = lifecycle_guard.scan_gateway_lifecycle_detail("ls")
    assert unsafe is True and "ran out of CPU time" in refusal


def test_a_scan_inside_a_scan_gets_no_fresh_limit(tmp_path, short_limit):
    plist = tmp_path / "com.example.job.plist"
    plist.write_bytes(plistlib.dumps({"Label": "com.example.job", "ProgramArguments": ["pkill a " * 6_000] * 4}))
    (unsafe, refusal, _), spent = _timed(
        lifecycle_guard.scan_gateway_lifecycle_detail, f"launchctl bootstrap gui/501 {plist}")
    assert spent < 2, f"scan took {spent:.1f} CPU seconds"
    assert unsafe is True and "ran out of CPU time" in refusal


def test_the_lifecycle_guard_counts_time_and_not_steps(no_steps):
    assert lifecycle_guard.scan_gateway_lifecycle_detail("echo \"$(date)\"; cat <<'E'\nx\nE\n") == (False, None, None)


def _terminal_block(command, monkeypatch, tmp_path, within=3):
    from gateway import systemd_scope
    monkeypatch.setattr(systemd_scope, "_is_supervised_gateway_process", lambda: True)
    blocked, spent = _timed(terminal_tool_guards.gateway_lifecycle_block, command=command, env=None, env_type="local",
                            cwd=str(tmp_path), workdir=None, session_key="t")
    assert spent < within, f"guard took {spent:.1f} CPU seconds"
    return json.loads(blocked)["error"]


def test_the_terminal_says_why_it_refused(short_limit, monkeypatch, tmp_path):
    error = _terminal_block("pkill a " * 6_000, monkeypatch, tmp_path)
    assert "could not scan" in error and "ran out of CPU time" in error


def test_choosing_the_words_of_a_refusal_has_a_limit_too(monkeypatch, tmp_path):
    """The scan finds the restart at once; which message to show then took a second, unlimited read."""
    monkeypatch.setattr(parser_budget, "SCAN_CPU_SECONDS", 2.0)  # enough for the scan on a busy host
    error = _terminal_block("hermes gateway restart; " + "pkill a " * 6_000, monkeypatch, tmp_path, within=7)
    assert "cannot restart, stop, or uninstall the gateway" in error


def test_all_checks_of_one_command_or_cell_share_one_limit(monkeypatch, tmp_path):
    """Each check has time of its own here; only the total is spent."""
    monkeypatch.setattr(parser_budget, "COMMAND_CPU_SECONDS", -1.0)
    assert "ran out of CPU time" in _terminal_block("ls", monkeypatch, tmp_path)
    assert "ran out of CPU time" in code_execution_lifecycle.lifecycle_guard_rejection("import os")


@pytest.mark.parametrize("script", [None, "job.sh", "job.py"])
def test_a_cron_job_out_of_time_is_not_created(script, short_limit, tmp_path):
    prompt = "pkill a " * 6_000
    if script:
        (tmp_path / script).write_text(prompt)
        prompt, script = "", str(tmp_path / script)
    start = time.thread_time()
    with pytest.raises(lifecycle_guard.GatewayLifecycleBlocked, match="ran out of CPU time"):
        lifecycle_guard.check_gateway_lifecycle(prompt, script)
    assert time.thread_time() - start < 2


def test_an_execute_code_cell_out_of_time_is_not_run(short_limit):
    error, spent = _timed(code_execution_lifecycle.lifecycle_guard_rejection, "pkill a " * 6_000)
    assert spent < 2, f"check took {spent:.1f} CPU seconds"
    assert "could not scan" in error and "ran out of CPU time" in error


def test_choosing_the_words_for_an_execute_code_cell_has_a_limit_too(monkeypatch):
    monkeypatch.setattr(parser_budget, "SCAN_CPU_SECONDS", 2.0)  # enough for the scan on a busy host
    error, spent = _timed(code_execution_lifecycle.lifecycle_guard_rejection,
                          "hermes gateway restart; " + "pkill a " * 6_000)
    assert spent < 7, f"check took {spent:.1f} CPU seconds"
    assert "cannot restart or stop the gateway" in error


# --- Python nested too deeply for Python's own parser -----------------------------------------------------

@pytest.mark.parametrize("body", [
    "x = " + "lambda: " * 3_000 + "1", "x = " + "-" * 6_000 + "1", "if a: pass\n" + "elif a: pass\n" * 6_000,
], ids=["lambda", "minus", "elif"])
def test_too_deep_python_refuses(body, monkeypatch, tmp_path):
    """The approval gate raised MemoryError, and the lifecycle guard dropped it and allowed the command."""
    command = f"python3 - <<'PY'\n{body}\nPY\n"
    assert "nested too deeply" in _terminal_block(command, monkeypatch, tmp_path)
    with pytest.raises(lifecycle_guard.GatewayLifecycleBlocked, match="nested too deeply"):
        lifecycle_guard.check_gateway_lifecycle(command)
    verdict = gate.check_all_command_guards(command, "local")
    assert verdict["approved"] is False and "nested too deeply" in verdict["message"]
    assert patterns.hardline_scan_incomplete(command)


# --- a heredoc with an empty delimiter on the last line ---------------------------------------------------

@pytest.mark.parametrize("command", [
    'cat <<""', "cat <<''", "cat <<-''", 'cat <<""<<-""', "cat <<$''", "bash -c \"cat <<''\"", "echo $x; ssh h 'reboot' <<''",
])
def test_an_empty_heredoc_delimiter_at_the_end_refuses(command):
    """The detectors raised IndexError, so the terminal tool failed with "string index out of range"."""
    assert patterns.detect_hardline_command(command)[0] is True
    message = gate.check_all_command_guards(command, "local")["message"]
    assert "empty heredoc delimiter" in message and "unconditional blocklist" not in message
    assert patterns.hardline_scan_incomplete(command)
    assert patterns.detect_dangerous_command(command)[0] is True
    assert isinstance(sudo_stdin.check_sudo_stdin_guard(command)[0], bool)


def test_an_empty_heredoc_delimiter_with_a_body_is_read():
    assert patterns.detect_hardline_command("cat <<''\nhello\n\nls") == (False, None)
    assert patterns.detect_hardline_command("cat <<''\nhello\n\n'reboot'")[0] is True
