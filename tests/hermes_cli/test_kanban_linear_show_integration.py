"""Linear cold recovery: the stage reader injected into the REAL CLI ``show`` and worker ``kanban_show`` (t_97c5d175).

Invented public fixtures only: no Linear, no network, no live board. Every stage is written by the real
:func:`stage_batch` into ``tmp_path``; the CLI runs through the ordinary ``kanban`` argparse tree and
``kanban_command``; the worker runs through the registered ``_handle_show`` (its unknown-argument wrapper included).
No store class or reader is replaced. A process audit hook records every file open, sqlite connect, socket and
subprocess while a staged handler runs; a real operational board and ``kanban-archive.db`` decoys sit beside it.
Expected values are literals written here, not the module's own output.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import inspect
import json
import os
import sqlite3
import sys
import urllib.parse
from pathlib import Path

import pytest

from tools import kanban_tools as kt
from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_linear_show as kls
from hermes_cli.kanban_linear_edges import RelationRecord
from hermes_cli.kanban_linear_identity import MigrationBinding, ScopedIssue
from hermes_cli.kanban_linear_intake import Enrollment, candidate_task_id
from hermes_cli.kanban_linear_show import StageShowReader
from hermes_cli.kanban_linear_stage import stage_batch

ENR = Enrollment(enrollment_id="enr-show", workspace_id="ws-show", team_id="team-show")
SCOPE = ("enr-show", "ws-show", "team-show")
U1 = "00000000-0000-4000-8000-0000000000a1"   # native, hostile title, CRLF body
U2 = "00000000-0000-4000-8000-0000000000a2"   # migrated, NULL body
U3 = "00000000-0000-4000-8000-0000000000a3"   # native, empty title and empty body
LEGACY = "t_5a5a5a5a"
T1, T3 = candidate_task_id(ENR, U1), candidate_task_id(ENR, U3)

HOSTILE_TITLE = "Ünï ✓ \x1b[31mred\x1b[0m \u202eevil\u202c \x07bell"
BODY = "Steps:\r\n- one ✓\r\n\r\n漢字 🚀\u00a0nbsp\ttab trailing  \r\n"
TEXTS = {U1: (HOSTILE_TITLE, BODY), U2: ("Legacy beta", None), U3: ("", "")}
ISSUES = (ScopedIssue(*SCOPE, U1, "native"), ScopedIssue(*SCOPE, U2, "migrated"), ScopedIssue(*SCOPE, U3, "native"))
BINDINGS = (MigrationBinding(*SCOPE, U2, LEGACY),)


def rec(parent, child, kind, revision, present):
    return RelationRecord("ws-show", "team-show", parent, child, kind, revision, present)


RECORDS = (
    rec(U1, U2, "blocks", 1, True), rec(U1, U2, "derived-from", 1, True),      # one parent, two active kinds
    rec(U3, U2, "after-merge", 1, True), rec(U3, U2, "after-merge", 2, False),  # removed: excluded
    rec(U2, U3, "blocks", 1, True),
)

UNAVAILABLE = sorted([
    "approval", "attachments", "comments", "diagnostics", "events", "home", "latest_review", "notifications",
    "placement", "runs", "unsatisfied_parents", "worker_context",
    "task.artifact_pointer", "task.boomerang_wake", "task.completed_at", "task.completion_contract",
    "task.created_at", "task.created_by", "task.current_run_id", "task.last_failure_error", "task.model_override",
    "task.priority", "task.provider_override", "task.reasoning_effort", "task.result", "task.started_at",
    "task.tenant", "task.workspace_kind", "task.workspace_path",
])
ENR_META = {"enrollment_id": "enr-show", "workspace_id": "ws-show", "team_id": "team-show"}
EXPECTED_LEGACY = {
    "schema": "linear-stage-show/1",
    "task": {"id": LEGACY, "title": "Legacy beta", "body": None, "status": "blocked", "assignee": None},
    "stage": {"issue_id": U2, "origin": "migrated", "enrollment": ENR_META},
    "parents": sorted([T1]),
    "children": [T3],
    "parent_links": [{"id": T1, "kind": "blocks"}, {"id": T1, "kind": "derived-from"}],
    "child_links": [{"id": T3, "kind": "blocks"}],
    "unavailable": UNAVAILABLE,
}
EXPECTED_T1 = {
    "schema": "linear-stage-show/1",
    "task": {"id": T1, "title": HOSTILE_TITLE, "body": BODY, "status": "blocked", "assignee": None},
    "stage": {"issue_id": U1, "origin": "native", "enrollment": ENR_META},
    "parents": [], "children": [LEGACY],
    "parent_links": [],
    "child_links": [{"id": LEGACY, "kind": "blocks"}, {"id": LEGACY, "kind": "derived-from"}],
    "unavailable": UNAVAILABLE,
}
EXPECTED_T3 = {
    "schema": "linear-stage-show/1",
    "task": {"id": T3, "title": "", "body": "", "status": "blocked", "assignee": None},
    "stage": {"issue_id": U3, "origin": "native", "enrollment": ENR_META},
    "parents": [LEGACY], "children": [],
    "parent_links": [{"id": LEGACY, "kind": "blocks"}],
    "child_links": [],
    "unavailable": UNAVAILABLE,
}
CASES = [(LEGACY, EXPECTED_LEGACY), (T1, EXPECTED_T1), (T3, EXPECTED_T3)]


# --- recorder: every file open, sqlite connect, socket and subprocess while a staged handler runs ---------------

class _Recorder:
    active = False
    events: list = []


def _audit(event, args):
    if not _Recorder.active:
        return
    if event in ("open", "os.open") or event.startswith(("sqlite3.", "socket.", "subprocess.", "os.exec",
                                                           "os.posix_spawn", "os.remove", "os.rename",
                                                           "os.replace", "os.mkdir", "shutil.")):
        _Recorder.events.append((event, args))


sys.addaudithook(_audit)


@contextlib.contextmanager
def recording():
    _Recorder.events = []
    saved, sys.dont_write_bytecode = sys.dont_write_bytecode, True   # a first lazy import's .pyc is not the handler
    _Recorder.active = True
    try:
        yield _Recorder.events
    finally:
        _Recorder.active = False
        sys.dont_write_bytecode = saved


def _is_write_open(event, args):
    if event == "open":
        mode, flags = args[1], args[2]
        if isinstance(mode, str) and any(c in mode for c in "wax+"):
            return True
        return isinstance(flags, int) and bool(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC))
    return False


def assert_only_stage_read(events, stage, home):
    connects = [a for e, a in events if e == "sqlite3.connect"]
    assert connects == [("file:" + urllib.parse.quote(os.path.realpath(stage)) + "?mode=ro",)]
    assert not [e for e, _ in events if e.startswith(("socket.", "subprocess.", "os.exec", "os.posix_spawn",
                                                       "os.remove", "os.rename", "os.replace", "os.mkdir",
                                                       "shutil."))]
    assert not [(e, a) for e, a in events if _is_write_open(e, a)]
    opened = [str(a[0]) for e, a in events if e == "open" and isinstance(a[0], (str, bytes, os.PathLike))]
    assert not [p for p in opened if str(home) in p or "kanban-archive" in p or p.endswith(".db")]


# --- fixtures -----------------------------------------------------------------------------------------------------

def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _tree(root: Path) -> dict:
    return {str(p.relative_to(root)): (_digest(p) if p.is_file() else "dir") for p in sorted(root.rglob("*"))}


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A real operational board (one real card) with archive decoys, and a separate stage written by stage_batch."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for var in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID", "HERMES_KANBAN_DB", "HERMES_KANBAN_BOARD",
                "HERMES_KANBAN_OWNER_PID"):
        monkeypatch.delenv(var, raising=False)
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    with kbc.connect_closing() as conn:
        real = kb.create_task(conn, title="operational decoy card", body="board body")
    board_dbs = [p for p in home.rglob("kanban.db")]
    assert board_dbs
    for db in board_dbs:
        (db.parent / "kanban-archive.db").write_bytes(b"decoy archive: must never be opened")
    stage_dir = tmp_path / "stage dir %20 ü"          # spaces, percent and non-ASCII must survive URI escaping
    stage_dir.mkdir()
    stage = stage_dir / "stage.db"
    conn = sqlite3.connect(stage)
    try:
        stage_batch(conn, ENR, ISSUES, BINDINGS, RECORDS, dict(TEXTS))
    finally:
        conn.close()
    (stage_dir / "kanban-archive.db").write_bytes(b"decoy archive beside the stage")
    return {"home": home, "real": real, "stage": stage, "reader": StageShowReader(stage, ENR),
            "tmp": tmp_path}


def _parser():
    parser = argparse.ArgumentParser(prog="hermes", add_help=False)
    kc.build_parser(parser.add_subparsers(dest="command"))
    return parser


def _cli(world, argv, capsys, **kw):
    args = _parser().parse_args(["kanban", *argv])
    before = _tree(world["tmp"])
    with recording() as events:
        rc = kc.kanban_command(args, **kw)
    out = capsys.readouterr()
    assert _tree(world["tmp"]) == before                # nothing created, changed or removed anywhere
    return rc, out, list(events)


def _worker(world, args, **kw):
    before = _tree(world["tmp"])
    with recording() as events:
        out = kt._handle_show(args, **kw)
    assert _tree(world["tmp"]) == before
    return out, list(events)


# --- the injection point itself -----------------------------------------------------------------------------------

def test_injection_is_keyword_only_with_none_default():
    # The worker injection belongs to the recovery wrapper, not its SQLite handler.
    worker_recovery = kt._handle_show.__wrapped__
    for fn in (kc.kanban_command, kc._cmd_show, worker_recovery):
        param = inspect.signature(fn, follow_wrapped=False).parameters["stage_reader"]
        assert param.kind is inspect.Parameter.KEYWORD_ONLY and param.default is None
    assert "stage_reader" not in inspect.signature(inspect.unwrap(kt._handle_show)).parameters


# --- CLI: ordinary parser, real kanban_command, injected reader ---------------------------------------------------

@pytest.mark.parametrize("task_id,expected", CASES)
def test_cli_json_is_the_exact_projection(world, capsys, task_id, expected):
    rc, out, events = _cli(world, ["show", task_id, "--json"], capsys, stage_reader=world["reader"])
    assert rc == 0 and out.err == ""
    assert json.loads(out.out) == expected
    assert_only_stage_read(events, world["stage"], world["home"])


def test_cli_json_preserves_text_bytes_null_and_empty(world, capsys):
    _rc, out, _ = _cli(world, ["show", T1, "--json"], capsys, stage_reader=world["reader"])
    got = json.loads(out.out)
    assert got["task"]["body"].encode("utf-8") == BODY.encode("utf-8")      # CRLF, NBSP, tab, trailing spaces
    assert got["task"]["title"] == HOSTILE_TITLE
    assert "\x1b" not in out.out and "\u202e" not in out.out                 # escaped inside JSON strings
    _rc, out, _ = _cli(world, ["show", LEGACY, "--json"], capsys, stage_reader=world["reader"])
    assert json.loads(out.out)["task"]["body"] is None
    _rc, out, _ = _cli(world, ["show", T3, "--json"], capsys, stage_reader=world["reader"])
    assert json.loads(out.out)["task"]["body"] == "" and json.loads(out.out)["task"]["title"] == ""


def test_cli_text_labels_escapes_and_distinguishes_null_empty_unavailable(world, capsys):
    rc, out, events = _cli(world, ["show", T1], capsys, stage_reader=world["reader"])
    assert rc == 0
    text = out.out
    assert all(ch not in text for ch in ("\x1b", "\x07", "\r", "\u202e", "\u202c"))
    assert text.splitlines()[0] == (f'Task {T1} [STAGED, blocked]: "Ünï ✓ \\x1b[31mred\\x1b[0m '
                                    f'\\u202eevil\\u202c \\x07bell"')
    assert "  status:    blocked (staged)" in text
    assert "  source:    linear stage (offline read-only projection; not an operational board)" in text
    assert "  assignee:  (none: unassigned)" in text
    assert f"  children:  {LEGACY} (blocks), {LEGACY} (derived-from)" in text
    assert "  parents:   (none)" in text
    assert "Body (5 lines, escaped; '|' starts each line):" in text
    assert "  |- one ✓\\r" in text and "  |漢字 🚀\u00a0nbsp\\ttab trailing  \\r" in text
    assert "Unavailable (not held by a stage; not shown, not inferred):" in text
    assert "  " + ", ".join(UNAVAILABLE) in text
    assert_only_stage_read(events, world["stage"], world["home"])

    _rc, out, _ = _cli(world, ["show", LEGACY], capsys, stage_reader=world["reader"])
    assert "Body: (null: the issue has no description)" in out.out
    _rc, out, _ = _cli(world, ["show", T3], capsys, stage_reader=world["reader"])
    assert out.out.splitlines()[0] == f'Task {T3} [STAGED, blocked]: ""  (empty)'
    assert 'Body: ""  (empty)' in out.out


@pytest.mark.parametrize("argv,flags", [
    (["show", LEGACY, "--board", "default"], "--board"),
    (["--board", "default", "show", LEGACY, "--json"], "--board"),
    (["show", LEGACY, "--state-type", "status", "--state-name", "done"], "--state-name, --state-type"),
    (["show", LEGACY, "--state-type", "outcome"], "--state-type"),
])
def test_cli_unsupported_combinations_are_refused_by_name(world, capsys, argv, flags):
    rc, out, events = _cli(world, argv, capsys, stage_reader=world["reader"])
    assert rc == 2 and out.out == ""
    assert f"not supported for a staged card (a stage is not a board and holds no runs): {flags}; nothing was read" \
        in out.err
    assert events == [] or not [e for e, _ in events if e == "sqlite3.connect"]


def test_cli_reader_refuses_every_other_verb(world, capsys):
    rc, out, events = _cli(world, ["list"], capsys, stage_reader=world["reader"])
    assert rc == 2 and "a stage reader serves only `show`, not 'list'; nothing was read" in out.err
    assert not [e for e, _ in events if e == "sqlite3.connect"]


def test_cli_no_fallback_to_the_board_for_a_card_not_in_the_stage(world, capsys):
    rc, out, events = _cli(world, ["show", world["real"], "--json"], capsys, stage_reader=world["reader"])
    assert rc == 1 and out.out == ""
    assert f"no such task in the stage: {world['real']}" in out.err
    assert_only_stage_read(events, world["stage"], world["home"])


def test_cli_missing_or_invalid_stage_refused_without_fallback(world, capsys, tmp_path):
    missing = StageShowReader(tmp_path / "absent.db", ENR)
    rc, out, events = _cli(world, ["show", LEGACY], capsys, stage_reader=missing)
    assert rc == 1 and "stage unreadable, refused with no fallback" in out.err and out.out == ""
    assert not [e for e, _ in events if e == "sqlite3.connect"]
    wrong_enr = StageShowReader(world["stage"], Enrollment("enr-other", "ws-show", "team-show"))
    rc, out, events = _cli(world, ["show", LEGACY, "--json"], capsys, stage_reader=wrong_enr)
    assert rc == 1 and "does not match the requested enrollment" in out.err and out.out == ""
    assert_only_stage_read(events, world["stage"], world["home"])
    board_as_stage = StageShowReader(next(world["home"].rglob("kanban.db")), ENR)
    with recording():
        rc = kc.kanban_command(_parser().parse_args(["kanban", "show", LEGACY]), stage_reader=board_as_stage)
    assert rc == 1 and "schema is not exactly the expected stage tables" in capsys.readouterr().err


def test_cli_untrusted_reader_object_is_a_type_error(world):
    args = _parser().parse_args(["kanban", "show", LEGACY])
    for bogus in (str(world["stage"]), lambda tid: {"schema": "x"}, {"path": str(world["stage"])}):
        with recording() as events, pytest.raises(TypeError, match="must be a StageShowReader"):
            kc.kanban_command(args, stage_reader=bogus)
        assert not [e for e, _ in events if e == "sqlite3.connect"]


def test_cli_parser_has_no_way_to_name_a_stage(capsys):
    for argv in (["kanban", "show", LEGACY, "--stage", "x.db"], ["kanban", "show", LEGACY, "--stage-reader", "x"]):
        with pytest.raises(SystemExit):
            _parser().parse_args(argv)
    capsys.readouterr()


# --- worker: registered handler, injected reader, active run context ----------------------------------------------

@pytest.mark.parametrize("task_id,expected", CASES)
def test_worker_result_is_the_exact_projection(world, task_id, expected):
    out, events = _worker(world, {"task_id": task_id}, stage_reader=world["reader"])
    assert json.loads(out) == expected
    assert json.loads(out)["task"]["body"] == expected["task"]["body"]     # null vs "" kept
    assert_only_stage_read(events, world["stage"], world["home"])


def test_worker_in_active_run_context_reads_only_the_stage(world, monkeypatch, execution_from_env):
    with kbc.connect_closing() as conn:
        assert kb.claim_task(conn, world["real"], claimer="test-worker") is not None
        run_id = kb.get_task(conn, world["real"]).current_run_id
    board = next(world["home"].rglob("kanban.db"))
    board_digest = _digest(board)
    monkeypatch.setenv("HERMES_KANBAN_TASK", world["real"])
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(run_id))
    monkeypatch.setenv("HERMES_KANBAN_OWNER_PID", str(os.getpid()))   # this process owns the run, as a worker does

    out, events = _worker(world, {"task_id": T1}, stage_reader=world["reader"])
    assert json.loads(out) == EXPECTED_T1
    assert "\x1b" in json.loads(out)["task"]["title"]           # exact text in the structured result
    assert_only_stage_read(events, world["stage"], world["home"])

    # The run's own card id is not in the stage: refused, never answered from the board.
    out, events = _worker(world, {}, stage_reader=world["reader"])
    assert json.loads(out) == {"error": f"kanban_show: no such task in the stage: {world['real']} "
                                        f"(linear stage read: task {world['real']!r} is not in this stage); "
                                        f"nothing else was read"}
    assert_only_stage_read(events, world["stage"], world["home"])
    assert _digest(board) == board_digest
    with kbc.connect_closing() as conn:                  # no live-comment context was recorded for the run
        assert conn.execute("SELECT count(*) FROM task_events WHERE task_id = ? AND kind LIKE '%context%'",
                            (world["real"],)).fetchone()[0] == 0


def test_worker_board_argument_refused_and_stage_not_selectable_by_args(world):
    out, events = _worker(world, {"task_id": LEGACY, "board": "default"}, stage_reader=world["reader"])
    assert "not supported for a staged card" in json.loads(out)["error"] and "board" in json.loads(out)["error"]
    assert not [e for e, _ in events if e == "sqlite3.connect"]
    for key in ("stage_reader", "stage", "stage_path"):
        with recording() as events:
            out = kt.registry.dispatch("kanban_show", {"task_id": LEGACY, key: str(world["stage"])})
        assert "unknown parameter(s)" in json.loads(out)["error"]
        assert not [e for e, _ in events if e == "sqlite3.connect"]


def test_worker_missing_stage_refused_without_fallback(world, tmp_path):
    out, events = _worker(world, {"task_id": world["real"]}, stage_reader=StageShowReader(tmp_path / "gone.db", ENR))
    assert "stage unreadable, refused with no fallback" in json.loads(out)["error"]
    assert not [e for e, _ in events if e == "sqlite3.connect"]


# --- default behaviour unchanged ----------------------------------------------------------------------------------

def test_default_cli_and_worker_still_read_the_board_and_never_the_stage(world, capsys):
    stage_digest = _digest(world["stage"])
    args = _parser().parse_args(["kanban", "show", world["real"], "--json"])
    assert kc.kanban_command(args) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["task"]["title"] == "operational decoy card" and "runs" in shown and "events" in shown
    worker = json.loads(kt._handle_show({"task_id": world["real"]}))
    assert worker["task"]["title"] == "operational decoy card" and "worker_context" in worker

    # A staged id is unknown to the default handlers: they read the board only.
    assert kc.kanban_command(_parser().parse_args(["kanban", "show", LEGACY, "--board", "default"])) == 1
    assert f"no such task: {LEGACY}" in capsys.readouterr().err
    assert "not found" in json.loads(kt._handle_show({"task_id": LEGACY, "board": "default"}))["error"]
    assert _digest(world["stage"]) == stage_digest
