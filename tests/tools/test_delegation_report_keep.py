"""A finished pool child's report outlives its workspace: it is attached to the delegation's own card (t_f993fc63).
ssh is a local shell here: the scripts that run on the pool host are the real ones."""
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from agent.delegation_context import delegated_child_context
from tests.tools import test_delegation_unit_worker as units
from tests.tools.test_delegation_unit_worker import _card, _parent, _record
from tools import delegate_pool_placement as dpp
from tools import delegation_report_keep as keep
from tools import delegation_unit_worker as duw


home, unit = units.home, units.unit  # fixtures


@pytest.fixture
def lease(tmp_path, monkeypatch):
    import hermes_cli.kanban_worker_pool as kwp
    monkeypatch.setattr(kwp, "_ssh_argv", lambda _host, cmd: ["sh", "-c", cmd])
    ws = tmp_path / "pool" / "delegate-sa-0-read"
    (ws / "repro").mkdir(parents=True)
    (ws / "REPORT.md").write_text("two faults\n")
    (ws / "repro" / "case1.py").write_text("print(1)\n")
    (ws / "notes.txt").write_text("not named\n")
    return dpp.PoolLease(host="gpu-box", reservation_id="r", env_key="k", workspace=str(ws), values={}, pool_host=object())


@pytest.fixture
def kept(monkeypatch, tmp_path):
    """A keeper that writes to a directory; what it was given."""
    got = {}

    def _keeper(name, data):
        got[name] = data
        return str(tmp_path / "kept" / Path(name).name)

    monkeypatch.setattr(keep, "file_keeper", _keeper)
    return got


def _attachments(task_id):
    from hermes_cli import kanban_db as kb
    with kb.connect_closing(board="delegations") as conn:
        return kb.list_attachments(conn, task_id)


@pytest.mark.parametrize("nested", [False, True])
def test_the_report_is_readable_after_the_folder_is_pruned(unit, lease, nested, monkeypatch):
    from hermes_cli import kanban_db as kb
    monkeypatch.setenv("HERMES_KANBAN_DB", str(kb.kanban_db_path(board="delegations")))  # the dispatcher's only board pin
    monkeypatch.delenv("HERMES_KANBAN_BOARD")
    message = f"Two faults. Full text in `{lease.workspace}/REPORT.md`, run repro/case1.py:3."

    def factory(_record_, _parent_):
        def runner():
            if nested:  # a grandchild ends inside its parent's turn, where the board is fenced
                with delegated_child_context("child"):
                    left = dpp.hand_back(lease, message)
            else:
                left = dpp.hand_back(lease, message)
            child = {"task_index": 0, "status": "completed", "summary": message, "workspace_left": left}
            return {"status": "completed", "summary": "s", "results": [child]}
        return runner

    assert duw.run(runner_factory=factory, parent_factory=_parent) == 0
    assert _card(unit.task_id).status == "done"
    shutil.rmtree(lease.workspace)

    assert (kb.board_dir("delegations") / "attachments" / unit.task_id / "REPORT.md").is_file()
    stored = {a.filename: Path(a.stored_path) for a in _attachments(unit.task_id)}
    assert {n: p.read_text() for n, p in stored.items()} == {"REPORT.md": "two faults\n", "case1.py": "print(1)\n"}
    event = [e for e in _record(unit.did)["outbox"] if e["type"] == "async_delegation"][0]["payload"]
    line = event["results"][0]["workspace_left"]
    assert "REPORT KEPT" in line and "FILES LEFT on gpu-box" in line
    assert f"REPORT.md, case1.py in {stored['REPORT.md'].parent}/" in line
    # what a worker on a pool host runs: the printed command, with ssh as a local shell
    printed = re.search(r"ssh -n \S+ '(.+?)'\)", line).group(1)
    assert subprocess.run(["sh", "-c", printed], capture_output=True, text=True).stdout == "two faults\n"
    assert keep.file_keeper is None


def test_only_files_inside_the_folder_are_read(lease, kept, tmp_path):
    outside = tmp_path / "id_key"
    outside.write_text("secret")
    (Path(lease.workspace) / "link.txt").symlink_to(outside)
    dpp.hand_back(lease, f"See {outside}, ../../id_key, link.txt, repro/, missing.md and notes.txt.")
    assert set(kept) == {"REPORT.md", "notes.txt"}


def test_a_report_one_folder_down_is_found_and_names_are_read_from_there(lease, kept):
    ws = Path(lease.workspace)
    (ws / "REPORT.md").unlink()
    (ws / "clone" / ".git").mkdir(parents=True)
    (ws / "clone" / "docs").mkdir()
    (ws / "clone" / "docs" / "REPORT.md").write_text("the repository's own")
    (ws / "work" / "out").mkdir(parents=True)
    (ws / "work" / "REPORT.md").write_text("mine")
    (ws / "work" / "out" / "rows.json").write_text("[]")
    dpp.hand_back(lease, f"The full thing is in `{ws}/work`: `REPORT.md`, `out/rows.json` (every row).")
    assert kept == {"work/REPORT.md": b"mine", "work/out/rows.json": b"[]"}


def test_the_size_cap_is_for_all_files_and_names_what_it_dropped(lease, kept, monkeypatch):
    monkeypatch.setattr(keep, "MAX_BYTES", 2_000_000)
    (Path(lease.workspace) / "film.mp4").write_bytes(b"x" * 1_999_995)
    line = dpp.hand_back(lease, "film.mp4 and notes.txt")
    assert set(kept) == {"REPORT.md", "notes.txt"}
    assert "Not copied (over 2 MB or 20 files): film.mp4." in line


def test_no_card_or_no_report_changes_nothing(lease, kept, monkeypatch):
    (Path(lease.workspace) / "REPORT.md").unlink()
    assert dpp.hand_back(lease, "done, 2.5 s").startswith("FILES LEFT")
    (Path(lease.workspace) / "REPORT.md").write_text("r")
    monkeypatch.setattr(keep, "file_keeper", None)
    assert dpp.hand_back(lease, "done").startswith("FILES LEFT")
    assert kept == {}


def test_a_copy_that_fails_is_said_and_keeps_the_result(lease, monkeypatch):
    def _full(_name, _data):
        raise OSError("disk full")
    monkeypatch.setattr(keep, "file_keeper", _full)
    line = dpp.hand_back(lease, "done")
    assert line.startswith("REPORT NOT COPIED from gpu-box (OSError)") and "FILES LEFT on gpu-box" in line


def test_a_run_child_hands_its_final_message_over(kept, monkeypatch):
    import agent.subagents.spawn as dt
    from tests.tools.test_delegate_late_completion import _Agent
    seen = []
    monkeypatch.setattr(dt, "hand_back", lambda lease, message=None: seen.append(message))
    parent = _Agent(None, depth=0)
    done = {"final_response": "read out/rows.json", "completed": True, "api_calls": 1}
    dt._run_single_child(0, "goal", _Agent("sa-0-msg", parent=parent, behavior=lambda self: done), parent)
    assert seen == ["read out/rows.json"]
