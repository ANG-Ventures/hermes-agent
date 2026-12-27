"""Native foreign-lane worker (harness-parity spec 9.6, card t_3a8e4e30).

A profile with ``foreign_lane.worker_command`` is spawned as the no-LLM
runner ``hermes_cli.kanban_native_worker`` instead of ``hermes chat``;
the runner execs the lane and makes the receipt's one board call itself. A
profile without the knob keeps the shim argv unchanged.
"""
from __future__ import annotations

import json
import signal
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

MODULE = "hermes_cli.kanban_native_worker"
_TREE = Path(__file__).resolve().parents[2]


def _make_task(kb, **over):
    fields = dict(
        id="t_native", title="native", body=None, assignee="lane-worker",
        status="running", priority=0, created_by="test", created_at=1,
        started_at=None, completed_at=None, workspace_kind="dir",
        workspace_path=None, claim_lock="lock", claim_expires=None,
        tenant=None, current_run_id=7,
    )
    fields.update(over)
    return kb.Task(**fields)


def _profile(root: Path, lane_yaml: str) -> Path:
    profile = root / "profiles" / "lane-worker"
    profile.mkdir(parents=True)
    profile.joinpath("config.yaml").write_text(
        "model:\n  default: claude-bpr/claude-haiku-4-5\n  provider: claude-bpr\n" + lane_yaml,
        encoding="utf-8",
    )
    return profile


def _spawn(monkeypatch, tmp_path, lane_yaml: str, **task_over):
    root = tmp_path / ".hermes"
    _profile(root, lane_yaml)
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.delenv("PYTHONPATH", raising=False)
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_dispatch as kbd

    monkeypatch.setattr(kbd, "_resolve_hermes_argv", lambda: ["hermes"])
    # Pin the worker RLIMIT_NPROC ceiling so the launcher prefix is exact.
    from hermes_cli import kanban_proc_bounds as kpb
    monkeypatch.setattr(kpb, "resolve_worker_nproc_limit", lambda *a, **k: _NPROC)
    captured = {}

    class FakeProc:
        pid = 4242

    def fake_popen(cmd, *args, **kwargs):
        captured["cmd"] = list(cmd)
        captured["env"] = dict(kwargs.get("env") or {})
        return FakeProc()

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    kbd._default_spawn(_make_task(kb, **task_over), str(workspace))
    return captured


_NPROC = 777


def _module_tail(cmd):
    """argv after the dispatcher's prefixes: taskpolicy on darwin, then the
    worker-limits launcher (t_b9a61253), which must sit right before the
    runner argv so it execs the runner in place."""
    from hermes_cli import kanban_proc_bounds as kpb

    launcher = kpb.worker_limits_launcher_argv(_NPROC, 0)
    start = cmd.index(launcher[0])
    assert cmd[start:start + len(launcher)] == launcher
    return cmd[start + len(launcher):]


# --------------------------------------------------------------------------
# Dispatcher: knob set / unset
# --------------------------------------------------------------------------

def test_knob_unset_keeps_the_llm_shim(monkeypatch, tmp_path):
    got = _spawn(monkeypatch, tmp_path, "foreign_lane:\n  harness: claude-code\n")
    assert "chat" in got["cmd"] and "-q" in got["cmd"]
    assert MODULE not in got["cmd"]
    assert "PYTHONPATH" not in got["env"]


def test_knob_set_spawns_native_runner_with_worker_env(monkeypatch, tmp_path):
    got = _spawn(monkeypatch, tmp_path,
                 "foreign_lane:\n  harness: claude-code\n  worker_command: [/bin/true]\n")
    cmd = _module_tail(got["cmd"])
    assert cmd[:4] == [sys.executable, "-P", "-m", MODULE]
    # The profile's route, as a shim's argv would state it (the lane's model gate reads it).
    assert cmd[4:] == ["-m", "claude-bpr/claude-haiku-4-5", "--provider", "claude-bpr"]
    assert "chat" not in cmd
    env = got["env"]
    assert env["PYTHONPATH"] == str(_TREE)
    assert env["HERMES_KANBAN_TASK"] == "t_native"
    assert env["HERMES_KANBAN_RUN_ID"] == "7"
    from agent.delegation_context import KANBAN_OWNER_PID_ENV, KANBAN_OWNER_PID_PENDING

    assert env[KANBAN_OWNER_PID_ENV] == KANBAN_OWNER_PID_PENDING


def test_knob_set_carries_card_override_and_effort(monkeypatch, tmp_path):
    got = _spawn(monkeypatch, tmp_path,
                 "foreign_lane:\n  worker_command: [/bin/true]\n",
                 model_override="claude-sonnet-5", provider_override="claude-bpr",
                 reasoning_effort="high")
    cmd = _module_tail(got["cmd"])
    assert cmd[4:] == ["-m", "claude-sonnet-5", "--provider", "claude-bpr", "--reasoning", "high"]


# --------------------------------------------------------------------------
# Pure helpers
# --------------------------------------------------------------------------

def test_tests_command_requires_exactly_one():
    from hermes_cli.kanban_native_worker import tests_command

    assert tests_command("x\nTest command: `pytest -q a.py`\nreview: human")[0] == "pytest -q a.py"
    assert tests_command("Test command: `true`\nTest command: `true`")[0] == "true"
    assert tests_command("no command here")[0] is None
    cmd, why = tests_command("Test command: `a`\nTest command: `b`")
    assert cmd is None and "2 different" in why


def test_build_argv_substitutes_per_argument():
    from hermes_cli.kanban_native_worker import build_argv

    argv = build_argv(["run_lane.py", "--task-id", "{task_id}", "--workspace", "{workspace}",
                       "--tests-cmd", "{tests_cmd}"],
                      task_id="t_1", workspace="/w", tests_cmd="pytest -q {x}")
    assert argv == ["run_lane.py", "--task-id", "t_1", "--workspace", "/w", "--tests-cmd", "pytest -q {x}"]
    with pytest.raises(ValueError):
        build_argv("run_lane.py --task-id {task_id}", task_id="t", workspace="/w", tests_cmd=None)


def test_a_home_path_in_the_test_command_is_left_to_the_host_that_runs_it(monkeypatch, tmp_path):
    from hermes_cli.kanban_native_worker import build_argv

    monkeypatch.setenv("HOME", "/Users/dispatcher")
    monkeypatch.setenv("USERPROFILE", "/Users/dispatcher")
    cmd = "~/venv/bin/python -m pytest -q x"
    argv = build_argv(["~/lane.py", "--tests-cmd", "{tests_cmd}"], task_id="t_1", workspace="/w", tests_cmd=cmd)
    assert argv[1:] == ["--tests-cmd", cmd]
    assert argv[0].startswith("/Users/dispatcher")  # the lane's own path is still the dispatcher's
    if sys.platform != "win32":  # the lane runs the line through sh, as here, with the pool host's own home
        python = tmp_path / "venv" / "bin" / "python"
        python.parent.mkdir(parents=True)
        python.write_text('#!/bin/sh\necho "ran $0 $*"\n', encoding="utf-8")
        python.chmod(0o755)
        ran = subprocess.run(argv[2], shell=True, env={"HOME": str(tmp_path)}, capture_output=True, text=True, check=True)
        assert ran.stdout.strip() == f"ran {python} -m pytest -q x"


# --------------------------------------------------------------------------
# Runner: the handback path against a real (isolated) board
# --------------------------------------------------------------------------

def _board_with_running_card(monkeypatch, tmp_path, lane_script: str, body: str):
    home = tmp_path / ".hermes"
    profile = _profile(home, "")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    lane = tmp_path / "lane.py"
    lane.write_text(textwrap.dedent(lane_script), encoding="utf-8")
    profile.joinpath("config.yaml").write_text(
        "foreign_lane:\n  worker_command: [" + json.dumps(sys.executable) + ", " + json.dumps(str(lane))
        + ", '{task_id}', '{workspace}', '{tests_cmd}']\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_HOME", str(profile))
    monkeypatch.setenv("HERMES_KANBAN_DB", str(home / "kanban.db"))
    monkeypatch.setenv("HERMES_KANBAN_WORKSPACE", str(workspace))
    monkeypatch.setenv("HERMES_PROFILE", "lane-worker")
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_dispatch as kbd

    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    conn = kb.connect()
    try:
        tid = kb.create_task(conn, title="lane card", body=body, assignee="lane-worker",
                             workspace_kind="scratch", workspace_path=str(workspace))
        claim = kb.claim_task(conn, tid)
        assert claim is not None
        run_id = kb.get_task(conn, tid).current_run_id
    finally:
        conn.close()
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(run_id))
    monkeypatch.setenv("HERMES_KANBAN_CLAIM_LOCK", claim.claim_lock or "lock")
    from agent.delegation_context import KANBAN_OWNER_PID_ENV, KANBAN_OWNER_PID_PENDING

    monkeypatch.setenv(KANBAN_OWNER_PID_ENV, KANBAN_OWNER_PID_PENDING)
    monkeypatch.setattr(signal, "signal", lambda *a, **k: None)
    return kb, tid, lane


def _card(kb, tid):
    conn = kb.connect()
    try:
        task = kb.get_task(conn, tid)
        events = [(e.kind, e.payload) for e in kb.list_events(conn, tid)]
        return task, events
    finally:
        conn.close()


_REVIEW_LANE = """
    import json, sys
    task_id, ws, tests = sys.argv[1:4]
    print("lane working on", task_id, "tests:", tests)
    print(json.dumps({"verdict": "ok", "handback": {"tool": "kanban_request_review",
        "args": {"summary": "lane ok: " + tests, "metadata": {"harness": "fake", "tests_cmd": tests}}}}))
"""

_BLOCK_LANE = """
    import json, sys
    print(json.dumps({"verdict": "block", "handback": {"tool": "kanban_block",
        "args": {"reason": "tests_match_claim false [run metadata: x/receipt.json]"}, "metadata": {}}}))
    sys.exit(3)
"""

_SILENT_LANE = """
    import sys
    sys.stderr.write("setup: foreign_lane.harness missing\\n")
    sys.exit(2)
"""


def test_runner_hands_back_request_review(monkeypatch, tmp_path):
    kb, tid, _ = _board_with_running_card(monkeypatch, tmp_path, _REVIEW_LANE,
                                          "do it\nTest command: `pytest -q t.py`\n")
    from hermes_cli import kanban_native_worker as nw

    assert nw.run() == 0
    task, events = _card(kb, tid)
    assert task.status != "running"
    kinds = [k for k, _ in events]
    assert "review_requested" in kinds or "review_skipped" in kinds or task.status in ("review", "done")
    conn = kb.connect()
    try:
        run = kb.latest_run(conn, tid)
    finally:
        conn.close()
    assert run.summary == "lane ok: pytest -q t.py"
    assert (run.metadata or {}).get("tests_cmd") == "pytest -q t.py"


def test_runner_hands_back_block_reason_verbatim(monkeypatch, tmp_path):
    kb, tid, _ = _board_with_running_card(monkeypatch, tmp_path, _BLOCK_LANE,
                                          "Test command: `true`")
    from hermes_cli import kanban_native_worker as nw

    assert nw.run() == 0
    task, events = _card(kb, tid)
    assert task.status == "blocked"
    reasons = [(p or {}).get("reason") for k, p in events if k == "blocked"]
    # The lane's text stays first and verbatim; Need/Why/How follow it (t_2fecb5d0).
    assert len(reasons) == 1
    assert reasons[0].startswith("tests_match_claim false [run metadata: x/receipt.json]\nNeed: ")


def test_runner_blocks_when_lane_exits_without_reporting(monkeypatch, tmp_path):
    kb, tid, _ = _board_with_running_card(monkeypatch, tmp_path, _SILENT_LANE,
                                          "Test command: `true`")
    from hermes_cli import kanban_native_worker as nw

    assert nw.run() == 0
    task, events = _card(kb, tid)
    assert task.status == "blocked"
    reason = [(p or {}).get("reason") for k, p in events if k == "blocked"][0]
    assert "rc=2 without reporting" in reason
    assert "setup: foreign_lane.harness missing" in reason


def test_card_without_a_test_command_is_worked(monkeypatch, tmp_path):
    kb, tid, _ = _board_with_running_card(monkeypatch, tmp_path, _REVIEW_LANE, "no command")
    from hermes_cli import kanban_native_worker as nw

    assert nw.run() == 0
    conn = kb.connect()
    try:
        assert kb.latest_run(conn, tid).summary.strip() == "lane ok:"
    finally:
        conn.close()


def test_runner_blocks_card_without_test_command_when_the_profile_requires_one(monkeypatch, tmp_path):
    kb, tid, lane = _board_with_running_card(monkeypatch, tmp_path, _REVIEW_LANE, "no command")
    config = tmp_path / ".hermes" / "profiles" / "lane-worker" / "config.yaml"
    config.write_text(config.read_text(encoding="utf-8") + "  require_tests_cmd: true\n", encoding="utf-8")
    lane.unlink()  # starting it would now fail loudly with a different reason
    from hermes_cli import kanban_native_worker as nw

    assert nw.run() == 0
    task, events = _card(kb, tid)
    assert task.status == "blocked"
    reason = [(p or {}).get("reason") for k, p in events if k == "blocked"][0]
    assert "card names no test command" in reason


def test_runner_refuses_a_handback_tool_outside_the_allowlist(monkeypatch, tmp_path):
    kb, tid, _ = _board_with_running_card(monkeypatch, tmp_path, """
        import json
        print(json.dumps({"handback": {"tool": "kanban_complete", "args": {"summary": "done"}}}))
    """, "Test command: `true`")
    from hermes_cli import kanban_native_worker as nw

    assert nw.run() == 0
    task, _ = _card(kb, tid)
    assert task.status == "blocked"


def test_a_block_posts_the_workers_message_as_a_comment_first(monkeypatch, tmp_path):
    kb, tid, _ = _board_with_running_card(monkeypatch, tmp_path, """
        import json
        print(json.dumps({"handback": {"tool": "kanban_block", "args": {"reason": "push refused"},
                                       "comment": "what I did and could not do"}}))
    """, "")
    from hermes_cli import kanban_native_worker as nw

    assert nw.run() == 0
    conn = kb.connect()
    try:
        assert [c.body for c in kb.list_comments(conn, tid)] == ["what I did and could not do"]
        assert kb.get_task(conn, tid).status == "blocked"
    finally:
        conn.close()


# --------------------------------------------------------------------------
# A run placed on a pool host
# --------------------------------------------------------------------------

_POOL_LANE = """
    import json, sys
    if sys.argv[-1] == "--export-job":
        print("setup-warning: noise", file=sys.stderr)
        print(json.dumps({"task_id": sys.argv[1], "from": "studio"}))
    else:
        job = json.loads(sys.stdin.readline())
        if job["from"] != "studio" or sys.argv[-1] != "--job":
            sys.exit(2)
        print(json.dumps({"handback": {"tool": "kanban_request_review",
            "args": {"summary": "worked on the host: " + job["task_id"]}}}))
"""


def _placed_on(monkeypatch, tmp_path, remote_argv):
    from hermes_cli import kanban_native_worker as nw

    monkeypatch.setenv("KANBAN_WORKER_PLACEMENT", json.dumps({"host": "gpu-box", "env": {}}))
    monkeypatch.setattr(nw, "host_argv", lambda argv, task_id: remote_argv)
    return nw


def test_placed_run_sends_the_exported_job_and_hands_back_the_hosts_receipt(monkeypatch, tmp_path):
    kb, tid, lane = _board_with_running_card(monkeypatch, tmp_path, _POOL_LANE, "")
    nw = _placed_on(monkeypatch, tmp_path, [sys.executable, str(lane), "--job"])
    assert nw.run() == 0
    conn = kb.connect()
    try:
        assert kb.latest_run(conn, tid).summary == f"worked on the host: {tid}"
    finally:
        conn.close()


def test_lost_connection_writes_nothing_on_the_board(monkeypatch, tmp_path):
    kb, tid, _ = _board_with_running_card(monkeypatch, tmp_path, _POOL_LANE, "")
    nw = _placed_on(monkeypatch, tmp_path, [sys.executable, "-c", "raise SystemExit(255)"])
    assert nw.run() == 1
    assert _card(kb, tid)[0].status == "running"


def test_host_argv_runs_the_hosts_copy_of_the_same_script(monkeypatch):
    from hermes_cli.kanban_native_worker import host_argv

    monkeypatch.setenv("KANBAN_WORKER_PLACEMENT", json.dumps(
        {"host": "gpu-box", "env": {"TERMINAL_SSH_HOST": "gpu-box", "TERMINAL_SSH_USER": "ace"}}))
    argv = host_argv(["/usr/bin/python3", "/Users/x/.hermes/skills-shared/kanban/lane/scripts/run_lane.py", "--task-id", "t_1"], "t_1")
    assert "ace@gpu-box" in argv
    assert '"$HOME/.hermes-worker/skills-shared/"kanban/lane/scripts/run_lane.py --job' in argv[-1]
    with pytest.raises(ValueError):
        host_argv(["/opt/lane.py"], "t_1")


@pytest.mark.parametrize("extra,placeable", [("", False), ("  pool_host: true\n", True)])
def test_only_a_profile_with_the_switch_is_placeable(monkeypatch, tmp_path, extra, placeable):
    root = tmp_path / ".hermes"
    _profile(root, "foreign_lane:\n  worker_command: [/bin/true]\n" + extra)
    monkeypatch.setenv("HERMES_HOME", str(root))
    from hermes_cli.kanban_db_dispatch import _native_command_profile

    assert _native_command_profile("lane-worker", {}) is not placeable


def test_a_lane_whose_config_cannot_be_read_is_not_on_the_pool(monkeypatch, tmp_path):
    """The dispatcher asks inside a tick: ``ConfigBackendUnavailable`` is a ``SystemExit`` and would end it."""
    from hermes_cli import config_backend
    from hermes_cli.config_backend import ConfigBackendUnavailable
    from hermes_cli.kanban_native_worker import lane_on_pool

    root = tmp_path / ".hermes"
    _profile(root, "foreign_lane:\n  worker_command: [/bin/true]\n  pool_host: true\n")
    monkeypatch.setenv("HERMES_HOME", str(root))
    assert lane_on_pool("lane-worker") and not lane_on_pool("nobody") and not lane_on_pool(None)

    def down(path=None):
        raise ConfigBackendUnavailable("down")

    monkeypatch.setattr(config_backend, "read_config_doc_readonly", down)
    assert not lane_on_pool("lane-worker")


@pytest.mark.parametrize("assignee", ["orion cc", "a/b", "hermes", " "])
def test_an_assignee_that_is_no_profile_name_is_not_on_the_pool(monkeypatch, tmp_path, assignee):
    """The dispatcher asks inside a tick: the profile lookup's ``ValueError`` would end it."""
    from hermes_cli.kanban_native_worker import lane_on_pool

    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    assert lane_on_pool(assignee) is False


def test_many_cards_of_one_profile_do_not_parse_its_config_each(monkeypatch, tmp_path):
    """The dispatcher asks per ready card under the board lock, and a live profile's config takes ~40 ms to parse."""
    import utils.files
    from hermes_cli.kanban_native_worker import lane_on_pool

    root = tmp_path / ".hermes"
    config = _profile(root, "foreign_lane:\n  worker_command: [/bin/true]\n  pool_host: true\n") / "config.yaml"
    monkeypatch.setenv("HERMES_HOME", str(root))
    parses, parse = [], utils.files.yaml.safe_load
    monkeypatch.setattr(utils.files.yaml, "safe_load", lambda stream: parses.append(1) or parse(stream))
    assert [lane_on_pool("lane-worker") for _ in range(50)] == [True] * 50
    assert len(parses) <= 2     # one, and one more when the 2 s old file settles in between

    config.write_text("foreign_lane:\n  worker_command: [/bin/true]\n", encoding="utf-8")
    assert not lane_on_pool("lane-worker")      # an edit counts at the next question
