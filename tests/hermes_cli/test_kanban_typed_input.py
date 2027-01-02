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
    origin, _, rest = saved.partition("\n\n")
    assert origin.startswith("origin: ") and rest == body  # byte for byte but the birth certificate every card has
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


def test_edit_and_manage(board, cli):
    home, c = board
    tid = kb.create_task(c, title="edit")
    before = kb.get_task(c, tid).body
    cli("edit", tid, "--requires", "docker=build", "--reach", "ci-a", "--repo", "O/R",
        "--kind", "code", "--scope", "src/a", "--scope", "src/b")
    assert kb.get_task(c, tid).body == before
    assert {(a.name, a.value, a.reason) for a in attrs.read_attrs(c, tid)} == {
        ("requires", "docker", "build"), ("reach", "ci-a", None), ("repo", "o/r", None),
        ("work_kind", "code", None), ("scope_path", "src/a", None), ("scope_path", "src/b", None)}
    cli("attr", "set", tid, "host", "ci-a")
    assert attrs.requirements(c, tid).host == "ci-a"
    cli("attr", "rm", tid, "host", "ci-a")
    assert attrs.requirements(c, tid).host is None
    cli("waits", "open", tid, "overlap:t_123")
    assert waits.open_waits(c, tid)[0].scope == "spawn"
    rec.switch(home, attrs="off", placement="off", waits="off")
    assert "docker" in cli("attr", tid)
    assert "overlap" in cli("waits", tid)
    shown = cli("show", tid)
    assert "docker" in shown and "overlap" in shown
    saved = snapshot(c)
    cli("attr", "rm", tid, "requires", "docker", error="records.placement")
    cli("edit", tid, "--repo", "a/b", error="records.attrs")
    cli("attr", "set", tid, "scope", "src/c", error="records.attrs")
    assert snapshot(c) == saved


def test_studio_and_factory(board, cli, monkeypatch):
    _, c = board
    before = snapshot(c)
    cli("create", "test pin", "--host", "studio", error="Studio")
    monkeypatch.setattr(kb, "factory_intake", lambda: "open")
    monkeypatch.setattr(kb, "_factory_first_cfg", lambda: (True, {"o/r"}))
    cli("create", "implement", "--repo", "o/r", error="factory first")
    assert snapshot(c) == before


def test_tools_and_human_shape(board, monkeypatch):
    from hermes_cli import kanban_human_ask
    home, c = board
    monkeypatch.setattr(kanban_human_ask, "enabled", lambda: True)
    tid = kb.create_task(c, title="tools")
    args = dict(task_id=tid, board="default", reason="pending", kind="needs_input")
    assert "Need:" in json.loads(kanban_tools._handle_block(dict(args, wait=[PR, "ruling:q"])))['error']
    before = snapshot(c)  # existing malformed-question refusal posts a comment
    rec.switch(home, waits="off", attrs="on", placement="shadow")
    assert "records.waits" in json.loads(kanban_tools._handle_block(dict(args, wait=[PR])))['error']
    data = json.loads(kanban_tools._handle_create(dict(title="pin", assignee="coder", board="default",
                                                       requires=["docker"], unhomed=True)))
    assert "records.placement" in data.get("error", ""), data
    assert snapshot(c) == before
    rec.switch(home, waits="shadow")
    assert "records.waits" in json.loads(kanban_tools._handle_block(
        dict(args, wait=[PR], reason="unblock_when: card_done:t_12345678")))['error']
    assert snapshot(c) == before
    rec.switch(home, waits="on")
    result = json.loads(kanban_tools._handle_block(dict(args, wait=[PR, "pr_deployed:o/r#2"])))
    assert not result.get('error'), result
    assert [w.kind for w in waits.open_waits(c, tid)] == ['pr_merged', 'pr_deployed']


def test_reschedule_preserves_wait(board, cli):
    _, c = board
    tid = kb.create_task(c, title="reschedule")
    at = int(time.time()) + 3600
    cli("schedule", tid, "--at", str(at), "--wait", PR)
    cli("schedule", tid, "--at", str(at + 60))
    assert kb.wake_due_scheduled(c, now=at + 60) == []
    assert [w.target for w in waits.open_waits(c, tid)] == ['o/r#1']


def test_event_gate_is_additive(board, cli):
    _, c = board
    tid = kb.create_task(c, title="event", body="unblock_when: event:deploy")
    cli("schedule", tid, "--wait", PR)
    assert {(w.kind, w.target) for w in waits.open_waits(c, tid)} == {("event", "deploy"), ("pr_merged", "o/r#1")}

def test_deferred_deadline(board):
    _, c = board
    tid = kb.create_task(c, title="deferred")
    at = int(time.time()) + 3600
    assert kb.block_task(c, tid, kind="deferred", until=at, reason="unblock_when: " + PR)
    assert kb.wake_due_scheduled(c, now=at) == [tid]


def test_block_additive(board, cli):
    _, c = board
    tid = kb.create_task(c, title="both")
    cli("block", tid, "unblock_when: ruling:approval", "--wait", PR)
    assert {w.kind for w in waits.open_waits(c, tid)} == {"ruling", "pr_merged"}


def test_priority_rollback(board, cli):
    _, c = board
    tid = kb.create_task(c, title="priority")
    before = snapshot(c)
    cli("edit", tid, "--priority", "90", "--host", "studio", error="Studio")
    assert snapshot(c) == before


@pytest.mark.parametrize("kind", ["fix-round", "multi-repo"])
def test_factory_kind(board, cli, monkeypatch, kind):
    monkeypatch.setattr(kb, "factory_intake", lambda: "open")
    monkeypatch.setattr(kb, "_factory_first_cfg", lambda: (True, {"o/r"}))
    cli("create", "follow up", "--repo", "o/r", "--kind", kind)


def test_restore_pin(board, cli):
    _, c = board
    tid = kb.create_task(c, title="pin", body="host: ci-a")
    assert attrs.requirements(c, tid).host == "ci-a"
    cli("edit", tid, "--host", "ci-b")
    assert attrs.requirements(c, tid).host == "ci-b"
    cli("attr", "rm", tid, "host", "ci-b")
    assert attrs.requirements(c, tid).host == "ci-a"


def test_reason_redaction(board, monkeypatch):
    _, c = board
    monkeypatch.setattr(kanban_tools, "_redact", lambda x: x.replace("sensitive", "masked"))
    data = json.loads(kanban_tools._handle_create(dict(title="redaction", assignee="coder", board="default",
                                                       requires=["docker=sensitive"], unhomed=True)))
    assert not data.get("error"), data
    assert c.execute("SELECT reason FROM task_attrs WHERE name='requires'").fetchone()[0] == "masked"

def test_parent_rows(board):
    _, c = board
    parent = kb.create_task(c, title="parent", typed_attrs=kb.card_flags({"requires": "docker"}))
    child = kb.create_task(c, title="child", parents=[parent])
    assert "docker" in [a.value for a in attrs.read_attrs(c, child, "requires")]


def test_reschedule_identity(board, cli):
    _, c = board
    tid = kb.create_task(c, title="reschedule")
    at = int(time.time()) + 3600
    cli("schedule", tid, "--at", str(at))
    wid = cli("waits", "open", tid, "ruling:q", "--on", "apollo").strip()
    cli("schedule", tid, "--at", str(at + 60))
    assert [(str(w.id), w.on_actor) for w in waits.open_waits(c, tid) if w.kind == 'ruling'] == [(wid, 'apollo')]
    waits.reconcile(c, [tid])
    assert [(str(w.id), w.on_actor) for w in waits.open_waits(c, tid) if w.kind == 'ruling'] == [(wid, 'apollo')]
    cli("waits", "close", wid, "--reason", "answered")
    waits.reconcile(c, [tid])
    assert not waits.open_waits(c, tid)


def test_discord_page(board, monkeypatch):
    _, c = board
    monkeypatch.setattr(kb, "format_origin_line", lambda *a, **k: "origin: discord (123456789012345678) · session test")
    for title, fields in [("ordinary", {}), ("typed", {"requires": "docker"})]:
        tid = kb.create_task(c, title=title, session_id="test", typed_attrs=kb.card_flags(fields))
        assert kb.block_task(c, tid, kind="needs_input", reason="question")
        assert tid in [item["task_id"] for item in kb.needs_input_page_candidates(c, min_priority=1)]


def test_review_reconcile(board, cli):
    _, c = board
    tid = kb.create_task(c, title="turn")
    cli("waits", "open", tid, "verdict:o/r#1", "--on", "apollo")
    before = waits.card_turn(c, tid)
    assert before
    waits.reconcile(c, [tid])
    assert waits.card_turn(c, tid) == before


def test_schedule_again_without_gate(board, cli):
    _, c = board
    tid = kb.create_task(c, title="again")
    cli("schedule", tid, "--at", str(int(time.time()) + 3600))
    before = snapshot(c)
    cli("schedule", tid, "--wait", PR, error="needs --at")
    assert snapshot(c) == before


def test_child_page(board, monkeypatch):
    _, c = board
    with monkeypatch.context() as m:
        m.setattr(kb, "format_origin_line", lambda *a, **k: "origin: discord (123456789012345678) · session test")
        parent = kb.create_task(c, title="typed", session_id="test", typed_attrs=kb.card_flags({"requires": "docker"}))
    child = kb.create_task(c, title="child", parents=[parent], parents_kind="derived-from")
    assert kb.block_task(c, child, kind="needs_input", reason="question")
    assert child in [item["task_id"] for item in kb.needs_input_page_candidates(c, min_priority=1)]


def test_factory_existing(board, cli, monkeypatch):
    _, c = board
    tid = kb.create_task(c, title="existing", body="Repo: o/r")
    monkeypatch.setattr(kb, "factory_intake", lambda: "open")
    monkeypatch.setattr(kb, "_factory_first_cfg", lambda: (True, {"o/r"}))
    cli("edit", tid, "--requires", "docker")
    cli("attr", "set", tid, "reach", "ci-a")


def test_override_typed(board, cli, monkeypatch):
    from hermes_cli import kanban_requires_words as words
    _, c = board
    monkeypatch.setattr(words, "refusal", lambda body: "bad word" if "xword" in (body or "") else None)
    monkeypatch.setattr(words, "unknown_words", lambda body, cmap: ["xword"] if "xword" in (body or "") else [])
    cli("create", "override", "--requires", "xword", "--requires-unknown-ok", "test reason")
    tid, = c.execute("SELECT id FROM tasks").fetchone()
    assert c.execute("SELECT count(*) FROM task_events WHERE kind=?", (words.OVERRIDE_EVENT,)).fetchone()[0] == 1
    cli("edit", tid, "--requires", "docker")
    cli("edit", tid, "--requires", "xword2", "--requires-unknown-ok", "test reason")
    assert c.execute("SELECT count(*) FROM task_events WHERE kind=?", (words.OVERRIDE_EVENT,)).fetchone()[0] == 2

def test_retired_and_studio_overrides(board, cli, monkeypatch):
    from hermes_cli import kanban_retired_repo as retired, kanban_studio_browser_pin as studio
    _, c = board
    monkeypatch.setattr(retired, "dead_aliases", lambda: {"old/r": "new/r"})
    monkeypatch.setattr(studio, "enabled", lambda: True)
    tid = kb.create_task(c, title="operator")
    cli("edit", tid, "--repo", "old/r", error="retired-repo")
    cli("edit", tid, "--repo", "old/r", "--retired-repo-ok", "upstream fork")
    assert c.execute("SELECT count(*) FROM task_comments WHERE body LIKE '%upstream fork%'").fetchone()[0] == 1
    cli("edit", tid, "--requires", "studio-host", error="studio-pin")
    cli("edit", tid, "--requires", "studio-host", "--studio-pin-ok", "ssh cannot: an operator step there")
    assert c.execute("SELECT count(*) FROM task_events WHERE kind=?", (studio.OVERRIDE_EVENT,)).fetchone()[0] == 1
