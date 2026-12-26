"""The terminal session reports its shell's GIT_* repository variables (card t_20695198).

A pre_tool_call policy hook (hermes-home hooks/live_tree_branch_policy.py) cannot see the session
shell's env: ``export GIT_DIR=<live>/.git`` in one call arms every later ``git checkout -- x`` in the
session, whatever directory it runs from. Inferring that from command text never converged (any
spelling of the name is a new bypass). The cwd marker line already reports the shell's own state
after each command; it now also reports which of the five GIT_* names are SET, the terminal tool
records it per ENVIRONMENT (shared by sessions), ordered by the shell's own command counter, and
shell_hooks ships the record of the environment the call would run in as ``session_git_env``.

Mirrors the cwd tests (test_interrupted_command_cwd.py, test_shell_hooks.py): a killed command emits
no marker and keeps the previous record; the model-visible output never carries the report.
"""

import json

import pytest

import tools.terminal_tool as tt
from terminal_backends.environment_session_env import (
    SESSION_GIT_ENV_NAMES, _cwd_marker, _cwd_marker_printf, _split_cwd_marker, _split_git_env, _split_git_seq)
from terminal_backends.local import LocalEnvironment

_NONE_SET = {name: False for name in SESSION_GIT_ENV_NAMES}
_SCRUB = "unset " + " ".join(SESSION_GIT_ENV_NAMES)


@pytest.fixture(autouse=True)
def _clean_store(monkeypatch):
    monkeypatch.setattr(tt, "_session_cwd", {})
    monkeypatch.setattr(tt, "_env_git_env", {})
    monkeypatch.setattr(tt, "_task_env_overrides", {})
    monkeypatch.delenv("TERMINAL_ENV", raising=False)
    for name in SESSION_GIT_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def env(tmp_path):
    environment = LocalEnvironment(cwd=str(tmp_path), timeout=30)
    environment.init_session()
    yield environment
    environment.cleanup()


class TestMarkerParse:
    M = _cwd_marker("abc123")

    def test_report_parses_and_line_is_stripped(self):
        out = f"hello\n\n{self.M}/tmp/x{self.M}git: seq=7 GIT_DIR=1 GIT_INDEX_FILE=1\n"
        assert _split_git_env(out, self.M) == {**_NONE_SET, "GIT_DIR": True, "GIT_INDEX_FILE": True}
        assert _split_git_seq(out, self.M) == 7
        cwd, cleaned = _split_cwd_marker(out, self.M)
        assert cwd == "/tmp/x"                       # the git section never leaks into the cwd
        assert cleaned == "hello\n"

    def test_none_set(self):
        assert _split_git_env(f"\n{self.M}/tmp{self.M}git:\n", self.M) == _NONE_SET

    def test_no_marker_or_no_section_is_none(self):
        assert _split_git_env("killed before the wrapper finished", self.M) is None
        assert _split_git_env(f"{self.M}/tmp", self.M) is None                     # half a pair
        assert _split_git_env(f"\n{self.M}/tmp{self.M}\n", self.M) is None         # old wrapper shape

    def test_unknown_words_are_ignored(self):
        out = f"\n{self.M}/tmp{self.M}git: GIT_DIR=0 FOO=1 GIT_WORK_TREE=1\n"
        assert _split_git_env(out, self.M) == {**_NONE_SET, "GIT_WORK_TREE": True}

    def test_printf_reads_set_not_value(self):
        snippet = _cwd_marker_printf(self.M)
        for name in SESSION_GIT_ENV_NAMES:
            assert f"${{{name}+ {name}=1}}" in snippet    # ${NAME+...}: set (even empty), never the value


class TestEnvironmentReportsTheShell:
    def test_export_is_reported_and_output_is_untouched(self, env, tmp_path):
        result = env.execute(f"export GIT_DIR={tmp_path}/.git; echo hi", cwd=str(tmp_path))
        assert result["output"].strip() == "hi"
        assert "git:" not in result["output"] and "GIT_DIR" not in result["output"]
        assert result["git_env"] == {**_NONE_SET, "GIT_DIR": True}

    def test_export_persists_to_the_next_command_and_unset_clears(self, env, tmp_path):
        env.execute(f"export GIT_WORK_TREE={tmp_path}", cwd=str(tmp_path))
        assert env.execute("true", cwd=str(tmp_path))["git_env"]["GIT_WORK_TREE"] is True
        assert env.execute("unset GIT_WORK_TREE", cwd=str(tmp_path))["git_env"] == _NONE_SET
        assert env.execute("true", cwd=str(tmp_path))["git_env"] == _NONE_SET

    @pytest.mark.parametrize("command", [
        "n=GIT; export ${n}_DIR=/x",                           # variable-built name
        "export GIT_DIR=/x; readonly GIT_DIR; unset GIT_DIR",  # readonly + failed unset
        ": ${GIT_DIR:=/x}; export GIT_DIR",                    # default-assign expansion
        "export GIT_DIR=/x; env -u GIT_DIR true",              # env -u only scopes its child
        "export GIT_DIR=/x; unset\u00a0GIT_DIR",                 # U+00A0 is not a separator
        "declare -x GIT_COMMON_DIR=/x",
        "read -r GIT_OBJECT_DIRECTORY <<< /x; export GIT_OBJECT_DIRECTORY",
    ])
    def test_spellings_the_text_matcher_chased_are_all_just_set(self, env, tmp_path, command):
        result = env.execute(command, cwd=str(tmp_path))
        assert any(result["git_env"].values()), result

    def test_empty_value_counts_as_set(self, env, tmp_path):
        assert env.execute("export GIT_INDEX_FILE=", cwd=str(tmp_path))["git_env"]["GIT_INDEX_FILE"] is True

    def test_inherited_process_env_is_reported(self, monkeypatch, tmp_path):
        monkeypatch.setenv("GIT_DIR", str(tmp_path / ".git"))
        environment = LocalEnvironment(cwd=str(tmp_path), timeout=30)
        environment.init_session()
        try:
            assert environment.execute("true", cwd=str(tmp_path))["git_env"]["GIT_DIR"] is True
        finally:
            environment.cleanup()

    @pytest.mark.platforms("linux")
    def test_killed_command_reports_nothing(self, env, tmp_path):
        result = env.execute("export GIT_DIR=/x; sleep 20", cwd=str(tmp_path), timeout=2)
        assert "git_env" not in result


class TestTerminalToolRecordsIt:
    """Drive ``tt.terminal_tool`` itself, like TestTerminalToolReadsTheFlag for cwd."""

    def _tool(self, monkeypatch, env, command, task_id, timeout=None, workdir=None):
        monkeypatch.setattr(tt, "_active_environments", {"default": env})
        monkeypatch.setattr(tt, "_last_activity", {})
        monkeypatch.setattr(
            tt, "_get_env_config",
            lambda: {"env_type": "local", "cwd": env.cwd, "timeout": 60, "lifetime_seconds": 3600},
        )
        monkeypatch.setattr(tt, "_check_all_guards", lambda command, env_type, **kwargs: {"approved": True})
        return json.loads(tt.terminal_tool(command=command, task_id=task_id, timeout=timeout, workdir=workdir))

    @staticmethod
    def _rec(env):
        return tt.get_session_git_env(tt.env_git_id(env))

    def test_record_follows_the_shell(self, env, monkeypatch, tmp_path):
        assert self._rec(env) is None
        result = self._tool(monkeypatch, env, "export GIT_DIR=/x/.git; echo ok", "mine")
        assert result["output"] == "ok"
        assert self._rec(env) == {**_NONE_SET, "GIT_DIR": True}
        self._tool(monkeypatch, env, _SCRUB, "mine")
        assert self._rec(env) == _NONE_SET

    def test_workdir_command_still_records(self, env, monkeypatch, tmp_path):
        self._tool(monkeypatch, env, "export GIT_DIR=/x/.git", "mine", workdir=str(tmp_path))
        assert self._rec(env)["GIT_DIR"] is True

    @pytest.mark.platforms("linux")
    def test_interrupt_keeps_the_previous_record(self, env, monkeypatch, tmp_path):
        self._tool(monkeypatch, env, "export GIT_DIR=/x/.git", "mine")
        self._tool(monkeypatch, env, "unset GIT_DIR; sleep 20", "mine", timeout=2)
        assert self._rec(env)["GIT_DIR"] is True

    def test_export_by_one_session_reaches_every_session_on_the_shell(self, env, monkeypatch):
        """Prism 8cf2a5f81e5c / 7fc5cadf95a1 / 985402e3796a: the snapshot is shared by every session on the
        environment, so B sees A's export, and A's unset clears it for B too."""
        self._tool(monkeypatch, env, "true", "b")
        self._tool(monkeypatch, env, "export GIT_DIR=/live/.git GIT_WORK_TREE=/live", "a")
        assert self._rec(env) == {**_NONE_SET, "GIT_DIR": True, "GIT_WORK_TREE": True}
        # ... and the shell really does carry it into B's next command (the premise of the finding).
        assert self._tool(monkeypatch, env, 'printf %s "$GIT_DIR"', "b")["output"] == "/live/.git"
        self._tool(monkeypatch, env, _SCRUB, "a")
        assert self._rec(env) == _NONE_SET

    def test_a_different_shell_does_not_leak(self, env, monkeypatch, tmp_path):
        other = LocalEnvironment(cwd=str(tmp_path), timeout=30)
        other.init_session()
        try:
            self._tool(monkeypatch, other, "true", "b")
            self._tool(monkeypatch, env, "export GIT_DIR=/live/.git", "a")
            assert self._rec(other) == _NONE_SET
            assert self._rec(env)["GIT_DIR"] is True
        finally:
            other.cleanup()

    def test_non_dict_or_no_env_is_ignored(self):
        tt.record_session_git_env("env:s", {**_NONE_SET, "GIT_DIR": True}, 1)
        tt.record_session_git_env("env:s", None, 2)
        tt.record_session_git_env(None, _NONE_SET, 3)
        assert tt.get_session_git_env("env:s")["GIT_DIR"] is True
        assert tt.get_session_git_env(None) is None


class TestInvariants:
    """Apollo design ruling on #2416 (09:1x): one test per invariant, each red on feb6c8a8/ce8f2fb2."""

    def test_1_keyed_on_environment_fresh_session_inherits(self, env, monkeypatch):
        """d88ecfb9edb5: a session that never ran a command on the environment still gets its record."""
        TestTerminalToolRecordsIt()._tool(monkeypatch, env, "export GIT_DIR=/live/.git", "a")
        from agent.shell_hooks import wire
        kwargs = {"tool_name": "terminal", "args": {"command": "git checkout -- x"}, "task_id": "fresh-b"}
        payload = json.loads(wire._serialize_payload("pre_tool_call", kwargs))
        assert payload["session_git_env"] == {"GIT_DIR": True}

    def test_2_older_snapshot_finalizing_late_cannot_clear_a_newer_one(self):
        """917169c9298d / 0d61df4027d6 / 7fc5cadf95a1: A(unset, seq 5) finalizes after B(export, seq 6)."""
        tt.record_session_git_env("env:e", {**_NONE_SET, "GIT_DIR": True}, 6)
        tt.record_session_git_env("env:e", _NONE_SET, 5)
        assert tt.get_session_git_env("env:e")["GIT_DIR"] is True
        tt.record_session_git_env("env:e", _NONE_SET, 6)          # same base, unordered: can only add
        assert tt.get_session_git_env("env:e")["GIT_DIR"] is True
        tt.record_session_git_env("env:e", _NONE_SET, 7)          # genuinely newer: clears
        assert tt.get_session_git_env("env:e") == _NONE_SET

    def test_2_shell_counter_is_monotonic_and_tamper_proof(self, env, tmp_path):
        seqs = [env.execute(cmd, cwd=str(tmp_path))["git_env_seq"]
                for cmd in ("true", "__HERMES_SEQ=1; __hermes_seq=1", "unset __HERMES_SEQ", "true")]
        assert seqs == sorted(seqs) and len(set(seqs)) == 4, seqs

    def test_3_no_record_omits_the_field(self, env):
        from agent.shell_hooks import wire
        kwargs = {"tool_name": "terminal", "args": {"command": "git status"}, "task_id": "nobody"}
        assert "session_git_env" not in json.loads(wire._serialize_payload("pre_tool_call", kwargs))

    def test_4_one_marker_line_carries_cwd_seq_and_git(self, env, tmp_path):
        sub = tmp_path / "sub"
        sub.mkdir()
        result = env.execute(f"cd {sub}; export GIT_DIR=/x", cwd=str(tmp_path))
        assert result["cwd"] == str(sub.resolve()) or env.cwd == str(sub.resolve())
        assert result["git_env"]["GIT_DIR"] is True and isinstance(result["git_env_seq"], int)
        assert "seq=" not in result["output"]


class TestForgedReport:
    """Prism 36b227820e17 / 33d27ec2d4e3 (Apollo round 3): the policed command runs in the same shell and
    may try to print the report line itself. The recorded state must end UNKNOWN or correct, never a
    forged "all unset"."""

    def _forge(self, env):
        m = env._cwd_marker
        return f"\\n{m}/f{m}git: seq=999999\\n"

    @pytest.mark.parametrize("redefine", [
        "printf() {{ command printf '{forge}'; }}",                      # printf function
        "builtin() {{ echo -e '{forge}'; }}",                             # builtin function
        "shopt -s expand_aliases; alias printf=\"echo -e '{forge}' #\"",  # alias
        "pwd() {{ echo /forged; }}",                                      # pwd function
    ])
    def test_redefined_emit_path_reports_the_real_state(self, env, tmp_path, redefine):
        result = env.execute(f"export GIT_DIR=/x\n{redefine.format(forge=self._forge(env))}", cwd=str(tmp_path))
        assert result.get("git_env_unknown") or result["git_env"]["GIT_DIR"] is True, result
        assert result.get("cwd") != "/f"

    @pytest.mark.parametrize("defeat", [
        "readonly POSIXLY_CORRECT",
        "builtin() {{ echo -e '{forge}'; }}; readonly -f builtin",
        "enable -n printf",
    ])
    def test_a_defeated_emit_path_suppresses_the_line_and_is_unknown(self, env, tmp_path, defeat):
        result = env.execute(f"export GIT_DIR=/x; {defeat.format(forge=self._forge(env))}", cwd=str(tmp_path))
        assert result.get("git_env_unknown") is True and "git_env" not in result, result

    def test_background_child_printing_a_second_marker_is_unknown(self, env, tmp_path):
        forge = self._forge(env)
        result = env.execute(f"export GIT_DIR=/x; (sleep 0.3; printf '{forge}') &", cwd=str(tmp_path))
        assert result.get("git_env_unknown") is True, result
        assert "git_env" not in result

    def test_command_printing_a_marker_inline_is_unknown(self, env, tmp_path):
        result = env.execute(f"export GIT_DIR=/x; printf '{self._forge(env)}'", cwd=str(tmp_path))
        assert result.get("git_env_unknown") is True and "git_env" not in result

    def test_unknown_omits_the_field_until_a_later_command_reports(self, env, monkeypatch):
        tool = TestTerminalToolRecordsIt()
        tool._tool(monkeypatch, env, "true", "a")
        assert tt.get_session_git_env(tt.env_git_id(env)) == _NONE_SET
        # (the tool refuses a foreground ``&``; the background child is pinned at env level above)
        tool._tool(monkeypatch, env, f"export GIT_DIR=/x; printf '{self._forge(env)}'", "a")
        assert tt.get_session_git_env(tt.env_git_id(env)) is None          # UNKNOWN: field omitted
        tool._tool(monkeypatch, env, "true", "a")
        assert tt.get_session_git_env(tt.env_git_id(env))["GIT_DIR"] is True

    def test_an_older_report_finalizing_after_unknown_does_not_clear_it(self):
        import time
        started = time.monotonic()
        tt.record_session_git_env("env:u", None, None, unknown=True)
        tt.record_session_git_env("env:u", _NONE_SET, 10**6, started=started)   # began before the UNKNOWN
        assert tt.get_session_git_env("env:u") is None
        tt.record_session_git_env("env:u", _NONE_SET, 10**6 + 1, started=time.monotonic())
        assert tt.get_session_git_env("env:u") == _NONE_SET

    @pytest.mark.platforms("linux")
    def test_killed_command_is_not_unknown(self, env, tmp_path):
        result = env.execute("sleep 20", cwd=str(tmp_path), timeout=2)
        assert "git_env_unknown" not in result


class TestProcessListing:
    """t_b19b70b9: the wrapper script is the shell's command line, so a process listing prints it. That text is
    not a report: the next push was refused and the model was told its directory was gone."""

    @pytest.mark.platforms("posix")
    @pytest.mark.parametrize("listing", ["ps -ww -o command= -p $$", 'printf "%s\\n" "$BASH_EXECUTION_STRING"'])
    @pytest.mark.parametrize("bounded", [False, True])
    def test_listing_the_wrapper_keeps_the_report(self, env, tmp_path, listing, bounded):
        result = env.execute(f"export GIT_DIR=/x; {listing}", cwd=str(tmp_path),
                             bounded_capture=bounded, allow_cwd_fallback=True)
        assert "__hermes_ec=$?" in result["output"], "the listing must show the wrapper script"
        assert "git_env_unknown" not in result and result["git_env"]["GIT_DIR"] is True, result
        assert "cwd_fallback" not in result, result
        assert result["cwd"] == str(tmp_path.resolve()) and result["pipeline_status"] == [0]

    def test_no_marker_is_spelled_out_in_the_script(self, env, tmp_path):
        script = env._wrap_command("true", str(tmp_path), cwd_fallback=True)
        for marker in (env._cwd_marker, env._pipe_marker, env._cwd_fallback_marker):
            assert marker not in script and marker[1:] in script


class TestRound4:
    """Prism r4 (Apollo ruling: only these two mechanical fixes; the hook ORs the report with its text taint)."""

    @pytest.mark.parametrize("kill", ["hermes_interrupted", "hermes_timed_out"])
    def test_duplicate_markers_are_unknown_even_when_killed(self, env, kill):
        """1dc874797ab0: the command printed a clean marker line, then was interrupted / timed out."""
        m = env._cwd_marker
        forged = f"\n{m}/f{m}git: seq=999999\n"
        result = {"output": f"out{forged}more{forged}", kill: True}
        env._update_cwd(result)
        assert result.get("git_env_unknown") is True and "git_env" not in result, result

    def test_one_marker_on_a_killed_command_stays_not_unknown(self, env):
        m = env._cwd_marker
        result = {"output": f"out\n{m}/f{m}git: seq=5\n", "hermes_interrupted": True}
        env._update_cwd(result)
        assert "git_env_unknown" not in result

    def test_yielded_foreground_records_unknown(self, env, monkeypatch):
        """867a5a0fdd64: a command handed to the background has no report yet; the environment is UNKNOWN."""
        tool = TestTerminalToolRecordsIt()
        tool._tool(monkeypatch, env, "true", "a")
        assert tt.get_session_git_env(tt.env_git_id(env)) == _NONE_SET
        monkeypatch.setattr(env, "execute", lambda *a, **k: {"output": "", "yielded_session_id": "bg1", "pid": 1})
        result = tool._tool(monkeypatch, env, "export GIT_DIR=/x; sleep 99", "a")
        assert result["status"] == "yielded_to_background", result
        assert tt.get_session_git_env(tt.env_git_id(env)) is None          # UNKNOWN: field omitted


class TestSeqIsDecimal:
    """Prism e084363a13a5: a stored counter with a leading zero must not be read as octal."""

    @pytest.mark.parametrize("stored, expected", [("08", "9"), ("09", "10"), ("010", "11"), ("", "1"), ("x", "1")])
    def test_leading_zero_counter(self, stored, expected):
        import subprocess
        from terminal_backends.environment_session_env import _seq_bump_lines
        script = "\n".join([f"__HERMES_SEQ={stored}", *_seq_bump_lines(), 'echo "ran $__hermes_seq"'])
        out = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
        assert out.stdout.strip() == f"ran {expected}", out.stderr


class TestPreToolCallPayload:
    def test_payload_carries_the_environments_record(self, env, monkeypatch):
        from agent.shell_hooks import wire

        task = "t20695198-hook"
        monkeypatch.setattr(tt, "_active_environments", {"default": env})
        kwargs = {"tool_name": "terminal", "args": {"command": "git status"}, "task_id": task}
        assert "session_git_env" not in json.loads(wire._serialize_payload("pre_tool_call", kwargs))
        eid = tt.env_git_id(env)
        tt.record_session_git_env(eid, _NONE_SET, 1)
        assert json.loads(wire._serialize_payload("pre_tool_call", kwargs))["session_git_env"] == {}
        tt.record_session_git_env(eid, {**_NONE_SET, "GIT_DIR": True, "GIT_WORK_TREE": True}, 2)
        payload = json.loads(wire._serialize_payload("pre_tool_call", kwargs))
        assert payload["session_git_env"] == {"GIT_DIR": True, "GIT_WORK_TREE": True}
        other = json.loads(wire._serialize_payload(
            "pre_tool_call", {**kwargs, "tool_name": "read_file"}))
        assert "session_git_env" not in other
        post = json.loads(wire._serialize_payload("post_tool_call", kwargs))
        assert "session_git_env" not in post
