"""The local missing-workdir refusal runs inside the bounded pre-exec guard (t_6472b50d).

PR 640 (t_09df9eb7) refuses an explicit local workdir the launch cannot enter. Its check,
``_cwd_usable`` (``os.path.isdir`` + ``os.access``), ran in the tool thread ahead of the
deadline-bounded guard chain, so a workdir on a network mount that stopped answering blocked
the tool call forever. It now runs as the first step of ``_pre_exec_block``: a hang ends in the
existing fail-closed "safety checks did not finish" error, and the refusal still precedes every
other guard.
"""

from __future__ import annotations

import json
import threading
import time

import pytest

import tools.environments.local as local_env
import tools.terminal_tool as tt


@pytest.fixture(autouse=True)
def _local_terminal(monkeypatch, tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setenv("TERMINAL_ENV", "local")
    monkeypatch.setenv("TERMINAL_CWD", str(work))
    monkeypatch.delenv("HERMES_SESSION_KEY", raising=False)
    monkeypatch.setattr(tt, "_session_cwd", {})
    monkeypatch.setattr(tt, "_task_env_overrides", {})
    monkeypatch.setattr(tt, "_container_aliases", {})
    monkeypatch.setattr(tt, "_active_environments", {})
    monkeypatch.setattr(tt, "_last_activity", {})
    yield work
    for env in list(tt._active_environments.values()):
        try:
            env.cleanup()
        except Exception:
            pass


def _launch_spies(monkeypatch) -> list:
    launches: list = []
    monkeypatch.setattr(tt, "_run_foreground", lambda *_a, **_k: launches.append("foreground") or "{}")
    monkeypatch.setattr(tt, "spawn_background_process", lambda **_k: launches.append("background") or "{}")
    return launches


@pytest.mark.parametrize("background", [False, True])
def test_hung_workdir_stat_ends_in_bounded_guard_error(_local_terminal, monkeypatch, background):
    """A workdir stat that never returns is bounded by the guard deadline; nothing launches."""
    target = _local_terminal / "mount"
    target.mkdir()
    monkeypatch.setattr(tt, "_PRE_EXEC_GUARD_MIN_TIMEOUT_S", 0)
    launches = _launch_spies(monkeypatch)

    real_usable = local_env._cwd_usable

    def _dark_mount(path):  # only the call's workdir is on the dark mount (env setup stats its own cwd)
        if path == str(target):
            time.sleep(5)
            return False  # the abandoned worker is refused here, never reaching a later test's guard spies
        return real_usable(path)

    monkeypatch.setattr(local_env, "_cwd_usable", _dark_mount)
    start = time.monotonic()
    result = json.loads(tt.terminal_tool("pwd", task_id="t", timeout=1, workdir=str(target), background=background))
    elapsed = time.monotonic() - start

    assert elapsed < 4, f"workdir check held terminal_tool for {elapsed:.2f}s past a 1s guard deadline"
    assert result["status"] == "error", result
    assert "safety checks did not finish" in result["error"], result
    assert launches == []


def test_workdir_refusal_is_first_inside_the_bounded_guard(_local_terminal, monkeypatch):
    """Order: the workdir check runs on the guard's deadline worker, before the lifecycle and home guards."""
    target = _local_terminal / "ok"
    target.mkdir()
    _launch_spies(monkeypatch)
    order: list = []
    real_usable = local_env._cwd_usable
    real_lifecycle, real_home = tt.gateway_lifecycle_block, tt.home_deletion_block

    def usable_spy(path):
        if path.startswith(str(_local_terminal) + "/"):  # the call's workdir, not env setup's own cwd
            order.append(("cwd_usable", threading.current_thread().name))
        return real_usable(path)

    def lifecycle_spy(**kw):
        order.append(("lifecycle", threading.current_thread().name))
        return real_lifecycle(**kw)

    def home_spy(**kw):
        order.append(("home_deletion", threading.current_thread().name))
        return real_home(**kw)

    monkeypatch.setattr(local_env, "_cwd_usable", usable_spy)
    monkeypatch.setattr(tt, "gateway_lifecycle_block", lifecycle_spy)
    monkeypatch.setattr(tt, "home_deletion_block", home_spy)

    tt.terminal_tool("pwd", task_id="t", timeout=30, workdir=str(target))
    assert [name for name, _ in order] == ["cwd_usable", "lifecycle", "home_deletion"], order
    assert {thread for _, thread in order} == {"deadline-terminal.pre-exec-guard"}, order

    # A refused workdir stops there: neither later guard sees the command.
    order.clear()
    result = json.loads(tt.terminal_tool("pwd", task_id="t", timeout=30, workdir=str(_local_terminal / "missing")))
    assert "not an existing directory" in (result.get("error") or ""), result
    assert [name for name, _ in order] == ["cwd_usable"], order
