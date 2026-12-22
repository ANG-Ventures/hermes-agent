"""Fork canary (A19): a dispatch tick names the flagship workers it started.

``hermes_cli/kanban_ops.py::_cmd_dispatch`` classifies every spawned route with
``hermes_cli.model_policy.route_kind`` (fork-only): ``firepower`` for Fable and Mythos, else ``standard``. The
operator reads it on the text line, scripts read ``route_kind`` from ``--json``.

``hermes_cli/kanban_output.py::_pin_badge`` is dead code: ``hermes_cli/kanban.py`` defines and calls its own copy,
guarded by ``tests/hermes_cli/test_kanban_sub_pin_optin.py::
test_cli_set_model_pin_accepted_with_flag_refused_without``.

RED: in ``_cmd_dispatch`` print a constant instead of ``route_kind(...)`` (either the JSON field or the text line).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd

pytestmark = pytest.mark.usefixtures("no_relay_health_probe")

FABLE, OPUS = "claude-fable-5-2", "claude-opus-5-5"


@pytest.fixture
def cards(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for name in ("HERMES_SESSION_ID", "HERMES_KANBAN_TASK"):
        monkeypatch.delenv(name, raising=False)
    kb.init_db()
    routes = {}

    def _tick(conn, **_kw):  # the spawn itself (host probes, processes) is the boundary
        spawned = [(t.id, t.assignee, "") for t in kb.list_tasks(conn)]
        return kbd.DispatchResult(spawned=spawned, spawn_routes=dict(routes))

    monkeypatch.setattr(kbd, "dispatch_once", _tick)
    with kb.connect_closing() as conn:
        for model in (FABLE, OPUS):
            tid = kb.create_task(conn, title=model, assignee="daedalus-opus")
            routes[tid] = f"claude-bpr/{model}"
    return {route.split("/")[1]: tid for tid, route in routes.items()}


def test_dispatch_json_marks_the_flagship_route(cards):
    out = kc.run_slash("--board default dispatch --json")
    payload, _end = json.JSONDecoder().raw_decode(out)  # run_slash appends stderr after the JSON
    kinds = {row["task_id"]: row["route_kind"] for row in payload["spawned"]}
    assert kinds == {cards[FABLE]: "firepower", cards[OPUS]: "standard"}


def test_dispatch_text_marks_the_flagship_route(cards):
    lines = kc.run_slash("--board default dispatch").splitlines()
    (fable,) = [line for line in lines if cards[FABLE] in line and "route=" in line]
    (opus,) = [line for line in lines if cards[OPUS] in line and "route=" in line]
    assert "kind=firepower" in fable and "kind=standard" in opus
