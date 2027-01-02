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


@pytest.mark.usefixtures("kanban_home")
def test_one_patch_takes_the_pin_out_and_gives_the_card_to_a_worker():
    app = FastAPI()
    app.include_router(_load_plugin_router(), prefix="/api/plugins/kanban")
    client = naming_board(TestClient(app))
    pool = "Fix the tablet page.\nrequires: none\nreach: studio\n"
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="t", body=PINNED, assignee="human:apollo")
        before = kb.get_task(conn, tid).body
        url = f"/api/plugins/kanban/tasks/{tid}"
        still = client.patch(url, json={"assignee": "alice", "body": PINNED + "More.\n"})
        empty = client.patch(url, json={"assignee": "alice", "body": pool, "title": " "})
        card = kb.get_task(conn, tid)
        assert (still.status_code, empty.status_code) == (409, 400)
        assert (card.assignee, card.body) == ("human:apollo", before)      # a refused patch writes nothing
        assert client.patch(url, json={"status": "nowhere", "body": pool}).status_code == 400
        assert kb.get_task(conn, tid).body == before                       # nor does one with no assignee
        assert client.patch(url, json={"assignee": "alice", "body": pool, "title": "new"}).status_code == 200
        card = kb.get_task(conn, tid)
        assert (card.assignee, card.body, card.title) == ("alice", pool, "new")
        assert [e.payload for e in kb.list_events(conn, tid) if e.kind == "edited"] == [{"fields": ["title", "body"]}]


@pytest.mark.usefixtures("kanban_home")
@pytest.mark.parametrize("reviewer", ["default", "alice"])
def test_a_review_move_does_not_hand_a_human_pin_to_a_worker(monkeypatch, reviewer):
    from hermes_cli import kanban_db_dispatch as kbd
    from hermes_cli import profiles
    monkeypatch.setattr(profiles, "profile_exists", lambda name: True)
    monkeypatch.setattr(kb, "_worker_processes", {})               # another test's fake worker is not ours to reap
    app = FastAPI()
    app.include_router(_load_plugin_router(), prefix="/api/plugins/kanban")
    client = naming_board(TestClient(app))
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="t", body=PINNED, assignee="human:apollo")
        assert kb.assign_task(conn, tid, None)
        kb.recompute_ready(conn)
        assert kb.get_task(conn, tid).status == "ready"
        move = {"status": "review", "assignee": reviewer}
        patched = client.patch(f"/api/plugins/kanban/tasks/{tid}", json=move)
        assert patched.status_code == 409 and "`reach: studio`" in patched.json()["detail"]
        [bulk] = client.post("/api/plugins/kanban/tasks/bulk", json={"ids": [tid], **move}).json()["results"]
        assert not bulk["ok"] and "`reach: studio`" in bulk["error"]
        card = kb.get_task(conn, tid)
        assert (card.status, card.assignee) == ("ready", None)
        assert kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: 12345).spawned == []


@pytest.mark.usefixtures("kanban_home")
@pytest.mark.parametrize("bad, code", [
    ({"status": "nowhere"}, 400),
    ({"status": "running"}, 400),
    ({"status": "done"}, 409),                                     # an open parent
    ({"status": "done", "summary": "built and tested"}, 409),      # an open parent
    ({"status": "ready"}, 409),                                    # an open parent
    ({"status": "blocked"}, 409),                                  # not from todo
    ({"reasoning_effort": "enormous"}, 400),
    ({"clear_model_override": True, "provider_override": "p"}, 400),
    ({"title": " "}, 400),
])
def test_a_refused_patch_writes_nothing(bad, code):
    app = FastAPI()
    app.include_router(_load_plugin_router(), prefix="/api/plugins/kanban")
    client = naming_board(TestClient(app))
    with kbc.connect_closing() as conn:
        parent = kb.create_task(conn, title="parent", assignee="human:apollo")
        tid = kb.create_task(conn, title="t", body="old", assignee="alice", parents=[parent])
        before, events = kb.get_task(conn, tid), len(kb.list_events(conn, tid))
        asked = {"assignee": "bob", "body": "new", "title": "T2", "priority": 7, **bad}
        answer = client.patch(f"/api/plugins/kanban/tasks/{tid}", json=asked)
        assert answer.status_code == code, answer.text
        assert kb.get_task(conn, tid) == before and len(kb.list_events(conn, tid)) == events


@pytest.mark.usefixtures("kanban_home")
def test_a_close_with_no_evidence_writes_nothing():
    app = FastAPI()
    app.include_router(_load_plugin_router(), prefix="/api/plugins/kanban")
    client = naming_board(TestClient(app))
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="t", body="old", assignee="alice")
        before = kb.get_task(conn, tid)
        asked = {"assignee": "bob", "body": "new", "status": "done"}
        assert client.patch(f"/api/plugins/kanban/tasks/{tid}", json=asked).status_code == 400
        assert kb.get_task(conn, tid) == before


@pytest.mark.usefixtures("kanban_home")
@pytest.mark.parametrize("extra", [{}, {"assignee": "human:ace"}])
def test_a_persons_card_still_closes_from_todo(extra):
    app = FastAPI()
    app.include_router(_load_plugin_router(), prefix="/api/plugins/kanban")
    client = naming_board(TestClient(app))
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="t", assignee="human:apollo")
        assert kb.get_task(conn, tid).status == "todo"
        asked = {"status": "done", "summary": "merged and deployed", **extra}
        answer = client.patch(f"/api/plugins/kanban/tasks/{tid}", json=asked)
        assert answer.status_code == 200, answer.text
        assert kb.get_task(conn, tid).status == "done"


@pytest.mark.usefixtures("kanban_home")
def test_a_refused_archive_writes_nothing():
    app = FastAPI()
    app.include_router(_load_plugin_router(), prefix="/api/plugins/kanban")
    client = naming_board(TestClient(app))
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="t", assignee="alice")
        kb.create_task(conn, title="waits", assignee="alice", parents=[tid])
        before = kb.get_task(conn, tid)
        asked = {"status": "archived", "assignee": "bob", "title": "Renamed"}
        answer = client.patch(f"/api/plugins/kanban/tasks/{tid}", json=asked)
        assert answer.status_code == 409 and "wait on it" in answer.json()["detail"]
        assert kb.get_task(conn, tid) == before


@pytest.mark.usefixtures("kanban_home")
def test_text_kept_by_a_later_refusal_is_announced(monkeypatch):
    """What only the kernel finds out (here: a close gate) comes after the text and its notice."""
    app = FastAPI()
    app.include_router(_load_plugin_router(), prefix="/api/plugins/kanban")
    client = naming_board(TestClient(app))
    told = []
    monkeypatch.setattr(kb, "notify_task_updated", lambda conn, tid, fields, **kw: told.append(list(fields)))

    def refuse(*args, **kwargs):
        raise ValueError("its PR is open")

    monkeypatch.setattr(kb, "complete_task", refuse)
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="t", body="old", assignee="alice")
        asked = {"assignee": "bob", "body": "new", "status": "done", "summary": "built and tested"}
        assert client.patch(f"/api/plugins/kanban/tasks/{tid}", json=asked).status_code == 400
        assert kb.get_task(conn, tid).body == "new" and told == [["assignee"], ["body"]]
