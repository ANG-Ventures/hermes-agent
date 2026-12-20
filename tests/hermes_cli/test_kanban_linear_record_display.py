"""Linear cold show: informational record status and exact priority (t_836ecca6).

Invented fixtures only: no Linear, no network, no live board. Every stage is written by the real
:func:`stage_batch` with synthetic recovery ``details``. The optional paired keys ``record_status`` /
``record_priority`` are display metadata under ``recovery`` only; the staged card stays blocked, unassigned,
non-executable, and ``task.priority`` stays unavailable.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import traceback

import pytest

from hermes_cli import kanban as kc
from hermes_cli.kanban_linear_show import StageShowReader
from hermes_cli.kanban_linear_stage import stage_batch
from hermes_cli.kanban_linear_stage_read import StageInvalidError, read_stage_show
from tests.hermes_cli.test_kanban_linear_stage_read import (
    BINDINGS, ENR, ISSUES, LEGACY_U2, RECORDS, TEXTS, T1, T3, T4, U1, U2, U3, U4, UNAVAILABLE,
)
from tools import kanban_tools as kt

ISSUE_TASK = {U1: T1, U2: LEGACY_U2, U3: T3, U4: T4}
NOTE = ("informational: provider record metadata captured at recovery; not current, not operational, "
        "not used for execution, scheduling or authorization")


def details(**extra):
    """One details entry per staged issue; ``extra`` maps issue id -> extra keys for that issue."""
    return {u: {"comments": [], "unbound_comments": 0, "removed_links": [], **extra.get(u, {})}
            for u in (U1, U2, U3, U4)}


def pair(status, priority):
    return {"record_status": status, "record_priority": priority}


def make(tmp_path, det, name="stage.db"):
    path = tmp_path / name
    conn = sqlite3.connect(path)
    try:
        stage_batch(conn, ENR, ISSUES, BINDINGS, RECORDS, dict(TEXTS), details=det)
    finally:
        conn.close()
    return path


def assert_invariants(got):
    assert got["task"]["status"] == "blocked" and got["task"]["assignee"] is None
    assert "priority" not in got["task"]
    assert set(got["task"]) == {"id", "title", "body", "status", "assignee"}
    assert "task.priority" in got["unavailable"]
    assert "record_status" not in got and "record_priority" not in got and "priority" not in got
    assert "record" not in got["task"] and "record" not in got["stage"]


ALL = {U1: pair("todo", 3), U2: pair("todo", 1), U3: pair("done", 0), U4: pair("blocked", -2)}


# --- the pair is shown, exactly, under recovery only ---------------------------------------------------------

@pytest.mark.parametrize("issue,status,priority", [(u, p["record_status"], p["record_priority"])
                                                   for u, p in ALL.items()])
def test_pair_exposed_under_recovery_exact(tmp_path, issue, status, priority):
    got = read_stage_show(make(tmp_path, details(**ALL)), ENR, ISSUE_TASK[issue], recovery=True)
    assert got["recovery"]["record"] == {"availability": "recorded", "status": status, "priority": priority,
                                         "note": NOTE}
    assert type(got["recovery"]["record"]["priority"]) is int
    assert_invariants(got)


def test_same_status_bucket_distinct_priorities_stay_distinct(tmp_path):
    stage = make(tmp_path, details(**ALL))
    a = read_stage_show(stage, ENR, T1, recovery=True)["recovery"]["record"]
    b = read_stage_show(stage, ENR, LEGACY_U2, recovery=True)["recovery"]["record"]
    assert (a["status"], b["status"]) == ("todo", "todo")
    assert (a["priority"], b["priority"]) == (3, 1)


def test_pair_on_some_cards_only(tmp_path):
    stage = make(tmp_path, details(**{U1: pair("ready", 4)}))
    assert read_stage_show(stage, ENR, T1, recovery=True)["recovery"]["record"]["priority"] == 4
    other = read_stage_show(stage, ENR, T3, recovery=True)
    assert other["recovery"]["record"] == {"availability": "unknown", "status": None, "priority": None,
                                           "note": NOTE}
    assert_invariants(other)


def test_pair_with_legacy_removed_parents_cache(tmp_path):
    det = details(**ALL)
    for entry in det.values():
        del entry["removed_links"]
        entry["removed_parents"] = []
    got = read_stage_show(make(tmp_path, det), ENR, T1, recovery=True)
    assert got["recovery"]["record"]["status"] == "todo" and got["recovery"]["removed_links"] == []


# --- absent pair: legacy stages stay readable, values unknown -------------------------------------------------

def test_absent_pair_legacy_recovery_stage_values_unknown(tmp_path):
    got = read_stage_show(make(tmp_path, details()), ENR, T1, recovery=True)
    assert got["recovery"]["record"] == {"availability": "unknown", "status": None, "priority": None,
                                         "note": NOTE}
    assert got["recovery"]["completeness"] == "unknown"
    assert_invariants(got)


def test_non_recovery_stage_unchanged(tmp_path):
    path = tmp_path / "plain.db"
    conn = sqlite3.connect(path)
    try:
        stage_batch(conn, ENR, ISSUES, BINDINGS, RECORDS, dict(TEXTS))
    finally:
        conn.close()
    got = read_stage_show(path, ENR, T1)
    assert "recovery" not in got and got["unavailable"] == UNAVAILABLE
    assert_invariants(got)


# --- rejected: partial, malformed, unsupported; raw input never exposed --------------------------------------

RAW = "RAW-SENTINEL-7f3a"

BAD = {
    "disk_record_legacy": {"record": {"status": RAW}},
    "disk_record_with_pair": {**pair("todo", 1), "record": None},
    "status_only": {"record_status": "todo"},
    "priority_only": {"record_priority": 2},
    "unknown_status": pair(RAW, 1),
    "linear_state_name": pair("In Progress", 1),
    "status_case": pair("TODO", 1),
    "status_none": pair(None, 1),
    "status_int": pair(3, 1),
    "status_list": pair([RAW], 1),
    "priority_true": pair("todo", True),
    "priority_false": pair("todo", False),
    "priority_float": pair("todo", 2.0),
    "priority_str": pair("todo", RAW),
    "priority_none": pair("todo", None),
    "priority_dict": pair("todo", {"v": RAW}),
    "extra_instruction": {**pair("todo", 1), "record_authorization": RAW},
    "extra_execute": {**pair("todo", 1), "execution_permitted": 1},
}


@pytest.mark.parametrize("case", sorted(BAD))
def test_bad_pair_rejected_without_raw_input(tmp_path, case):
    stage = make(tmp_path, details(**{U3: BAD[case]}))
    with pytest.raises(StageInvalidError) as info:
        read_stage_show(stage, ENR, T1, recovery=True)     # whole stage verified: another card's bad pair refuses
    text = "".join(traceback.format_exception(info.value))
    assert RAW not in text and "In Progress" not in text
    assert str(info.value) == "linear stage read: malformed recovery details"


# --- the real CLI show and the registered worker show ---------------------------------------------------------

@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / ".hermes"
    h.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(h))
    for var in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID", "HERMES_KANBAN_DB", "HERMES_KANBAN_BOARD", "HERMES_KANBAN_OWNER_PID"):
        monkeypatch.delenv(var, raising=False)
    return h


def _cli_json(reader, task_id, capsys):
    parser = argparse.ArgumentParser(prog="hermes", add_help=False)
    kc.build_parser(parser.add_subparsers(dest="command"))
    rc = kc.kanban_command(parser.parse_args(["kanban", "show", task_id, "--json"]), stage_reader=reader)
    out = capsys.readouterr()
    assert rc == 0, out.err
    return json.loads(out.out)


def test_cli_and_worker_show_expose_the_pair(tmp_path, home, capsys):
    reader = StageShowReader(make(tmp_path, details(**ALL)), ENR, recovery=True)
    cli = _cli_json(reader, LEGACY_U2, capsys)
    worker = json.loads(kt._handle_show({"task_id": LEGACY_U2}, stage_reader=reader))
    assert cli == worker
    assert cli["recovery"]["record"] == {"availability": "recorded", "status": "todo", "priority": 1, "note": NOTE}
    assert_invariants(cli)


def test_cli_and_worker_show_refuse_bad_pair(tmp_path, home, capsys):
    reader = StageShowReader(make(tmp_path, details(**{U1: pair("todo", True)})), ENR, recovery=True)
    parser = argparse.ArgumentParser(prog="hermes", add_help=False)
    kc.build_parser(parser.add_subparsers(dest="command"))
    rc = kc.kanban_command(parser.parse_args(["kanban", "show", T1, "--json"]), stage_reader=reader)
    out = capsys.readouterr()
    assert rc == 1 and out.out == "" and "malformed recovery details" in out.err
    result = kt._handle_show({"task_id": T1}, stage_reader=reader)
    assert "malformed recovery details" in result and '"recovery"' not in result
