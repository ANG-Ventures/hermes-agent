"""Tests for Kanban task file attachments (#35338).

Covers three layers:
  * ``hermes_cli.kanban_db`` accessors (add/list/get/delete + path helpers)
  * the dashboard REST surface (upload / list / download / delete)
  * worker-context surfacing so a kanban worker sees the absolute paths

The plugin router is attached to a bare FastAPI app — same approach as
``test_kanban_dashboard_plugin.py`` — so we exercise the real HTTP path
(multipart upload, streaming download) without the whole dashboard.
"""

from __future__ import annotations

import importlib.util
import sys
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from tests.plugins._kanban_board_client import naming_board

from hermes_cli import kanban_attachment_files as attachment_files
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_workspace as kbw


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _load_plugin_router():
    repo_root = Path(__file__).resolve().parents[2]
    plugin_file = repo_root / "plugins" / "kanban" / "dashboard" / "plugin_api.py"
    assert plugin_file.exists(), f"plugin file missing: {plugin_file}"
    spec = importlib.util.spec_from_file_location(
        "hermes_dashboard_plugin_kanban_attach_test", plugin_file,
    )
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
    kb.init_db()
    return home


@pytest.fixture
def client(kanban_home):
    app = FastAPI()
    app.include_router(_load_plugin_router(), prefix="/api/plugins/kanban")
    return naming_board(TestClient(app))


def _make_task(conn, title="t") -> str:
    return kb.create_task(conn, title=title)


# ---------------------------------------------------------------------------
# DB-layer accessors
# ---------------------------------------------------------------------------


def test_add_list_get_delete_attachment(kanban_home, tmp_path):
    conn = kbc.connect()
    try:
        task_id = _make_task(conn)
        # Write a real blob under the per-task dir so delete can unlink it.
        dest_dir = kb.task_attachments_dir(task_id)
        dest_dir.mkdir(parents=True, exist_ok=True)
        blob = dest_dir / "source.pdf"
        blob.write_bytes(b"%PDF-1.4 fake")

        att_id = kb.add_attachment(
            conn,
            task_id,
            filename="source.pdf",
            stored_path=str(blob),
            content_type="application/pdf",
            size=blob.stat().st_size,
            uploaded_by="tester",
        )
        assert att_id > 0

        atts = kb.list_attachments(conn, task_id)
        assert len(atts) == 1
        a = atts[0]
        assert a.filename == "source.pdf"
        assert a.content_type == "application/pdf"
        assert a.size == len(b"%PDF-1.4 fake")
        assert a.uploaded_by == "tester"
        assert a.stored_path == str(blob)

        got = kb.get_attachment(conn, att_id)
        assert got is not None and got.id == att_id

        removed = kb.delete_attachment(conn, att_id)
        assert removed is not None and removed.id == att_id
        assert kb.list_attachments(conn, task_id) == []
        assert not blob.exists(), "delete should unlink the on-disk blob"
        assert kb.get_attachment(conn, att_id) is None
    finally:
        conn.close()



def test_delete_attachment_missing_returns_none(kanban_home):
    conn = kbc.connect()
    try:
        assert kb.delete_attachment(conn, 999999) is None
    finally:
        conn.close()


def test_delete_attachment_keeps_blob_referenced_by_another_row(kanban_home):
    conn = kbc.connect()
    try:
        task_id = _make_task(conn)
        blob = kb.task_attachments_dir(task_id) / "shared.txt"
        blob.parent.mkdir(parents=True, exist_ok=True)
        blob.write_bytes(b"shared attachment")

        first_id = kb.add_attachment(
            conn,
            task_id,
            filename="first.txt",
            stored_path=str(blob),
            size=blob.stat().st_size,
        )
        second_id = kb.add_attachment(
            conn,
            task_id,
            filename="second.txt",
            stored_path=str(blob),
            size=blob.stat().st_size,
        )

        assert kb.delete_attachment(conn, first_id) is not None
        assert blob.exists(), "a surviving attachment row must keep its shared blob"
        assert kb.get_attachment(conn, second_id) is not None
    finally:
        conn.close()


def test_delete_attachment_keeps_blob_outside_attachments_root(kanban_home, tmp_path):
    outside = tmp_path / "outside-keep.txt"
    outside.write_bytes(b"keep")
    with kbc.connect_closing() as conn:
        task_id = _make_task(conn)
        att_id = kb.add_attachment(
            conn, task_id, filename="keep.txt", stored_path=str(outside), size=4,
        )
        assert kb.delete_attachment(conn, att_id) is not None
        assert kb.get_attachment(conn, att_id) is None
    assert outside.read_bytes() == b"keep"


def test_delete_attachment_respects_board_root_and_unlinks_in_board_blob(kanban_home, client, tmp_path):
    kb.create_board("alpha", name="Alpha")
    kb.create_board("beta", name="Beta")

    outside_api = tmp_path / "outside-api-keep.txt"
    outside_api.write_bytes(b"keep-api")
    beta_blob = kb.attachments_root(board="beta") / "t_beta0001" / "other.txt"
    beta_blob.parent.mkdir(parents=True, exist_ok=True)
    beta_blob.write_bytes(b"beta")

    with kbc.connect_closing(board="alpha") as conn:
        task_id = _make_task(conn)
        in_board_id = kb.store_attachment_bytes(conn, task_id, "local.txt", b"local", board="alpha")
        in_board_row = kb.get_attachment(conn, in_board_id)
        assert in_board_row is not None
        in_board_path = Path(in_board_row.stored_path)

        cross_id = kb.add_attachment(
            conn, task_id, filename="other.txt", stored_path=str(beta_blob), size=4,
        )
        api_id = kb.add_attachment(
            conn, task_id, filename="keep-api.txt", stored_path=str(outside_api), size=8,
        )

        # In-board blob is still unlinked when its only row is removed.
        assert kb.delete_attachment(conn, in_board_id, board="alpha") is not None
        assert not in_board_path.exists()

        # Cross-board blob survives while the row is removed.
        assert kb.delete_attachment(conn, cross_id, board="alpha") is not None
        assert kb.get_attachment(conn, cross_id) is None
        assert beta_blob.read_bytes() == b"beta"

    resp = client.delete(f"/api/plugins/kanban/attachments/{api_id}", params={"board": "alpha"})
    assert resp.status_code == 200
    assert outside_api.read_bytes() == b"keep-api"


# ---------------------------------------------------------------------------
# Worker context surfacing
# ---------------------------------------------------------------------------


def test_worker_context_lists_attachments_with_absolute_path(kanban_home):
    conn = kbc.connect()
    try:
        task_id = _make_task(conn, title="translate PDF")
        dest_dir = kb.task_attachments_dir(task_id)
        dest_dir.mkdir(parents=True, exist_ok=True)
        blob = dest_dir / "manual.pdf"
        blob.write_bytes(b"data")
        kb.add_attachment(
            conn,
            task_id,
            filename="manual.pdf",
            stored_path=str(blob.resolve()),
            content_type="application/pdf",
            size=4,
        )
        ctx = kb.build_worker_context(conn, task_id)
        assert "## Attachments" in ctx
        assert "manual.pdf" in ctx
        # The board-host path is kept for local readers; pool-host workers read
        # the bytes by id through kanban_attachment_read (t_0fc58360).
        assert str(blob.resolve()) in ctx
        assert "kanban_attachment_read" in ctx
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# REST surface — upload / list / download / delete round-trip
# ---------------------------------------------------------------------------


def _create_task_via_api(client) -> str:
    r = client.post("/api/plugins/kanban/tasks", json={"title": "x"})
    assert r.status_code == 200, r.text
    return r.json()["task"]["id"]


def test_upload_list_download_delete_roundtrip(client):
    task_id = _create_task_via_api(client)
    content = b"hello attachment world"

    # Upload
    r = client.post(
        f"/api/plugins/kanban/tasks/{task_id}/attachments",
        files={"file": ("notes.txt", content, "text/plain")},
    )
    assert r.status_code == 200, r.text
    att = r.json()["attachment"]
    assert att["filename"] == "notes.txt"
    assert att["size"] == len(content)
    att_id = att["id"]

    # List (drawer also embeds it in GET /tasks/:id)
    r = client.get(f"/api/plugins/kanban/tasks/{task_id}/attachments")
    assert r.status_code == 200
    assert [a["filename"] for a in r.json()["attachments"]] == ["notes.txt"]

    detail = client.get(f"/api/plugins/kanban/tasks/{task_id}").json()
    assert "attachments" in detail
    assert len(detail["attachments"]) == 1

    # Download streams the exact bytes back
    r = client.get(f"/api/plugins/kanban/attachments/{att_id}")
    assert r.status_code == 200
    assert r.content == content

    # Delete removes the row and the file
    r = client.delete(f"/api/plugins/kanban/attachments/{att_id}")
    assert r.status_code == 200
    assert client.get(f"/api/plugins/kanban/attachments/{att_id}").status_code == 404
    assert client.get(
        f"/api/plugins/kanban/tasks/{task_id}/attachments"
    ).json()["attachments"] == []


def _read_events() -> list:
    """Every ``attachment_read`` event on the board, whichever card it is on."""
    with kbc.connect_closing() as conn:
        return [kb.Event.from_row(r) for r in conn.execute(
            "SELECT * FROM task_events WHERE kind = 'attachment_read' ORDER BY id")]


@pytest.mark.parametrize("session, user", [
    (None, {}),
    (SimpleNamespace(provider="session-token", display_name="shared", user_id="shared"), {}),
    (SimpleNamespace(provider="oidc", display_name="ada@example.com", user_id="u1"), {"user": "ada"}),
])
def test_a_download_leaves_one_event_that_names_the_dashboard(kanban_home, monkeypatch, session, user):
    """t_33a506cb: the whole payload, so no content, file name, path or network address can be in it."""
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    app = FastAPI()
    app.include_router(_load_plugin_router(), prefix="/api/plugins/kanban")

    @app.middleware("http")
    async def signed_in(request, call_next):  # what the dashboard's auth gate does
        request.state.session = session
        return await call_next(request)

    client = naming_board(TestClient(app))
    task_id = _create_task_via_api(client)
    sent = client.post(f"/api/plugins/kanban/tasks/{task_id}/attachments",
                       files={"file": ("leaked-name.txt", b"hunter2", "text/plain")})
    att_id = sent.json()["attachment"]["id"]
    assert _read_events() == []
    assert client.get(f"/api/plugins/kanban/attachments/{att_id}").content == b"hunter2"
    (event,) = _read_events()
    assert event.task_id == task_id
    assert event.payload == {"attachment_id": att_id, "by": "dashboard", "session": None, **user}


def test_a_refused_or_missing_download_leaves_no_event(client, tmp_path):
    task_id = _create_task_via_api(client)
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"outside")
    with kbc.connect_closing() as conn:
        escaped = kb.add_attachment(conn, task_id, filename="o.txt", stored_path=str(outside), size=7)
        gone = kb.add_attachment(
            conn, task_id, filename="g.txt", stored_path=str(kb.task_attachments_dir(task_id) / "g.txt"), size=1)
    for att_id in (9999, escaped, gone):
        assert client.get(f"/api/plugins/kanban/attachments/{att_id}").status_code == 404
    assert _read_events() == []


def test_upload_rejects_linked_task_attachment_directory(client, kanban_home):
    task_id = _create_task_via_api(client)
    outside = kanban_home / "outside"
    outside.mkdir()
    task_dir = kb.task_attachments_dir(task_id)
    task_dir.parent.mkdir(parents=True, exist_ok=True)
    try:
        task_dir.symlink_to(outside, target_is_directory=True)
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"directory symlinks unavailable: {exc}")

    response = client.post(
        f"/api/plugins/kanban/tasks/{task_id}/attachments",
        files={"file": ("notes.txt", b"notes", "text/plain")},
    )

    assert response.status_code == 400
    assert not (outside / "notes.txt").exists()


def test_upload_sanitizes_traversal_filename(client):
    task_id = _create_task_via_api(client)
    r = client.post(
        f"/api/plugins/kanban/tasks/{task_id}/attachments",
        files={"file": ("../../../../etc/passwd", b"x", "text/plain")},
    )
    assert r.status_code == 200, r.text
    stored_path = r.json()["attachment"]["stored_path"]
    # The leaf name only; never escapes the per-task attachments dir.
    assert Path(stored_path).name == "passwd"
    task_dir = kb.task_attachments_dir(task_id).resolve()
    assert Path(stored_path).resolve().is_relative_to(task_dir)


# ---------------------------------------------------------------------------
# Shared helper — store_attachment_bytes (used by dashboard + tool + CLI)
# ---------------------------------------------------------------------------


@pytest.fixture
def other_writer(monkeypatch):
    """Another writer takes the free name between the look and the open, once per patched name finder."""
    taken = []

    def patch(finder):
        real = getattr(attachment_files, finder)

        def racing(*args):
            path = real(*args)
            if not taken:
                path.write_bytes(b"the other writer's")
                taken.append(path)
            return path
        monkeypatch.setattr(attachment_files, finder, racing)
        return taken
    return patch


def _stored(task_id):
    with kbc.connect() as conn:
        return {a.filename: Path(a.stored_path).read_bytes() for a in kb.list_attachments(conn, task_id)}


def test_store_bytes_never_overwrites_a_name_taken_meanwhile(kanban_home, other_writer):
    taken = other_writer("collision_free_path")
    with kbc.connect() as conn:
        task_id = _make_task(conn)
        kb.store_attachment_bytes(conn, task_id, "report.txt", b"mine")
    assert taken[0].read_bytes() == b"the other writer's"
    assert _stored(task_id) == {"report (1).txt": b"mine"}


def test_dashboard_upload_never_overwrites_a_name_taken_meanwhile(client, other_writer):
    taken = other_writer("collision_free_path")
    with kbc.connect() as conn:
        task_id = _make_task(conn)
    r = client.post(f"/api/plugins/kanban/tasks/{task_id}/attachments", files={"file": ("report.txt", b"mine")})
    assert r.status_code == 200, r.text
    assert taken[0].read_bytes() == b"the other writer's"
    assert _stored(task_id) == {"report (1).txt": b"mine"}


def test_completion_copy_keeps_the_file_that_took_its_name(kanban_home, other_writer):
    taken = other_writer("unique_attachment_path")
    with kbc.connect() as conn:
        task_id = _make_task(conn)
        ws = kbw.resolve_workspace(kb.get_task(conn, task_id))
        kbw.set_workspace_path(conn, task_id, ws)
        (ws / "chart.png").write_bytes(b"mine")
        assert kb.complete_task(conn, task_id, result="ok", metadata={"artifacts": [str(ws / "chart.png")]})
    assert taken[0].read_bytes() == b"the other writer's"
    assert _stored(task_id) == {"chart_1.png": b"mine"}


def test_dashboard_upload_keeps_the_file_of_a_row_that_was_committed(client, monkeypatch):
    """``write_txn`` can raise after its COMMIT; without the file the committed row would download as a 404."""
    with kbc.connect() as conn:
        task_id = _make_task(conn)

    def torn(_conn):
        raise sqlite3.DatabaseError("torn extend")
    with monkeypatch.context() as patched:
        patched.setattr(kbc, "_check_file_length_invariant", torn)
        with pytest.raises(sqlite3.DatabaseError):
            client.post(f"/api/plugins/kanban/tasks/{task_id}/attachments", files={"file": ("report.txt", b"mine")})
    assert _stored(task_id) == {"report.txt": b"mine"}


def test_dashboard_upload_that_gets_no_row_leaves_no_file(client, monkeypatch):
    with kbc.connect() as conn:
        task_id = _make_task(conn)

    def refuse(*_a, **_k):
        raise ValueError("no row")
    monkeypatch.setattr(kb, "add_attachment", refuse)
    r = client.post(f"/api/plugins/kanban/tasks/{task_id}/attachments", files={"file": ("report.txt", b"mine")})
    assert r.status_code == 400
    assert list(kb.task_attachments_dir(task_id).iterdir()) == []


# ---------------------------------------------------------------------------
# CLI — hermes kanban attach / attachments / attach-rm
# ---------------------------------------------------------------------------


def test_cli_attach_attachments_and_rm(kanban_home, tmp_path):
    from hermes_cli.kanban import run_slash

    conn = kbc.connect()
    try:
        task_id = _make_task(conn, title="cli-attach")
    finally:
        conn.close()

    src = tmp_path / "upload.txt"
    src.write_bytes(b"cli file body")

    out = run_slash(f"attach {task_id} {src}")
    assert "Attached" in out, out

    conn = kbc.connect()
    try:
        atts = kb.list_attachments(conn, task_id)
        assert len(atts) == 1
        att_id = atts[0].id
        assert atts[0].filename == "upload.txt"
        assert Path(atts[0].stored_path).read_bytes() == b"cli file body"
    finally:
        conn.close()

    listed = run_slash(f"attachments {task_id}")
    assert "upload.txt" in listed

    removed = run_slash(f"--board default attach-rm {att_id}")
    assert "Deleted attachment" in removed
    conn = kbc.connect()
    try:
        assert kb.list_attachments(conn, task_id) == []
    finally:
        conn.close()
