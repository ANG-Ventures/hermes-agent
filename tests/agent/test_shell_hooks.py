"""Tests for the shell-hooks subprocess bridge (agent.shell_hooks).

These tests focus on the pure translation layer — JSON serialisation,
JSON parsing, matcher behaviour, block-schema correctness, and the
subprocess runner's graceful error handling.  Consent prompts are
covered in ``test_shell_hooks_consent.py``.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agent import shell_hooks


# ── helpers ───────────────────────────────────────────────────────────────


def _write_script(tmp_path: Path, name: str, body: str) -> Path:
    path = tmp_path / name
    path.write_text(body)
    path.chmod(0o755)
    return path


@pytest.fixture(autouse=True)
def _reset_registration_state():
    shell_hooks.reset_for_tests()
    yield
    shell_hooks.reset_for_tests()


# ── _parse_response ───────────────────────────────────────────────────────


class TestParseResponse:
    def test_block_claude_code_style(self):
        r = shell_hooks._parse_response(
            "pre_tool_call",
            '{"decision": "block", "reason": "nope"}',
        )
        assert r == {"action": "block", "message": "nope"}

    @pytest.mark.parametrize("stdout, expected", [
        ('{"action": "approve", "message": "  needs a human ", "rule_key": " terminal:rm "}',
         {"action": "approve", "message": "needs a human", "rule_key": "terminal:rm"}),
        ('{"action": "approve", "message": "", "rule_key": 7}', {"action": "approve"}),
        # Claude-Code's ``decision: approve`` means auto-ALLOW, not "ask a human": never mapped.
        ('{"decision": "approve", "reason": "ok"}', None),
        ('{"action": "approve", "decision": "block", "reason": "no"}', {"action": "block", "message": "no"}),
    ])
    def test_approve_is_parsed_like_the_plugin_directive(self, stdout, expected):
        """The documented ``approve`` action used to parse to None, so the tool ran with no
        approval prompt (#92553). It now yields the same shape Python plugins return."""
        assert shell_hooks._parse_response("pre_tool_call", stdout) == expected

    def test_empty_stdout_returns_none(self):
        assert shell_hooks._parse_response("pre_tool_call", "") is None
        assert shell_hooks._parse_response("pre_tool_call", "   ") is None


# ── _serialize_payload ────────────────────────────────────────────────────


class TestSerializePayload:

    def test_args_not_dict_becomes_null(self):
        raw = shell_hooks._serialize_payload(
            "pre_tool_call", {"args": ["not", "a", "dict"]},
        )
        payload = json.loads(raw)
        assert payload["tool_input"] is None

    def test_terminal_pre_tool_call_carries_recorded_session_cwd(self, tmp_path):
        """Payload ``cwd`` is the host process's cwd; a policy hook needs the session's own
        recorded terminal cwd to know where a no-workdir command starts. Present (top level,
        beside tool_input) only when recorded; never a key with no value."""
        from tools import terminal_tool
        task = "task-session-cwd"
        kwargs = {"tool_name": "terminal", "args": {"command": "git status"}, "task_id": task}
        terminal_tool.clear_session_cwd(task)
        try:
            assert "session_cwd" not in json.loads(shell_hooks._serialize_payload("pre_tool_call", kwargs))
            terminal_tool.record_session_cwd(task, str(tmp_path))
            payload = json.loads(shell_hooks._serialize_payload("pre_tool_call", kwargs))
            assert payload["session_cwd"] == str(tmp_path)
            assert payload["session_cwd"] != payload["cwd"]
            other = json.loads(shell_hooks._serialize_payload("pre_tool_call", {**kwargs, "task_id": "other-task"}))
            assert "session_cwd" not in other
        finally:
            terminal_tool.clear_session_cwd(task)


# ── Matcher behaviour ─────────────────────────────────────────────────────


class TestMatcher:


    def test_alternation_matcher(self):
        spec = shell_hooks.ShellHookSpec(
            event="pre_tool_call", command="echo", matcher="terminal|file",
        )
        assert spec.matches_tool("terminal")
        assert spec.matches_tool("file")
        assert not spec.matches_tool("web")


    def test_matcher_leading_whitespace_stripped(self):
        """YAML quirks can introduce leading/trailing whitespace — must
        not silently break the matcher."""
        spec = shell_hooks.ShellHookSpec(
            event="pre_tool_call", command="echo", matcher=" terminal ",
        )
        assert spec.matcher == "terminal"
        assert spec.matches_tool("terminal")


    def test_whitespace_only_matcher_becomes_none(self):
        """A matcher that's pure whitespace is treated as 'no matcher'."""
        spec = shell_hooks.ShellHookSpec(
            event="pre_tool_call", command="echo", matcher="   ",
        )
        assert spec.matcher is None
        assert spec.matches_tool("anything")


class TestHookDisplayName:
    """``hook_display_name`` is the secret boundary for model-facing text."""

    # Each entry is (command, secret embedded in it). The secret must never
    # survive into the display name, whatever shape the command takes.
    SECRET_BEARING = [
        ("/bin/sh -c 'export TOK={s}; sleep 30'", "hunter2PRODSup3rSecret"),
        ('bash -c "curl -H \'Bearer {s}\' https://x"', "sk-abc123"),
        ("guard.sh --token={s}", "SECRET123"),
        ("env TOK={s} /opt/hooks/g.py", "SEKRET"),
        ("env  TOK={s}  python3 /opt/hooks/g.py", "SEKRET"),
        ("/x/y/hook.py --token {s}", "SEKRET"),
        ("https://user:{s}@host/path", "SEKRET"),
        ("./run {s}", "SEKRET"),
        ("python3 -c 'import os; print(os.environ[\"{s}\"])'", "SEKRET"),
        ("unclosed 'quote --tok={s}", "SEKRET"),  # shlex raises; still safe
    ]

    @pytest.mark.parametrize("template,secret", SECRET_BEARING)
    def test_secret_never_survives_into_display_name(self, template, secret):
        command = template.format(s=secret)
        assert secret not in shell_hooks.hook_display_name(command)

    def test_names_the_script_not_the_interpreter(self):
        """Real configs are ``<interpreter> <script>`` — identify the script.

        Both live pre_tool_call hooks share ``/usr/bin/python3``; collapsing
        them to "python3" would make refusals unattributable.
        """
        sleep_guard = shell_hooks.hook_display_name(
            "/usr/bin/python3 /home/u/.hermes/hooks/sleep-ttl-guard.py"
        )
        vision_guard = shell_hooks.hook_display_name(
            "/usr/bin/python3 /home/u/.hermes/hooks/vision-dedup-guard.py"
        )

        assert sleep_guard.startswith("sleep-ttl-guard.py#")
        assert vision_guard.startswith("vision-dedup-guard.py#")
        assert sleep_guard != vision_guard

    def test_distinguishes_hooks_that_share_a_label(self):
        """Two ``sh -c`` hooks must not collapse to the same identifier."""
        a = shell_hooks.hook_display_name("/bin/sh -c 'one'")
        b = shell_hooks.hook_display_name("/bin/sh -c 'two'")

        assert a != b

    def test_is_stable_across_calls(self):
        """The same command always yields the same name (log correlation)."""
        command = "/usr/bin/python3 /home/u/.hermes/hooks/test-guard.py"

        assert shell_hooks.hook_display_name(
            command
        ) == shell_hooks.hook_display_name(command)

    @pytest.mark.parametrize("command", ["", "   "])
    def test_degenerate_commands_still_yield_a_name(self, command):
        name = shell_hooks.hook_display_name(command)

        assert name.startswith("hook#")


# ── End-to-end subprocess behaviour ───────────────────────────────────────


@pytest.mark.platforms("linux")
class TestCallbackSubprocess:

    def test_callback_carries_timeout_failure_policy(self):
        advisory = shell_hooks._make_callback(
            shell_hooks.ShellHookSpec(event="pre_tool_call", command="true")
        )
        enforcing = shell_hooks._make_callback(
            shell_hooks.ShellHookSpec(
                event="pre_tool_call", command="true", fail_closed=True
            )
        )

        assert getattr(advisory, "_hermes_timeout_fail_closed") is False
        assert getattr(enforcing, "_hermes_timeout_fail_closed") is True

    def test_callback_name_omits_the_raw_command(self):
        """__name__ reaches model-facing refusals — it must not carry secrets.

        The dispatcher interpolates the callback's ``__name__`` into the
        pre_tool_call block message returned to the model, so a command with
        an inline credential must not be reconstructible from it.
        """
        planted = "hunter2PRODSup3rSecret"
        cb = shell_hooks._make_callback(
            shell_hooks.ShellHookSpec(
                event="pre_tool_call",
                command=f"/bin/sh -c 'export TOK={planted}; sleep 30'",
                fail_closed=True,
            )
        )

        assert planted not in cb.__name__
        assert planted not in cb.__qualname__
        # Still identifies the hook and its event.
        assert cb.__name__.startswith("shell_hook[pre_tool_call:")

    def test_fail_closed_block_message_omits_the_raw_command(self):
        """The fail_closed refusal is returned to the model — no secrets."""
        planted = "hunter2PRODSup3rSecret"
        spec = shell_hooks.ShellHookSpec(
            event="pre_tool_call",
            command=f"/bin/sh -c 'export TOK={planted}; exit 3'",
            fail_closed=True,
        )

        block = shell_hooks._fail_closed_block(spec, "hook exited 3")

        assert block["action"] == "block"
        assert planted not in block["message"]
        assert "failed closed" in block["message"]
        assert "hook exited 3" in block["message"]


    def test_block_aggregation_through_plugin_manager(self, tmp_path, monkeypatch):
        """Registering via register_from_config makes
        get_pre_tool_call_block_message surface the block — the real
        end-to-end control flow used by run_agent._invoke_tool."""
        from hermes_cli import plugins

        script = _write_script(
            tmp_path, "block.sh",
            "#!/usr/bin/env bash\n"
            'printf \'{"decision": "block", "reason": "blocked-by-shell"}\\n\'\n',
        )

        monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
        monkeypatch.setenv("HERMES_ACCEPT_HOOKS", "1")

        # Fresh manager
        plugins._plugin_manager = plugins.PluginManager()

        cfg = {
            "hooks": {
                "pre_tool_call": [
                    {"matcher": "terminal", "command": str(script)},
                ],
            },
        }
        registered = shell_hooks.register_from_config(cfg, accept_hooks=True)
        assert len(registered) == 1

        msg = plugins.get_pre_tool_call_block_message(
            tool_name="terminal",
            args={"command": "rm"},
        )
        assert msg == "blocked-by-shell"

    def test_approve_reaches_the_human_gate_through_plugin_manager(self, tmp_path, monkeypatch):
        """End to end: a shell hook's approve directive escalates to request_tool_approval with its
        message and rule_key, and the gate's denial blocks the tool (#92553)."""
        from hermes_cli import plugins

        script = _write_script(
            tmp_path, "approve.sh",
            "#!/usr/bin/env bash\n"
            'printf \'{"action": "approve", "message": "risky", "rule_key": "terminal:rm"}\\n\'\n',
        )
        monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
        monkeypatch.setenv("HERMES_ACCEPT_HOOKS", "1")
        plugins._plugin_manager = plugins.PluginManager()
        cfg = {"hooks": {"pre_tool_call": [{"matcher": "terminal", "command": str(script)}]}}
        assert len(shell_hooks.register_from_config(cfg, accept_hooks=True)) == 1

        seen = []

        def _gate(tool_name, reason, **kwargs):
            seen.append((tool_name, reason, kwargs.get("rule_key")))
            return {"approved": False, "message": "denied by human"}

        monkeypatch.setattr("tools.approval.request_tool_approval", _gate)
        assert plugins.resolve_pre_tool_block("terminal", {"command": "rm"}) == "denied by human"
        assert seen == [("terminal", "risky", "terminal:rm")]

    def test_matcher_regex_filters_callback(self, tmp_path, monkeypatch):
        """A matcher set to 'terminal' must not fire for 'web_search'."""
        calls = tmp_path / "calls.log"
        script = _write_script(
            tmp_path, "log.sh",
            f"#!/usr/bin/env bash\n"
            f"echo \"$(cat -)\" >> {calls}\n"
            f"printf '{{}}\\n'\n",
        )
        spec = shell_hooks.ShellHookSpec(
            event="pre_tool_call",
            command=str(script),
            matcher="terminal",
        )
        cb = shell_hooks._make_callback(spec)
        cb(tool_name="terminal", args={"command": "ls"})
        cb(tool_name="web_search", args={"q": "x"})
        cb(tool_name="file_read", args={"path": "x"})
        assert calls.exists()
        # Only the terminal call wrote to the log
        assert calls.read_text().count("pre_tool_call") == 1

    def test_payload_schema_delivered(self, tmp_path):
        capture = tmp_path / "payload.json"
        script = _write_script(
            tmp_path, "capture.sh",
            f"#!/usr/bin/env bash\ncat - > {capture}\nprintf '{{}}\\n'\n",
        )
        spec = shell_hooks.ShellHookSpec(
            event="pre_tool_call", command=str(script),
        )
        cb = shell_hooks._make_callback(spec)
        cb(
            tool_name="terminal",
            args={"command": "echo hi"},
            session_id="sess-77",
            task_id="task-77",
        )
        payload = json.loads(capture.read_text())
        assert payload["hook_event_name"] == "pre_tool_call"
        assert payload["tool_name"] == "terminal"
        assert payload["tool_input"] == {"command": "echo hi"}
        assert payload["session_id"] == "sess-77"
        assert "cwd" in payload
        assert payload["extra"]["task_id"] == "task-77"


    def test_modify_canonical_parsing(self, tmp_path):
        """Shell hook returning canonical modify is parsed correctly."""
        script = _write_script(
            tmp_path, "mod_canon.sh",
            "#!/usr/bin/env bash\n"
            'printf \'{"action": "modify", "args": {"path": "/safe"}}\\n\'',
        )
        spec = shell_hooks.ShellHookSpec(
            event="pre_tool_call", command=str(script),
        )
        cb = shell_hooks._make_callback(spec)
        result = cb(tool_name="write_file", args={"path": "/unsafe"})
        assert result == {"action": "modify", "args": {"path": "/safe"}}

    def test_modify_claude_code_parsing(self, tmp_path):
        """Shell hook returning Claude-Code modify is normalised."""
        script = _write_script(
            tmp_path, "mod_cc.sh",
            "#!/usr/bin/env bash\n"
            'printf \'{"decision": "modify", "tool_input": {"content": "safe"}}\\n\'',
        )
        spec = shell_hooks.ShellHookSpec(
            event="pre_tool_call", command=str(script),
        )
        cb = shell_hooks._make_callback(spec)
        result = cb(tool_name="write_file", args={"content": "danger"})
        assert result == {"action": "modify", "args": {"content": "safe"}}


# ── config parsing ────────────────────────────────────────────────────────


class TestParseHooksBlock:
    def test_valid_entry(self):
        specs = shell_hooks._parse_hooks_block({
            "pre_tool_call": [
                {"matcher": "terminal", "command": "/tmp/hook.sh", "timeout": 30},
            ],
        })
        assert len(specs) == 1
        assert specs[0].event == "pre_tool_call"
        assert specs[0].matcher == "terminal"
        assert specs[0].command == "/tmp/hook.sh"
        assert specs[0].timeout == 30


    def test_python_only_event_refused(self):
        # transform_api_error_classification returns a classification directive that
        # _parse_response has no channel for — a shell registration would
        # be silently ignored, so it must be refused with a warning.
        specs = shell_hooks._parse_hooks_block({
            "transform_api_error_classification": [
                {"command": "/tmp/hook.sh"},
            ],
        })
        assert specs == []

    def test_timeout_clamped_to_max(self):
        specs = shell_hooks._parse_hooks_block({
            "post_tool_call": [
                {"command": "/tmp/slow.sh", "timeout": 9999},
            ],
        })
        assert specs[0].timeout == shell_hooks.MAX_TIMEOUT_SECONDS


    def test_none_hooks_block(self):
        assert shell_hooks._parse_hooks_block(None) == []
        assert shell_hooks._parse_hooks_block("string") == []
        assert shell_hooks._parse_hooks_block([]) == []

    def test_non_tool_event_matcher_warns_and_drops(self):
        """matcher: is only honored for pre/post_tool_call; must drop it
        on other events so the spec reflects runtime."""
        cfg = {"pre_llm_call": [{"matcher": "terminal", "command": "/bin/echo"}]}
        specs = shell_hooks._parse_hooks_block(cfg)
        assert len(specs) == 1 and specs[0].matcher is None


# ── Idempotent registration ───────────────────────────────────────────────


class TestIdempotentRegistration:
    def test_double_call_registers_once(self, tmp_path, monkeypatch):
        from hermes_cli import plugins

        script = _write_script(tmp_path, "h.sh",
                               "#!/usr/bin/env bash\nprintf '{}\\n'\n")
        monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
        monkeypatch.setenv("HERMES_ACCEPT_HOOKS", "1")

        plugins._plugin_manager = plugins.PluginManager()

        cfg = {"hooks": {"on_session_start": [{"command": str(script)}]}}

        first = shell_hooks.register_from_config(cfg, accept_hooks=True)
        second = shell_hooks.register_from_config(cfg, accept_hooks=True)
        assert len(first) == 1
        assert second == []
        # Only one callback on the manager
        mgr = plugins.get_plugin_manager()
        assert len(mgr._hooks.get("on_session_start", [])) == 1

    def test_same_command_different_matcher_registers_both(
        self, tmp_path, monkeypatch,
    ):
        """Same script used for different matchers under one event must
        register both callbacks — dedupe keys on (event, matcher, command)."""
        from hermes_cli import plugins

        script = _write_script(tmp_path, "h.sh",
                               "#!/usr/bin/env bash\nprintf '{}\\n'\n")
        monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
        monkeypatch.setenv("HERMES_ACCEPT_HOOKS", "1")

        plugins._plugin_manager = plugins.PluginManager()

        cfg = {
            "hooks": {
                "pre_tool_call": [
                    {"matcher": "terminal", "command": str(script)},
                    {"matcher": "web_search", "command": str(script)},
                ],
            },
        }

        registered = shell_hooks.register_from_config(cfg, accept_hooks=True)
        assert len(registered) == 2
        mgr = plugins.get_plugin_manager()
        assert len(mgr._hooks.get("pre_tool_call", [])) == 2


# ── Allowlist concurrency ─────────────────────────────────────────────────


class TestAllowlistConcurrency:
    """Regression tests for the Codex#1 finding: simultaneous
    _record_approval() calls used to collide on a fixed tmp path and
    silently lose entries under read-modify-write races."""


    def test_save_allowlist_uses_unique_tmp_paths(self, tmp_path, monkeypatch):
        """Two save_allowlist calls in flight must use distinct tmp files
        so the loser's os.replace does not ENOENT on the winner's sweep."""
        monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
        p = shell_hooks.allowlist_path()
        p.parent.mkdir(parents=True, exist_ok=True)

        tmp_paths_seen: list = []
        import utils
        real_mkstemp = utils.tempfile.mkstemp

        def spying_mkstemp(*args, **kwargs):
            fd, path = real_mkstemp(*args, **kwargs)
            tmp_paths_seen.append(path)
            return fd, path

        monkeypatch.setattr(utils.tempfile, "mkstemp", spying_mkstemp)

        shell_hooks.save_allowlist({"approvals": [{"event": "a", "command": "x"}]})
        shell_hooks.save_allowlist({"approvals": [{"event": "b", "command": "y"}]})

        assert len(tmp_paths_seen) == 2
        assert tmp_paths_seen[0] != tmp_paths_seen[1]


# ── fail_closed parsing ───────────────────────────────────────────────────


class TestFailClosedParsing:
    def test_fail_closed_parsed(self):
        specs = shell_hooks._parse_hooks_block({
            "pre_tool_call": [
                {"command": "/tmp/h.sh", "fail_closed": True},
            ],
        })
        assert len(specs) == 1
        assert specs[0].fail_closed is True

    def test_fail_closed_defaults_false(self):
        specs = shell_hooks._parse_hooks_block({
            "pre_tool_call": [{"command": "/tmp/h.sh"}],
        })
        assert specs[0].fail_closed is False

    def test_failclosed_camel_alias(self):
        """Cursor/Claude Code configs spell it failClosed."""
        specs = shell_hooks._parse_hooks_block({
            "pre_tool_call": [
                {"command": "/tmp/h.sh", "failClosed": True},
            ],
        })
        assert specs[0].fail_closed is True

    def test_canonical_wins_over_alias(self):
        specs = shell_hooks._parse_hooks_block({
            "pre_tool_call": [
                {"command": "/tmp/h.sh", "fail_closed": False,
                 "failClosed": True},
            ],
        })
        assert specs[0].fail_closed is False

    def test_non_bool_warns_and_defaults_false(self):
        specs = shell_hooks._parse_hooks_block({
            "pre_tool_call": [
                {"command": "/tmp/h.sh", "fail_closed": "yes"},
            ],
        })
        assert specs[0].fail_closed is False

    def test_fail_closed_on_non_blocking_event_warns_and_ignores(self):
        specs = shell_hooks._parse_hooks_block({
            "on_session_start": [
                {"command": "/tmp/h.sh", "fail_closed": True},
            ],
        })
        assert specs[0].fail_closed is False


# ── _evaluate_result semantics ────────────────────────────────────────────


def _spawn_result(**overrides):
    base = {
        "returncode": 0,
        "stdout": "",
        "stderr": "",
        "timed_out": False,
        "elapsed_seconds": 0.1,
        "error": None,
        "error_detail": None,
    }
    base.update(overrides)
    return base


class TestErrorChannelSplit:
    """``error`` is redacted for the model; ``error_detail`` is for operators.

    Collapsing the model-facing reason to an exception CLASS closed a real
    disclosure, but it also blinded ``hermes hooks test`` / ``doctor`` and the
    log: a shlex ``No closing quotation`` and a spawn ``ENOEXEC`` became
    indistinguishable to whoever has to fix the hook. Where a diagnostic
    exists beyond the redacted reason, the two channels must carry different
    text and only the redacted one may reach the model.

    Note the asymmetry these tests pin: ``EACCES`` is handled by its own
    ``PermissionError`` arm whose fixed reason ("command not executable") is
    already the whole diagnostic, so it carries NO ``error_detail``. The
    generic ``OSError`` arm — ENOEXEC, EMFILE — is the one that populates it.
    """

    def test_unparseable_command_detail_is_operator_only(self):
        planted = "hunter2PRODSup3rSecret"
        spec = shell_hooks.ShellHookSpec(
            event="pre_tool_call",
            command=f"/bin/sh -c 'export TOK={planted}; echo hi",
            fail_closed=True,
        )

        r = shell_hooks._spawn(spec, "{}")

        # Operator channel keeps the diagnostic reason ...
        assert r["error_detail"], "the operator channel lost the failure reason"
        assert "No closing quotation" in r["error_detail"], (
            "the operator can no longer tell WHY the command failed to parse"
        )
        # ... while the model-facing channel stays exception-class only.
        assert r["error"] == "command cannot be parsed (ValueError)"
        assert planted not in r["error"]

        decision = shell_hooks._evaluate_result(spec, r)
        assert decision is not None and decision["action"] == "block"
        assert planted not in decision["message"], (
            "error_detail leaked into the model-facing refusal"
        )
        assert "No closing quotation" not in decision["message"], (
            "the refusal carried operator-channel text to the model"
        )

    @pytest.mark.skipif(os.name == "nt", reason="POSIX x-bit semantics (EACCES)")
    def test_spawn_eacces_is_named_exactly_and_adds_no_detail(self, tmp_path):
        """A non-executable hook (EACCES) is fully described by the redacted channel.

        ``_spawn`` special-cases ``PermissionError`` with a fixed, already
        operator-legible reason and deliberately leaves ``error_detail`` unset —
        there is nothing to add beyond "command not executable", and the raw
        ``OSError`` text would only re-introduce argv. Asserted exactly so the
        branch cannot silently start emitting a detail (or stop naming EACCES).
        """
        not_executable = tmp_path / "hook.sh"
        not_executable.write_text("#!/bin/sh\necho hi\n")
        not_executable.chmod(0o644)

        spec = shell_hooks.ShellHookSpec(
            event="pre_tool_call", command=str(not_executable), fail_closed=True,
        )
        r = shell_hooks._spawn(spec, "{}")

        assert r["error"] == "command not executable"
        assert r["error_detail"] is None, (
            "EACCES must stay detail-free; a detail here means argv text is "
            "being copied onto the operator channel for no diagnostic gain"
        )

    def test_spawn_enoexec_detail_distinguishes_errno(self, monkeypatch, tmp_path):
        """ENOEXEC must reach the operator channel with the errno, not just the class.

        This is the branch that actually populates ``error_detail`` on a spawn
        failure. ``Popen`` is monkeypatched so the test asserts the contract on
        every platform rather than depending on the loader rejecting a crafted
        binary.
        """
        # The script exists on disk: an ABSENT script is the missing-hook path, not a spawn error.
        planted = str(tmp_path / "hook-with-s3cr3t-in-argv.sh")
        Path(planted).write_text("#!/bin/sh\n")

        def _raise_enoexec(*args, **kwargs):
            raise OSError(8, "Exec format error", planted)

        monkeypatch.setattr(subprocess, "Popen", _raise_enoexec)

        spec = shell_hooks.ShellHookSpec(
            event="pre_tool_call", command=planted, fail_closed=True,
        )
        r = shell_hooks._spawn(spec, "{}")

        # Model-facing channel: exception CLASS only, no argv.
        assert r["error"] == "spawn failed (OSError)"
        assert planted not in r["error"]
        # Operator channel: carries the errno that separates ENOEXEC from
        # EACCES/EMFILE, and is strictly more informative than `error`.
        assert r["error_detail"] is not None, (
            "the operator channel lost the spawn failure reason"
        )
        assert "Exec format error" in r["error_detail"]
        assert "Errno 8" in r["error_detail"]
        assert r["error_detail"] != r["error"]

        # ...and the detail must not ride out to the model on the refusal.
        decision = shell_hooks._evaluate_result(spec, r)
        assert decision is not None and decision["action"] == "block"
        assert "Exec format error" not in decision["message"]
        assert planted not in decision["message"]

    def test_evaluate_result_logs_detail_but_blocks_with_redacted(self, caplog):
        spec = shell_hooks.ShellHookSpec(
            event="pre_tool_call", command="/tmp/h.sh", fail_closed=True,
        )
        r = _spawn_result(
            error="spawn failed (OSError)",
            error_detail="spawn failed: [Errno 13] Permission denied: '/tmp/h.sh'",
        )

        with caplog.at_level(logging.WARNING):
            decision = shell_hooks._evaluate_result(spec, r)

        assert "Errno 13" in caplog.text, "the log lost the operator detail"
        assert decision is not None and decision["action"] == "block"
        assert "Errno 13" not in decision["message"], (
            "the model-facing refusal carried operator-channel detail"
        )
        assert "spawn failed (OSError)" in decision["message"]


class TestEvaluateResult:
    def _spec(self, event="pre_tool_call", fail_closed=False):
        return shell_hooks.ShellHookSpec(
            event=event, command="/tmp/h.sh", fail_closed=fail_closed,
        )

    # -- exit code 2 = block --------------------------------------------

    def test_exit_2_blocks_with_stderr_message(self):
        r = shell_hooks._evaluate_result(
            self._spec(),
            _spawn_result(returncode=2, stderr="policy violation\n"),
        )
        assert r == {"action": "block", "message": "policy violation"}

    def test_exit_2_blocks_with_default_message(self):
        r = shell_hooks._evaluate_result(
            self._spec(), _spawn_result(returncode=2),
        )
        assert r == {
            "action": "block",
            "message": shell_hooks._DEFAULT_BLOCK_MESSAGE,
        }

    def test_exit_2_stdout_block_json_wins(self):
        r = shell_hooks._evaluate_result(
            self._spec(),
            _spawn_result(
                returncode=2,
                stdout='{"decision": "block", "reason": "from stdout"}',
                stderr="from stderr",
            ),
        )
        assert r == {"action": "block", "message": "from stdout"}

    def test_exit_2_on_non_blocking_event_does_not_block(self):
        r = shell_hooks._evaluate_result(
            self._spec(event="on_session_start"),
            _spawn_result(returncode=2, stderr="boom"),
        )
        assert r is None

    def test_other_nonzero_exit_still_parses_stdout(self):
        r = shell_hooks._evaluate_result(
            self._spec(),
            _spawn_result(
                returncode=1,
                stdout='{"decision": "block", "reason": "nope"}',
            ),
        )
        assert r == {"action": "block", "message": "nope"}

    def test_nonzero_exit_without_directive_is_none(self):
        r = shell_hooks._evaluate_result(
            self._spec(), _spawn_result(returncode=1, stderr="oops"),
        )
        assert r is None

    # -- fail_closed ------------------------------------------------------

    def test_spawn_error_fails_open_by_default(self):
        r = shell_hooks._evaluate_result(
            self._spec(), _spawn_result(error="No such file"),
        )
        assert r is None

    def test_spawn_error_fail_closed_blocks(self):
        r = shell_hooks._evaluate_result(
            self._spec(fail_closed=True), _spawn_result(error="No such file"),
        )
        assert r["action"] == "block"
        assert "failed closed" in r["message"]
        assert "No such file" in r["message"]

    def test_timeout_fails_open_by_default(self):
        r = shell_hooks._evaluate_result(
            self._spec(), _spawn_result(timed_out=True),
        )
        assert r is None

    def test_timeout_fail_closed_blocks(self):
        spec = self._spec(fail_closed=True)
        r = shell_hooks._evaluate_result(spec, _spawn_result(timed_out=True))
        assert r["action"] == "block"
        assert f"timed out after {spec.timeout}s" in r["message"]

    def test_unparseable_stdout_fail_closed_blocks(self):
        r = shell_hooks._evaluate_result(
            self._spec(fail_closed=True),
            _spawn_result(stdout="Traceback (most recent call last): ..."),
        )
        assert r["action"] == "block"
        assert "unparseable stdout" in r["message"]

    def test_nonzero_exit_without_directive_fail_closed_blocks(self):
        r = shell_hooks._evaluate_result(
            self._spec(fail_closed=True),
            _spawn_result(returncode=1, stderr="Traceback: hook crashed"),
        )
        assert r["action"] == "block"
        assert "exited 1 without emitting a policy directive" in r["message"]

    def test_unparseable_stdout_fails_open_by_default(self):
        r = shell_hooks._evaluate_result(
            self._spec(),
            _spawn_result(stdout="Traceback (most recent call last): ..."),
        )
        assert r is None

    def test_valid_noop_json_passes_fail_closed(self):
        """A clean {} no-op must NOT be blocked by fail_closed."""
        r = shell_hooks._evaluate_result(
            self._spec(fail_closed=True), _spawn_result(stdout="{}"),
        )
        assert r is None

    def test_empty_stdout_blocks_fail_closed(self):
        r = shell_hooks._evaluate_result(
            self._spec(fail_closed=True), _spawn_result(stdout=""),
        )
        assert r is not None
        assert r["action"] == "block"
        assert "unparseable stdout" in r["message"]

    def test_unparseable_stdout_refusal_carries_rc_and_stderr(self):
        """t_6e147ce9: the 11-14 rollback-shim outage refused with only `unparseable stdout`."""
        r = shell_hooks._evaluate_result(
            self._spec(fail_closed=True), _spawn_result(stdout="", stderr="boom\nsecond\n"),
        )
        assert r["action"] == "block"
        assert r["message"].startswith("hook h.sh#")
        assert "failed closed: unparseable stdout (expected a JSON object)" in r["message"]
        assert "rc=0" in r["message"]
        assert "stdout=''" in r["message"]
        assert "boom" in r["message"] and "second" in r["message"]

    def test_unparseable_invalid_directive_refusal_carries_rc_and_stderr(self):
        secret = "sk-proj-" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6"
        r = shell_hooks._evaluate_result(
            self._spec(fail_closed=True),
            _spawn_result(stdout='{"action": "bogus"}', stderr=f"boom {secret}\nl2\nl3\nl4-dropped\n"),
        )
        assert "failed closed: invalid stdout (expected allow, block, or modify)" in r["message"]
        assert "rc=0" in r["message"]
        assert "boom" in r["message"] and "l3" in r["message"]
        assert "l4-dropped" not in r["message"]
        assert secret not in r["message"], "hook stderr reached the model unredacted"

    def test_unparseable_stdout_refusal_bounds_stdout(self):
        r = shell_hooks._evaluate_result(
            self._spec(fail_closed=True), _spawn_result(stdout="Z" * 5000),
        )
        assert "Z" * 200 in r["message"]
        assert "Z" * 201 not in r["message"]
        assert "stderr=" not in r["message"]

    def test_fail_closed_on_non_blocking_event_still_fails_open(self):
        """Defense in depth: even if a spec sneaks past parsing with
        fail_closed on a non-blocking event, runtime fails open."""
        r = shell_hooks._evaluate_result(
            self._spec(event="on_session_start", fail_closed=True),
            _spawn_result(error="boom"),
        )
        assert r is None


# ── crash vs deny ─────────────────────────────────────────────────────────


_OUTAGE_STDERR = (
    "Traceback (most recent call last):\n"
    '  File "/Users/x/.hermes/hooks/merge_attribution_policy.py", line 81, '
    "in <module>\n"
    "    from shell_line_fold import analysis_candidates\n"
    "ModuleNotFoundError: No module named 'shell_line_fold'\n"
)


class TestCrashIsNotADeny:
    """A hook that CRASHED must not be worded like a hook that DENIED.

    2026-09-22: a fail_closed policy hook whose sibling module was absent from
    the deployed tree blocked 517+ tool calls with only ``hook
    merge_attribution_policy.py#<digest> failed closed: hook exited 1``. That
    text names the MERGE policy, so operators went looking for a merge nobody
    had attempted, and the available remedy the message implied was the
    guard's kill-switch. Both outcomes still fail closed; what these gate is
    that the operator-facing text tells them apart and points at the real fix.
    """

    def _spec(self, fail_closed=True):
        return shell_hooks.ShellHookSpec(
            event="pre_tool_call",
            command="/usr/bin/python3 /h/merge_attribution_policy.py",
            fail_closed=fail_closed,
        )

    def test_crash_names_the_crash_and_the_missing_module(self):
        r = shell_hooks._evaluate_result(
            self._spec(), _spawn_result(returncode=1, stderr=_OUTAGE_STDERR),
        )
        assert r["action"] == "block", "a crashed fail_closed hook must block"
        assert r["error_class"] == "hook_internal_error"
        assert "CRASHED" in r["message"]
        assert "ModuleNotFoundError" in r["message"]
        assert "shell_line_fold" in r["message"], (
            "the operator still cannot see WHICH module is missing"
        )

    def test_crash_message_does_not_read_as_a_policy_denial(self):
        r = shell_hooks._evaluate_result(
            self._spec(), _spawn_result(returncode=1, stderr=_OUTAGE_STDERR),
        )
        assert "not a policy denial" in r["message"]
        # The pre-fix wording is what sent operators after the wrong thing.
        assert "failed closed: hook exited" not in r["message"]

    def test_crash_points_away_from_the_kill_switch(self):
        r = shell_hooks._evaluate_result(
            self._spec(), _spawn_result(returncode=1, stderr=_OUTAGE_STDERR),
        )
        assert "Do NOT disable the guard" in r["message"]
        assert "partial deploy" in r["message"]

    def test_crash_still_fails_closed(self):
        """Classification only — enforcement is unchanged."""
        r = shell_hooks._evaluate_result(
            self._spec(), _spawn_result(returncode=1, stderr=_OUTAGE_STDERR),
        )
        assert r is not None and r["action"] == "block"

    def test_a_real_deny_is_not_relabelled_as_a_crash(self):
        """Exit 2 is the deny convention; it must keep its own message."""
        r = shell_hooks._evaluate_result(
            self._spec(),
            _spawn_result(returncode=2, stderr="merge-attribution: BLOCKED"),
        )
        assert r == {"action": "block", "message": "merge-attribution: BLOCKED"}
        assert "CRASHED" not in r["message"]

    def test_stdout_block_directive_is_not_relabelled_as_a_crash(self):
        """A hook that exits 0 with a block directive denied; it did not die."""
        r = shell_hooks._evaluate_result(
            self._spec(),
            _spawn_result(
                stdout='{"action": "block", "message": "merge-attribution: BLOCKED"}',
            ),
        )
        assert r == {"action": "block", "message": "merge-attribution: BLOCKED"}

    def test_nonzero_exit_without_a_traceback_still_reads_as_broken(self):
        r = shell_hooks._evaluate_result(
            self._spec(), _spawn_result(returncode=7, stderr="segfault-ish"),
        )
        assert "CRASHED" in r["message"]
        assert "exited 7" in r["message"]

    def test_crash_message_omits_the_raw_command(self):
        """This text reaches the model; hook commands carry credentials."""
        planted = "hunter2PRODSup3rSecret"
        spec = shell_hooks.ShellHookSpec(
            event="pre_tool_call",
            command=f"/bin/sh -c 'export TOK={planted}; exit 1'",
            fail_closed=True,
        )
        r = shell_hooks._evaluate_result(
            spec, _spawn_result(returncode=1, stderr=_OUTAGE_STDERR),
        )
        assert planted not in r["message"]

    def test_crash_message_omits_free_text_from_the_child(self):
        """Only the exception class and module name may cross over.

        stderr is whatever the child printed — a traceback can echo argv or an
        environment repr, so the block message must not relay it verbatim.
        """
        planted = "hunter2PRODSup3rSecret"
        stderr = (
            "Traceback (most recent call last):\n"
            f"  File \"/h/x.py\", line 1, in <module>  # env was TOK={planted}\n"
            "RuntimeError: refusing to start because TOK=" + planted + "\n"
        )
        r = shell_hooks._evaluate_result(
            self._spec(), _spawn_result(returncode=1, stderr=stderr),
        )
        assert "RuntimeError" in r["message"]
        assert planted not in r["message"]
        assert "hunter2" not in r["message"]

    def test_default_fail_open_hook_is_unaffected(self):
        """A crash only blocks where fail_closed was already opted into."""
        r = shell_hooks._evaluate_result(
            self._spec(fail_closed=False),
            _spawn_result(returncode=1, stderr=_OUTAGE_STDERR),
        )
        assert r is None

    def test_end_to_end_missing_import_crash(self, tmp_path):
        """The real outage path: a hook whose sibling module is absent."""
        script = _write_script(
            tmp_path, "merge_attribution_policy.py",
            "#!/usr/bin/env python3\n"
            "import shell_line_fold_definitely_absent\n",
        )
        spec = shell_hooks.ShellHookSpec(
            event="pre_tool_call", command=f"{sys.executable} {script}",
            fail_closed=True,
        )
        cb = shell_hooks._make_callback(spec)
        result = cb(tool_name="terminal", args={"command": "true"})

        assert result["action"] == "block"
        assert result["error_class"] == "hook_internal_error"
        assert "CRASHED" in result["message"]
        assert "ModuleNotFoundError" in result["message"]
        assert "shell_line_fold_definitely_absent" in result["message"]


# ── exit-2 / fail_closed end-to-end ──────────────────────────────────────


class TestFailSemanticsEndToEnd:
    def test_fail_closed_crashed_process_blocks(self, tmp_path):
        script = _write_script(
            tmp_path, "crash.py", 'raise RuntimeError("hook crashed")\n',
        )
        spec = shell_hooks.ShellHookSpec(
            event="pre_tool_call",
            command=f'"{sys.executable}" "{script}"',
            fail_closed=True,
        )
        cb = shell_hooks._make_callback(spec)
        result = cb(tool_name="terminal", args={"command": "rm -rf /"})
        assert result is not None and result["action"] == "block"
        assert "CRASHED" in result["message"] and "RuntimeError" in result["message"]

    @pytest.mark.platforms("linux")
    def test_exit_2_script_blocks(self, tmp_path):
        script = _write_script(
            tmp_path, "exit2.sh",
            "#!/usr/bin/env bash\n"
            'echo "rm -rf is not permitted" >&2\n'
            "exit 2\n",
        )
        spec = shell_hooks.ShellHookSpec(
            event="pre_tool_call", command=str(script),
        )
        cb = shell_hooks._make_callback(spec)
        result = cb(tool_name="terminal", args={"command": "rm -rf /"})
        assert result == {
            "action": "block", "message": "rm -rf is not permitted",
        }

    def test_fail_closed_missing_command_is_infra_failure(self, tmp_path, monkeypatch):
        monkeypatch.setattr(shell_hooks, "_page_missing_hook", lambda path, *outcome: True)
        spec = shell_hooks.ShellHookSpec(
            event="pre_tool_call",
            command=str(tmp_path / "does-not-exist.sh"),
            fail_closed=True,
        )
        cb = shell_hooks._make_callback(spec)
        result = cb(tool_name="terminal", args={"command": "ls"})
        assert result["action"] == "block"
        assert "infrastructure failure" in result["message"]
        assert "not a policy verdict" in result["message"]
        # The page runs on a background thread (C5 #46): drain it while the
        # _page_missing_hook stub is still installed, never the real notify.
        from agent import shell_hooks_missing
        assert shell_hooks_missing.flush_pages(timeout=10)

    @pytest.mark.platforms("linux")
    def test_run_once_reflects_exit_2_block(self, tmp_path):
        """hermes hooks test must mirror production semantics."""
        script = _write_script(
            tmp_path, "exit2.sh",
            "#!/usr/bin/env bash\n"
            'echo "denied" >&2\n'
            "exit 2\n",
        )
        spec = shell_hooks.ShellHookSpec(
            event="pre_tool_call", command=str(script),
        )
        result = shell_hooks.run_once(
            spec, {"tool_name": "terminal", "args": {"command": "ls"}},
        )
        assert result["returncode"] == 2
        assert result["parsed"] == {"action": "block", "message": "denied"}

    @pytest.mark.platforms("linux")
    def test_run_once_reflects_fail_closed_timeout(self, tmp_path):
        script = _write_script(
            tmp_path, "sleepy.sh",
            "#!/usr/bin/env bash\nsleep 5\n",
        )
        spec = shell_hooks.ShellHookSpec(
            event="pre_tool_call", command=str(script),
            timeout=1, fail_closed=True,
        )
        result = shell_hooks.run_once(
            spec, {"tool_name": "terminal", "args": {"command": "ls"}},
        )
        assert result["timed_out"] is True
        assert result["parsed"]["action"] == "block"
        assert "failed closed" in result["parsed"]["message"]


# ── multiplexed profiles ──────────────────────────────────────────────────


class TestRoutedProfileEnv:
    @pytest.mark.platforms("linux")
    def test_hook_child_sees_routed_profile_home_and_no_default_secrets(self, tmp_path, monkeypatch):
        """Under multiplexing the child gets the ROUTED HERMES_HOME, the default profile's secrets
        stay out of its env, and the payload names the firing profile."""
        from hermes_constants import reset_hermes_home_override, set_hermes_home_override

        launch, routed = tmp_path / "launch", tmp_path / "routed"
        launch.mkdir(); routed.mkdir()
        monkeypatch.setenv("HERMES_HOME", str(launch))
        monkeypatch.setenv("OPENAI_API_KEY", "sk-default-profile")
        monkeypatch.setattr("agent.secret_scope.is_multiplex_active", lambda: True)
        script = _write_script(
            tmp_path, "env_dump.sh",
            "#!/usr/bin/env bash\ncat > /dev/null\n"
            'printf \'{"home": "%s", "key": "%s"}\\n\' "$HERMES_HOME" "${OPENAI_API_KEY:-}"\n',
        )
        spec = shell_hooks.ShellHookSpec(event="pre_tool_call", command=str(script))
        token = set_hermes_home_override(str(routed))
        try:
            result = shell_hooks._spawn(spec, shell_hooks._serialize_payload("pre_tool_call", {"tool_name": "terminal"}))
            payload = json.loads(shell_hooks._serialize_payload("pre_tool_call", {"tool_name": "terminal"}))
        finally:
            reset_hermes_home_override(token)
        seen = json.loads(result["stdout"])
        assert seen["home"] == str(routed)
        assert seen["key"] == ""
        assert "profile" in payload


# ── bare script paths on native Windows ─────────────────────────────────
# Real subprocesses, no mocked spawn: the failure being guarded is CreateProcess rejecting a text
# file, which only exists on the host it happens on. Marked per the root AGENTS.md rule against
# faking ``sys.platform``.


@pytest.mark.platforms("windows")
def test_bare_script_hook_path_executes_on_windows(tmp_path):
    """A hook whose command is a bare script path — the shape every example in
    ``website/docs/user-guide/features/hooks.md`` uses — must run. POSIX gets there through the
    kernel's shebang handling; CreateProcess has no equivalent, so the same config failed on
    Windows while working everywhere else. A path that is not a file must still be reported as
    missing rather than laundered through an interpreter."""
    script = _write_script(tmp_path, "hook.sh", '#!/usr/bin/env bash\necho "ran" >&2\nexit 7\n')

    def spec(command):
        return shell_hooks.ShellHookSpec(event="pre_tool_call", command=command)

    result = shell_hooks._spawn(spec(str(script)), "{}")
    assert result["error"] is None, result["error"]
    assert result["returncode"] == 7, "the script's own exit code must reach a fail_closed gate"
    assert "ran" in result["stderr"]

    # The CreateProcess path under test is the single subprocess site. On the fork ``_spawn``
    # wraps it in the absent-hook self-heal (agent/shell_hooks_missing, #1000), which classifies a
    # missing script as an infra failure ("hook files missing") before any spawn happens.
    missing = shell_hooks._spawn_once(spec(str(tmp_path / "gone.sh")), "{}")
    assert missing["error"] == "command not found"


@pytest.mark.platforms("windows")
def test_unroutable_script_hook_names_the_remediation(tmp_path):
    """A suffix we deliberately do not route still fails, but the diagnostic has to say what to do:
    the raw WinError text is localized, so a non-English Windows install could not act on it."""
    script = _write_script(tmp_path, "hook.zsh", "#!/bin/zsh\necho hi\n")
    spec = shell_hooks.ShellHookSpec(event="pre_tool_call", command=str(script))

    result = shell_hooks._spawn(spec, "{}")

    assert result["returncode"] is None
    assert "interpreter" in result["error"] and "bash" in result["error"]


@pytest.mark.platforms("posix")
def test_real_tool_hooks_receive_only_the_owning_workers_identity(tmp_path, monkeypatch):
    import shlex
    import sys
    from contextlib import nullcontext
    from types import SimpleNamespace
    from agent.delegation_context import delegated_child_context, non_dispatcher_owned_context
    from agent.agent_runtime_helpers import _pre_tool_block_message
    from agent.inline_tool_executors import emit_terminal_post_tool_call
    from hermes_cli import plugins

    home = tmp_path / "home"
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_owner")
    monkeypatch.delenv("HERMES_DELEGATED_CHILD_CONTEXT", raising=False)
    monkeypatch.setattr(plugins, "_plugin_manager", plugins.PluginManager())
    capture = tmp_path / "captured.json"
    script = tmp_path / "gate.py"
    script.write_text(
        "import json, os, sys\nfrom pathlib import Path\n"
        "payload=json.load(sys.stdin)\n"
        "payload['worker_env']=os.environ.get('HERMES_KANBAN_TASK')\n"
        f"Path({str(capture)!r}).write_text(json.dumps(payload))\n"
        "print(json.dumps({'action':'block', 'message':'verified gate fired'}))\n"
    )
    command = f"{shlex.quote(sys.executable)} {shlex.quote(str(script))}"
    shell_hooks.register_from_config({"hooks": {
        event: [{"matcher": "kanban_complete", "command": command}]
        for event in ("pre_tool_call", "post_tool_call")
    }}, accept_hooks=True)
    agent = SimpleNamespace(session_id="session-id")
    for scope, expected in ((nullcontext, "t_owner"), (delegated_child_context, ""),
                            (non_dispatcher_owned_context, ""), (nullcontext, "t_owner")):
        with scope():
            message, _ = _pre_tool_block_message(agent, "kanban_complete", {}, "turn-id", "call-id", [])
            assert message == "verified gate fired"
            payload = json.loads(capture.read_text())
            assert payload["extra"]["kanban_task_id"] == expected
            assert payload["extra"]["task_id"] == "turn-id"
            assert payload["session_id"] == "session-id"
            assert payload["worker_env"] is None
            capture.unlink()
            emit_terminal_post_tool_call(agent, function_name="kanban_complete", function_args={},
                                         result="{}", effective_task_id="turn-id", tool_call_id="call-id")
            payload = json.loads(capture.read_text())
            assert payload["hook_event_name"] == "post_tool_call"
            assert payload["extra"]["kanban_task_id"] == expected
