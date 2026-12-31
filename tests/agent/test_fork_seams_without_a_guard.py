"""Fork behaviours the slice 3 merge carried by hand and that no test named (the lanes' NO-GUARD lines)."""

import logging
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.error_classifier import FailoverReason

_BAD_BYTE = r"printf '\377' >&2"  # not UTF-8: a strict decode raises


@pytest.mark.parametrize("reason, words", [
    (FailoverReason.lane_incapable, "this route cannot serve this request"),
    (FailoverReason.session_busy, "previous turn was still running"),
    (FailoverReason.relay_door_down, "our own servers were not answering"),
])
def test_fork_failover_reasons_have_their_own_label(reason, words):
    from agent.fallback_notice import fallback_reason_text

    assert words in fallback_reason_text(reason)


@pytest.mark.platforms("posix")
def test_key_command_output_that_is_not_utf8_still_yields_the_key():
    from agent.command_token_source import _mint

    assert _mint(f"{_BAD_BYTE}; echo tok-1", "custom")[0] == "tok-1"


@pytest.mark.platforms("posix")
def test_verify_phase_output_that_is_not_utf8_is_reported_not_raised(tmp_path):
    from agent.verify.runner import _run_phase_command

    result = _run_phase_command("test", f"{_BAD_BYTE}; echo passed", tmp_path, 30)
    assert result.exit_code == 0 and "passed" in result.output_tail


@pytest.mark.parametrize("bind_fails", [False, True])
def test_background_review_fork_never_compacts(bind_fails):
    from agent.background_review import _detach_fork_compression

    bound = []

    def bind_session_state(**kw):
        bound.append(kw)
        if bind_fails:
            raise TypeError("a plugin engine without these kwargs")

    fork = SimpleNamespace(compression_enabled=True, compression_in_place=False,
                           context_compressor=SimpleNamespace(bind_session_state=bind_session_state))
    _detach_fork_compression(fork)
    assert fork.compression_enabled is False
    assert bound == [{"session_db": None, "session_id": ""}]  # never the parent's row


def test_git_reference_probe_does_not_take_the_index_lock(tmp_path: Path, monkeypatch):
    from agent import context_references as refs

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    calls = []
    real = refs._run_quiet

    def spy(cmd, cwd, timeout, **kw):
        calls.append((cmd, kw.get("env") or {}))
        return real(cmd, cwd, timeout, **kw)

    monkeypatch.setattr(refs, "_run_quiet", spy)
    refs._expand_git_reference(SimpleNamespace(raw="@diff"), tmp_path, ["diff"], "git diff")
    probes = [env for cmd, env in calls if "diff" in cmd]
    assert probes and all(env.get("GIT_OPTIONAL_LOCKS") == "0" for env in probes)


def test_an_async_rewake_hook_is_never_part_of_the_dispatcher_batch(monkeypatch):
    from agent import shell_hooks_batch

    monkeypatch.setattr(shell_hooks_batch, "IS_WINDOWS", False)
    hook = SimpleNamespace(command="python3 /hooks/h.py", batch=True, async_rewake=False)
    assert shell_hooks_batch.batch_argv(hook) == ("python3", "/hooks/h.py", [])
    hook.async_rewake = True
    assert shell_hooks_batch.batch_argv(hook) is None  # rewake.py runs it; the batch would run it twice


def test_a_failed_rewake_hook_logs_the_detailed_reason(caplog):
    from agent.shell_hooks import rewake

    spec = SimpleNamespace(event="post_tool_call", command="hook.sh", timeout=5)
    result = {"error": "spawn failed", "error_detail": "spawn failed: no such file hook.sh", "timed_out": False,
              "returncode": None}
    with caplog.at_level(logging.WARNING):
        rewake._log_quiet_end(spec, result)
    assert "no such file hook.sh" in caplog.text
