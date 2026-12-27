"""``loop_stayed`` (t_4b155d60): a run whose agent loop stays on the board's host says why, and a deploy between the start
line and the spawn puts no full loop there."""
from __future__ import annotations

import subprocess

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_loop_host as loop_host
from hermes_cli import kanban_loop_stub as stub_mod

from tests.hermes_cli.test_agent_start_line import _starts, load  # noqa: F401  (fixture)
from tests.hermes_cli.test_kanban_loop_host import (  # noqa: F401  (fixtures)
    _REAL_SPAWN, COMMIT, _capture, _events, _is_stub, _profile, _provider, _switch, card, load1, root)
from tests.hermes_cli.test_kanban_pause_hold import _no_real_spawn, _plan, home  # noqa: F401  (fixtures)

@pytest.fixture
def rig(request):
    """(the kanban home, the start line's load)."""
    return request.getfixturevalue("root"), request.getfixturevalue("load1")


@pytest.fixture
def claimed(request):
    return request.getfixturevalue("card")


pytestmark = pytest.mark.platforms("linux", "macos")

_CPA = "http://127.0.0.1:7002/v1"


@pytest.mark.parametrize("reason, says, body, config, green, placed", [
    ("card_line", "loop: studio", "do it\nloop: studio", None, ["pool-1"], True),
    ("not_green", "not name the host", "do it", None, ["ace-ai"], True),
    ("no_table", "aaaaaaaaaaaa", "do it", None, None, True),
    ("no_door", "port 7002, answers on ace-ai", "do it", _provider(key_env="RIG_KEY", base_url=_CPA), ["ace-ai", "pool-1"], True),
    ("no_login", "no login", "do it", {"model": {"default": "gpt", "provider": "openai-codex"}}, ["pool-1"], True),
    ("unplaced", "placed on this host", "do it", None, ["pool-1"], False),
])
def test_a_loop_that_stays_here_says_why_on_its_run(claimed, rig, monkeypatch, tmp_path, reason, says, body, config, green, placed):
    """t_4b155d60: 55 of 928 loops in 12 hours ran on the Studio, and no event said why."""
    _switch(rig[0], monkeypatch, *(green or ["pool-1"]), commit=COMMIT if green else "b" * 40,
            also="Also answers: 7002 (cpa) on ace-ai\n")
    if config:
        _profile(rig[0], config=config)
    assert not _is_stub(_capture(_REAL_SPAWN, monkeypatch, tmp_path, body, placed=placed))
    said, = _events(claimed, loop_host.STAYED)
    assert said["reason"] == reason and says in said["detail"]
    assert said["host"] == ("pool-1" if placed else None)
    assert said["hosts"] == (sorted(green) if green and reason != "card_line" else [])
    assert said["provider"] == (config or {"model": {"provider": "rig"}})["model"]["provider"]


@pytest.mark.parametrize("default, body", [("studio", "do it"), ("host", "do it")])
def test_no_reason_is_written_where_no_loop_was_asked_for_or_none_stayed(claimed, rig, monkeypatch, tmp_path, default, body):
    _switch(rig[0], monkeypatch, "pool-1", default=default)
    assert _is_stub(_capture(_REAL_SPAWN, monkeypatch, tmp_path, body)) is (default == "host")
    assert _events(claimed, loop_host.STAYED) == []


@pytest.mark.parametrize("held", [True, False])
def test_a_deploy_during_a_start_puts_no_full_loop_past_the_start_line(rig, monkeypatch, held):
    """2026-12-26 23:56 (t_3ccf3620): claimed as a host loop at :02, the tree moved at :03, and at :06 the run was a full
    loop on the Studio although the start line held. It is no start now, and costs the card nothing."""
    _switch(rig[0], monkeypatch, "ci-box", "ace-ai")
    rig[1][0] = 90.0 if held else 10.0
    workers, popen = [], subprocess.Popen
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, *a, **k: workers.append(cmd) if "chat" in cmd else popen(cmd, *a, **k))
    monkeypatch.setattr(kb._kwh, "prepare_remote_workspace", lambda *a, **k: None)
    monkeypatch.setattr(kb._kwh, "check_worker_identity", lambda *a, **k: None)

    def deploy_then_spawn(task, workspace, *, board=None, placement=None, host_loop=False):
        monkeypatch.setattr(stub_mod, "runtime_commit", lambda: "b" * 40)
        return _REAL_SPAWN(task, workspace, board=board, placement=placement, host_loop=host_loop)

    plan = _plan()
    plan.default_remote = True
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="c", assignee="alpha", body="do it")
        res = kbd.dispatch_once(conn, spawn_fn=deploy_then_spawn, max_spawn=64, spillover=plan, reconcile_orphans=False)
        task = kb.get_task(conn, tid)
        error = conn.execute("SELECT error FROM task_runs WHERE task_id = ?", (tid,)).fetchone()["error"]
    assert workers == [] and res.spawned == [] and _starts(rig[0]) == 0
    assert (task.status, task.consecutive_failures) == ("ready", 0)
    assert "passed the agent start line" in error and "no_table" in error
    assert _events(tid, loop_host.BOOKED) == _events(tid, loop_host.STAYED) == []
