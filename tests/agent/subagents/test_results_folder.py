"""delegate_task ``results_folder`` (t_2151602b): a child's named files outlive its workspace.

The remote cases run the real find/tar/base64 commands in a LocalEnvironment that stands in for the pool host.
"""
from __future__ import annotations

import io
import json
import os
import shutil
import tarfile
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
    """A pool host whose disk is ``tmp_path/host``."""
    from terminal_backends.local import LocalEnvironment
    request.getfixturevalue("pool")  # its stubs first: the ones below replace two of them
    host = tmp_path / "host"
    host.mkdir()
    monkeypatch.setattr(dpp, "_workspace_for", lambda cid: str(host / f"delegate-{cid}"))
    import hermes_cli.kanban_worker_hosts as kwh
    monkeypatch.setattr(kwh, "prepare_remote_workspace", lambda _h, ws: Path(ws).mkdir())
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
    (workspace,) = pool_host.iterdir()
    shutil.rmtree(workspace)  # the host's sweep, days later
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
    monkeypatch.setattr(dpp, "_mark_workspace", lambda _lease, _until: {"files": 1, "bytes": 1, "whole": True})
    release.set()
    assert _wait_until(lambda: _late_results(parent), timeout=30)
    (late,) = _late_results(parent)
    assert (Path(late["results_folder"]["path"]) / "verdicts.md").read_text() == "v"
    assert "verdicts.md" in parent.steered[-1]
    assert "workspace_left" not in first and late["workspace_left"] in parent.steered[-1]  # t_0aab7067


def test_a_failed_copy_leaves_the_workspace_and_says_where(request, pool_host, monkeypatch):
    monkeypatch.setattr(rf, "_unpack", lambda *_a: (_ for _ in ()).throw(OSError("disk full")))
    entry, _ = _run(_child(placement="pool"), _table)
    (workspace,) = pool_host.iterdir()
    assert (workspace / "kept-results" / "verdicts.md").is_file()
    assert "disk full" in entry["results_folder"]["error"] and str(workspace) in "\n".join(rf.lines(entry))
    assert len(request.getfixturevalue("pool")["release"]) == 1  # the lease itself is still given back


def _too_much(folder):
    (folder / "huge.log").write_bytes(b"x" * 990)
    for i in range(4):
        (folder / f"{i}.md").write_text("v" * (10 + i))
    (folder / "link").symlink_to("/etc/hosts")


def test_a_copy_over_the_limits_keeps_the_small_files_and_names_the_rest(pool_host, monkeypatch):
    monkeypatch.setattr(rf, "MAX_BYTES", 1000)
    monkeypatch.setattr(rf, "MAX_FILES", 3)
    entry, _ = _run(_child(placement="pool"), _too_much)
    report = entry["results_folder"]
    assert sorted(p.name for p in Path(report["path"]).iterdir()) == ["0.md", "1.md", "2.md"]
    assert {"huge.log", "3.md"} <= set(report["not_kept"])
    assert "huge.log" in "\n".join(rf.lines(entry))


def test_a_child_on_this_host_over_the_limits_loses_nothing(monkeypatch):
    monkeypatch.setattr(rf, "MAX_BYTES", 1000)
    monkeypatch.setattr(rf, "MAX_FILES", 3)
    entry, goal = _run(_child(), _too_much)
    report = entry["results_folder"]
    assert {p.name for p in Path(report["path"]).iterdir()} == {"huge.log", "0.md", "1.md", "2.md", "3.md", "link"}
    assert report["file_count"] == 5 and "not_kept_count" not in report and "smallest kept" not in goal
    assert "nothing was deleted" in "\n".join(rf.lines(entry))


def test_a_cut_listing_still_keeps_the_smallest_and_counts_every_file(pool_host, monkeypatch):
    monkeypatch.setattr(rf, "_SCAN_LINES", 3)
    monkeypatch.setattr(rf, "MAX_FILES", 2)

    def _write(folder):
        for i in range(9):
            (folder / f"{i}.log").write_text("x" * (900 - i))
        (folder / "verdicts.md").write_text("v")

    entry, _ = _run(_child(placement="pool"), _write)
    report = entry["results_folder"]
    assert [f["name"] for f in report["files"]] == ["8.log", "verdicts.md"]
    assert report["not_kept_count"] == 8 and "and 7 more" in "\n".join(rf.lines(entry))


def test_two_names_of_one_file_are_both_kept(pool_host):
    def _write(folder):
        (folder / "a.md").write_text("v")
        os.link(folder / "a.md", folder / "b.md")

    entry, _ = _run(_child(placement="pool"), _write)
    assert [(Path(entry["results_folder"]["path"]) / n).read_text() for n in ("a.md", "b.md")] == ["v", "v"]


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


def _archive(path, files, mode="w"):
    with tarfile.open(path, mode) as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return path


def test_an_archive_cannot_write_outside_the_folder(tmp_path):
    top, outside = tmp_path / "top", tmp_path / "escaped.md"
    top.mkdir()
    rf._unpack(_archive(tmp_path / "a.tar", {"./ok.md": b"x", "../escaped.md": b"x"}), top, {"ok.md"})
    assert (top / "ok.md").is_file() and not outside.exists()
    for name in ("../escaped.md", str(outside)):  # asked for by a forged listing
        with pytest.raises(ValueError, match="outside the folder"):
            rf._unpack(_archive(tmp_path / "b.tar", {f"./{name}": b"x"}), top, {name})
        assert not outside.exists()


def test_an_archive_cannot_unpack_past_the_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(rf, "MAX_BYTES", 1000)
    files = {"a.log": b"x" * 600, "b.log": b"x" * 600}
    with pytest.raises(RuntimeError, match="more than 1000 bytes"):
        rf._unpack(_archive(tmp_path / "a.tar", files), tmp_path, set(files))
    with pytest.raises(tarfile.ReadError):
        rf._unpack(_archive(tmp_path / "a.tgz", {"c.log": b"x"}, "w:gz"), tmp_path, {"c.log"})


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
