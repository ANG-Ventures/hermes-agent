"""delegate_task ``results_folder`` (t_2151602b): a child's named files outlive its workspace.

The remote cases run the real find/tar/base64 commands in a LocalEnvironment that stands in for the pool host.
"""
from __future__ import annotations

import json
import os
import shutil
import threading
import time
import types
from pathlib import Path

import pytest

from agent.completion_notices.rendering import _format_batch_delegation
from agent.subagents import live_log, results_folder as rf
from tests.tools.test_delegate_late_completion import (
    _Agent, _clean_registry, _late_results, _wait_until, fleet_home,
)
from tests.tools.test_delegate_pool_placement import pool
from tools import delegate_pool_placement as dpp

pytestmark = pytest.mark.usefixtures("fleet_home")


@pytest.fixture
def pool_host(request, tmp_path, monkeypatch):
    """A pool host whose disk is ``tmp_path/host``: release really deletes the leased workspace."""
    from terminal_backends.local import LocalEnvironment
    request.getfixturevalue("pool")  # its stubs first: the ones below replace two of them
    host = tmp_path / "host"
    host.mkdir()
    monkeypatch.setattr(dpp, "_workspace_for", lambda cid: str(host / f"delegate-{cid}"))
    import hermes_cli.kanban_worker_hosts as kwh
    monkeypatch.setattr(kwh, "prepare_remote_workspace", lambda _h, ws: Path(ws).mkdir())
    monkeypatch.setattr(dpp, "_remove_workspace", lambda lease: shutil.rmtree(lease.workspace))
    env = LocalEnvironment(cwd=str(host), timeout=30)
    monkeypatch.setattr(rf, "_env", lambda _task_id: env)
    yield host
    env.cleanup()


def _run(agent, write=None, fail=False):
    """One child through the real ``_run_single_child``; *write* gets the folder its goal names."""
    from agent.subagents.spawn import _run_single_child
    seen = {}

    def _conversation(**kw):
        seen["goal"] = kw["user_message"]
        if "[results folder]" in seen["goal"]:
            folder = Path(seen["goal"].split("must keep under ")[1].split(" (create")[0])
            folder.mkdir(parents=True, exist_ok=True)
            if write:
                write(folder)
        if fail:
            raise RuntimeError("boom")
        return {"final_response": "ok", "completed": True, "api_calls": 1, "messages": []}

    agent.run_conversation = _conversation
    return _run_single_child(0, "probe the gate", agent, _Agent(None, depth=0)), seen["goal"]


def _child(name="gate-reader", placement=None):
    child = _Agent("sa-0-results")
    if name:
        child._delegate_results_name = name
    if placement:
        child._delegate_placement = placement
    return child


def _table(folder):
    (folder / "sub dir").mkdir()
    (folder / "verdicts.md").write_text("| case | verdict |\n")
    (folder / "sub dir" / "it's.bin").write_bytes(bytes(range(256)))


def test_a_pool_childs_files_survive_its_deleted_workspace(pool_host):
    entry, _ = _run(_child(placement="pool"), _table)
    assert list(pool_host.iterdir()) == []  # the workspace went, as before
    report = entry["results_folder"]
    kept = Path(report["path"])
    assert (kept / "verdicts.md").read_text() == "| case | verdict |\n"
    assert (kept / "sub dir" / "it's.bin").read_bytes() == bytes(range(256))
    assert report["file_count"] == 2 and "error" not in report
    text = _format_batch_delegation({"results": [entry], "goals": ["probe"]}, "d1", time.time())
    assert str(kept) in text and "verdicts.md (" in text


def test_files_of_a_failed_child_are_kept(pool_host):
    entry, _ = _run(_child(placement="pool"), _table, fail=True)
    assert entry["status"] == "error" and entry["results_folder"]["file_count"] == 2


def test_a_late_childs_files_reach_its_late_result(pool_host, monkeypatch):
    from agent.subagents import spawn
    monkeypatch.setattr("agent.subagents.child_run._get_child_timeout", lambda: 0.2)
    release = threading.Event()

    def _conversation(**kw):
        folder = Path(kw["user_message"].split("must keep under ")[1].split(" (create")[0])
        folder.mkdir()
        (folder / "verdicts.md").write_text("v")
        release.wait(20)
        return {"final_response": "ok", "completed": True, "api_calls": 1, "messages": []}

    parent, child = _Agent(None, depth=0), _child(placement="pool")
    child.run_conversation = _conversation
    first = spawn._run_single_child(0, "probe the gate", child, parent)
    assert first["status"] == spawn.TIMED_OUT_RUNNING and "results_folder" not in first
    release.set()
    assert _wait_until(lambda: _late_results(parent), timeout=30)
    (late,) = _late_results(parent)
    assert (Path(late["results_folder"]["path"]) / "verdicts.md").read_text() == "v"
    assert "verdicts.md" in parent.steered[-1]


def test_a_failed_copy_leaves_the_workspace_and_says_where(request, pool_host, monkeypatch):
    monkeypatch.setattr(rf, "_unpack", lambda *_a: (_ for _ in ()).throw(OSError("disk full")))
    entry, _ = _run(_child(placement="pool"), _table)
    (workspace,) = pool_host.iterdir()
    assert (workspace / "kept-results" / "verdicts.md").is_file()
    assert "disk full" in entry["results_folder"]["error"] and str(workspace) in "\n".join(rf.lines(entry))
    assert len(request.getfixturevalue("pool")["release"]) == 1  # the lease itself is still given back


@pytest.mark.parametrize("placement", [None, "pool"])
def test_limits_keep_the_small_files_and_name_the_rest(pool_host, monkeypatch, placement):
    monkeypatch.setattr(rf, "MAX_BYTES", 1000)
    monkeypatch.setattr(rf, "MAX_FILES", 3)

    def _write(folder):
        (folder / "huge.log").write_bytes(b"x" * 990)
        for i in range(4):
            (folder / f"{i}.md").write_text("v" * (10 + i))
        (folder / "link").symlink_to("/etc/hosts")

    entry, _ = _run(_child(placement=placement), _write)
    report = entry["results_folder"]
    assert sorted(p.name for p in Path(report["path"]).iterdir()) == ["0.md", "1.md", "2.md"]
    assert {"huge.log", "3.md"} <= set(report["not_kept"])
    assert "huge.log" in "\n".join(rf.lines(entry))


def test_a_child_on_this_host_writes_into_the_kept_folder():
    entry, goal = _run(_child(), _table)
    assert entry["results_folder"]["path"] in goal and entry["results_folder"]["file_count"] == 2


def test_a_child_that_wrote_nothing_says_so(pool_host):
    entry, _ = _run(_child(placement="pool"))
    assert entry["results_folder"]["file_count"] == 0
    assert "wrote no file" in "\n".join(rf.lines(entry))


def test_a_task_that_names_none_is_unchanged(pool_host):
    entry, goal = _run(_child(name=None, placement="pool"))
    assert "results_folder" not in entry and "[results folder]" not in goal
    assert not rf.root().exists() and rf.lines(entry) == []


def test_an_archive_cannot_write_outside_the_folder(tmp_path):
    import io
    import tarfile
    archive, top = tmp_path / "a.tar", tmp_path / "top"
    top.mkdir()
    with tarfile.open(archive, "w") as tar:
        for name in ("./ok.md", "../escaped.md"):
            info = tarfile.TarInfo(name)
            info.size = 1
            tar.addfile(info, io.BytesIO(b"x"))
    rf._unpack(archive, top, {"ok.md"})
    assert (top / "ok.md").is_file() and not (tmp_path / "escaped.md").exists()


@pytest.mark.parametrize("name", ["../x", "/abs", "a/b", ".hidden", "x" * 65, 7])
def test_a_path_is_refused_before_any_child_starts(name):
    from agent.subagents.spawn import delegate_task
    out = json.loads(delegate_task(tasks=[{"goal": "probe the gate", "results_folder": name}], parent_agent=_Agent(None, depth=0)))
    assert "results_folder must be a plain name" in out["error"]


def test_the_name_reaches_the_built_child():
    from agent.subagents.spawn import _attach_placement
    child = types.SimpleNamespace()
    _attach_placement(child, {"goal": "g", "results_folder": "gate-reader"})
    assert child._delegate_results_name == "gate-reader"


def test_old_folders_are_pruned_at_the_next_dispatch(tmp_path):
    old, new = rf.root(tmp_path) / "old", rf.root(tmp_path) / "new"
    for folder in (old, new):
        folder.mkdir(parents=True)
    then = time.time() - (rf.KEEP_DAYS + 1) * 86400
    os.utime(old, (then, then))
    live_log.create_live_transcripts([{"goal": "g"}], home=tmp_path)
    assert not old.exists() and new.exists()
