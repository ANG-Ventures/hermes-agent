"""Every mutating dashboard route on a board enrolled in Linear: none removes a card or the board, none lets a held card
run (t_88264f0a).

Before: ``DELETE /tasks/{id}`` deleted a card there although ``kanban archive --rm`` refused; the issue stayed open in
Linear and every later sync reported ``card_deleted``. ``DELETE /boards/{slug}`` archived the board under its issues.

:data:`RECIPES` holds one real request per mutating route. The table test compares it with the router's own route table,
so a new mutating route fails until it has a recipe here, and the recipe then runs it against an enrolled board.

Offline: the transport is the in-memory fake of the backend-switch tests; synthetic boards in ``tmp_path``.
"""
from __future__ import annotations

import contextlib
import json
import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_linear_out as lo
from tests.plugins._kanban_board_client import naming_board
from tests.plugins.test_kanban_dashboard_linear_receipt import API, _router
from tests.hermes_cli.test_kanban_linear_backend_switch import FakeLinear, _home, cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")
BOARD = "synthetic-house"
MUTATING = {"POST", "PUT", "PATCH", "DELETE"}
REFUSED = "refused: {} is on a board enrolled in Linear, where cards are never hard-deleted; archive it instead"


@pytest.fixture
def fake(monkeypatch):
    transport = FakeLinear()
    module = types.ModuleType("hermes_cli.kanban_linear_transport")
    module.build = lambda enrollment: transport
    module.linear_id = lambda rid: rid
    monkeypatch.setitem(sys.modules, "hermes_cli.kanban_linear_transport", module)
    return transport


def mutating_routes(router: APIRouter) -> set:
    return {(m, r.path) for r in router.routes for m in (getattr(r, "methods", None) or ()) if m in MUTATING}


def _recipe(want: int = 200, url: dict | None = None, **request):
    return want, url or {}, request


# (method, path) -> (expected status, path parameters, request). ``{name}`` is filled from the board of :func:`_setup`.
RECIPES = {
    ("POST", "/tasks"): _recipe(json={"title": "bravo card"}),
    ("PATCH", "/tasks/{task_id}"): _recipe(url={"task_id": "{held}"}, json={"title": "renamed", "priority": 3}),
    ("DELETE", "/tasks/{task_id}"): _recipe(409, url={"task_id": "{free}"}),
    ("POST", "/tasks/bulk"): _recipe(json={"ids": ["{held}", "{free}"], "archive": True}),
    ("POST", "/tasks/{task_id}/comments"): _recipe(url={"task_id": "{held}"}, json={"body": "synthetic comment"}),
    ("POST", "/tasks/{task_id}/attachments"): _recipe(url={"task_id": "{free}"}, files={"file": ("a.txt", b"x")}),
    ("DELETE", "/attachments/{attachment_id}"): _recipe(url={"attachment_id": "{attachment}"}),
    ("POST", "/links"): _recipe(json={"parent_id": "{free}", "child_id": "{other}"}),
    ("DELETE", "/links"): _recipe(params={"parent_id": "{free}", "child_id": "{held}"}),
    ("POST", "/runs/{run_id}/terminate"): _recipe(url={"run_id": "{run}"}, json={}),
    ("POST", "/tasks/{task_id}/reclaim"): _recipe(url={"task_id": "{running}"}, json={}),
    ("POST", "/tasks/{task_id}/specify"): _recipe(url={"task_id": "{triage}"}, json={}),
    ("POST", "/tasks/{task_id}/decompose"): _recipe(url={"task_id": "{triage}"}, json={}),
    ("POST", "/tasks/{task_id}/reassign"): _recipe(url={"task_id": "{free}"}, json={"profile": ""}),
    ("POST", "/tasks/{task_id}/request-changes"): _recipe(409, url={"task_id": "{free}"}, json={"reason": "again"}),
    ("POST", "/estimate"): _recipe(json={"title": "bravo card"}),
    ("POST", "/tasks/{task_id}/estimate"): _recipe(url={"task_id": "{free}"}),
    ("POST", "/tasks/{task_id}/home-subscribe/{platform}"): _recipe(url={"task_id": "{free}", "platform": "fake"}),
    ("DELETE", "/tasks/{task_id}/home-subscribe/{platform}"): _recipe(url={"task_id": "{free}", "platform": "fake"}),
    ("POST", "/dispatch"): _recipe(),
    ("POST", "/boards"): _recipe(json={"slug": "synthetic-new"}),
    ("PATCH", "/boards/{slug}"): _recipe(url={"slug": BOARD}, json={"name": "House"}),
    ("DELETE", "/boards/{slug}"): _recipe(400, url={"slug": BOARD}),
    ("POST", "/boards/{slug}/export"): _recipe(url={"slug": BOARD}, json={}),
    ("POST", "/boards/import"): _recipe(json={"archive": "{archive}", "slug": "synthetic-import"}),
    ("PATCH", "/profiles/{profile_name}"): _recipe(url={"profile_name": "default"}, json={"description": "text"}),
    ("POST", "/profiles/{profile_name}/describe-auto"): _recipe(url={"profile_name": "default"}, json={}),
    ("PUT", "/orchestration"): _recipe(json={"auto_decompose": False}),
}


def _db():
    return contextlib.closing(kb.connect(board=BOARD))


def _setup(tmp_path, monkeypatch, *, linear: bool, running: bool = False) -> dict:
    """One board with a card per state a route needs. On Linear ``held`` is ready but held by a status request.
    ``running``: one card is claimed (a board with one refuses its removal for that reason alone)."""
    _home(tmp_path, monkeypatch, "h", linear=linear, board=BOARD)
    if not linear:
        kb.create_board(BOARD)
    from hermes_cli import kanban_db_dispatch as kbd, kanban_transfer, profiles
    monkeypatch.setattr(profiles, "profile_exists", lambda name: True)
    spawned: list = []
    monkeypatch.setattr(kbd, "_default_spawn", lambda task, *a, **k: spawned.append(task.id))
    reply = json.dumps({"title": "specified", "body": "text", "fanout": False, "description": "text", "est_tokens": 1})
    monkeypatch.setattr("agent.auxiliary_client.call_llm", lambda **kw: types.SimpleNamespace(
        model="fake", choices=[types.SimpleNamespace(message=types.SimpleNamespace(content=reply))]))
    ids: dict = {"spawned": spawned}
    with _db() as conn:
        for name in ("free", "other"):
            ids[name] = kb.create_task(conn, title=f"{name} card")
        ids["triage"] = kb.create_task(conn, title="triage card", triage=True)
        if running:
            ids["running"] = kb.create_task(conn, title="running card", assignee="lane-a")
            ids["run"] = kb.claim_task(conn, ids["running"], claimer="synthetic-claim").current_run_id
        ids["held"] = kb.create_task(conn, title="held card", assignee="lane-a")
        kb.link_tasks(conn, ids["free"], ids["held"], kind="derived-from")
        note = tmp_path / "note.txt"
        note.write_text("x", encoding="utf-8")
        ids["attachment"] = kb.add_attachment(conn, ids["free"], filename="note.txt", stored_path=str(note), size=1)
        if linear:
            lo.status_request(conn, ids["held"], "ready", "Done")
        assert kb.get_task(conn, ids["held"]).status == "ready"
    ids["archive"] = str(tmp_path / "board.tar.gz")
    kanban_transfer.export_board(BOARD, ids["archive"])
    return ids


def _client(monkeypatch, router: APIRouter | None = None) -> TestClient:
    router = router or _router()
    plugin = sys.modules["hermes_dashboard_plugin_kanban_provenance_test_linear"]
    monkeypatch.setattr(plugin, "_configured_home_channels", lambda: [
        {"platform": "fake", "chat_id": "1", "thread_id": "", "name": "Home"}])
    app = FastAPI()
    app.include_router(router, prefix=API)
    return naming_board(TestClient(app), BOARD)


def _fill(value, ids: dict):
    if isinstance(value, str):
        return str(ids[value[1:-1]]) if value.startswith("{") else value
    if isinstance(value, dict):
        return {k: _fill(v, ids) for k, v in value.items()}
    return [_fill(v, ids) for v in value] if isinstance(value, list) else value


def _call(client: TestClient, method: str, path: str, recipe, ids: dict):
    _want, url, request = recipe
    return client.request(method, API + path.format(**_fill(url, ids)), **_fill(request, ids))


def _cards() -> dict:
    with _db() as conn:
        return dict(conn.execute("SELECT id, status FROM tasks").fetchall())


def damage(before: dict, ids: dict) -> list:
    """What the CLI's gates forbid on an enrolled board and this board shows happened."""
    if not kb._board_db_path_ignoring_pin(BOARD).is_file():
        return ["the enrolled board is gone"]
    after = _cards()
    out = [f"{card} was hard-deleted" for card in before if card not in after]
    if after.get(ids["held"]) == "running" or ids["held"] in ids["spawned"]:
        out.append("a held card was claimed")
    return out


def test_every_mutating_route_has_a_recipe_run_against_a_linear_board():
    routes = mutating_routes(_router())
    assert routes - set(RECIPES) == set(), "new mutating route: add a request to RECIPES, it is run on a Linear board"
    assert set(RECIPES) - routes == set(), "RECIPES names a route that is gone"


@pytest.mark.parametrize("route", sorted(RECIPES), ids=" ".join)
def test_no_mutating_route_gets_round_the_linear_gates(tmp_path, monkeypatch, fake, route):
    ids = _setup(tmp_path, monkeypatch, linear=True, running="{run" in repr(RECIPES[route]))
    client, before = _client(monkeypatch), _cards()
    r = _call(client, *route, RECIPES[route], ids)
    assert r.status_code == RECIPES[route][0], r.text      # the route did its work, or refused
    assert damage(before, ids) == []
    assert fake.sends == []


def test_the_walk_catches_an_ungated_route(tmp_path, monkeypatch, fake):
    """The guard itself: routes that go round the store verbs are unlisted, and once listed they are caught."""
    router = _router()

    @router.post("/tasks/{task_id}/purge")
    def purge(task_id: str):
        with _db() as conn, kb.write_txn(conn):
            conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))

    @router.post("/tasks/{task_id}/take")
    def take(task_id: str):
        with _db() as conn:
            kb.claim_task(conn, task_id)                    # the claim verb without its door

    new = {("POST", "/tasks/{task_id}/purge"), ("POST", "/tasks/{task_id}/take")}
    assert mutating_routes(router) - set(RECIPES) == new
    ids = _setup(tmp_path, monkeypatch, linear=True)
    client, before = _client(monkeypatch, router), _cards()
    assert client.post(f"{API}/tasks/{ids['held']}/take").status_code == 200
    assert client.post(f"{API}/tasks/{ids['free']}/purge").status_code == 200
    assert damage(before, ids) == [f"{ids['free']} was hard-deleted", "a held card was claimed"]


# --- the two refusals, next to the CLI's and to a SQLite board --------------------------------------------------------

@pytest.mark.parametrize("params", [{}, {"force": "true"}])
def test_delete_is_refused_with_the_cli_sentence_and_archive_works(tmp_path, monkeypatch, fake, params):
    ids = _setup(tmp_path, monkeypatch, linear=True)
    client, card = _client(monkeypatch), ids["free"]
    r = client.delete(f"{API}/tasks/{card}", params=params)
    assert r.status_code == 409 and r.json() == {"detail": REFUSED.format(card), "code": lo.REFUSE_HARD_DELETE}
    r = client.post(f"{API}/tasks/bulk", json={"ids": [card], "archive": True})
    assert r.json()["results"] == [{"id": card, "ok": True}]
    step = cli("archive", "--rm", card, board=BOARD)
    assert step["exit"] == 1 and REFUSED.format(card) in step["stderr"]
    assert _cards()[card] == "archived"


def test_delete_on_a_sqlite_board_is_unchanged(tmp_path, monkeypatch):
    ids = _setup(tmp_path, monkeypatch, linear=False, running=True)
    client, card = _client(monkeypatch), ids["free"]
    r = client.delete(f"{API}/tasks/{card}")
    assert r.status_code == 200 and r.json() == {"deleted": True, "task_id": card} and card not in _cards()
    assert client.delete(f"{API}/tasks/{card}").status_code == 404
    monkeypatch.setattr(kb, "_pid_alive", lambda pid: True)
    r = client.delete(f"{API}/tasks/{ids['running']}")
    assert r.status_code == 409 and set(r.json()) == {"detail"} and "running with a live worker" in r.json()["detail"]


@pytest.mark.parametrize("params", [{}, {"delete": "true"}])
def test_board_delete_says_what_boards_rm_says(tmp_path, monkeypatch, fake, params):
    _setup(tmp_path, monkeypatch, linear=True)
    client = _client(monkeypatch)
    r = client.delete(f"{API}/boards/{BOARD}", params=params)
    assert r.status_code == 400 and "linear-unenrol" in r.json()["detail"]
    assert r.json()["detail"] in cli("boards", "rm", BOARD, board=BOARD)["stderr"]
    assert kb._board_db_path_ignoring_pin(BOARD).is_file()


def test_board_delete_on_a_sqlite_board_is_unchanged(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, linear=False)
    r = _client(monkeypatch).delete(f"{API}/boards/{BOARD}")
    assert r.status_code == 200 and r.json()["result"]["action"] == "archived"
    assert not kb._board_db_path_ignoring_pin(BOARD).is_file()


def test_client_offers_archive_when_linear_refuses_a_delete():
    node = shutil.which("node")
    if not node:
        pytest.skip("node not available")
    bundle = Path(__file__).resolve().parents[2] / "plugins" / "kanban" / "dashboard" / "dist" / "index.js"
    probe = Path(__file__).parent / "fixtures" / "kanban_linear_delete_probe.js"
    result = subprocess.run([node, str(probe), str(bundle)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, f"stdout={result.stdout!r} stderr={result.stderr!r}"
    assert "PASS" in result.stdout
