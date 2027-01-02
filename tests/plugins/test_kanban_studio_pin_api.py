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


@pytest.mark.usefixtures("kanban_home")
def test_a_pinned_human_card_is_not_given_to_a_worker():
    app = FastAPI()
    app.include_router(_load_plugin_router(), prefix="/api/plugins/kanban")
    client = naming_board(TestClient(app))
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="t", body=PINNED, assignee="human:apollo")
        patched = client.patch(f"/api/plugins/kanban/tasks/{tid}", json={"assignee": "alice"})
        moved = client.post(f"/api/plugins/kanban/tasks/{tid}/reassign", json={"profile": "alice"})
        bulk = client.post("/api/plugins/kanban/tasks/bulk", json={"ids": [tid], "assignee": "alice"}).json()
        for answer in (patched, moved):
            assert answer.status_code == 409 and "`reach: studio`" in answer.json()["detail"]
        assert "`reach: studio`" in bulk["results"][0]["error"]
        assert kb.get_task(conn, tid).assignee == "human:apollo"
