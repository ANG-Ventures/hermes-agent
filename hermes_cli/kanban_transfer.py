"""Kanban board export / import — move a whole board between machines.

Backs ``hermes kanban export|import``, the ``/boards/{slug}/export`` and
``/boards/import`` REST endpoints, and the desktop board switcher. Archive
layout (``<slug>.tar.gz``, one top-level dir named for the source slug):
``manifest.json`` (format/version/provenance/counts), ``board.json`` (display
metadata, machine-local fields stripped), ``kanban.db`` (consistent snapshot),
``attachments/<task>/…`` (unless --no-attachments), ``logs/<task>.log`` (only
with --include-logs).

Two things make this more than ``tar czf`` of the board directory: the DB is
live (WAL mode, dispatcher may be mid-write) so export uses SQLite's online
backup instead of a file copy that would miss the ``-wal`` sidecar; and rows
carry machine-local state (claims, PIDs, heartbeats, absolute paths, gateway
chat subscriptions, session ids) that would import a stranger's claims or push
events into a stranger's Telegram thread — scrubbed on export and re-scrubbed
on import (an archive is untrusted); see :func:`_scrub_local_state` and
:func:`_relocate_imported_rows`. Imports always land as a **new** board (slug
auto-suffixes on collision), never ``default``, so the importer can ignore the
default board's split on-disk layout.
"""

from __future__ import annotations

import contextlib
import json
import shutil
import sqlite3
import tempfile
import time
from pathlib import Path
from typing import Any, Optional

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_event_status
from hermes_cli import kanban_records_schema as krs
from hermes_cli.archive_safe import (
    archive_root_dirs,
    copy_regular_files,
    make_targz,
    safe_extract_targz,
)
from hermes_cli.backup_sqlite import LOCK_WAIT_SECONDS, _lock_wait_guard, _SQLiteBackupTimeout
from hermes_cli.kanban_comment_archive import ARCHIVE_NAME, make_whole, marked

ARCHIVE_FORMAT = "hermes-kanban-board"
ARCHIVE_FORMAT_VERSION = 1

# Statuses from which the dispatcher can still act on a task. A task whose
# workspace cannot be rebuilt on this machine is parked in ``triage`` only
# if it is in one of these — terminal and already-parked tasks are left
# alone rather than having their history rewritten.
_DISPATCHABLE_STATUSES = ("ready", "running", "todo", "scheduled")
_COUNTED_TABLES = ("tasks", "task_links", "task_comments", "task_events", "task_runs", "task_attachments")
# Rows of the archive that say nothing about this board: chats of the exporting
# machine, and the receipt of the schema pass that ran on the archive's file.
_NEVER_IMPORTED_TABLES = frozenset({"kanban_notify_subs", "kanban_initialization"})


def _placeholders(items) -> str:
    return ", ".join("?" * len(items))


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------

def _snapshot_db(source: Path, target: Path) -> None:
    """Consistent copy of ``source`` via the online-backup API (a file copy
    would miss pages still in the ``-wal`` sidecar and could tear). ``TimeoutError``
    naming the holder, and no ``target``, when another process keeps ``source`` locked."""
    try:
        with contextlib.closing(sqlite3.connect(str(source))) as src, \
                contextlib.closing(sqlite3.connect(str(target))) as dst:
            src.backup(dst, progress=_lock_wait_guard())
    except _SQLiteBackupTimeout as exc:
        from hermes_cli.backup_restore import held_db_message

        target.unlink(missing_ok=True)
        raise TimeoutError(held_db_message(source, LOCK_WAIT_SECONDS, action="copy")) from exc


def _scrub_local_state(conn: sqlite3.Connection) -> None:
    """Strip machine-local runtime state (claims, PIDs, and above all the
    gateway chat ids subscribed to task events). Caller owns the transaction.
    Run on export and again on import (an archive is untrusted input)."""
    conn.execute("DELETE FROM kanban_notify_subs")
    krs.scrub_local(conn)
    # A receipt proves a write on the exporting board's database, not on a copy (Prism 2692773617a8).
    kb.drop_cron_receipts(conn)
    conn.execute(
        """
        UPDATE tasks
           SET claim_lock           = NULL,
               claim_expires        = NULL,
               worker_pid           = NULL,
               current_run_id       = NULL,
               last_heartbeat_at    = NULL,
               session_id           = 'unhomed',  -- kanban_db.UNHOMED_SESSION: never NULL
               project_id           = NULL,
               consecutive_failures = 0,
               last_failure_error   = NULL
        """
    )
    # A task caught mid-run is not running anywhere the importer can see.
    # Send it back to the queue rather than shipping a phantom claim.
    conn.execute("UPDATE tasks SET status = 'ready' WHERE status = 'running'")
    conn.execute(
        """
        UPDATE task_runs
           SET status            = 'released',
               outcome           = COALESCE(outcome, 'reclaimed'),
               ended_at          = COALESCE(ended_at, ?),
               last_heartbeat_at = NULL
         WHERE status = 'running'
        """,
        (int(time.time()),),
    )
    conn.execute("UPDATE task_runs SET claim_lock = NULL, worker_pid = NULL")
    # Obligation holders are sessions / jobs on the exporting machine: the decision is pending
    # again here. bound_ref (the binding record) and resolved history travel unchanged. Time is
    # banked by the one clock helper: a claim is claimed only up to claim_expires, the rest is
    # unclaimed and the expiry counts.
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'obligations'").fetchone():
        from hermes_cli import kanban_work_obligations as kwo

        now = int(time.time())
        cur = conn.execute("SELECT * FROM obligations WHERE state IN ('open_claimed', 'open_executor')")
        cols = [d[0] for d in cur.description]
        for ob in [kwo.Obligation.from_row(dict(zip(cols, r))) for r in cur.fetchall()]:
            cl, un, expired = kwo.split_stint(ob, now)
            conn.execute(
                """
                UPDATE obligations
                   SET claimed_s = ?, unclaimed_s = ?, lease_expiries = ?,
                       state = 'open_unclaimed', state_since = ?, holder_kind = 'operator',
                       holder_ref = NULL, claim_session = NULL, claim_expires = NULL,
                       holder_gen = holder_gen + 1
                 WHERE id = ?
                """,
                (ob.claimed_s + cl, ob.unclaimed_s + un, ob.lease_expiries + int(expired), now, ob.id),
            )

def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _count_rows(conn: sqlite3.Connection) -> dict[str, int]:
    return {t: int(conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]) for t in _COUNTED_TABLES}


def export_board(
    board: Optional[str],
    output_path: str,
    *,
    include_attachments: bool = True,
    include_logs: bool = False,
) -> dict[str, Any]:
    """Export ``board`` to a ``tar.gz`` (suffix optional on ``output_path``);
    returns a summary dict. Workspaces are never included — large,
    machine-local, rebuilt on demand."""
    slug = kb._normalize_board_slug(board) or kb.get_current_board()
    if not kb.board_exists(slug):
        raise ValueError(f"board {slug!r} does not exist")

    db_path = kb.kanban_db_path(slug)
    if not db_path.exists():
        raise FileNotFoundError(f"board {slug!r} has no database at {db_path}")

    base = str(Path(output_path).expanduser()).removesuffix(".tar.gz").removesuffix(".tgz")
    Path(base).parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory() as tmpdir:
        staged = Path(tmpdir) / slug
        staged.mkdir(parents=True)

        _snapshot_db(db_path, staged / "kanban.db")
        make_whole(staged / "kanban.db", db_path.resolve().with_name(ARCHIVE_NAME))
        # The snapshot is a private file with no other writers, so plain
        # commit/close is enough — no need for the board DB's WAL dance.
        with contextlib.closing(sqlite3.connect(str(staged / "kanban.db"))) as snapshot:
            # As in make_whole: the copied checkpoint triggers call this, and no witness speaks of a copy.
            snapshot.create_function("hermes_linear_checkpoint_dirty", 2, lambda *_: 1)
            _scrub_local_state(snapshot)
            snapshot.commit()
            counts = _count_rows(snapshot)

        meta = kb.read_board_metadata(slug)
        # Both name a location on the exporting machine; the importer
        # resolves its own.
        meta.pop("db_path", None)
        meta["default_workdir"] = None
        meta["project_id"] = None
        _write_json(staged / "board.json", meta)

        attachments = copy_regular_files(kb.attachments_root(slug), staged / "attachments") if include_attachments else 0
        logs = copy_regular_files(kb.worker_logs_dir(slug), staged / "logs") if include_logs else 0

        from hermes_cli.version_info import get_version_info

        manifest = {
            "format": ARCHIVE_FORMAT,
            "format_version": ARCHIVE_FORMAT_VERSION,
            "board": slug,
            "board_name": meta.get("name") or slug,
            "exported_at": int(time.time()),
            "hermes_version": get_version_info().base_version,
            "includes": {"attachments": bool(include_attachments), "logs": bool(include_logs)},
            "counts": {**counts, "attachment_files": attachments, "log_files": logs},
        }
        _write_json(staged / "manifest.json", manifest)

        archive = make_targz(base, tmpdir, slug)

    return {
        "board": slug,
        "archive": archive,
        "size": Path(archive).stat().st_size,
        "counts": manifest["counts"],
    }


# ---------------------------------------------------------------------------
# Import
# ---------------------------------------------------------------------------

def _available_slug(preferred: str) -> str:
    """``preferred`` or the first free ``<preferred>-N``. ``default`` always
    exists, so a default-board export lands as ``default-2``.

    OBSERVES only -- it does not RESERVE. Two concurrent imports both see the
    same slug free and both pick it. Use :func:`_reserve_slug`, which walks
    these candidates and claims one atomically.
    """
    for candidate in _slug_candidates(preferred):
        # Discovery ignores directories without board.json, but init_db would
        # reopen a kanban.db left there by an interrupted import.
        if candidate != kb.DEFAULT_BOARD and not kb.board_dir(candidate).exists():
            return candidate
    raise AssertionError("unreachable: _slug_candidates is infinite")


def _slug_candidates(preferred: str):
    """Yield ``preferred`` then ``<stem>-2``, ``<stem>-3``, ... forever."""
    yield preferred
    # Leave headroom for the suffix inside the 64-char slug limit.
    stem = preferred[:58].rstrip("-_") or "board"
    n = 2
    while True:
        yield f"{stem}-{n}"
        n += 1


def _reserve_slug(preferred: str) -> tuple[str, Path]:
    """Atomically claim a free board slug. Returns ``(slug, board_root)``.

    ``_available_slug`` only observes that a slug is free; between that
    observation and the ``shutil.move`` that installs the DB, another importer
    can claim the same one. Both then move onto the same ``kanban.db`` and the
    later write REPLACES the first board -- silent, total loss of an imported
    board (FleetReview on PR #785; reproduced with two real processes, one
    card permanently gone).

    The directory creation IS the reservation: ``mkdir(exist_ok=False)``
    succeeds for exactly one racer, and the loser advances to the next
    candidate. The returned root is therefore guaranteed to have been created
    by THIS call and to be empty, which is the premise the gate-dominance
    suppression at the ``shutil.move`` call sites rests on.
    """
    for candidate in _slug_candidates(preferred):
        if candidate == kb.DEFAULT_BOARD or kb.board_exists(candidate):
            continue
        board_root = kb.board_dir(candidate)
        try:
            board_root.mkdir(parents=True, exist_ok=False)
        except FileExistsError:
            continue  # lost the race for this slug; take the next one
        return candidate, board_root
    raise AssertionError("unreachable: _slug_candidates is infinite")


def _read_manifest(root: Path) -> dict[str, Any]:
    path = root / "manifest.json"
    if not path.exists():
        raise ValueError("archive is not a Hermes kanban board export (no manifest.json)")
    try:
        manifest = json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"archive manifest is not valid JSON: {exc}") from exc
    if not isinstance(manifest, dict) or manifest.get("format") != ARCHIVE_FORMAT:
        raise ValueError(
            "archive is not a Hermes kanban board export "
            f"(format={manifest.get('format') if isinstance(manifest, dict) else None!r})"
        )
    version = manifest.get("format_version")
    if not isinstance(version, int) or version > ARCHIVE_FORMAT_VERSION:
        raise ValueError(
            f"archive format version {version!r} is newer than this Hermes "
            f"understands (max {ARCHIVE_FORMAT_VERSION}) — update Hermes and retry"
        )
    return manifest


def _read_board_metadata(path: Path) -> dict[str, Any]:
    """Read an archive's ``board.json``, tolerating a missing/broken file."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _copy_archive_rows(conn: sqlite3.Connection) -> None:
    """Copy the attached ``archive`` DB's rows into this board's fresh tables,
    columns this schema knows only. Rows, never schema: a trigger or table
    definition shipped in the archive would otherwise run on every later
    write, the relocation pass below included.

    Every table a fresh board has is copied (obligations, status audit, failure
    ownership), not only the counted ones. This board's own triggers are off
    while the rows land: they judge NEW transitions, and on copied history they
    would refuse a legacy park, insert a second review handoff under an event id
    the archive also uses, and restamp audit rows as written by this process."""
    conn.execute("PRAGMA defer_foreign_keys = ON")
    triggers = conn.execute("SELECT name, sql FROM main.sqlite_master WHERE type = 'trigger'").fetchall()
    conn.execute("DROP TRIGGER IF EXISTS temp.kanban_status_audit_source")
    for trigger in triggers:
        conn.execute(f'DROP TRIGGER main."{trigger["name"]}"')
    for (table,) in conn.execute("SELECT name FROM main.sqlite_master WHERE type = 'table'").fetchall():
        if table.startswith("sqlite_") or table in _NEVER_IMPORTED_TABLES:
            continue
        shipped = {r["name"] for r in conn.execute(f"PRAGMA archive.table_info({table})")}
        cols = ", ".join(r["name"] for r in conn.execute(f"PRAGMA main.table_info({table})") if r["name"] in shipped)
        if cols:
            conn.execute(f"INSERT OR REPLACE INTO main.{table} ({cols}) SELECT {cols} FROM archive.{table}")
    for trigger in triggers:
        conn.execute(trigger["sql"])
    kb._install_status_audit_marker(conn)


def _relocate_imported_rows(conn: sqlite3.Connection, slug: str,
                            source_board_id: Optional[str]) -> tuple[dict[str, int], list[str]]:
    """Fill an imported board from the attached ``archive`` DB and re-anchor
    its rows to this machine, in one transaction; returns ``(stats, warnings)``.

    * Attachment rows are repointed at this board's tree; rows whose blob
      did not travel (``--no-attachments``) are dropped, since a dangling row
      breaks download in every UI.
    * Workspace paths are cleared. ``scratch`` regenerates on next claim;
      dispatchable ``dir``/``worktree`` tasks are parked in ``triage``,
      otherwise the dispatcher claims them, fails to build a workspace, and
      burns them into the failure breaker.
    * Runtime state is scrubbed again (untrusted input, one UPDATE).
    """
    warnings: list[str] = []
    now = int(time.time())
    attachments_dir = kb.attachments_root(slug)

    with kb.write_txn(conn):
        # Off until the scrub has ended the running runs: the copy replaces a conflicting row, so of two open runs of
        # one card (a damaged or hand-made archive) it would drop one.
        conn.execute("DROP INDEX main.idx_runs_one_open")
        _copy_archive_rows(conn)
        _scrub_local_state(conn)
        krs.enforce_one_open_run(conn, kb._stamp_no_worker_class)   # puts the index back
        krs.mark_imported(conn, slug, source_board_id)

        dropped = rehomed = 0
        for row in conn.execute("SELECT id, task_id, stored_path FROM task_attachments").fetchall():
            landed = attachments_dir / row["task_id"] / Path(row["stored_path"]).name
            if landed.is_file():
                conn.execute("UPDATE task_attachments SET stored_path = ? WHERE id = ?", (str(landed), row["id"]))
                rehomed += 1
            else:
                conn.execute("DELETE FROM task_attachments WHERE id = ?", (row["id"],))
                dropped += 1
        if dropped:
            warnings.append(f"{dropped} attachment record(s) dropped — the files were not in the archive")

        parked = [
            r["id"]
            for r in conn.execute(
                "SELECT id FROM tasks WHERE workspace_kind IN ('dir', 'worktree') "
                f"AND status IN ({_placeholders(_DISPATCHABLE_STATUSES)})",
                _DISPATCHABLE_STATUSES,
            ).fetchall()
        ]
        conn.execute("UPDATE tasks SET workspace_path = NULL, branch_name = NULL")
        if parked:
            conn.execute(f"UPDATE tasks SET status = 'triage' WHERE id IN ({_placeholders(parked)})", parked)
            warnings.append(
                f"{len(parked)} task(s) moved to triage — their workspace was a directory or git "
                f"worktree on the exporting machine and needs to be pointed somewhere on this one"
            )

        for row in conn.execute("SELECT id FROM tasks").fetchall():
            conn.execute(
                "INSERT INTO task_events (task_id, run_id, kind, payload, created_at) "
                "VALUES (?, NULL, 'imported', ?, ?)",
                (row["id"], json.dumps(kanban_event_status.stamp(
                    conn, row["id"], "imported", {"board": slug, "parked": row["id"] in parked}), ensure_ascii=False), now),
            )

    return {"attachments": rehomed, "parked": len(parked)}, warnings


def import_board(
    archive_path: str,
    slug: Optional[str] = None,
) -> dict[str, Any]:
    """Import an archive as a NEW board (``slug`` overrides the archive's;
    either way it auto-suffixes if taken). Returns a summary dict."""
    archive = Path(archive_path).expanduser()
    if not archive.exists():
        raise FileNotFoundError(f"archive not found: {archive}")

    roots = archive_root_dirs(archive)
    if len(roots) != 1:
        raise ValueError("a kanban board archive must contain exactly one top-level directory")
    archive_root = roots.pop()

    with tempfile.TemporaryDirectory() as tmpdir:
        staging = Path(tmpdir)
        safe_extract_targz(archive, staging)
        extracted = staging / archive_root

        manifest = _read_manifest(extracted)
        staged_db = extracted / "kanban.db"
        if not staged_db.is_file():
            raise ValueError("archive is missing kanban.db")
        if cards := sorted(marked(staged_db)):   # export writes them back, so this was not made by it
            raise ValueError(f"the export lacks the moved comments of {len(cards)} card(s), {cards[0]} first: export the "
                             "board again where it came from")
        # Before the database is published under any slug (Prism 5287aa206aa9).
        kb.scrub_archive_cron_receipts(staged_db)
        source_board_id = krs.archived_board_id(staged_db)

        requested = kb._normalize_board_slug(slug or manifest.get("board") or archive_root)
        if not requested:
            raise ValueError(
                "cannot determine a board name from the archive — pass one "
                "explicitly with --as <slug>"
            )
        # Bring the archive's schema up to this install's version, in staging,
        # so its rows can be copied across column by column.
        kb.init_db(db_path=staged_db)
        kb.check_archive_task_ids(staged_db)   # before any board directory exists

        # The slug is RESERVED, not merely observed free: the mkdir inside
        # _reserve_slug is the atomic claim, so a second importer racing this
        # one takes the next candidate instead of moving onto this kanban.db
        # (FleetReview on PR #785 -- measured board loss with two real
        # processes). Everything below may therefore assume board_root was
        # created by THIS call and is empty.
        probe = _available_slug(requested)
        if kb.kanban_db_path(board=probe) != kb.board_dir(probe) / "kanban.db":
            raise ValueError("cannot import a new board while the database is pinned elsewhere")
        target, board_root = _reserve_slug(requested)

        staged_meta = _read_board_metadata(extracted / "board.json")
        # noqa: gate-dominance -- target comes from _reserve_slug(), which
        # CREATED board_root with exist_ok=False, so it was just created empty
        # and cannot enclose any card's workspaces/ (measured: card t_63fb42f9
        # round-6 class sweep). No liveness gate is owed.
        for tree in ("attachments", "logs"):
            src = extracted / tree
            if src.is_dir():
                shutil.move(str(src), str(board_root / tree))  # noqa: gate-dominance -- freshly reserved slug, see above

        # Rewritten rather than moved across: the archive's copy names a slug
        # and a workdir that belong to the exporting machine.
        name = str(staged_meta.get("name") or manifest.get("board_name") or target)
        kb.write_board_metadata(
            target,
            name=name,
            description=str(staged_meta.get("description") or ""),
            icon=str(staged_meta.get("icon") or ""),
            color=str(staged_meta.get("color") or ""),
            archived=False,
        )
        # A fresh DB with this install's schema, not the archive's file.
        kb.init_db(board=target)

        with kbc.connect_closing(board=target) as conn:
            conn.execute("ATTACH DATABASE ? AS archive", (str(staged_db),))
            try:
                stats, warnings = _relocate_imported_rows(conn, target, source_board_id)
            finally:
                conn.execute("DETACH DATABASE archive")
            counts = _count_rows(conn)

    return {
        "board": target,
        "requested_board": requested,
        "renamed": target != requested,
        "name": name,
        "path": str(kb.board_dir(target)),
        "db_path": str(kb.kanban_db_path(target)),
        "source": {
            "board": manifest.get("board"),
            "exported_at": manifest.get("exported_at"),
            "hermes_version": manifest.get("hermes_version"),
        },
        "counts": counts,
        "attachments_restored": stats["attachments"],
        "tasks_parked": stats["parked"],
        "warnings": warnings,
    }
