"""The board's first load stays small, and a card link does not wait for it (t_6557a390).

A 41,000-card board sent every done card with its body: 200 MB before anything showed.
"""
from __future__ import annotations

import shutil
import subprocess
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.plugins._kanban_board_client import naming_board
from tests.plugins.test_kanban_board_done_order import _load_plugin_router
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc

BOARD = "/api/plugins/kanban/board"
DONE = 230


@pytest.fixture
def seeded(tmp_path, monkeypatch):
    """230 done cards (t_d0000 oldest) and 210 open ones, each with a 2 KB body."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    (tmp_path / ".hermes").mkdir()
    kb.init_db()
    app = FastAPI()
    app.include_router(_load_plugin_router(), prefix="/api/plugins/kanban")
    now = int(time.time())
    rows = [(f"t_d{i:04d}", f"done {i}", "x" * 2000, "done", "ann" if i < 5 else "bob", now - 9000 + i) for i in range(DONE)]
    rows += [(f"t_o{i:04d}", f"open {i}", "x" * 2000, "todo", "bob", None) for i in range(210)]
    with kbc.connect() as conn, kb.write_txn(conn):
        conn.executemany(
            "INSERT INTO tasks(id, title, body, status, assignee, completed_at, created_at) VALUES (?, ?, ?, ?, ?, ?, 1)", rows)
        conn.execute("UPDATE tasks SET body = 'the needle' WHERE id = 't_d0001'")
        conn.execute("UPDATE tasks SET title = '100% sure' WHERE id = 't_d0002'")
        conn.execute("INSERT INTO task_runs(task_id, status, started_at, summary) VALUES ('t_d0003', 'completed', 1, 'haystack')")
        conn.execute("UPDATE tasks SET title = 'Échéance de livraison' WHERE id = 't_d0005'")
        conn.execute("UPDATE tasks SET body = CAST(x'ff' || 'RÉSUMÉ' AS TEXT) WHERE id = 't_d0006'")
        conn.execute("UPDATE tasks SET title = 'ΚΟΣΜΟΣ' WHERE id = 't_d0009'")
        conn.execute("UPDATE tasks SET session_id = CASE id WHEN 't_d0007' THEN 'unhomed' WHEN 't_d0008' THEN NULL ELSE 's1' END")
        conn.execute("INSERT INTO task_comments(task_id, author, body, created_at) VALUES ('t_d0229', 'ann', 'hi', 1)")
    return naming_board(TestClient(app))


def _cols(response):
    assert response.status_code == 200, response.text
    return {c["name"]: c for c in response.json()["columns"]}


def test_first_load_has_newest_done_cards_a_total_and_every_open_card(seeded):
    cols = _cols(seeded.get(BOARD))
    done = [t["id"] for t in cols["done"]["tasks"]]
    assert done == [f"t_d{i:04d}" for i in range(DONE - 1, DONE - 201, -1)]
    assert cols["done"]["total"] == DONE
    assert len(cols["todo"]["tasks"]) == 210
    assert cols["done"]["tasks"][0]["comment_count"] == 1
    more = _cols(seeded.get(BOARD, params={"done_limit": 400}))["done"]
    assert len(more["tasks"]) == more["total"] == DONE


def test_cards_leave_out_drawer_text_and_the_response_is_compressed(seeded):
    response = seeded.get(BOARD, headers={"Accept-Encoding": "gzip"})
    assert response.headers["content-encoding"] == "gzip"
    card = _cols(response)["done"]["tasks"][0]
    assert not {"body", "result", "last_failure_error", "diagnostics"} & card.keys()
    assert seeded.get("/api/plugins/kanban/tasks/t_d0229").json()["task"]["body"] == "x" * 2000
    plain = seeded.get(BOARD, headers={"Accept-Encoding": "identity"})
    assert "content-encoding" not in plain.headers and _cols(plain)["done"]["total"] == DONE


@pytest.mark.parametrize("params, ids", [
    ({"q": "NEEDLE"}, ["t_d0001"]),        # body, any case
    ({"q": "100%"}, ["t_d0002"]),          # LIKE wildcards are literal
    ({"q": "haystack"}, ["t_d0003"]),      # run summary
    ({"q": "t_d0004"}, ["t_d0004"]),
    ({"q": "échéance"}, ["t_d0005"]),      # any case outside ASCII too
    ({"q": "ΚΟΣ"}, ["t_d0009"]),           # a final sigma lowercases differently from one inside a word
    ({"q": "résumé"}, ["t_d0006"]),        # in a cell that is not valid UTF-8
    ({"home": "unstamped"}, ["t_d0008", "t_d0007"]),  # no home session: NULL or the stored ``unhomed``
    ({"assignee": "ann"}, [f"t_d{i:04d}" for i in range(4, -1, -1)]),
])
def test_filters_reach_done_cards_outside_the_first_load(seeded, params, ids):
    first = {t["id"] for t in _cols(seeded.get(BOARD))["done"]["tasks"]}
    done = _cols(seeded.get(BOARD, params=params))["done"]
    assert [t["id"] for t in done["tasks"]] == ids and done["total"] == len(ids)
    assert not first & set(ids)


@pytest.mark.parametrize("probe_name", ["kanban_card_link_first_paint_probe.js", "kanban_link_picker_probe.js"])
def test_page_probe(probe_name):
    """A card link shows its drawer while the board loads; dependency pickers offer cards a search hides."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node not available")
    root = Path(__file__).resolve().parents[2]
    probe = Path(__file__).parent / "fixtures" / probe_name
    result = subprocess.run([node, str(probe), str(root / "plugins/kanban/dashboard/dist/index.js")],
                            capture_output=True, text=True, timeout=30, check=False)
    assert result.returncode == 0, f"stdout={result.stdout!r} stderr={result.stderr!r}"
    assert "PASS" in result.stdout
