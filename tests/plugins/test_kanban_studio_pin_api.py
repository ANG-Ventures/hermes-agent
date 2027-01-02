"""The dashboard refuses a body that pins a card to the Studio, like ``kanban create`` and ``kanban edit`` (t_e448fb9e)."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc

from tests.plugins._kanban_board_client import naming_board
from tests.plugins.test_kanban_edit_event_fields import _load_plugin_router, kanban_home  # noqa: F401

PINNED = "Fix the tablet page.\nrequires: studio-host\n"


@pytest.mark.usefixtures("kanban_home")
def test_create_and_body_edit_refuse_the_pin_and_write_nothing():
    app = FastAPI()
    app.include_router(_load_plugin_router(), prefix="/api/plugins/kanban")
    client = naming_board(TestClient(app))
    made = client.post("/api/plugins/kanban/tasks", json={"title": "t", "body": PINNED, "assignee": "alice"})
    assert made.status_code == 400 and "`reach: studio`" in made.json()["detail"]
    with kbc.connect_closing() as conn:
        assert kb.list_tasks(conn) == []
        tid = kb.create_task(conn, title="t", body="old body", assignee="alice")
        before = kb.get_task(conn, tid)
        edited = client.patch(f"/api/plugins/kanban/tasks/{tid}", json={"body": PINNED, "priority": 7})
        assert edited.status_code == 400 and "`reach: studio`" in edited.json()["detail"]
        after = kb.get_task(conn, tid)
    assert (after.body, after.priority) == (before.body, before.priority)
