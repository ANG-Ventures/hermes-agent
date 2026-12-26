"""A command check that runs out of memory or stack refuses or asks a person, and one terminal call has one CPU limit
for all its checks (t_033f1de9).

Commands are only passed to the guards, never run. The errors are forced where a scan is, except in the test that
calls the guards with little stack left.
"""

import contextvars
import json
import random
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from approval import context as approval_context
from approval import gate
from approval.detection import home_fold, parser_budget, patterns, scan_limits, sudo_stdin
from cron import lifecycle_guard
from tools import code_execution_lifecycle, terminal_tool, terminal_tool_guards

RESTART = "hermes gateway restart"
errors = pytest.mark.parametrize("error", [MemoryError, RecursionError])


@pytest.fixture(autouse=True)
def _setup(monkeypatch):
    from gateway import systemd_scope
    monkeypatch.setattr(systemd_scope, "_is_supervised_gateway_process", lambda: True)
    monkeypatch.setattr(sudo_stdin, "_sudo_password_configured", lambda: False)
    monkeypatch.setattr(parser_budget, "_scans", {})


@pytest.fixture
def smart(monkeypatch):
    """Smart mode with a person at the prompt; the verdict says who would have been asked."""
    monkeypatch.setattr(approval_context, "_get_approval_mode", lambda: "smart")
    monkeypatch.setattr(gate, "_presence", lambda callback=None: (callback, True, False, False))
    monkeypatch.setattr(gate, "_human_decision", lambda spec, **ask: {"approved": "guardian" if ask["smart"] else "person"})


def _raiser(error):
    def scan(*args, **kwargs):
        raise error
    return scan


def _refused_by_cron(prompt, script=None):
    try:
        lifecycle_guard.check_gateway_lifecycle(prompt, script)
    except lifecycle_guard.GatewayLifecycleBlocked:
        return True
    return False


def _pre_exec(command, cwd):
    plan = SimpleNamespace(env_type="local", cwd=cwd, host_cwd=None, effective_timeout=60)
    try:
        terminal_tool._bounded_pre_exec_block(
            command, env=SimpleNamespace(cwd=cwd, env={}), plan=plan, workdir=None, session_key="t", cwd=cwd, background=False)
    except terminal_tool._Rejected:
        return True
    return False


def _shell_entry_points(tmp_path):
    """Every way a shell command reaches the lifecycle guard, as "is it refused?"."""
    def block(command):
        return terminal_tool_guards.gateway_lifecycle_block(
            command=command, env=object(), env_type="local", cwd=str(tmp_path), workdir=None, session_key="t") is not None

    def script(command):
        (tmp_path / "job.sh").write_text(command)
        return _refused_by_cron("", str(tmp_path / "job.sh"))

    return {
        "detail": lambda c: lifecycle_guard.scan_gateway_lifecycle_detail(c, cwd=str(tmp_path))[0],
        "terminal": block, "pre-exec": lambda c: _pre_exec(c, str(tmp_path)),
        "cron prompt": _refused_by_cron, "cron .sh": script,
    }


# --- the lifecycle guard ----------------------------------------------------------------------------------

@errors
@pytest.mark.parametrize("scan", ["_walk_candidates", "_iter_shell_command_payloads", "describe_gateway_lifecycle_command"])
def test_the_lifecycle_guard_refuses_when_out_of_room(error, scan, monkeypatch, tmp_path):
    """The first two were dropped, and the text scan that then answered cannot see what ``r.sh`` does."""
    (tmp_path / "r.sh").write_text(RESTART)
    monkeypatch.setattr(lifecycle_guard, scan, _raiser(error))
    answers = {name: refused(f"bash {tmp_path}/r.sh") for name, refused in _shell_entry_points(tmp_path).items()}
    assert answers == dict.fromkeys(answers, True)


@errors
def test_the_scan_says_why_it_refused(error, monkeypatch):
    monkeypatch.setattr(lifecycle_guard, "_contains_unsafe_gateway_action", _raiser(error))
    unsafe, refusal, hit = lifecycle_guard.scan_gateway_lifecycle_detail("ls")
    assert unsafe is True and "out of memory or stack" in refusal and hit is None


@errors
def test_the_fallback_scans_do_not_answer_for_each_other(error, monkeypatch):
    monkeypatch.setattr(lifecycle_guard, "_contains_unsafe_gateway_action", _raiser(ValueError))
    monkeypatch.setattr(lifecycle_guard, "_describe_direct_lifecycle_scan", _raiser(error))
    assert lifecycle_guard.scan_gateway_lifecycle_detail("ls")[0] is True


@errors
@pytest.mark.parametrize("step", ["_is_inert_python", "contains_gateway_lifecycle_command"])
def test_an_execute_code_cell_is_refused_when_out_of_room(error, step, monkeypatch):
    module = code_execution_lifecycle if step == "_is_inert_python" else lifecycle_guard
    monkeypatch.setattr(module, step, _raiser(error))
    assert "out of memory or stack" in code_execution_lifecycle.lifecycle_guard_rejection("import os")


@errors
def test_a_python_cron_script_is_refused_when_out_of_room(error, monkeypatch, tmp_path):
    (tmp_path / "job.py").write_text("print(1)")
    monkeypatch.setattr(lifecycle_guard, "describe_gateway_lifecycle_command", _raiser(error))
    assert _refused_by_cron("", str(tmp_path / "job.py"))


@errors
def test_a_script_that_could_not_be_read_is_not_a_missing_script(error):
    """``None`` reads as "no such script", and the command that runs it passed."""
    env = SimpleNamespace(execute=_raiser(error))
    assert lifecycle_guard.scan_gateway_lifecycle(
        "bash /no/such/r.sh", read_remote_script=lambda path: terminal_tool_guards._read_script_for_guard(env, "/", path, 1000))[0]


@pytest.mark.parametrize("step", ["_expand_candidate_path", "_resolve_script_directory"])
def test_a_path_is_not_dropped_for_want_of_stack(step, monkeypatch):
    """RecursionError is a RuntimeError, which there means "no home directory"."""
    monkeypatch.setattr(lifecycle_guard, "Path" if step == "_expand_candidate_path" else "_resolve_script_path",
                        _raiser(RecursionError))
    with pytest.raises(RecursionError):
        getattr(lifecycle_guard, step)("/r.sh")


def test_little_stack_left_is_a_refusal(tmp_path):
    """Not forced: with 15 to 24 frames left the walk hit the limit, and the text scan after it did not."""
    (tmp_path / "r.sh").write_text(RESTART)
    command = f"sh -c 'bash {tmp_path}/r.sh'"

    def at_depth(frames, check):
        return check(command) if frames <= 0 else at_depth(frames - 1, check)

    used, frame = 0, sys._getframe()
    while frame:
        used, frame = used + 1, frame.f_back
    entry_points = _shell_entry_points(tmp_path)
    for name in ("detail", "terminal", "cron prompt"):  # pre-exec has a stack of its own, and .sh writes a file first
        check = entry_points[name]
        assert check(command), name
        for left in range(12, 60):
            try:
                refused = at_depth(sys.getrecursionlimit() - used - left, check)
            except RecursionError:  # not enough to call the check at all
                assert left < 20, f"{name} raised with {left} frames left"
                continue
            assert refused, f"{name} allowed it with {left} frames left"


# --- the approval gate ------------------------------------------------------------------------------------

@errors
@pytest.mark.parametrize(("module", "scan", "command"), [
    (patterns, "_normalize_command_for_detection", "ls"), (sudo_stdin, "_normalize_command_for_detection", "ls"),
    (sudo_stdin, "_scan", "sudo ls $x"), (patterns, "_detect_hardline_command", "ls"),
    (patterns, "_iter_dangerous_descriptions", "rm -rf build/"), (patterns, "_may_expand_prompt_string", "ls"),
    (home_fold, "_fold_home_prefixes", "ls"), (gate, "_command_matches_permanent_allowlist", "ls"),
])
def test_the_gate_never_lets_the_guardian_answer_when_out_of_room(error, module, scan, command, monkeypatch, smart):
    monkeypatch.setattr(module, scan, _raiser(error))
    assert gate.check_all_command_guards(command, "local")["approved"] in (False, "person")


@errors
def test_a_dangerous_scan_that_ran_out_of_room_once_goes_to_a_person(error, monkeypatch, smart):
    """The scans after it finish: only the finding itself can keep the guardian out."""
    whole, calls = patterns._iter_dangerous_descriptions, []

    def first_call_fails(command, only=None):
        calls.append(command)
        if len(calls) == 1:
            raise error
        return whole(command, only)

    monkeypatch.setattr(patterns, "_iter_dangerous_descriptions", first_call_fails)
    assert gate.check_all_command_guards("rm -rf build/", "local")["approved"] == "person"
    assert gate.check_all_command_guards("rm -rf build/", "local")["approved"] == "guardian"


@errors
def test_a_preconfirmed_command_is_refused_when_out_of_room(error, monkeypatch):
    monkeypatch.setattr(gate, "hardline_scan_incomplete", _raiser(error))
    verdict = gate.check_preconfirmed_command_guards("ls", "local")
    assert verdict["approved"] is False and "out of memory or stack" in verdict["message"]


@errors
def test_the_quick_hardline_reread_refuses_when_out_of_room(error, monkeypatch):
    monkeypatch.setattr(patterns, "_detect_hardline_command", _raiser(parser_budget.ParserBudgetExceeded))
    monkeypatch.setattr(patterns, "_hardline_fallback", _raiser(error))
    assert patterns.detect_hardline_command("ls")[0] is True


# --- one CPU limit for one terminal call ------------------------------------------------------------------

def _spend_all():
    with parser_budget.time_limit(whole_command=True) as spent:
        while not spent():
            pass


def test_the_checks_of_one_terminal_call_share_one_limit(monkeypatch):
    monkeypatch.setattr(parser_budget, "COMMAND_CPU_SECONDS", 0.05)
    monkeypatch.setattr(terminal_tool, "_pre_exec_block", lambda *args, **kwargs: _spend_all())  # in the guard's thread
    result = json.loads(terminal_tool.terminal_tool("true"))
    assert result["status"] == "blocked", result


def test_the_next_terminal_call_starts_afresh(monkeypatch):
    monkeypatch.setattr(parser_budget, "COMMAND_CPU_SECONDS", 0.05)
    for _ in range(2):
        with scan_limits.one_terminal_call():
            with parser_budget.time_limit(whole_command=True) as spent:
                assert not spent()
            with ThreadPoolExecutor(1) as pool:
                pool.submit(contextvars.copy_context().run, _spend_all).result()
            with parser_budget.time_limit(whole_command=True) as spent:
                assert spent()
    with parser_budget.time_limit(whole_command=True) as spent:
        assert not spent()


def test_a_limit_inside_a_limit_is_counted_once():
    with scan_limits.one_terminal_call():
        with parser_budget.time_limit(whole_command=True), parser_budget.time_limit(whole_command=True):
            start = time.thread_time()
            while time.thread_time() - start < 0.05:
                pass
        assert 0.05 <= scan_limits.call_cpu.get()[0] < 0.09


# --- the search for a lifecycle command -------------------------------------------------------------------

@pytest.mark.parametrize("pad", ["kill ", "pkill a "])
def test_words_after_the_last_hermes_are_not_searched(pad, monkeypatch, tmp_path):
    """50 KB behind a harmless ``status`` took 7 to 11 CPU s, so the 10 s limit refused it."""
    cell = f"import os\nos.system('hermes gateway status {pad * (50_000 // len(pad))}')"
    monkeypatch.setattr(parser_budget, "SCAN_CPU_SECONDS", 3.0)
    assert code_execution_lifecycle.lifecycle_guard_rejection(cell) is None
    (tmp_path / "job.py").write_text(cell)
    assert not _refused_by_cron("", str(tmp_path / "job.py"))


def test_the_bounded_search_finds_what_a_whole_search_finds():
    words = ["hermes", "HERMES", "he\u017fmes", "gateway", "restart", "status", "kill", "pkill", "taskkill", "launchctl", "stop",
             "systemctl", "-p x", "hermes-gateway", "\n", ";", ".", "/"]
    rnd, found = random.Random(33), 0
    for pattern in (lifecycle_guard._GATEWAY_LIFECYCLE_PATTERN, lifecycle_guard._PROFILE_FLAG_LIFECYCLE_PATTERN):
        for _ in range(20_000):
            text = "".join(rnd.choice(words) + rnd.choice([" ", " ", ""]) for _ in range(rnd.randint(2, 9)))
            expected = [match.span() for match in pattern.finditer(text)]
            assert [match.span() for match in lifecycle_guard._lifecycle_matches(pattern, text)] == expected, text
            found += bool(expected)
    assert found > 1_000


def test_a_guards_module_from_before_an_update_finds_scan_clock():
    from cron.lifecycle_guard import scan_clock
    with scan_clock():
        pass
