"""A background delegation unit queues for a busy auth store instead of failing its whole batch (t_93afc6de).

2026-12-26: at Studio load ~250 two batches (13 and 4 children) ended with no model call, because one
``_auth_store_lock`` timeout while the unit recovered a child's route failed every child.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.subagents import auth_lock_retry
from agent.subagents.auth_lock_retry import with_auth_lock_retry
from tests.integration.test_boomerang_parent_routing_http import endpoints
from hermes_cli.auth_constants import AuthLockTimeout

DRIVER = Path(__file__).parent / "fixtures" / "delegation_unit_busy_auth_lock.py"


@pytest.mark.skipif(os.name != "posix", reason="the lock holder uses flock")
def test_a_batch_survives_a_lock_held_past_the_timeout(tmp_path):
    children, wait, hold = 16, 1.0, 2.5
    home, user = tmp_path / "hermes-home", tmp_path / "user"  # apart: a test run may not write ~/.hermes/auth.json
    home.mkdir()
    user.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("HERMES_", "KANBAN_"))}
    env.update(HERMES_TEST_ISOLATION="1", HOME=str(user))
    with endpoints("ANSWER") as (base, trace):
        (home / "config.yaml").write_text(
            f"model:\n  provider: deepseek\n  default: m\ndelegation:\n  max_concurrent_children: {children}\n")
        (home / ".env").write_text(f"DEEPSEEK_BASE_URL={base}/cross-vendor/v1\n")
        (home / "auth.json").write_text(json.dumps({"version": 1, "providers": {}, "credential_pool": {"deepseek": [
            {"id": "row1", "label": "a", "auth_type": "api_key", "priority": 0, "source": "manual",
             "access_token": "k-not-a-real-key", "base_url": f"{base}/cross-vendor/v1"}]}}))
        proc = subprocess.run([sys.executable, "-P", str(DRIVER), str(home), base, str(children), str(wait), str(hold)],
                              env=env, cwd=str(tmp_path), capture_output=True, text=True, timeout=200, check=False)
    assert proc.returncode == 0, proc.stdout[-3000:] + proc.stderr[-3000:]
    out = json.loads((home / "out.json").read_text())
    assert out["timeouts"] and all("auth store lock" in t for t in out["timeouts"]), out
    assert [(r["status"], r["summary"]) for r in out["results"]] == [("completed", "ANSWER")] * children, out
    assert len(trace) == children


@pytest.fixture
def clock(monkeypatch):
    """A clock that only the backoff's sleeps move."""
    now = [0.0]
    monkeypatch.setattr(auth_lock_retry, "time", SimpleNamespace(
        monotonic=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + s)))
    return now


def _busy(calls):
    calls.append(1)
    try:
        raise AuthLockTimeout("Timed out waiting for auth store lock (x)")
    except AuthLockTimeout as exc:
        raise RuntimeError("resolver text") from exc


def test_the_wait_is_bounded_and_ends_with_the_resolvers_own_error(clock):
    calls = []
    with pytest.raises(RuntimeError, match="resolver text"):
        with_auth_lock_retry(lambda: _busy(calls), budget_seconds=100)
    assert clock[0] == pytest.approx(100) and 5 < len(calls) < 20


def test_other_failures_and_an_interrupted_parent_are_not_retried(clock):
    calls = []

    def broken():
        calls.append(1)
        raise TimeoutError("connect timed out")

    with pytest.raises(TimeoutError):
        with_auth_lock_retry(broken)
    with pytest.raises(RuntimeError):
        with_auth_lock_retry(lambda: _busy(calls), parent=SimpleNamespace(_interrupt_requested=True))
    assert len(calls) == 2 and clock[0] == 0
