"""An edit that changes a card's body records ``body`` in its ``edited`` event.

Provenance readers (hermes-home operator_read.card_body_worker_edit) decide
who last wrote a body from ``edited`` events' ``fields``. Two writers dropped
it: ``edit_task`` with ``result=`` (hardcoded ``[result, summary]``) and the
dashboard PATCH (``edited`` with a NULL payload and no actor). t_fcdfc4f2.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from tests.plugins._kanban_board_client import naming_board

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc


def _load_plugin_router():
    plugin_file = Path(__file__).resolve().parents[2] / "plugins" / "kanban" / "dashboard" / "plugin_api.py"
    spec = importlib.util.spec_from_file_location("hermes_dashboard_plugin_kanban_edit_fields_test", plugin_file)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod.router


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_PROFILE_NAME", "editor-profile")
    kb.init_db()
    return home


def _last_edited(tid):
    conn = kbc.connect()
    try:
        row = conn.execute(
            "SELECT payload, actor_profile FROM task_events WHERE task_id=? AND kind='edited' "
            "ORDER BY id DESC LIMIT 1", (tid,),
        ).fetchone()
        body = conn.execute("SELECT body FROM tasks WHERE id=?", (tid,)).fetchone()[0]
    finally:
        conn.close()
    assert row is not None, "no edited event"
    return (json.loads(row[0]) if row[0] else None), row[1], body


def test_edit_task_with_result_records_body_and_title(kanban_home):
    conn = kbc.connect()
    try:
        tid = kb.create_task(conn, title="t", body="old body", assignee="alice")
        assert kb.complete_task(conn, tid, result="first")
        assert kb.edit_task(conn, tid, title="t2", body="new body", result="second")
    finally:
        conn.close()
    payload, actor, body = _last_edited(tid)
    assert body == "new body"
    assert "body" in payload["fields"] and "title" in payload["fields"]
    assert {"result", "summary"} <= set(payload["fields"])
    assert actor == "editor-profile"


def test_dashboard_patch_body_records_fields_and_actor(kanban_home, monkeypatch):
    # A normally launched dashboard: no profile or session env pin.
    for env in ("HERMES_PROFILE_NAME", "HERMES_PROFILE", "HERMES_SESSION_ID"):
        monkeypatch.delenv(env, raising=False)
    import hermes_cli.profiles as profiles_mod
    monkeypatch.setattr(profiles_mod, "get_active_profile_name", lambda: "dash-profile")
    conn = kbc.connect()
    try:
        tid = kb.create_task(conn, title="t", body="old body", assignee="alice")
    finally:
        conn.close()
    app = FastAPI()
    app.include_router(_load_plugin_router(), prefix="/api/plugins/kanban")
    client = naming_board(TestClient(app))
    r = client.patch(f"/api/plugins/kanban/tasks/{tid}", json={"body": "new body"})
    assert r.status_code == 200, r.text
    payload, actor, body = _last_edited(tid)
    assert body == "new body"
    assert payload is not None and payload["fields"] == ["body"]
    assert actor == "dash-profile"


def test_dashboard_patch_unchanged_body_records_no_edit(kanban_home):
    # Save without typing: the PATCH resends the stored body; no new body author.
    conn = kbc.connect()
    try:
        tid = kb.create_task(conn, title="t", body="worker text", assignee="alice")
        assert kb.edit_task(conn, tid, body="worker text v2")
    finally:
        conn.close()
    before = _last_edited(tid)
    app = FastAPI()
    app.include_router(_load_plugin_router(), prefix="/api/plugins/kanban")
    client = naming_board(TestClient(app))
    r = client.patch(f"/api/plugins/kanban/tasks/{tid}", json={"title": "t", "body": "worker text v2"})
    assert r.status_code == 200, r.text
    assert _last_edited(tid) == before
    r = client.patch(f"/api/plugins/kanban/tasks/{tid}", json={"title": "t", "body": "dash text"})
    assert r.status_code == 200, r.text
    payload, _actor, body = _last_edited(tid)
    assert body == "dash text" and payload["fields"] == ["body"]
