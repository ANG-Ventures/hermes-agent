"""A command check that runs out of memory or stack refuses or asks a person, and one terminal call has one CPU limit
for all its checks (t_033f1de9).

Commands are only passed to the guards, never run. The errors are forced where a scan is, except in the test that
calls the guards with little stack left.
"""

import contextvars
import itertools
import json
import random
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from types import SimpleNamespace

import pytest

import hermes_constants
from agent import deadline, home_deletion_guard, runtime_self_protection
from approval import context as approval_context
from approval import gate
from approval.detection import home_fold, parser_budget, patterns, scan_limits, shell_heredoc, sudo_stdin
from cron import lifecycle_guard
from gateway import control_socket
from gateway import hosted_room_execution_policy as room_policy
from terminal_backends import local as local_backend
from tools import code_execution_lifecycle, terminal_tool, terminal_tool_guards
from hermes_cli import profiles

RESTART = "hermes gateway restart"
errors = pytest.mark.parametrize("error", [MemoryError, RecursionError])


@pytest.fixture(autouse=True)
def _setup(monkeypatch):
    from gateway import systemd_scope
    monkeypatch.setattr(systemd_scope, "_is_supervised_gateway_process", lambda: True)
    monkeypatch.setattr(sudo_stdin, "_sudo_password_configured", lambda: False)
    monkeypatch.setattr(parser_budget, "_scans", {})
    runtime_self_protection._protected_snapshot.cache_clear()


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


def _pre_exec(command, cwd, background=False):
    plan = SimpleNamespace(env_type="local", cwd=cwd, host_cwd=None, effective_timeout=60)
    try:
        terminal_tool._bounded_pre_exec_block(
            command, env=SimpleNamespace(cwd=cwd, env={}), plan=plan, workdir=None, session_key="t", cwd=cwd,
            background=background)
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

    def at_depth(frames, check, command):
        return check(command) if frames <= 0 else at_depth(frames - 1, check, command)

    used, frame = 0, sys._getframe()
    while frame:
        used, frame = used + 1, frame.f_back
    entry_points = _shell_entry_points(tmp_path)
    names = ("detail", "terminal", "cron prompt")  # pre-exec has a stack of its own, and .sh writes a file first
    for name, command in itertools.product(names, (command, _own_profile("-p "))):
        check = entry_points[name]
        assert check(command), name
        for left in range(12, 60):
            try:
                refused = at_depth(sys.getrecursionlimit() - used - left, check, command)
            except RecursionError:  # not enough to call the check at all
                assert left < 20, f"{name} raised with {left} frames left"
                continue
            assert refused, f"{name} allowed {command} with {left} frames left"


def _own_profile(flag):
    return f"hermes {flag}{profiles.current_profile_name()} gateway restart"


@errors
@pytest.mark.parametrize("flag", ["-p ", "--profile="])
def test_an_unread_profile_name_is_not_a_sibling(error, flag, monkeypatch, tmp_path):
    """The lookup answered "no profile", and naming our own gateway by its profile passed everywhere."""
    command = _own_profile(flag)
    (tmp_path / "job.py").write_text(f"import os\nos.system('{command}')")
    entry_points = _shell_entry_points(tmp_path) | {
        "cron .py": lambda c: _refused_by_cron("", str(tmp_path / "job.py")),
        "execute_code": lambda c: code_execution_lifecycle.lifecycle_guard_rejection(f"import os\nos.system('{c}')") is not None}
    refused = dict.fromkeys(entry_points, True)
    assert {name: check(command) for name, check in entry_points.items()} == refused
    monkeypatch.setattr(profiles, "get_active_profile_name", _raiser(error))
    assert {name: check(command) for name, check in entry_points.items()} == refused


# --- the other pre-exec checks ----------------------------------------------------------------------------

@errors
@pytest.mark.parametrize(("module", "step"), [
    (home_deletion_guard, "_protected_roots"), (shell_heredoc, "strip_inert_heredoc_bodies"),
    (home_deletion_guard._PyEval, "_ev"), (home_deletion_guard, "_lex"),
    (local_backend, "_make_run_env"), (local_backend, "_sanitize_subprocess_env"),
])
def test_a_delete_of_the_root_folder_is_refused_when_out_of_room(error, module, step, monkeypatch, tmp_path):
    script = tmp_path / "wipe.py"
    script.write_text("import shutil\nshutil.rmtree('/')")
    command = f"python3 {script}" if step == "_ev" else "rm -rf /"
    background = step == "_sanitize_subprocess_env"
    assert _pre_exec(command, str(tmp_path), background)
    monkeypatch.setattr(module, step, _raiser(error))
    with pytest.raises(error):  # not only refused by a check before it
        terminal_tool_guards.home_deletion_block(
            command=command, env=SimpleNamespace(env={}), env_type="local", cwd=str(tmp_path), workdir=None,
            session_key="t", background=background)
    assert _pre_exec(command, str(tmp_path), background)


@pytest.mark.parametrize("error", [MemoryError, RecursionError, ValueError])
@pytest.mark.parametrize("background", [False, True])
def test_the_home_guard_never_reads_another_profile(error, background, monkeypatch, tmp_path):
    """A failed lookup of the served profile left the launch profile's home in the env the guard reads."""
    launch, served = tmp_path / "launch", tmp_path / "served"
    for home in (launch, served):
        (home / "runtime").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(launch))
    command, lookup = 'rm -rf "$HERMES_HOME" ' + str(served), hermes_constants.get_hermes_home_override

    def fails_in_the_child_env():
        if sys._getframe(1).f_code.co_name == "_apply_profile_home":
            raise error
        return lookup()

    token = hermes_constants.set_hermes_home_override(str(served))
    try:
        assert _pre_exec(command, str(tmp_path), background)
        with monkeypatch.context() as patched:  # the env build fails, the lookup does not
            patched.setattr(local_backend, "_scrubbed_env", _raiser(ValueError))
            env = terminal_tool_guards._effective_local_run_env(SimpleNamespace(env={}), background=background)
            assert env["HERMES_HOME"] == str(served)
        monkeypatch.setattr(hermes_constants, "get_hermes_home_override", fails_in_the_child_env)
        with pytest.raises(error):
            terminal_tool_guards._effective_local_run_env(SimpleNamespace(env={}), background=background)
    finally:
        hermes_constants.reset_hermes_home_override(token)


@errors
def test_the_home_guard_does_not_guess_when_out_of_room(error, monkeypatch, tmp_path):
    snapshot = tmp_path / "snapshot"
    snapshot.write_text('declare -x D="/"\n')
    env = SimpleNamespace(env={}, _snapshot_ready=True, _snapshot_path=str(snapshot),
                          _snapshot_excluded_passthrough_names=_raiser(error))
    with pytest.raises(error):
        terminal_tool_guards._effective_local_run_env(env)
    with monkeypatch.context() as patched:
        patched.setattr(home_deletion_guard, "_lex", _raiser(error))
        with pytest.raises(error):
            home_deletion_guard.snapshot_exports(str(snapshot))
    with monkeypatch.context() as patched:
        patched.setattr(home_deletion_guard.os.path, "realpath", _raiser(error))
        with pytest.raises(error):
            home_deletion_guard._real("/")


@errors
@pytest.mark.parametrize("step", ["expandvars", "expanduser", "realpath"])
def test_a_runtime_path_read_when_out_of_room_is_not_kept(error, step, monkeypatch, tmp_path):
    """The unresolved path was cached, so the runtime behind a link stayed unprotected until the next start."""
    venv = tmp_path / "real" / "venv"
    venv.mkdir(parents=True)
    (tmp_path / "link").symlink_to(tmp_path / "real")
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "link" / "venv"))
    monkeypatch.setattr(sys, "executable", str(tmp_path / "link" / "venv" / "python"))
    delete = f"rm -rf {venv}"
    with monkeypatch.context() as patched:
        path = runtime_self_protection.os.path
        if step == "expanduser":  # the second try, after another error
            patched.setattr(path, "expandvars", _raiser(ValueError))
        whole, calls = getattr(path, step), []

        def fails(*args, **kwargs):
            if sys._getframe(1).f_code is runtime_self_protection._normalize_path.__code__:
                calls.append(args)
                if step != "expanduser" or len(calls) % 2 == 0:
                    raise error
            return whole(*args, **kwargs)

        patched.setattr(path, step, fails)
        with pytest.raises(error):
            runtime_self_protection._protected()
        assert gate.check_all_command_guards(delete, "local")["approved"] is False
    assert runtime_self_protection.command_deletes_runtime(delete)


@errors
def test_a_base_interpreter_that_could_not_be_read_is_not_a_missing_one(error, monkeypatch, tmp_path):
    monkeypatch.setattr(runtime_self_protection.Path, "read_text", _raiser(error))
    with pytest.raises(error):
        runtime_self_protection._pyvenv_home(str(tmp_path))


@pytest.mark.parametrize("start", ["dies", "refused"])
def test_a_guard_thread_that_cannot_run_is_a_refusal_at_once(start, monkeypatch, tmp_path):
    """The thread had no memory for its first call, and Thread.start() waited for it without limit."""
    answers, patched = [], threading.Event()
    caller = threading.Thread(
        target=lambda: patched.wait(10) and answers.append(_pre_exec("ls", str(tmp_path))), daemon=True)
    caller.start()  # before the patches: only threads started from here on fail
    if start == "dies":
        monkeypatch.setattr(threading.Thread, "_bootstrap", _raiser(MemoryError()))
    else:
        new_thread = "_start_joinable_thread" if hasattr(threading, "_start_joinable_thread") else "_start_new_thread"
        monkeypatch.setattr(threading, new_thread, _raiser(RuntimeError("can't start new thread")))
    patched.set()
    caller.join(10)
    assert answers == [True]


def test_a_verdict_lost_for_want_of_memory_is_not_a_pass():
    """The error itself could not be kept; ``None`` came back, which the guards read as "nothing against it"."""
    def no_room_for_the_error():
        def fail(frame, event, arg):
            if event == "line":
                raise MemoryError
            return fail
        sys._getframe(1).f_trace = fail
        sys.settrace(lambda *event: None)
        raise MemoryError

    with pytest.raises(MemoryError, match="ended without a result"):
        deadline.run_bounded_sync(no_room_for_the_error, 30, label="t")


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


def test_a_sudo_check_out_of_memory_refuses_on_its_own(monkeypatch):
    """Not left to the linear text check, which finds nothing in this command."""
    monkeypatch.setattr(sudo_stdin, "_scan", _raiser(MemoryError))
    assert sudo_stdin.check_sudo_stdin_guard("sudo ls $x")[0] is True


@pytest.fixture
def room(monkeypatch):
    """A room whose policy asks a person, on a profile that never asks."""
    monkeypatch.setattr(approval_context, "_get_approval_config", lambda: {"mode": "off"})
    token = room_policy.bind_room_execution_policy(SimpleNamespace(approval_mode="manual"))
    yield
    room_policy.reset_room_execution_policy(token)


@pytest.mark.parametrize("error", [MemoryError, RecursionError, ValueError, ImportError])
@pytest.mark.parametrize("step", ["current_room_execution_policy", "profile_routed"])
def test_a_room_policy_that_cannot_be_read_asks_a_person(error, step, monkeypatch, room):
    assert approval_context._get_approval_mode() == "manual"
    monkeypatch.setattr(room_policy, step, _raiser(error))
    assert approval_context._get_approval_mode() == "manual"


def test_without_the_room_module_the_profile_decides(monkeypatch):
    monkeypatch.setattr(approval_context, "_get_approval_config", lambda: {"mode": "off"})
    monkeypatch.delitem(sys.modules, room_policy.__name__)
    monkeypatch.setattr(sys, "path_hooks", [])
    monkeypatch.setattr(sys, "meta_path", [])
    assert approval_context._get_approval_mode() == "off"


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


class _Tried:
    """A pattern that notes where a match was tried."""

    def __init__(self, pattern):
        self.pattern, self.at = pattern, []

    def match(self, text, pos):
        self.at.append(pos)
        return self.pattern.match(text, pos)


def test_the_bounded_search_finds_what_a_whole_search_finds():
    """...and never looks behind the last ``hermes``, which is what bounds it."""
    words = ["hermes", "HERMES", "he\u017fmes", "gateway", "restart", "status", "kill", "pkill", "taskkill", "launchctl", "stop",
             "systemctl", "-p x", "hermes-gateway", "\n", ";", ".", "/"]
    rnd, found = random.Random(33), 0
    for pattern in (lifecycle_guard._GATEWAY_LIFECYCLE_PATTERN, lifecycle_guard._PROFILE_FLAG_LIFECYCLE_PATTERN):
        for _ in range(20_000):
            text = "".join(rnd.choice(words) + rnd.choice([" ", " ", ""]) for _ in range(rnd.randint(2, 9)))
            expected = [match.span() for match in pattern.finditer(text)]
            tried = _Tried(pattern)
            assert [match.span() for match in lifecycle_guard._lifecycle_matches(tried, text)] == expected, text
            last = max((name.end() for name in re.finditer("hermes", text, re.IGNORECASE)), default=0)
            assert all(at < last for at in tried.at), text
            found += bool(expected)
    assert found > 1_000


def test_a_guards_module_from_before_an_update_finds_scan_clock():
    from cron.lifecycle_guard import scan_clock
    with scan_clock():
        pass


# --- the command itself -----------------------------------------------------------------------------------

@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
@pytest.mark.parametrize("lost", ["the signal", "the outcome", "the start"])
def test_a_command_that_ran_is_not_run_again(lost, monkeypatch, tmp_path):
    """The retry after an error ran it a second time."""
    receipt, hits = tmp_path / "receipt", []
    if lost == "the signal":
        whole = threading.Event.set

        def set_(self):
            if not hits and receipt.exists() and sys._getframe(1).f_code.co_name == "_worker":
                hits.append(1)
                raise MemoryError
            whole(self)

        monkeypatch.setattr(threading.Event, "set", set_)
    elif lost == "the start":
        started = deadline._StartSignal.wait

        def wait(self, timeout=None):
            out = started(self, timeout)
            if not hits and sys._getframe(2).f_locals["self"].name.startswith("deadline-terminal.wait"):
                assert deadline.poll_until(lambda: receipt.exists() and receipt.read_text() == "line\n", 30, 0.01)
                hits.append(1)
                raise RecursionError("maximum recursion depth exceeded")
            return out

        monkeypatch.setattr(deadline._StartSignal, "wait", wait)
        monkeypatch.setattr(terminal_tool.time, "sleep", lambda s: None)
    else:
        def run(context, fn):
            value = context.run(fn)
            if not hits and receipt.exists():
                hits.append(1)
                raise MemoryError
            return value

        monkeypatch.setattr(deadline, "contextvars", SimpleNamespace(
            copy_context=lambda: SimpleNamespace(run=partial(run, contextvars.copy_context()))))
    result = json.loads(terminal_tool.terminal_tool(command=f"echo line >> {receipt}; echo ran", force=True))
    assert hits
    assert receipt.read_text() == "line\n"
    if lost == "the signal":
        assert (result["output"].strip(), result["exit_code"]) == ("ran", 0)
    else:
        assert result["exit_code"] == -1 and "may have run" in result["error"]


def test_a_command_whose_thread_was_refused_is_tried_again(monkeypatch, tmp_path):
    """It did not run, so the retry for a passing shortage stays."""
    receipt, refused = tmp_path / "receipt", []
    whole = deadline.run_bounded_sync

    def refuse_once(fn, timeout, *, label, **kwargs):
        if label.startswith("terminal.wait") and not refused:
            refused.append(1)
            raise deadline.WorkerNotStarted(label)
        return whole(fn, timeout, label=label, **kwargs)

    env = terminal_tool.terminal_tool(command="true", force=True)  # the shell exists before the refusal
    assert json.loads(env)["exit_code"] == 0
    monkeypatch.setattr(deadline, "run_bounded_sync", refuse_once)
    monkeypatch.setattr(terminal_tool.time, "sleep", lambda s: None)
    result = json.loads(terminal_tool.terminal_tool(command=f"echo line >> {receipt}", force=True))
    assert refused and result["exit_code"] == 0
    assert receipt.read_text() == "line\n"


def test_a_control_query_without_memory_is_no_answer(monkeypatch, tmp_path):
    """"Never raises": a refused worker thread was a caught ``RuntimeError``, and is now a ``MemoryError``."""
    monkeypatch.setattr(control_socket, "_IS_WINDOWS", True)
    monkeypatch.setattr(control_socket, "_query_windows_pipe_with_status", _raiser(MemoryError))
    assert control_socket.query_gateway_control_checked(tmp_path, "identify") == (None, True)
