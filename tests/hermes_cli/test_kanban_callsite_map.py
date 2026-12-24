"""The checked-in kanban call-site / connection map is current and fully classified.

Map: ``fixtures/kanban_callsite_map.json``; generator and the audited classes:
``kanban_callsite_census.py``. A red here means a connection-taking call site in
``tools/kanban_tools.py`` or ``hermes_cli/kanban.py`` changed: classify a new
callee in ``CALLEE_CLASS`` if it has none, then refresh with
``python -m tests.hermes_cli.kanban_callsite_census --write``.
"""

from __future__ import annotations

import json

from tests.hermes_cli import kanban_callsite_census as census


def test_kanban_callsite_map_is_current():
    live = census.frozen_map()
    unclassified = live["by_class"].get("UNCLASSIFIED", [])
    assert not unclassified, f"connection-taking callees with no audited class: {unclassified}"
    stored = json.loads(census.MAP_PATH.read_text(encoding="utf-8-sig"))
    assert stored == live, (
        "kanban call-site map is stale; refresh: python -m tests.hermes_cli.kanban_callsite_census --write")


def test_kanban_callsite_census_resolves_the_shapes_the_review_named():
    rows = census.census()["surfaces"]
    tools = rows["tools/kanban_tools.py"]["by_function"]
    cli = rows["hermes_cli/kanban.py"]["by_function"]

    def has(fn_rows, **want):
        return any(all(r.get(k) == v for k, v in want.items()) for r in fn_rows)

    # ``with _board(...) as (kb, conn)`` binds kb to kanban_db; the record adapter is built on that
    # handle and a record call through it lands on the kanban_db function it forwards to (S1-C1)
    assert has(tools["_handle_comment"], kind="handle", callee="hermes_cli.kanban_db.SqliteRecordStore")
    assert has(tools["_handle_comment"], kind="store", callee="hermes_cli.kanban_db.add_comment")
    # the one raw read in the worker tools (the assignee_remapped event payload)
    assert has(tools["_handle_create"], kind="raw_sql", callee="conn.execute:SELECT")
    # the auto-heartbeat bridge opens its board through ``_board``
    assert has(tools["heartbeat_current_worker_from_env"], kind="open", callee="tools.kanban_tools._board")
    # ... and its two heartbeat writes, made inside lambdas, are recorded, not dropped
    for callee in ("hermes_cli.kanban_db.heartbeat_claim", "hermes_cli.kanban_db_dispatch.heartbeat_worker"):
        assert has(tools["heartbeat_current_worker_from_env"], kind="handle", callee=callee)
    # a helper's ``kb`` parameter is the kanban_db module
    assert has(tools["_existing_task"], kind="handle", callee="hermes_cli.kanban_db.SqliteRecordStore")
    assert has(tools["_existing_task"], kind="store", callee="hermes_cli.kanban_db.get_task")
    # the CLI's lazy ``kbd = Module("hermes_cli.kanban_db_dispatch")`` binding
    assert has(cli["_cmd_heartbeat"], kind="handle", callee="hermes_cli.kanban_db_dispatch.heartbeat_worker")
    # keyword ``conn=`` is a handle too
    assert any(has(v, callee="hermes_cli.kanban_db._validate_comment_args", mode="keyword") for v in cli.values())
    # an in-file helper handed the connection, and the separate operator-gate open
    assert has(cli["_cmd_priority"], kind="handle", callee="hermes_cli.kanban._set_priority")
    assert has(cli["kanban_command"], kind="handle", callee="hermes_cli.kanban_db.enforce_operator_flag_gate")
    # the CLI's inline adapter calls are store rows; set_asap resolves to kanban_priority, its owner
    assert has(cli["_cmd_show"], kind="store", callee="hermes_cli.kanban_db.get_task")
    assert has(cli["_cmd_edit"], kind="store", callee="hermes_cli.kanban_priority.set_asap")
    # lazily imported command handlers are listed, not silently skipped
    assert census.frozen_map()["imported_handlers"]["dispatch"] == "hermes_cli.kanban_ops._cmd_dispatch"
