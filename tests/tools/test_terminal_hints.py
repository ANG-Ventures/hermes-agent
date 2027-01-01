"""Tests for tools/terminal_hints.py — output-pattern failure hints."""

import json
import shlex
import subprocess
from unittest.mock import patch as mock_patch

import pytest

from terminal_backends.environment_session_env import _wrap_command_script
from tools import terminal_hints
from tools.terminal_hints import annotate_failure, annotate_masked_success, process_limit_note


class TestAnnotateFailureBasics:
    def test_success_never_annotated(self):
        assert annotate_failure("python x.py", 0, "python: command not found") is None

    def test_empty_output_falls_to_exit_code_tier(self):
        assert "126" in annotate_failure("./run.sh", 126, "")
        assert "timeout" in annotate_failure("sleep 999", 124, "")

    def test_timeout_hint_quotes_the_enforced_cap(self, monkeypatch):
        import tools.terminal_tool as tt

        monkeypatch.setattr(tt, "_effective_foreground_max_timeout", lambda: (123, False))
        assert "(foreground max 123s)" in annotate_failure("sleep 999", 124, "")

    def test_unknown_failure_returns_none(self):
        assert annotate_failure("./x", 1, "some unrecognized error") is None

    def test_only_first_matching_hint(self):
        out = 'CONFLICT (content): Merge conflict in a.py\npython: command not found'
        hint = annotate_failure("git merge x && python t.py", 1, out)
        assert "conflict" in hint.lower()
        assert "python3" not in hint


class TestGhUnknownJsonField:
    def test_field_name_extracted(self):
        out = 'Unknown JSON field: "authorAssociation"\nAvailable fields:\n  additions\n  author'
        hint = annotate_failure("gh pr view 1 --json authorAssociation", 1, out)
        assert "authorAssociation" in hint


class TestCommandNotFound:
    def test_bare_python_gets_python3_hint(self):
        out = "/usr/bin/bash: line 1: python: command not found"
        hint = annotate_failure("python x.py", 127, out)
        assert "python3" in hint

    def test_bare_pip_gets_pip3_hint(self):
        out = "bash: pip: command not found"
        hint = annotate_failure("pip install x", 127, out)
        assert "pip3" in hint or "-m pip" in hint

    def test_generic_command(self):
        out = "bash: line 3: shellcheck: command not found"
        hint = annotate_failure("shellcheck s.sh", 127, out)
        assert "shellcheck" in hint


class TestModuleNotFound:
    def test_module_named(self):
        out = ("Traceback (most recent call last):\n  File \"x.py\", line 1\n"
               "ModuleNotFoundError: No module named 'requests'")
        hint = annotate_failure("python3 x.py", 1, out)
        assert "requests" in hint

    def test_dotted_module(self):
        out = "ImportError: No module named 'hermes_cli.main'"
        hint = annotate_failure("python3 -m hermes_cli.main", 1, out)
        assert "hermes_cli" in hint


class TestGitShapes:

    def test_branch_already_exists(self):
        out = "fatal: a branch named 'fix/x' already exists"
        hint = annotate_failure("git checkout -b fix/x", 128, out)
        assert "fix/x" in hint

    def test_rate_limit(self):
        out = "GraphQL: API rate limit already exceeded for user ID 1."
        hint = annotate_failure("gh pr list", 1, out)
        assert "rate limit" in hint.lower()


class TestPermissionDenied:
    def test_permission_denied(self):
        hint = annotate_failure("touch /etc/x", 1, "touch: cannot touch '/etc/x': Permission denied")
        assert "Permission denied" in hint


class TestBoundedScan:
    def test_pattern_beyond_scan_window_ignored(self):
        out = "x" * 5000 + "\npython: command not found"
        assert annotate_failure("noop", 1, out) is None

    def test_hint_functions_cannot_crash_annotate(self):
        # A hint raising must not propagate.
        with mock_patch("tools.terminal_hints._OUTPUT_HINTS", [lambda c, o: 1 / 0]):
            assert annotate_failure("x", 1, "boom") is None


class TestWrapperCdFailure:
    """A 126 from the session wrapper's own ``cd`` is a missing working directory, not chmod."""

    @pytest.mark.platforms("posix")
    def test_missing_working_directory_is_named_not_chmod(self, tmp_path):
        gone = tmp_path / "gone dir"  # never created: a deleted session cwd looks the same
        # The real per-command wrapper every backend runs, pointed at the missing directory.
        script = _wrap_command_script(
            "pwd", quoted_cwd=shlex.quote(str(gone)), quoted_snap=shlex.quote(str(tmp_path / "no-snap")),
            snap_tmp_template=shlex.quote(str(tmp_path / "snap.XXXXXX")), passthrough_names=(),
            snapshot_ready=False, cwd_marker="__HERMES_CWD_test__")
        proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)
        assert proc.returncode == 126
        hint = annotate_failure("pwd", 126, proc.stdout + proc.stderr) or ""
        assert str(gone) in hint and "workdir" in hint and "chmod" not in hint
        # bash localizes "line N: " and Git Bash prefixes a drive-letter path.
        de = annotate_failure("pwd", 126, "bash: Zeile 4: cd: /srv/app: No such file or directory") or ""
        assert "/srv/app" in de and "chmod" not in de

    @pytest.mark.parametrize("out", [
        "",
        "bash: line 1: cd: OLDPWD not set",
        "bash: cd: build: No such file or directory\nbash: ./run.sh: Permission denied",
    ])
    def test_other_126s_keep_the_not_executable_hints(self, out):
        hint = annotate_failure("./run.sh", 126, out) or ""
        assert "chmod" in hint or "Permission denied" in hint



class TestMaskedSuccess:
    """annotate_masked_success: exit-0 pipelines that hide real failures."""

    def _fail_out(self):
        return (
            "error[E0308]: mismatched types\n"
            "error: could not compile `llama_manager` due to 11 previous errors\n"
        )

    def test_cargo_pipe_tail_flagged(self):
        hint = annotate_masked_success(
            "cargo build --release 2>&1 | tail -20", self._fail_out()
        )
        assert hint is not None


    def test_or_echo_fallback_flagged(self):
        hint = annotate_masked_success(
            'cargo build || echo "BUILD FAILED"',
            "error: could not compile `x`\nBUILD FAILED\n",
        )
        assert hint and "||" in hint

    def test_or_true_flagged(self):
        hint = annotate_masked_success(
            "pytest tests/ || true",
            "FAILED tests/test_x.py::test_y - AssertionError\n= 3 failed in 1.2s\n",
        )
        assert hint is not None

    @pytest.mark.parametrize("failure", ["1 failed", "0 failed, 1 error", "0 failed, 1 file CRASHED"])
    def test_runner_summary_survives_later_success(self, failure):
        line = f"=== Summary: 2 files, 3 tests passed, {failure}; FAILED: 1 of 2 files (100% complete) in 0.5s (2 workers) ==="
        cmd = "scripts/run_tests.sh tests/test_a.py; echo done"
        hint = annotate_masked_success(cmd, "progress\n" * 600 + line + "\ndone")
        assert hint and "reported" in hint and "exit_code" in hint
        for quoted in ('bash "scripts/run_tests.sh" tests/a.py; echo done', "scripts/run_tests.sh; echo done"):
            assert annotate_masked_success(quoted, line) == hint
        assert not annotate_masked_success("cat test.log; echo done", line)
        assert not annotate_masked_success(cmd, "=== Summary: 2 files, 3 tests passed, 0 failed (100% complete) in 0.5s (2 workers) ===")

    def test_bare_command_not_flagged(self):
        # No pipe, no ||: exit 0 with error-looking output is not our call.
        assert annotate_masked_success("cargo build", self._fail_out()) is None

    def test_clean_output_pipe_not_flagged(self):
        assert (
            annotate_masked_success(
                "cargo build 2>&1 | tail -20",
                "   Compiling llama_manager v0.1.0\n    Finished release\n",
            )
            is None
        )

    def test_grep_pipeline_excluded(self):
        # Search output legitimately CONTAINS failure text; grep|head exit 0
        # is a real success (matches found).
        assert (
            annotate_masked_success(
                "grep -rn 'error\\[E' build.log | head -20",
                "build.log:12:error[E0308]: mismatched types\n",
            )
            is None
        )

    def test_rg_pipeline_excluded(self):
        assert (
            annotate_masked_success(
                "rg 'could not compile' logs/ | tail -5",
                "logs/b.txt:error: could not compile `x`\n",
            )
            is None
        )

    def test_pipe_into_grep_not_flagged(self):
        # grep as CONSUMER filters and its exit status is meaningful
        # (0 = matched) — not a passthrough truncation consumer.
        assert (
            annotate_masked_success(
                "cargo build 2>&1 | grep -c error",
                "error[E0308]: mismatched types\n",
            )
            is None
        )

    def test_or_operator_alone_not_confused_with_pipe(self):
        # `a || b` must not match the single-pipe regex.
        assert (
            annotate_masked_success(
                "test -f x || stat y",
                "error[E0308]\n",  # would need a masking shape too
            )
            is None
        )

    def test_generic_error_word_not_enough(self):
        # Weak signal ("error" substring) must not fire the note.
        assert (
            annotate_masked_success(
                "make install 2>&1 | tail -30",
                "checking error handling support... yes\nInstall complete.\n",
            )
            is None
        )

    def test_pytest_summary_via_tee(self):
        hint = annotate_masked_success(
            "pytest tests/ | tee /tmp/out.log",
            "FAILED tests/a.py::test_b\n=========== 2 failed, 10 passed ===========\n",
        )
        assert hint is not None

    def test_empty_inputs(self):
        assert annotate_masked_success("", "") is None
        assert annotate_masked_success("cargo build | tail", "") is None
        assert annotate_masked_success("", "error[E0308]") is None

    def test_echo_printf_heads_excluded(self):
        assert (
            annotate_masked_success(
                "printf 'a.rs:1:error[E0308]: x\\n' | cat | tail -3",
                "a.rs:1:error[E0308]: x\n",
            )
            is None
        )
        assert (
            annotate_masked_success(
                'echo "error: could not compile x" | tee log.txt',
                "error: could not compile x\n",
            )
            is None
        )


class TestProcessLimit:
    """A fork refused by the session's own process limit is named as that, with the numbers and the way to raise it."""

    REFUSED = "bash: fork: retry: Resource temporarily unavailable"

    def _session(self, tmp_path, monkeypatch, refused=3, limit="8192"):
        own = open("/proc/self/cgroup", encoding="utf-8").read().strip().removeprefix("0::").strip("/")
        scope = tmp_path / own
        scope.mkdir(parents=True, exist_ok=True)
        for name, value in (("pids.max", limit), ("pids.events", f"max {refused}"), ("pids.peak", "8192")):
            (scope / name).write_text(value + "\n")
        monkeypatch.setattr(terminal_hints, "_CGROUPS", tmp_path)
        monkeypatch.setenv("HERMES_REAL_HOME", str(tmp_path))

    @pytest.mark.platforms("linux")
    def test_names_the_limit_the_count_and_the_raise_command(self, tmp_path, monkeypatch):
        self._session(tmp_path, monkeypatch)
        tool = tmp_path / ".hermes-worker/repo/scripts/worker-process-limit.py"
        assert "raise" not in process_limit_note(self.REFUSED)      # no such tool on this machine
        tool.parent.mkdir(parents=True)
        tool.touch()
        note = process_limit_note("x" * 9000 + self.REFUSED)        # a storm's own output comes first
        assert "8192 processes" in note and "highest count 8192" in note and f"{tool} raise 16384" in note

    @pytest.mark.platforms("linux")
    @pytest.mark.parametrize("session, output", [
        ({"refused": 0}, REFUSED), ({"limit": "max"}, REFUSED),
        ({"limit": "634292"}, REFUSED),          # a login slice that only counts another session's refusals
        ({}, "error: something else")])
    def test_says_nothing_when_the_limit_was_not_the_cause(self, tmp_path, monkeypatch, session, output):
        self._session(tmp_path, monkeypatch, **session)
        assert process_limit_note(output) is None

    @pytest.mark.platforms("linux")
    def test_a_command_on_another_machine_is_not_told_this_machines_limit(self, tmp_path, monkeypatch):
        from tools.terminal_tool_result import _failure_hint

        self._session(tmp_path, monkeypatch)
        assert "process limit" in _failure_hint("make", 254, self.REFUSED, None, "local")
        for env_type in ("ssh", "docker"):
            assert "process limit" not in (_failure_hint("make", 254, self.REFUSED, None, env_type) or "")

    @pytest.mark.platforms("linux")
    @pytest.mark.parametrize("action, key", [("poll", "output_preview"), ("log", "output"), ("wait", "output")])
    def test_a_background_process_gets_the_note_only_in_this_sessions_group(self, tmp_path, monkeypatch, action, key):
        from tools import process_manage_tool as pm
        from terminal_backends.process_registry import ProcessSession

        self._session(tmp_path, monkeypatch)
        session = ProcessSession(id="proc_0123456789ab", command="make", task_id="t", exited=True, exit_code=254,
                                 output_buffer=self.REFUSED)
        monkeypatch.setitem(pm.process_registry._finished, session.id, session)

        def hint():
            result = json.loads(pm._handle_process({"action": action, "session_id": session.id}, task_id="t"))
            assert self.REFUSED in result[key]
            return result.get("hint") or ""

        assert "process limit: 8192" in hint()
        session.systemd_unit = "hermes-bg-1.scope"      # its own group, so its own limit
        assert not hint()
        session.systemd_unit, session.pid_scope = "", "sandbox"
        assert not hint()

    @pytest.mark.platforms("linux")
    def test_execute_code_gets_the_note(self, tmp_path, monkeypatch):
        from tools.code_execution_tool import execute_code

        self._session(tmp_path, monkeypatch)
        for code in ("raise BlockingIOError(11, 'Resource temporarily unavailable')", f"print({self.REFUSED!r})"):
            assert "process limit: 8192" in json.loads(execute_code(code, task_id="limit-note", enabled_tools=[]))["hint"]
        assert "hint" not in json.loads(execute_code("print('fine')", task_id="limit-note", enabled_tools=[]))
