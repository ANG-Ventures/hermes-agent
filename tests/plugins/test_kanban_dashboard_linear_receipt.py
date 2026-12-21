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
import shutil
import sqlite3
import subprocess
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


def test_a_parent_conflict_reaches_the_write_reply_while_the_detail_reads_pending(tmp_path, monkeypatch):
    """Prism 7ce6c0f480b0: child C of a conflicted gating parent P. The PATCH and comment replies say conflict
    (``C: linear_parent_conflict``) while C's own detail state reads pending. The client keeps the reply apart from
    the state (kanban_linear_receipt_probe.js); here the server side of that pair."""
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    parent, _iid = _conflicted_card(tmp_path, monkeypatch, fake)
    with contextlib.closing(kb.connect()) as conn:
        child = kb.create_task(conn, title="child card", body="", parents=[parent])
        assert lo.conflict_hold(conn, child) == lo.REFUSE_PARENT_CONFLICT
    client = _client()
    n = len(fake.requests)
    want = {"status": lo.CONFLICT, "reason": f"{child}: {lo.REFUSE_PARENT_CONFLICT}"}
    r = client.patch(f"{API}/tasks/{child}", json={"title": "child card renamed"})
    assert r.status_code == 200, r.text
    assert r.json()["task"]["title"] == "child card renamed"
    assert r.json()["linear"] == want
    r = client.post(f"{API}/tasks/{child}/comments", json={"body": eg.synthetic_text(2, 4)})
    assert r.json() == {"ok": True, "linear": want}
    assert fake.requests[n:] == []
    assert _state(client, child) == {"status": lo.PENDING}                 # the state alone would hide the conflict


def test_an_unreadable_enrollment_before_the_write_is_never_a_silent_success(linear_board, monkeypatch):
    """_linear_mark used to turn any read error into "not enrolled": the write then returned no receipt at all."""
    from hermes_cli import kanban_db_capture as cap
    client, fake, card, _real = linear_board
    real = cap.enrollment
    calls = []

    def flaky(conn):
        calls.append(1)
        if len(calls) == 1:                                                  # the read before the write
            raise sqlite3.OperationalError("synthetic: database is locked")
        return real(conn)
    monkeypatch.setattr(cap, "enrollment", flaky)
    r = client.patch(f"{API}/tasks/{card}", json={"title": "alpha card renamed"})
    assert r.status_code == 200, r.text
    assert r.json()["task"]["title"] == "alpha card renamed"                # the SQLite save is unchanged
    assert r.json()["linear"] == {"status": lo.PENDING, "reason": "board_unreadable: OperationalError"}


def test_an_unreadable_enrollment_on_an_unenrolled_board_adds_nothing(tmp_path, monkeypatch):
    with contextlib.closing(_cli_board(tmp_path, monkeypatch, backend="hermes")) as conn:
        card = kb.create_task(conn, title="alpha card", body="")
    client = _client()
    plugin = sys.modules["hermes_dashboard_plugin_kanban_provenance_test_linear"]
    real = plugin._linear_settings
    calls = []

    def flaky(conn):
        calls.append(1)
        if len(calls) == 1:
            raise sqlite3.OperationalError("synthetic: database is locked")
        return real(conn)
    monkeypatch.setattr(plugin, "_linear_settings", flaky)
    r = client.patch(f"{API}/tasks/{card}", json={"title": "alpha card renamed"})
    assert r.status_code == 200 and set(r.json()) == {"task"}, r.text
    assert len(calls) == 2                                                  # decided again after the write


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


def test_client_receipt_lifecycle_through_save_refresh_and_render():
    """Prism 7ce6c0f480b0 / 22273f75d9fd: runs the bundle's own createTask, performMoveTask, loadBoard and the
    drawer's load, doPatch and handleComment under node against a scripted fetch, and reads what the page renders
    after each step: the receipt survives the board refresh, a parent conflict in the reply is shown next to the
    card's pending (or older confirmed) state, the next save replaces it, and it is scoped by board and card."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node not available")
    bundle = Path(__file__).resolve().parents[2] / "plugins" / "kanban" / "dashboard" / "dist" / "index.js"
    probe = Path(__file__).parent / "fixtures" / "kanban_linear_receipt_probe.js"
    result = subprocess.run([node, str(probe), str(bundle)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, f"stdout={result.stdout!r} stderr={result.stderr!r}"
    assert "PASS" in result.stdout
