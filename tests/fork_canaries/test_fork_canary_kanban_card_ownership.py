"""Fork canary K12: a card id alone finds the card's board, and the card shows and cleans up all it owns.

Every test goes through the registered ``kanban_*`` tool or the real ``kanban`` command line.

* ``_board``: a tool call that names only a card id reaches that card's board; an unknown board is refused.
* ``_target_file``: a write to a board file enrolled for Linear, but absent from the config, reports ``repair``.
* ``_cmd_show`` lists the notifications the notify filter withheld (JSON and text).
* ``_handle_show`` returns the closed card's artifact pointer as a list.
* ``_cleanup_workspace`` (on completion) and ``_gc_remove_workspaces`` remove the directory on the pool host
  that ran the card.

``_recovered_show`` is covered by
``test_kanban_linear_cli_recovery.py::test_config_only_rebuild_shows_confirmed_migrated_records``.

RED: replace the producer call in each of those functions with what upstream has (the current board, no
target mark, no section, the raw column, no remote host).
"""
from __future__ import annotations

import functools
import json
import os
import subprocess
from pathlib import Path

import pytest

from tools import kanban_tools  # noqa: F401  (registers the kanban_* tools)
from tools.registry import registry
from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_worker_pool as kwp
from tests.fork_canaries._kanban_dispatcher_rig import empty_home


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = empty_home(tmp_path, monkeypatch, "HERMES_SESSION", "HERMES_PROFILE")
    kb.init_db()
    kb.create_board("second")
    return home


def _tool(name: str, **args) -> dict:
    return json.loads(registry.dispatch(name, args))


def _card(board: str, **kw) -> str:
    with kb.connect_closing(board=board) as conn:
        return kb.create_task(conn, title=kw.pop("title", f"card on {board}"), assignee="worker", **kw)


def test_a_card_id_alone_reaches_the_board_that_holds_the_card(home):
    card = _card("second")
    shown = _tool("kanban_show", task_id=card)
    assert "error" not in shown, shown
    assert shown["task"]["title"] == "card on second"
    assert _tool("kanban_comment", task_id=card, body="found you")["ok"] is True
    with kb.connect_closing(board="second") as conn:
        assert [c.body for c in kb.list_comments(conn, card)] == ["found you"]


def test_an_unknown_board_is_refused_and_not_created(home):
    card = _card("default")
    assert "board 'typo' does not exist" in _tool("kanban_comment", task_id=card, body="x", board="typo")["error"]
    assert not kb.board_exists("typo")


def test_a_tool_write_to_an_enrolled_but_unconfigured_board_reports_repair(home):
    from hermes_cli import kanban_linear_out as lo

    (home / "config.yaml").write_text(
        "kanban:\n  backend:\n    boards:\n      default: linear\n  linear:\n    boards:\n      default:\n"
        "        namespace: canary-ns\n        team_id: team\n        workspace_id: org\n", encoding="utf-8")
    card = _card("second")
    with kb.connect_closing(board="second") as conn:
        lo.enroll(conn, "canary-ns", board="second")
    answer = _tool("kanban_comment", task_id=card, body="synthetic note")
    assert answer["ok"] is True
    assert answer.get("linear") == {"status": lo.PENDING, "reason": lo.REFUSE_REPAIR}


def test_show_lists_the_notifications_that_were_withheld(home):
    card = _card("default")
    with kb.connect_closing(board="default") as conn, kb.write_txn(conn):
        kb._append_event(conn, card, "notify_suppressed", {
            "event_id": 41, "kind": "completed", "reason": "own_close", "path": "notifier", "actor": "apollo"})
    shown = json.loads(kc.run_slash(f"--board default show {card} --json"))
    (row,) = shown["withheld_notifications"]
    assert (row["event_id"], row["kind"], row["reason"], row["actor"]) == (41, "completed", "own_close", "apollo")
    text = kc.run_slash(f"--board default show {card}")
    assert "Withheld notifications (1):" in text
    assert "completed #41 withheld: own_close (notifier, by apollo)" in text


def test_a_closed_card_shows_what_it_produced(home):
    card = _card("default")
    url = "https://example.invalid/report/7"
    with kb.connect_closing(board="default") as conn:
        assert kb.complete_task(conn, card, summary=f"report at {url}")
    assert _tool("kanban_show", task_id=card)["task"]["artifact_pointer"] == [url]


@pytest.fixture
def pool_host(home, tmp_path, monkeypatch):
    """A pool host whose disk is ``tmp_path/pool-disk``: the ssh payload runs for real against that tree."""
    fleet = home / "fleet"
    fleet.mkdir()
    (fleet / kwp.ROLES_FILE).write_text(json.dumps({"schema": 1, "hosts": {
        "pool-a": {"roles": {"kanban-worker": {}}, "state": "active"}}}), encoding="utf-8")
    (fleet / kwp.SIDECAR_FILE).write_text(json.dumps({
        "schema": 1, "ssh_user": "worker", "ssh_identity": "/k/worker", "priority": ["pool-a"],
        "profiles": ["worker"], "hosts": {"pool-a": {"enabled": True, "absence": "optional"}}}), encoding="utf-8")
    disk = tmp_path / "pool-disk"
    root = str(kb.workspaces_root("default"))
    real_run = subprocess.run

    def run(argv, *args, **kwargs):
        if not (isinstance(argv, list) and argv and argv[0] == "ssh"):
            return real_run(argv, *args, **kwargs)
        assert "worker@pool-a" in argv, argv
        assert root in argv[-1], f"the payload names no workspace, so it is not run: {argv[-1]}"
        remote = argv[-1].replace(root, str(disk))
        proc = real_run(["sh", "-c", remote], env={**os.environ, "FLEET_WORKER_SESSION": "1"}, **kwargs)
        proc.stdout = proc.stdout.replace(str(disk), root)  # gc's probe answers by path
        return proc

    monkeypatch.setattr(subprocess, "run", run)
    # gc's probe binds its default runner at import, so the patch above does not reach it
    monkeypatch.setattr(kwp, "probe_host", functools.partial(kwp.probe_host, runner=run))
    return disk, root


def _ran_on_pool_host(card: str, pool_host) -> Path:
    disk, root = pool_host
    there = disk / card
    (there / "build").mkdir(parents=True)  # gc asks the host first and skips a tree with nothing in it
    (Path(root) / card).mkdir(parents=True)  # the dispatcher host's empty placeholder
    with kb.connect_closing(board="default") as conn:
        claimed = kb.claim_task(conn, card)
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET workspace_path = ? WHERE id = ?", (f"{root}/{card}", card))
            conn.execute("UPDATE task_runs SET host = 'pool-a' WHERE id = ?", (claimed.current_run_id,))
    return there


def test_completion_removes_the_workspace_on_the_pool_host(home, pool_host):
    card = _card("default")
    there = _ran_on_pool_host(card, pool_host)
    with kb.connect_closing(board="default") as conn:
        assert kb.complete_task(conn, card, summary="done")
    assert not there.exists(), "the finished card's directory was left on the pool host"


def test_gc_removes_an_archived_card_s_workspace_on_the_pool_host(home, pool_host):
    card = _card("default")
    there = _ran_on_pool_host(card, pool_host)
    with kb.connect_closing(board="default") as conn, kb.write_txn(conn):
        conn.execute("UPDATE task_runs SET status = 'done', ended_at = started_at WHERE task_id = ?", (card,))
        conn.execute("UPDATE tasks SET status = 'archived', claim_lock = NULL, claim_expires = NULL, "
                     "current_run_id = NULL WHERE id = ?", (card,))
    assert "GC complete:" in kc.run_slash("--board default gc")
    assert not there.exists(), "gc left the archived card's directory on the pool host"
