"""Dashboard writes on a board enrolled for Linear say the save is local and awaiting Linear (t_a57ce071).

Before: ``PATCH /tasks/{id}`` on an enrolled board with Linear unreachable returned only ``{"task": ...}``; the capture
row stayed dirty and the card pending, and nothing told the operator Linear had not confirmed the edit. Now the
write response carries the receipt the CLI and the tools already use (``"linear": {"status", "reason"}``), decided
from the board file alone: the dashboard sends nothing to Linear itself, so it never reports a confirmation. The task
detail carries the card's current state (pending, confirmed or conflict), so the drawer shows it until linear-sync
confirms the card.

Offline: Linear is W1's recorded GraphQL fake (``FakeLinear``). Synthetic boards and text in ``tmp_path``; no network,
no credentials, no live board.
"""
from __future__ import annotations

import contextlib
import importlib.util
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_linear_out as lo
from hermes_cli import kanban_mirror_egress as eg
from tests.plugins._kanban_board_client import naming_board
from tests.hermes_cli.test_kanban_linear_transport import FakeLinear, _cli_board
from tests.hermes_cli.test_kanban_linear_w5 import _conflicted_card, _inject, cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")
API = "/api/plugins/kanban"
PENDING = {"status": lo.PENDING, "reason": lo.LEFT_FOR_SYNC}


def _router():
    plugin_file = Path(__file__).resolve().parents[2] / "plugins" / "kanban" / "dashboard" / "plugin_api.py"
    spec = importlib.util.spec_from_file_location("hermes_dashboard_plugin_kanban_provenance_test_linear", plugin_file)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod.router


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(_router(), prefix=API)
    return naming_board(TestClient(app))


def _down(fake) -> None:
    def refuse(*_a, **_k):
        raise TimeoutError("synthetic: Linear unreachable")
    fake.post = refuse


@pytest.fixture
def linear_board(tmp_path, monkeypatch):
    """An enrolled board with one confirmed card, then Linear unreachable. Yields (client, fake, card)."""
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    with contextlib.closing(_cli_board(tmp_path, monkeypatch)) as conn:
        card = kb.create_task(conn, title="alpha card", body="synthetic fixture note")
    assert str(kb.kanban_db_path()).startswith(str(tmp_path))
    assert cli("linear-sync")["exit"] == 0                      # enrols the file and confirms the card
    with contextlib.closing(kb.connect()) as conn:
        assert lo.card_state(conn, card) == lo.CONFIRMED
    real = fake.post
    _down(fake)
    yield _client(), fake, card, real


def _state(client, card) -> dict:
    r = client.get(f"{API}/tasks/{card}")
    assert r.status_code == 200, r.text
    return r.json()["task"].get("linear")


@pytest.mark.parametrize("patch", [
    {"title": "alpha card renamed"},
    {"body": "synthetic body two"},
    {"priority": 7},
    {"status": "blocked"},
    {"title": "alpha card renamed", "body": "synthetic body two", "priority": 3},
])
def test_offline_patch_returns_pending_receipt_not_success(linear_board, patch):
    client, fake, card, _real = linear_board
    n = len(fake.requests)
    r = client.patch(f"{API}/tasks/{card}", json=patch)
    assert r.status_code == 200, r.text
    body = r.json()
    for field, want in patch.items():                                   # the SQLite save itself is unchanged
        assert body["task"][field] == want
    assert body["linear"] == PENDING                                    # local save, awaiting Linear
    assert fake.requests[n:] == []                                      # the dashboard sent nothing
    with contextlib.closing(kb.connect()) as conn:
        assert lo.card_state(conn, card) == lo.PENDING
        assert kb.get_task(conn, card).title == body["task"]["title"]
    assert _state(client, card) == {"status": lo.PENDING}


def test_pending_then_confirmed_after_sync(linear_board):
    client, fake, card, real = linear_board
    title = eg.synthetic_text(1, 3)                                     # text the egress policy lets out
    assert client.patch(f"{API}/tasks/{card}", json={"title": title}).json()["linear"] == PENDING
    assert _state(client, card) == {"status": lo.PENDING}
    step = cli("linear-sync")                                           # still down: nothing is confirmed
    assert step["exit"] == 3 and "TimeoutError" in step["stdout"], step
    assert _state(client, card) == {"status": lo.PENDING}
    fake.post = real
    assert cli("linear-sync")["exit"] == 0
    assert _state(client, card) == {"status": lo.CONFIRMED}
    issue = next(iter(fake.issues.values()))
    assert issue["title"] == title


def test_an_edit_linear_sync_does_not_send_stays_pending(linear_board):
    """A free-text rename the egress policy holds back: sync runs clean against Linear, the card is still pending."""
    client, fake, card, real = linear_board
    fake.post = real
    assert client.patch(f"{API}/tasks/{card}", json={"title": "alpha card renamed"}).json()["linear"] == PENDING
    step = cli("linear-sync")
    assert step["exit"] == 3 and f"pending {card}" in step["stdout"] and "field_unapproved:title" in step["stdout"]
    assert _state(client, card) == {"status": lo.PENDING}


def test_create_and_comment_return_the_same_receipt(linear_board):
    client, fake, card, real = linear_board
    n = len(fake.requests)
    r = client.post(f"{API}/tasks", json={"title": "bravo card", "body": "synthetic fixture note"})
    assert r.status_code == 200, r.text
    assert r.json()["linear"] == PENDING and r.json()["task"]["title"] == "bravo card"
    created = r.json()["task"]["id"]
    r = client.post(f"{API}/tasks/{card}/comments", json={"body": eg.synthetic_text(2, 4)})
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "linear": PENDING}
    assert fake.requests[n:] == []
    assert _state(client, created) == {"status": lo.PENDING}
    assert _state(client, card) == {"status": lo.PENDING}
    fake.post = real
    assert cli("linear-sync")["exit"] == 0
    assert _state(client, created) == {"status": lo.CONFIRMED}
    assert _state(client, card) == {"status": lo.CONFIRMED}


def test_a_held_conflict_reads_as_conflict_never_confirmed(tmp_path, monkeypatch):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    card, _iid = _conflicted_card(tmp_path, monkeypatch, fake)
    client = _client()
    n = len(fake.requests)
    r = client.patch(f"{API}/tasks/{card}", json={"title": "alpha card renamed"})
    assert r.status_code == 200, r.text
    assert r.json()["linear"] == {"status": lo.CONFLICT, "reason": f"{card}: {lo.REFUSE_CONFLICT}"}
    assert fake.requests[n:] == []
    assert _state(client, card) == {"status": lo.CONFLICT}
    assert cli("linear-sync")["exit"] == 3                              # sync keeps holding it
    assert _state(client, card) == {"status": lo.CONFLICT}


def test_deferred_board_reports_deferred(tmp_path, monkeypatch):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    with contextlib.closing(_cli_board(tmp_path, monkeypatch)) as conn:
        card = kb.create_task(conn, title="alpha card", body="")
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text(encoding="utf-8") + "        send: deferred\n", encoding="utf-8")
    assert cli("linear-sync")["exit"] == 0
    r = _client().patch(f"{API}/tasks/{card}", json={"title": "alpha card renamed"})
    assert r.json()["linear"] == {"status": lo.PENDING, "reason": lo.DEFERRED}


def test_enrolled_file_needing_repair_reports_pending_with_the_repair_code(linear_board):
    """Apollo's reproduction: an enrolled file whose config no longer names it (an isolated copy, a dropped entry)."""
    client, fake, card, _real = linear_board
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text(encoding="utf-8").replace("default: linear", "default: hermes"), encoding="utf-8")
    r = client.patch(f"{API}/tasks/{card}", json={"title": "alpha card renamed"})
    assert r.status_code == 200, r.text
    assert r.json()["linear"] == {"status": lo.PENDING, "reason": lo.REFUSE_REPAIR}
    assert _state(client, card) == {"status": lo.PENDING, "reason": lo.REFUSE_REPAIR}


def test_unenrolled_board_responses_are_unchanged(tmp_path, monkeypatch):
    with contextlib.closing(_cli_board(tmp_path, monkeypatch, backend="hermes")) as conn:
        card = kb.create_task(conn, title="alpha card", body="")
    client = _client()
    r = client.patch(f"{API}/tasks/{card}", json={"title": "alpha card renamed"})
    assert r.status_code == 200 and set(r.json()) == {"task"}
    assert "linear" not in r.json()["task"]
    r = client.post(f"{API}/tasks/{card}/comments", json={"body": "synthetic comment"})
    assert r.json() == {"ok": True}
    r = client.post(f"{API}/tasks", json={"title": "bravo card"})
    assert "linear" not in r.json()
    assert _state(client, card) is None


def test_bundle_renders_the_receipt_and_the_card_state():
    """The client shows the receipt after a save and the card's Linear state in the drawer; it never says synced
    unless the detail says confirmed."""
    js = (Path(__file__).resolve().parents[2] / "plugins" / "kanban" / "dashboard" / "dist" / "index.js").read_text(
        encoding="utf-8")
    assert "function linearReceiptText(" in js
    assert js.count("linearReceiptText(t, res)") >= 4     # move, create, drawer patch, drawer comment
    assert "hermes-kanban-linear-state" in js
