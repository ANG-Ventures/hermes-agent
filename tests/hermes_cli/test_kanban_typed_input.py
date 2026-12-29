"""D2 X1: exercise typed inputs through the board CLI and tools."""
import argparse
import json
import time

import pytest

from hermes_cli import kanban, kanban_db as kb, kanban_db_attrs as attrs
from hermes_cli import kanban_db_waits as waits, kanban_parser, kanban_pr_gate
from tests.hermes_cli import kanban_records_board as rec
from tools import kanban_tools

PR = "pr_merged:o/r#1"


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = rec.isolate(tmp_path, monkeypatch)
    rec.switch(home, attrs="on", placement="on", waits="on")
    kb.init_db()
    with kb.connect_closing() as conn:
        yield home, conn


@pytest.fixture
def cli(capsys):
    parser = argparse.ArgumentParser()
    kanban_parser.build_parser(parser.add_subparsers())

    def run(*args, error=None):
        rc = kanban.kanban_command(parser.parse_args(["kanban", "--board", "default", *args]))
        out, err = capsys.readouterr()
        if error is None:
            assert rc == 0, err
        else:
            assert rc and error in err, (out, err)
        return out

    return run


def snapshot(conn):
    return [[tuple(row) for row in conn.execute(f"SELECT * FROM {table}")]
            for table in ("tasks", "task_events", "task_waits", "task_attrs", "task_comments", "task_runs")]


def test_create(board, cli):
    _, c = board
    body = "plain body\nsecond line"
    cli("create", "typed", "--body", body, "--requires", "docker")
    tid, saved = c.execute("SELECT id, body FROM tasks").fetchone()
    assert saved == body
    assert [(a.name, a.value, a.source) for a in attrs.read_attrs(c, tid)] == [("requires", "docker", "flag")]


@pytest.mark.parametrize("mode", ["shadow", "off"])
@pytest.mark.parametrize("flag,value", [("--requires", "docker"), ("--host", "ci-a"), ("--reach", "ci-a")])
def test_placement_gate(board, cli, mode, flag, value):
    home, c = board
    rec.switch(home, attrs="on", placement=mode)
    before = snapshot(c)
    cli("create", "typed", flag, value, error="records.placement")
    assert snapshot(c) == before


@pytest.mark.parametrize("mode", ["on", "shadow"])
def test_block(board, cli, mode):
    home, c = board
    rec.switch(home, waits=mode)
    tid = kb.create_task(c, title="park")
    cli("block", tid, "pending", "--wait", PR)
    wait, = waits.open_waits(c, tid)
    assert (wait.kind, wait.target) == ("pr_merged", "o/r#1")
    if mode == "shadow":
        assert kanban_pr_gate._gate_ref_text(wait.reason) == "o/r#1"


@pytest.mark.parametrize("extra", [[PR, "--wait", "card_done:t_123"], ["pr_deployed:o/r#1"]])
def test_shadow_refuses_lossy_inputs(board, cli, extra):
    home, c = board
    rec.switch(home, waits="shadow")
    tid = kb.create_task(c, title="park")
    before = snapshot(c)
    cli("block", tid, "pending", "--wait", *extra, error="records.waits")
    assert snapshot(c) == before


@pytest.mark.parametrize("mode", ["shadow", "off"])
@pytest.mark.parametrize("verb", ["schedule", "open", "close", "tool"])
def test_wait_gate(board, cli, mode, verb):
    home, c = board
    tid = kb.create_task(c, title="park")
    wid = waits.open_wait(c, tid, scope="review", kind="checks", target="o/r#1")
    rec.switch(home, waits=mode)
    before = snapshot(c)
    at = str(int(time.time()) + 3600)
    if verb == "tool":
        data = json.loads(kanban_tools._handle_schedule(dict(task_id=tid, board="default", until=at, wait=[PR])))
        assert "records.waits" in data.get("error", ""), data
    else:
        args = {"schedule": ["schedule", tid, "--at", at, "--wait", PR],
                "open": ["waits", "open", tid, PR], "close": ["waits", "close", str(wid), "--reason", "x"]}
        cli(*args[verb], error="records.waits")
    assert snapshot(c) == before


def test_timed_wake_honours_park_wait(board, cli):
    _, c = board
    tid = kb.create_task(c, title="park")
    at = int(time.time()) + 3600
    cli("schedule", tid, "pending", "--at", str(at), "--wait", PR)
    wait, = waits.open_waits(c, tid)
    assert (wait.kind, wait.target) == ("pr_merged", "o/r#1")
    assert kb.wake_due_scheduled(c, now=at) == []
    assert kb.get_task(c, tid).status == "scheduled"
    cli("waits", "close", str(wait.id), "--reason", "merged")
    assert kb.wake_due_scheduled(c, now=at) == [tid]


def test_verdict(board, cli):
    _, c = board
    tid = kb.create_task(c, title="turn")
    cli("waits", "open", tid, "verdict:o/r#1", error="--on")
    assert not waits.open_waits(c, tid)
    cli("waits", "open", tid, "verdict:o/r#1", "--on", "apollo")
    wait, = waits.open_waits(c, tid)
    assert (wait.scope, wait.on_actor) == ("review", "apollo")
    assert waits.card_turn(c, tid) == wait
