"""A finished pool child's workspace is kept, dated and reported; a brief with nowhere to save files is refused
(t_0aab7067). ssh is a local shell here: the script that runs on the pool host is the real one."""
from __future__ import annotations

import json
import shlex
import socket
import subprocess
import sys
import time
import types

import pytest

from tests.tools.test_delegate_late_completion import _Agent, _clean_registry, fleet_home  # noqa: F401
from tests.tools.test_delegate_pool_placement import pool  # noqa: F401
from tools import delegate_pool_placement as dpp
from tools.delegation_output_check import missing_output_location

pytestmark = pytest.mark.usefixtures("fleet_home")
_REAL_MARK = dpp._mark_workspace
_REAL_LEFTOVERS = dpp._end_browser_leftovers
watched: list[tuple[str, bool]] = []


@pytest.fixture
def host(request, monkeypatch, tmp_path):
    """The pool host's scratch is ``tmp_path`` and its shell is this machine's."""
    import hermes_cli.kanban_worker_hosts as kwh
    import hermes_cli.kanban_worker_pool as kwp
    request.getfixturevalue("pool")
    monkeypatch.setattr(dpp, "_mark_workspace", _REAL_MARK)
    monkeypatch.setattr(dpp, "_workspace_for", lambda slug: str(tmp_path / f"delegate-{slug}"))
    monkeypatch.setattr(kwh, "prepare_remote_workspace", lambda _host, ws: subprocess.run(["mkdir", "-p", ws], check=True))
    real = kwp._ssh_argv
    monkeypatch.setattr(kwp, "_ssh_argv", lambda host, cmd: ["sh", "-c", cmd] if cmd else real(host, cmd))
    # The watcher would judge this machine's own desktops and browsers: hand it to a recorder instead of a shell.
    monkeypatch.setattr(dpp, "_end_browser_leftovers", lambda lease: watched.append(
        (lease.workspace, (tmp_path / f"{lease.workspace}{dpp.KEEP_SUFFIX}").exists())))
    watched.clear()
    return tmp_path


def _run(sid, writes=()):
    import agent.subagents.spawn as dt

    def _answers(self):
        seen["goal"] = self.calls[-1]
        for path in writes:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("x" * 600)
        return {"final_response": "done", "completed": True, "api_calls": 1}

    seen = {}
    parent = _Agent(None, depth=0)
    child = _Agent(sid, parent=parent, behavior=_answers)
    dt._attach_placement(child, {"goal": "g", "placement": "pool"})
    return dt._run_single_child(0, "goal", child, parent), seen["goal"]


def test_files_left_by_a_finished_child_are_kept_dated_and_reported(host):
    ws = host / "delegate-sa-0-site"
    before = time.time()
    entry, _goal = _run("sa-0-site", [ws / "site" / "index.html", ws / "site" / "js" / "main.js"])
    assert (ws / "site" / "index.html").is_file() and (ws / "site" / "js" / "main.js").is_file()
    until = json.loads((host / "delegate-sa-0-site.keep.json").read_text())["delete_after"]
    assert before + 3 * 86400 - 1 <= until <= time.time() + 3 * 86400 + 1  # whole seconds
    line = entry["workspace_left"]
    assert "ace-ai" in line and str(ws) in line and "2 files, 1.2 KB" in line
    assert time.strftime("%Y-%m-%d %H:%M", time.localtime(until)) in line
    assert f"on {socket.gethostname()}: rsync -a -e " in line and f" kanbanw@192.0.2.16:{ws}/ DEST/" in line


def test_the_copy_command_logs_in_as_the_probe_does(tmp_path):
    from hermes_cli.kanban_worker_pool import _ssh_argv
    key = tmp_path / "worker key"
    key.write_text("k")
    pool_host = types.SimpleNamespace(ssh_port=2222, ssh_identity=str(key), target="w@h")
    argv = shlex.split(dpp._copy_command(pool_host, "/ws/a b").split(": ", 1)[1])
    assert argv[:3] == ["rsync", "-a", "-e"] and argv[4:] == ["w@h:/ws/a b/", "DEST/"]
    assert shlex.split(argv[3]) == _ssh_argv(pool_host, "true")[:-2]
    assert str(key) in shlex.split(argv[3])


def test_the_marker_is_not_written_through_a_link(tmp_path):
    ws, other = tmp_path / "delegate-x", tmp_path / "other"
    ws.mkdir()
    (ws / "f").write_text("x")
    other.write_text("mine")
    (tmp_path / "delegate-x.keep.json.tmp").symlink_to(other)
    subprocess.run([sys.executable, "-c", dpp._HAND_BACK_SCRIPT, str(ws), "9"], check=True, capture_output=True)
    assert other.read_text() == "mine"
    assert json.loads((tmp_path / "delegate-x.keep.json").read_text()) == {"delete_after": 9}


def test_a_finished_childs_host_is_asked_to_end_its_browser_leftovers(host, monkeypatch):
    """Asked after the marker is written: the marker is the watcher's proof that the child ended (t_f593fad7)."""
    import hermes_cli.kanban_worker_pool as kwp
    from bots.desktop import host_watch
    assert dpp.KEEP_SUFFIX == host_watch.KEEP_SUFFIX
    ws = host / "delegate-sa-0-web"
    _run("sa-0-web", [ws / "f"])
    assert watched == [(str(ws), True)]
    sent = host / "sent"
    monkeypatch.setattr(kwp, "_ssh_argv", lambda _host, cmd: ["sh", "-c", f"cat > {sent}; exit 1", cmd])
    lease = types.SimpleNamespace(pool_host=types.SimpleNamespace(target="ace@h"), host="h", workspace=str(ws), reservation_id="rid",
                                  values={"TERMINAL_SSH_CONTROL_SCOPE": "dlg-sa-0-web-1"})
    calls = []
    real_run = subprocess.run
    monkeypatch.setattr(dpp.subprocess, "run", lambda argv, **kw: calls.append(argv[-1]) or real_run(argv, **kw))
    _REAL_LEFTOVERS(lease)  # the host refused: logged, never raised
    monkeypatch.setattr("bots.desktop.runtime.idle_stop_seconds", lambda: 0.0)  # idle_stop_minutes: 0
    _REAL_LEFTOVERS(lease)
    # no-tmp: ok -- the pool host's path, never opened here
    told = [host_watch.NAME, "/tmp/hermes-bot-desktop-ace", str(host), "dlg-sa-0-web-1"]
    assert [shlex.split(c)[2:] for c in calls] == [told, [*told, "inf"]]
    assert sent.read_text() == host_watch.source()


def test_a_child_that_leaves_nothing_reports_nothing(host):
    entry, _goal = _run("sa-0-none")
    assert "workspace_left" not in entry
    assert list(host.glob("delegate-*")) == []


def test_the_retention_period_is_one_config_value(host, monkeypatch):
    import agent.subagents.config as cfg
    for raw, days in ((7, 7), ("2.5", 2.5), (0, 1), (-4, 1), ("soon", 3), ("nan", 3), (None, 3)):
        monkeypatch.setattr(cfg, "_load_config", lambda raw=raw: {"workspace_retention_days": raw})
        assert dpp.retention_days() == days, raw
    monkeypatch.setattr(cfg, "_load_config", lambda: {"workspace_retention_days": 7})
    _entry, goal = _run("sa-0-week", [host / "delegate-sa-0-week" / "f"])
    until = json.loads((host / "delegate-sa-0-week.keep.json").read_text())["delete_after"]
    assert abs(until - time.time() - 7 * 86400) < 60 and "deleted 7 days after" in goal


def test_config_default_is_three_days():
    from hermes_cli.config_defaults import DEFAULT_CONFIG
    assert DEFAULT_CONFIG["delegation"]["workspace_retention_days"] == 3


def test_a_host_that_does_not_answer_is_said_not_hidden(host, monkeypatch):
    import hermes_cli.kanban_worker_pool as kwp
    monkeypatch.setattr(kwp, "_ssh_argv", lambda _host, _cmd: ["sh", "-c", "exit 255"])
    ws = host / "delegate-sa-0-dark"
    entry, _goal = _run("sa-0-dark", [ws / "f"])
    assert entry["status"] == "completed" and (ws / "f").is_file()
    assert "FILES MAY BE LEFT on ace-ai" in entry["workspace_left"] and "rsync -a" in entry["workspace_left"]


def test_a_run_that_ends_without_a_result_is_still_dated(host, request):
    lease, _note, _out = dpp.acquire("sa-9", "pool")
    (host / "delegate-sa-9" / "f").write_text("x")
    dpp.release(lease)
    assert (host / "delegate-sa-9" / "f").is_file() and (host / "delegate-sa-9.keep.json").is_file()
    assert request.getfixturevalue("pool")["release"] == ["rid-sa-9"]


def test_the_background_completion_message_carries_the_line():
    from agent.completion_notices import rendering
    from tools.delegation_store.sidecars import preview_result
    left = "FILES LEFT on ace-ai in /w: 2 files"
    result = {"task_index": 0, "status": "completed", "summary": "done", "workspace_left": left}
    evt = {"is_batch": True, "delegation_id": "d", "goals": ["g"], "results": [result], "status": "completed"}
    assert left in rendering.format_process_notification({"type": "async_delegation", **evt}).splitlines()
    assert preview_result({"results": [result]})["results"][0]["workspace_left"] == left


def test_the_child_is_told_its_folder_is_temporary(host):
    _entry, goal = _run("sa-0-told")
    assert str(host / "delegate-sa-0-told") in goal
    assert "TEMPORARY: it is deleted 3 days after you finish" in goal and "~/<job name>/" in goal


# ── the brief check ──────────────────────────────────────────────────────────

#: The brief whose site was lost on 2026-12-24, shortened.
_LOST = ("Build a showpiece website: an explorable 3D outdoor world in three.js that runs in a desktop browser.",
         "Work under the pool account's unbacked scratch area (never /tmp, nothing large in the home directory). "
         "Self-contained static site. Final answer: hostname, absolute path of the site folder, screenshot paths.")


@pytest.mark.parametrize("goal, context", [
    _LOST,
    ("Render a short film of the bay.", "Work in /tmp/film/out and report the path."),
    ("Write the report file.", "Do not push. Read ~/notes/input.md first."),
    ("Make 3 logos", None),
    ("Build a website. Commit it locally. Do not push.", None),
    ("Build a website", "Save it to /Volumes/fleet-scratch/workspaces/default/t_1/site."),
    ("Build a website", "Save it to ~/.hermes/kanban/boards/b/workspaces/t_1/site."),
    ("Build a website", "Read the notes, the data and the copy in ~/notes/input.md."),
])
def test_a_file_deliverable_without_a_place_is_found(goal, context):
    assert missing_output_location(goal, context)


@pytest.mark.parametrize("goal, context", [
    (_LOST[0], _LOST[1] + " Save everything to ~/JOB_NAME/ on the host you run on and report that path."),
    (_LOST[0], _LOST[1] + " Push it to branch NAME."),
    (_LOST[0], _LOST[1] + " Nothing to keep."),
    ("Build the site under ~/.hermes/var/oneshot/site/.", ""),
    ("Build a website", "Save the site to ~/workspaces/site."),
    ("Build a website", "Read the data and save the site to ~/deliverables/site."),
    ("Build a dashboard video.", "The full brief is /Users/a/briefs/7.md: read it first."),
    ("Build a small video game.", "Work under the scratch area named in the skill."),
    ("Review the pull request that builds the site. Read only.", ""),
    ("Codify how to produce a tracked-change docx.", ""),
    ("Find the exact owner of the company and report with sources.", ""),
    ("", None),
])
def test_other_briefs_pass(goal, context):
    assert missing_output_location(goal, context) is None


def test_the_refusal_covers_pool_bound_tasks_only(monkeypatch):
    lost = {"goal": _LOST[0], "context": _LOST[1]}

    def refusal(mode, *tasks, inherited=False):
        monkeypatch.setattr(dpp, "mode", lambda: mode)
        return dpp.settle_tasks(list(tasks), inherited=inherited)[1]

    said = refusal(dpp.MODE_DEFAULT, {"goal": "count lines"}, lost)
    assert "task 1 asks for files" in said and "~/JOB_NAME/" in said and "3 days" in said
    assert refusal(dpp.MODE_DEFAULT, lost, inherited=True) is None  # a fork: its brief is the conversation
    assert refusal(dpp.MODE_DEFAULT, {**lost, "inherit_context": True}) is None
    assert refusal(dpp.MODE_DEFAULT, {**lost, "results_folder": "site"}) is None  # copied home when it ends
    assert refusal(dpp.MODE_DEFAULT, {**lost, "inherit_context": False}, inherited=True)
    assert refusal(dpp.MODE_DEFAULT, {**lost, "placement": "studio", "studio_reason": "needs the vault"}) is None
    assert refusal(dpp.MODE_OPT_IN, lost) is None
    assert refusal(dpp.MODE_OPT_IN, {**lost, "placement": "pool"})
    assert refusal(dpp.MODE_OFF, {**lost, "placement": "pool"}) is None


def test_delegate_task_refuses_before_any_child_is_built(monkeypatch):
    import agent.subagents.spawn as dt
    monkeypatch.setattr(dpp, "mode", lambda: dpp.MODE_DEFAULT)
    monkeypatch.setattr(dt, "_build_child_agent", lambda *a, **k: pytest.fail("a child was built"))
    out = json.loads(dt.delegate_task(goal=_LOST[0], context=_LOST[1], parent_agent=_Agent(None, depth=0)))
    assert "No child started: task 0 asks for files" in out["error"]
