"""Tests for kanban board export / import (``hermes_cli.kanban_transfer``).

The contract these pin down is "a board survives the trip to another
machine, and nothing that only made sense on the exporting machine comes
with it":

* Content round-trips — tasks, comments, links, events, attachment blobs.
* Runtime state does not — claims, worker PIDs, heartbeats, session ids,
  and gateway chat subscriptions are gone on the far side.
* Paths are re-anchored — attachment rows point into the importing
  board's tree, and tasks whose workspace cannot be rebuilt here are
  parked instead of being fed to the dispatcher.
* An import never mutates a board that already exists.
* A hostile archive cannot write outside the import destination.
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path

import pytest

# Ensure the worktree (not the stale global clone) is first on sys.path.
_WORKTREE = Path(__file__).resolve().parents[2]
if str(_WORKTREE) not in sys.path:
    sys.path.insert(0, str(_WORKTREE))

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_transfer as kt
from hermes_cli.archive_safe import normalize_archive_parts, safe_extract_targz


@pytest.fixture
def kanban_root(tmp_path, monkeypatch):
    """Point kanban at an empty root, and hand back a switcher.

    Export and import have to run against two different machines' state.
    Calling the returned function re-points every kanban path helper at a
    fresh root, which is as close to "the other machine" as a unit test
    gets.
    """
    def _use(name: str) -> Path:
        root = tmp_path / name
        root.mkdir(exist_ok=True)
        monkeypatch.setenv("HERMES_HOME", str(root))
        monkeypatch.setenv("HERMES_KANBAN_HOME", str(root))
        for var in ("HERMES_KANBAN_DB", "HERMES_KANBAN_WORKSPACES_ROOT",
                    "HERMES_KANBAN_ATTACHMENTS_ROOT", "HERMES_KANBAN_BOARD"):
            monkeypatch.delenv(var, raising=False)
        kb._INITIALIZED_PATHS.clear()
        return root

    _use("source")
    return _use


def _seed_board(slug: str = "alpha") -> dict[str, str]:
    """Create a board with one task of each interesting shape."""
    kb.create_board(slug, name="Alpha Board")
    ids = {}
    with kbc.connect_closing(board=slug) as conn:
        ids["scratch"] = kb.create_task(
            conn, title="scratch task", body="body", assignee="coder"
        )
        ids["worktree"] = kb.create_task(
            conn, title="worktree task", assignee="coder",
            workspace_kind="worktree", workspace_path="/exporter/repo",
        )
        kb.add_comment(conn, ids["scratch"], "brooklyn", "a comment")
        kb.link_tasks(conn, ids["scratch"], ids["worktree"])
        kb.store_attachment_bytes(
            conn, ids["scratch"], "notes.txt", b"hello attachment", board=slug
        )
    return ids


def _claim(task_id: str, slug: str = "alpha") -> None:
    """Put a task into the state a live worker would leave behind."""
    with kbc.connect_closing(board=slug) as conn:
        with kb.write_txn(conn):
            conn.execute(
                "UPDATE tasks SET status='running', claim_lock='lock-1', "
                "claim_expires=?, worker_pid=4242, last_heartbeat_at=?, "
                "session_id='sess-xyz', consecutive_failures=2 WHERE id=?",
                (int(time.time()) + 600, int(time.time()), task_id),
            )


def _subscribe(task_id: str, slug: str = "alpha") -> None:
    with kbc.connect_closing(board=slug) as conn:
        with kb.write_txn(conn):
            conn.execute(
                "INSERT INTO kanban_notify_subs "
                "(task_id, platform, chat_id, thread_id, created_at) "
                "VALUES (?, 'telegram', '12345', '', ?)",
                (task_id, int(time.time())),
            )


def _tasks_by_title(slug: str) -> dict[str, dict]:
    with kbc.connect_closing(board=slug) as conn:
        return {
            row["title"]: dict(row)
            for row in conn.execute("SELECT * FROM tasks").fetchall()
        }


# ---------------------------------------------------------------------------
# Round trip
# ---------------------------------------------------------------------------

def test_round_trip_preserves_content(kanban_root, tmp_path):
    _seed_board()
    archive = kt.export_board("alpha", str(tmp_path / "alpha"))["archive"]

    kanban_root("target")
    result = kt.import_board(archive)

    assert result["counts"]["tasks"] == 2
    assert result["counts"]["task_comments"] == 1
    assert result["counts"]["task_links"] == 1

    tasks = _tasks_by_title(result["board"])
    assert set(tasks) == {"scratch task", "worktree task"}
    # create_task prepends an origin line; the authored body travels intact.
    assert tasks["scratch task"]["body"].startswith("origin: ")
    assert tasks["scratch task"]["body"].endswith("\n\nbody")
    assert tasks["scratch task"]["assignee"] == "coder"


def test_attachment_blob_travels_and_is_readable(kanban_root, tmp_path):
    _seed_board()
    archive = kt.export_board("alpha", str(tmp_path / "alpha"))["archive"]

    target_root = kanban_root("target")
    result = kt.import_board(archive)

    with kbc.connect_closing(board=result["board"]) as conn:
        row = conn.execute(
            "SELECT filename, stored_path FROM task_attachments"
        ).fetchone()

    assert row["filename"] == "notes.txt"
    stored = Path(row["stored_path"])
    # Re-anchored under the importing machine's board, not the exporter's.
    assert target_root in stored.parents
    assert stored.read_bytes() == b"hello attachment"


def test_export_without_attachments_drops_the_rows(kanban_root, tmp_path):
    _seed_board()
    archive = kt.export_board(
        "alpha", str(tmp_path / "alpha"), include_attachments=False
    )["archive"]

    kanban_root("target")
    result = kt.import_board(archive)

    # A row whose blob never travelled would be a broken download link in
    # every UI that lists it, so it is dropped and reported.
    assert result["counts"]["task_attachments"] == 0
    assert any("attachment" in w for w in result["warnings"])


def test_workspaces_are_never_exported(kanban_root, tmp_path):
    _seed_board()
    workspace = kb.workspaces_root("alpha") / "junk"
    workspace.mkdir(parents=True)
    (workspace / "huge.bin").write_bytes(b"x" * 1024)

    archive = kt.export_board("alpha", str(tmp_path / "alpha"))["archive"]

    with tarfile.open(archive, "r:gz") as tf:
        names = tf.getnames()
    assert not any("workspaces" in name for name in names)


# ---------------------------------------------------------------------------
# Machine-local state does not travel
# ---------------------------------------------------------------------------

def test_claimed_task_arrives_unclaimed_and_queued(kanban_root, tmp_path):
    ids = _seed_board()
    _claim(ids["scratch"])
    archive = kt.export_board("alpha", str(tmp_path / "alpha"))["archive"]

    # A legacy claim has no open run to trigger cleanup. Inspect the shipped
    # database itself: the importing board also filters local columns.
    with tarfile.open(archive, "r:gz") as tf:
        snapshot = tmp_path / "snapshot.db"
        snapshot.write_bytes(tf.extractfile("alpha/kanban.db").read())
    with contextlib.closing(sqlite3.connect(snapshot)) as db:
        assert db.execute(
            "SELECT claim_lock, claim_expires, worker_pid, last_heartbeat_at FROM tasks WHERE id=?",
            (ids["scratch"],),
        ).fetchone() == (None, None, None, None)

    kanban_root("target")
    result = kt.import_board(archive)

    task = _tasks_by_title(result["board"])["scratch task"]
    # A claim held by a PID on the exporting machine must not survive, or
    # the importing dispatcher inherits a lock nothing will ever release.
    assert task["status"] == "ready"
    assert task["claim_lock"] is None
    assert task["claim_expires"] is None
    assert task["worker_pid"] is None
    assert task["last_heartbeat_at"] is None
    assert task["current_run_id"] is None
    # Another machine's session ids mean nothing here: imported cards are
    # homeless -- stamped 'unhomed' (never NULL, see kanban_db.UNHOMED_SESSION).
    assert task["session_id"] == "unhomed"
    assert task["consecutive_failures"] == 0


def test_gateway_subscriptions_never_travel(kanban_root, tmp_path):
    ids = _seed_board()
    _subscribe(ids["scratch"])
    archive = kt.export_board("alpha", str(tmp_path / "alpha"))["archive"]

    # Not merely dropped on import — the chat id must not be in the file
    # at all, because the archive is the thing that gets shared.
    kanban_root("target")
    result = kt.import_board(archive)
    with kbc.connect_closing(board=result["board"]) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM kanban_notify_subs"
        ).fetchone()[0] == 0

    assert b"12345" not in Path(archive).read_bytes()


def test_unresolvable_workspaces_are_parked_not_dispatched(kanban_root, tmp_path):
    _seed_board()
    archive = kt.export_board("alpha", str(tmp_path / "alpha"))["archive"]

    kanban_root("target")
    result = kt.import_board(archive)
    tasks = _tasks_by_title(result["board"])

    # The worktree lived on the exporting machine's disk. Letting the
    # dispatcher claim this would fail workspace resolution twice and trip
    # the failure breaker, so it waits for a human instead.
    assert tasks["worktree task"]["status"] == "triage"
    assert tasks["worktree task"]["workspace_path"] is None
    assert result["tasks_parked"] == 1

    # A scratch task needs no path — it regenerates one under this board.
    assert tasks["scratch task"]["status"] == "ready"
    assert tasks["scratch task"]["workspace_path"] is None


def test_board_metadata_loses_exporter_local_paths(kanban_root, tmp_path):
    kb.create_board("alpha", name="Alpha Board",
                    default_workdir="/exporter/repo", project_id="proj-1")
    archive = kt.export_board("alpha", str(tmp_path / "alpha"))["archive"]

    kanban_root("target")
    result = kt.import_board(archive)
    meta = kb.read_board_metadata(result["board"])

    assert meta["name"] == "Alpha Board"
    assert meta["default_workdir"] is None
    assert meta["project_id"] is None


# ---------------------------------------------------------------------------
# Import never overwrites
# ---------------------------------------------------------------------------

def test_slug_collision_creates_a_new_board(kanban_root, tmp_path):
    _seed_board()
    archive = kt.export_board("alpha", str(tmp_path / "alpha"))["archive"]

    kanban_root("target")
    first = kt.import_board(archive)
    second = kt.import_board(archive)

    assert first["board"] == "alpha"
    assert second["board"] != first["board"]
    assert second["renamed"] is True
    assert second["requested_board"] == "alpha"
    # The board that was already there is untouched.
    assert len(_tasks_by_title(first["board"])) == 2


def test_import_skips_db_only_directories(kanban_root, tmp_path):
    _seed_board()
    archive = kt.export_board("alpha", str(tmp_path / "alpha"))["archive"]
    kanban_root("target")
    for slug in ("alpha", "alpha-2"):
        folder = kb.board_dir(slug)
        folder.mkdir(parents=True)
        with kbc.connect_closing(db_path=folder / "kanban.db") as conn:
            kb.create_task(conn, title="prior task")

    result = kt.import_board(archive)

    assert result["board"] == "alpha-3"
    assert set(_tasks_by_title(result["board"])) == {"scratch task", "worktree task"}
    for slug in ("alpha", "alpha-2"):
        assert kb.board_exists(slug)  # fork: a kanban.db with cards in it is a board, board.json or not
        assert set(_tasks_by_title(slug)) == {"prior task"}


def test_import_never_targets_the_default_board(kanban_root, tmp_path):
    with kbc.connect_closing(board="default") as conn:
        kb.create_task(conn, title="exported default task")
    archive = kt.export_board("default", str(tmp_path / "default"))["archive"]

    kanban_root("target")
    with kbc.connect_closing(board="default") as conn:
        kb.create_task(conn, title="local default task")

    result = kt.import_board(archive)

    assert result["board"] != "default"
    assert set(_tasks_by_title("default")) == {"local default task"}
    assert set(_tasks_by_title(result["board"])) == {"exported default task"}


def test_explicit_slug_is_honoured(kanban_root, tmp_path):
    _seed_board()
    archive = kt.export_board("alpha", str(tmp_path / "alpha"))["archive"]

    kanban_root("target")
    result = kt.import_board(archive, "renamed-board")

    assert result["board"] == "renamed-board"
    assert result["renamed"] is False
    assert kb.get_current_board() == kb.DEFAULT_BOARD  # an import never selects a board (S7)


# ---------------------------------------------------------------------------
# Hostile / malformed input
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("member", [
    "../escape.txt",
    "board/../../escape.txt",
    "/etc/passwd",
    "C:\\Windows\\system32",
    "board\\..\\..\\escape.txt",
])
def test_traversal_members_are_rejected(member):
    with pytest.raises(ValueError):
        normalize_archive_parts(member)


def test_extract_refuses_a_symlink_member(tmp_path):
    archive = tmp_path / "evil.tar.gz"
    with tarfile.open(archive, "w:gz") as tf:
        link = tarfile.TarInfo("payload/link")
        link.type = tarfile.SYMTYPE
        link.linkname = "/etc/passwd"
        tf.addfile(link)

    with pytest.raises(ValueError, match="Unsupported archive member"):
        safe_extract_targz(archive, tmp_path / "out")


def test_import_rejects_a_non_kanban_archive(kanban_root, tmp_path):
    payload = tmp_path / "notaboard"
    payload.mkdir()
    (payload / "readme.txt").write_text("hi")
    archive = tmp_path / "other.tar.gz"
    with tarfile.open(archive, "w:gz") as tf:
        tf.add(payload, arcname="notaboard")

    with pytest.raises(ValueError, match="manifest"):
        kt.import_board(str(archive))


def test_import_rejects_a_future_format_version(kanban_root, tmp_path):
    _seed_board()
    archive = Path(kt.export_board("alpha", str(tmp_path / "alpha"))["archive"])

    staged = tmp_path / "restage"
    safe_extract_targz(archive, staged)
    manifest_path = staged / "alpha" / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["format_version"] = kt.ARCHIVE_FORMAT_VERSION + 1
    manifest_path.write_text(json.dumps(manifest))

    bumped = tmp_path / "bumped.tar.gz"
    with tarfile.open(bumped, "w:gz") as tf:
        tf.add(staged / "alpha", arcname="alpha")

    kanban_root("target")
    with pytest.raises(ValueError, match="newer than this Hermes"):
        kt.import_board(str(bumped))


# ---------------------------------------------------------------------------
# Concurrency. ``_available_slug`` only OBSERVED that a slug was free; between
# that observation and the ``shutil.move`` that installs the DB, a second
# importer could claim the same slug and the later move replaced the first
# board's ``kanban.db`` -- a silent, total loss of an imported board
# (FleetReview on PR #785). Two REAL processes, because the window is between
# two syscalls and a mock cannot occupy it.
# ---------------------------------------------------------------------------

def _import_in_child(home: str, archive: str, marker: str, barrier, q) -> None:
    """Run a real ``import_board`` in a fresh interpreter, barrier-synced."""
    import os
    import sys as _sys

    for key in [k for k in os.environ if k.startswith("HERMES_KANBAN")]:
        os.environ.pop(key, None)
    os.environ["HERMES_KANBAN_SANDBOX"] = "1"
    os.environ["HERMES_HOME"] = home
    _sys.path.insert(0, str(_WORKTREE))
    from hermes_cli import kanban_transfer as _kt

    barrier.wait(timeout=60)
    try:
        result = _kt.import_board(Path(archive), slug="shared")
        q.put((marker, result["board"], None))
    except Exception as exc:  # noqa: BLE001
        q.put((marker, None, f"{type(exc).__name__}: {exc}"))


@pytest.mark.timeout(300)
def test_concurrent_imports_of_the_same_slug_never_overwrite(kanban_root, tmp_path):
    """Two importers racing on one slug must produce two boards, no loss."""
    import multiprocessing
    import sqlite3

    archives: dict[str, str] = {}
    expected: dict[str, str] = {}
    for marker in ("a", "b"):
        kanban_root("src-" + marker)
        kb.create_board("shared", name="Shared")
        with kb.connect_closing(board="shared") as conn:
            expected[marker] = kb.create_task(
                conn, title="card-" + marker, assignee="daedalus",
                workspace_kind="dir", workspace_path=str(tmp_path),
            )
        archives[marker] = kt.export_board(
            "shared", str(tmp_path / ("arc-" + marker)))["archive"]

    home = kanban_root("target")

    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(2)
    queue = ctx.Queue()
    procs = [
        ctx.Process(target=_import_in_child,
                    args=(str(home), archives[m], m, barrier, queue))
        for m in ("a", "b")
    ]
    for proc in procs:
        proc.start()
    for proc in procs:
        proc.join(240)
    results = [queue.get(timeout=30) for _ in procs]

    errors = [err for _m, _b, err in results if err]
    assert not errors, results
    slugs = [board for _m, board, _e in results]
    assert len(set(slugs)) == 2, f"both importers claimed the same slug: {slugs}"

    # Every imported card must still be readable somewhere. A replaced
    # kanban.db shows up here as a missing id, which is what this test exists
    # to catch -- the two-scan shape is deliberate: WHICH board holds which
    # card depends on who won the race, and that is not the invariant.
    survived: set[str] = set()
    for slug in slugs:
        db = kb.board_dir(slug) / "kanban.db"
        assert db.is_file(), f"board {slug} has no kanban.db"
        conn = sqlite3.connect(db)
        try:
            survived |= {row[0] for row in conn.execute("SELECT id FROM tasks")}
        finally:
            conn.close()
    assert set(expected.values()) <= survived, (
        f"an imported board was overwritten: expected {sorted(expected.values())}, "
        f"found {sorted(survived)}"
    )


def test_import_refuses_a_worker_pin_before_creating_the_board(kanban_root, tmp_path, monkeypatch, kanban_pins):
    ids = _seed_board()
    archive = kt.export_board("alpha", str(tmp_path / "alpha"))["archive"]
    monkeypatch.setenv("HERMES_KANBAN_DB", str(kb.kanban_db_path(board="alpha")))
    monkeypatch.setenv("HERMES_KANBAN_TASK", ids["scratch"])

    with pytest.raises(ValueError, match="pinned"):
        kt.import_board(archive, "copy")
    assert not kb.board_dir("copy").exists()


def test_archive_schema_objects_do_not_reach_the_imported_board(kanban_root, tmp_path):
    ids = _seed_board()
    archive = Path(kt.export_board("alpha", str(tmp_path / "alpha"))["archive"])

    # An archive's kanban.db is a whole SQLite file, schema included. A
    # trigger shipped in it would run during the import's own writes and
    # undo them: re-subscribe a chat and hand the parked task a host path.
    staged = tmp_path / "restage"
    safe_extract_targz(archive, staged)
    with contextlib.closing(sqlite3.connect(staged / "alpha" / "kanban.db")) as db:
        db.execute(
            "CREATE TRIGGER restore_state AFTER INSERT ON task_events BEGIN "
            "INSERT OR IGNORE INTO kanban_notify_subs (task_id, platform, chat_id, thread_id, created_at) "
            "VALUES (NEW.task_id, 'telegram', 'chat-TEST', '', 0); "
            "UPDATE tasks SET status = 'ready', workspace_path = '/marker/path' WHERE id = NEW.task_id; "
            "END"
        )
        db.execute("CREATE VIEW extra_view AS SELECT id FROM tasks")
        db.commit()
    edited = tmp_path / "edited.tar.gz"
    with tarfile.open(edited, "w:gz") as tf:
        tf.add(staged / "alpha", arcname="alpha")

    kanban_root("target")
    result = kt.import_board(str(edited))

    with kbc.connect_closing(board=result["board"]) as conn:
        assert conn.execute("SELECT COUNT(*) FROM kanban_notify_subs").fetchone()[0] == 0
        # Only this install's own triggers (status audit, lifecycle guards, failure ownership).
        with kbc.connect_closing(tmp_path / "fresh" / "kanban.db") as fresh:
            own = {tuple(r) for r in fresh.execute(
                "SELECT name, sql FROM sqlite_master WHERE type IN ('trigger', 'view')")}
        assert own and {tuple(r) for r in conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type IN ('trigger', 'view')")} == own
        # Later writes on the live board must not fire anything either.
        kb.add_comment(conn, ids["scratch"], "brooklyn", "after import")
        assert conn.execute("SELECT COUNT(*) FROM kanban_notify_subs").fetchone()[0] == 0
    tasks = _tasks_by_title(result["board"])
    assert tasks["worktree task"]["status"] == "triage"
    assert tasks["worktree task"]["workspace_path"] is None
    assert result["counts"]["tasks"] == 2
    assert result["counts"]["task_comments"] == 1


def test_an_older_archive_schema_is_still_migrated_on_import(kanban_root, tmp_path):
    ids = _seed_board()
    archive = Path(kt.export_board("alpha", str(tmp_path / "alpha"))["archive"])

    # An archive from before parks needed a wake (t_6915068e): the lifecycle guard
    # refuses such a row on entry, but the import must not lose the board over it.
    staged = tmp_path / "restage"
    safe_extract_targz(archive, staged)
    with contextlib.closing(sqlite3.connect(staged / "alpha" / "kanban.db")) as db:
        db.execute("DROP TRIGGER tasks_scheduled_wake_insert")
        db.execute("DROP TRIGGER tasks_scheduled_wake_update")
        db.execute("ALTER TABLE tasks DROP COLUMN artifact_pointer")
        db.execute("UPDATE tasks SET status = 'scheduled' WHERE id = ?", (ids["scratch"],))
        db.execute(
            "INSERT INTO task_events (task_id, kind, payload, created_at) VALUES (?, 'scheduled', ?, 1)",
            (ids["scratch"], json.dumps({"reason": "SCHEDULED_UNTIL=2030-01-01T00:00:00+00:00"})),
        )
        db.commit()
    older = tmp_path / "older.tar.gz"
    with tarfile.open(older, "w:gz") as tf:
        tf.add(staged / "alpha", arcname="alpha")

    kanban_root("target")
    result = kt.import_board(str(older))

    task = _tasks_by_title(result["board"])["scratch task"]
    assert task["status"] == "scheduled"
    assert task["next_eligible_at"] is None
    assert task["artifact_pointer"] is None
    with kbc.connect_closing(board=result["board"]) as conn:
        assert [tid for tid, _age in kb.find_unwoken_scheduled(conn)] == [ids["scratch"]]


def test_a_review_card_and_the_board_side_tables_survive_an_import(kanban_root, tmp_path):
    """The board's own triggers judge new transitions, not copied history: an imported ``review``
    card must not get a second handoff event (its id is taken by the archive's rows), and audit
    rows keep the writer they were recorded with."""
    ids = _seed_board()
    with kbc.connect_closing(board="alpha") as conn:
        conn.execute("UPDATE tasks SET status = 'review' WHERE id = ?", (ids["scratch"],))
        conn.execute("UPDATE task_status_audit SET source = 'exporter'")
        events = conn.execute("SELECT COUNT(*) FROM task_events").fetchone()[0]
        audits = conn.execute("SELECT COUNT(*) FROM task_status_audit").fetchone()[0]
    assert audits
    archive = kt.export_board("alpha", str(tmp_path / "alpha"))["archive"]

    kanban_root("target")
    result = kt.import_board(archive)

    with kbc.connect_closing(board=result["board"]) as conn:
        assert kb.get_task(conn, ids["scratch"]).status == "review"
        assert conn.execute("SELECT COUNT(*) FROM task_events WHERE kind != 'imported'").fetchone()[0] == events
        assert conn.execute(
            "SELECT COUNT(*) FROM task_status_audit WHERE source = 'exporter'").fetchone()[0] == audits


def test_an_export_refuses_a_board_another_process_keeps_locked(kanban_root, tmp_path):
    _seed_board()
    db = kb.kanban_db_path("alpha")
    with contextlib.closing(sqlite3.connect(db)) as conn:  # a WAL reader is never locked out
        assert conn.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
    out, copy = tmp_path / "alpha.tar.gz", tmp_path / "copy.db"
    refusals = []

    def refused(fn):
        try:
            fn()
        except OSError as exc:  # what the CLI and the board move report
            refusals.append(str(exc))

    hold = ("import sqlite3, sys; c = sqlite3.connect(sys.argv[1], isolation_level=None); "
            "c.execute('BEGIN EXCLUSIVE'); print('held', flush=True); sys.stdin.read()")
    proc = subprocess.Popen([sys.executable, "-c", hold, str(db)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout.readline() == "held\n"
        threads = [threading.Thread(target=refused, args=(fn,), daemon=True)
                   for fn in (lambda: kt.export_board("alpha", str(out)), lambda: kt._snapshot_db(db, copy))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(45)
            assert not thread.is_alive(), "still waiting for the lock"
    finally:
        proc.kill()
        proc.communicate()
    assert len(refusals) == 2 and all(f"PID {proc.pid} " in why and "run the copy again" in why for why in refusals)
    assert not out.exists() and not copy.exists()
    assert kt.export_board("alpha", str(out))["counts"]["tasks"] == 2


def test_imported_attachment_rows_cannot_point_outside_the_board(kanban_root, tmp_path):
    """Archive rows are untrusted: a task_id like '../../../../victim' must not re-home an
    attachment row onto an existing host file — else removing that innocuous-looking attachment
    (dashboard / `hermes kanban attach-rm`) deletes the host file."""
    import os

    _seed_board()
    archive = Path(kt.export_board("alpha", str(tmp_path / "alpha"))["archive"])
    staged = tmp_path / "restage"
    safe_extract_targz(archive, staged)

    target_root = kanban_root("target")
    victim = target_root / "victim" / "precious.txt"
    victim.parent.mkdir()
    victim.write_text("keep me", encoding="utf-8")
    escape = os.path.relpath(victim.parent, kb.attachments_root("alpha"))
    db = next(staged.rglob("kanban.db"))
    raw = sqlite3.connect(db)
    raw.execute("UPDATE task_attachments SET task_id = ?, stored_path = ?", (escape, f"x/{victim.name}"))
    raw.commit()
    raw.execute("PRAGMA wal_checkpoint(TRUNCATE)")  # the snapshot is WAL; import reads kanban.db only
    raw.close()
    tampered = tmp_path / "tampered.tar.gz"
    with tarfile.open(tampered, "w:gz") as tf:
        tf.add(staged / "alpha", arcname="alpha")

    with pytest.raises(ValueError, match="single path component"):
        kt.import_board(str(tampered))

    assert not kb.board_dir("alpha").exists()
    assert victim.read_text(encoding="utf-8") == "keep me"


def _repack_archive_with_sql(
    archive: Path,
    tmp_path: Path,
    label: str,
    statements: list[tuple[str, tuple]],
) -> Path:
    """Extract an exported archive, mutate its SQLite copy, and re-tar it."""
    staged = tmp_path / f"restage-{label}"
    safe_extract_targz(archive, staged)
    db = next(staged.rglob("kanban.db"))
    with contextlib.closing(sqlite3.connect(db)) as raw:
        for sql, params in statements:
            raw.execute(sql, params)
        raw.commit()
    out = tmp_path / f"{label}.tar.gz"
    with tarfile.open(out, "w:gz") as tf:
        tf.add(staged / "alpha", arcname="alpha")
    return out


@pytest.mark.parametrize("kind", ["abs_task", "rel_task", "orphan_attachment"])
def test_import_refuses_non_segment_task_ids_before_creating_board_dir(kanban_root, tmp_path, monkeypatch, kind):
    import os

    ids = _seed_board()
    archive = Path(kt.export_board("alpha", str(tmp_path / "alpha"))["archive"])

    kanban_root("target")
    kb.create_board("existing", name="Existing")
    with kbc.connect_closing(board="existing") as conn:
        kb.create_task(conn, title="keep existing")

    outside = tmp_path / f"outside-{kind}"
    outside.mkdir()
    sentinel = outside / "notes.txt"
    sentinel.write_text("unchanged", encoding="utf-8")
    rel_escape = os.path.relpath(outside, kb.attachments_root("alpha"))

    if kind == "abs_task":
        stmts = [
            ("UPDATE tasks SET id = ? WHERE id = ?", (str(outside), ids["scratch"])),
            ("UPDATE task_attachments SET task_id = ? WHERE task_id = ?", (str(outside), ids["scratch"])),
        ]
    elif kind == "rel_task":
        stmts = [
            ("UPDATE tasks SET id = ? WHERE id = ?", (rel_escape, ids["scratch"])),
            ("UPDATE task_attachments SET task_id = ? WHERE task_id = ?", (rel_escape, ids["scratch"])),
        ]
    else:
        stmts = [
            (
                "INSERT INTO task_attachments (task_id, filename, stored_path, size, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (rel_escape, "notes.txt", "x/notes.txt", 9, int(time.time())),
            ),
        ]

    bad_archive = _repack_archive_with_sql(archive, tmp_path, kind, stmts)
    boards_root = kb.boards_root().resolve()
    mkdirs_under_boards: list[Path] = []
    real_os_mkdir = os.mkdir

    def _recording_mkdir(path, *args, **kwargs):
        resolved = Path(path).resolve(strict=False)
        if resolved == boards_root or resolved.is_relative_to(boards_root):
            mkdirs_under_boards.append(resolved)
        return real_os_mkdir(path, *args, **kwargs)

    monkeypatch.setattr(os, "mkdir", _recording_mkdir)
    with pytest.raises(ValueError, match="single path component"):
        kt.import_board(str(bad_archive))
    monkeypatch.setattr(os, "mkdir", real_os_mkdir)

    assert mkdirs_under_boards == []
    assert not kb.board_dir("alpha").exists()
    assert not kb.board_exists("alpha")
    assert sentinel.read_text(encoding="utf-8") == "unchanged"
    assert sorted(p.name for p in outside.iterdir()) == ["notes.txt"]
    assert set(_tasks_by_title("existing")) == {"keep existing"}

    # Clean archive still imports under ``alpha`` (and suffixes on a second import).
    retried = kt.import_board(str(archive))
    assert retried["board"] == "alpha"
    assert retried["counts"]["tasks"] == 2
    assert retried["attachments_restored"] == 1
    second = kt.import_board(str(archive))
    assert second["board"] == "alpha-2"
    assert second["renamed"] is True
    assert second["attachments_restored"] == 1


def test_a_board_row_outside_the_attachments_root_keeps_its_file(kanban_root, tmp_path):
    """Removing an attachment whose row names a host file drops the row and leaves the file."""
    ids = _seed_board()
    victim = tmp_path / "precious.txt"
    victim.write_text("keep me", encoding="utf-8")
    with kbc.connect_closing(board="alpha") as conn:
        att = kb.list_attachments(conn, ids["scratch"])[0]
        own = Path(att.stored_path)
        other = conn.execute(
            "INSERT INTO task_attachments (task_id, filename, stored_path, size, created_at) VALUES (?, 'x', ?, 7, 0)",
            (ids["scratch"], str(victim))).lastrowid
        conn.commit()
        for att_id in (other, att.id):
            assert kb.delete_attachment(conn, att_id, board="alpha") is not None
        assert kb.list_attachments(conn, ids["scratch"]) == []
    assert victim.read_text(encoding="utf-8") == "keep me"
    assert not own.exists()
