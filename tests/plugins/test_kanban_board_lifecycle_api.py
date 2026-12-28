"""Kanban dashboard plugin: board rename + delete over the REST surface.

The desktop board switcher drives both from its kebab menu and reads
``result.new_path`` back to tell the user where an archived board went, so
these assert the response shape as well as the on-disk outcome.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hermes_cli import kanban_db as kb


def _load_plugin_router():
    repo_root = Path(__file__).resolve().parents[2]
    plugin_file = repo_root / "plugins" / "kanban" / "dashboard" / "plugin_api.py"
    spec = importlib.util.spec_from_file_location("hermes_kanban_plugin_lifecycle_test", plugin_file)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod.router


@pytest.fixture
def client(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()

    app = FastAPI()
    app.include_router(_load_plugin_router(), prefix="/api/plugins/kanban")
    return TestClient(app)


def test_rename_board_keeps_slug(client):
    client.post("/api/plugins/kanban/boards", json={"slug": "widget", "name": "Widget"})

    r = client.patch("/api/plugins/kanban/boards/widget", json={"name": "Gadget"})
    assert r.status_code == 200, r.text
    assert r.json()["board"] == {**r.json()["board"], "slug": "widget", "name": "Gadget"}

    listed = next(b for b in client.get("/api/plugins/kanban/boards").json()["boards"] if b["slug"] == "widget")
    assert listed["name"] == "Gadget"


def test_delete_board_archives(client):
    client.post("/api/plugins/kanban/boards", json={"slug": "widget", "name": "Widget"})
    client.post("/api/plugins/kanban/tasks?board=widget", json={"title": "do the thing"})

    r = client.delete("/api/plugins/kanban/boards/widget")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["result"]["action"] == "archived"
    assert "current" not in body  # S7 D5: the server keeps no current board

    # The switcher shows this path, so it must point at real recoverable data.
    archived = Path(body["result"]["new_path"])
    assert archived.is_dir()
    assert (archived / "kanban.db").exists()
    # The original slug keeps only an archived tombstone (no DB) — a stale
    # dashboard tab must not resurrect an empty board there (#43243).
    assert not (kb.board_dir("widget") / "kanban.db").exists()
    assert kb.read_board_metadata("widget")["archived"] is True

    assert all(b["slug"] != "widget" for b in client.get("/api/plugins/kanban/boards").json()["boards"])


def test_delete_board_hard_leaves_nothing(client):
    client.post("/api/plugins/kanban/boards", json={"slug": "widget"})

    r = client.delete("/api/plugins/kanban/boards/widget?delete=true")
    assert r.status_code == 200, r.text
    assert r.json()["result"]["action"] == "deleted"
    assert not kb.board_dir("widget").exists()


def test_delete_default_board_is_refused(client):
    r = client.delete("/api/plugins/kanban/boards/default")
    assert r.status_code == 400
    assert "default" in r.json()["detail"]


# --- S7 D5: no server-side current board ------------------------------------------------------

@pytest.mark.kanban_board_refusal
def test_board_query_omitted_is_400_under_refuse_and_default_under_the_switch(client, tmp_path):
    """Mutation: let ``_resolve_board(None)`` fall through to an ambient board -> the 400 is 200."""
    r = client.get("/api/plugins/kanban/board")
    assert r.status_code == 400, r.text
    assert "board required" in r.json()["detail"]
    (tmp_path / ".hermes" / "config.yaml").write_text("kanban:\n  bare_verb: default\n", encoding="utf-8")
    assert client.get("/api/plugins/kanban/board").status_code == 200
    assert client.get("/api/plugins/kanban/board?board=default").status_code == 200


def test_set_current_endpoint_and_field_are_gone(client):
    created = client.post("/api/plugins/kanban/boards", json={"slug": "widget", "switch": True})
    assert created.status_code == 200, created.text
    assert "current" not in created.json()
    assert client.post("/api/plugins/kanban/boards/widget/switch").status_code in (404, 405)
    listed = client.get("/api/plugins/kanban/boards").json()
    assert "current" not in listed
    assert all("is_current" not in b for b in listed["boards"])
    assert kb.get_current_board() == kb.DEFAULT_BOARD


@pytest.mark.kanban_board_refusal
def test_blank_board_query_is_omitted_not_default(client, tmp_path):
    """Prism b68acd4edf81: ``?board=%20`` normalises to no board and takes the omitted branch:
    400 under ``refuse`` (no write lands on default), ``default`` only under the kill switch."""
    r = client.post("/api/plugins/kanban/tasks?board=%20", json={"title": "stray"})
    assert r.status_code == 400, r.text
    assert "board required" in r.json()["detail"]
    with kb.connect(board=kb.DEFAULT_BOARD) as conn:
        assert not [t for t in kb.list_tasks(conn) if t.title == "stray"]
    (tmp_path / ".hermes" / "config.yaml").write_text("kanban:\n  bare_verb: default\n", encoding="utf-8")
    assert client.get("/api/plugins/kanban/board?board=%20").status_code == 200


def test_archived_flag_that_is_not_a_bool_is_refused_by_name(client):
    client.post("/api/plugins/kanban/boards", json={"slug": "widget", "name": "Widget"})
    path = kb.board_metadata_path("widget")
    path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), "archived": "false"}), encoding="utf-8")

    for url in ("/api/plugins/kanban/boards", "/api/plugins/kanban/board?board=widget"):
        r = client.get(url)
        assert r.status_code == 400, r.text
        assert 'board widget is unreadable (its board.json has "archived": "false")' in r.json()["detail"]


@pytest.mark.parametrize("value,live", [(False, True), (True, False), ("false", False), (0, False)])
def test_event_stream_opens_only_on_a_board_that_is_not_archived(client, value, live):
    client.post("/api/plugins/kanban/boards", json={"slug": "widget"})
    path = kb.board_metadata_path("widget")
    path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), "archived": value}), encoding="utf-8")
    plugin = sys.modules["hermes_kanban_plugin_lifecycle_test"]
    assert plugin._ws_board_live("widget") == ("widget" if live else None)
