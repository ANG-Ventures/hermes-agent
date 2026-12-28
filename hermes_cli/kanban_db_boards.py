"""Board metadata (``board.json``) and board lifecycle management for the Kanban DB:
read/write of per-board display metadata, board creation/discovery/archival, and the
``board.json``-as-identity-marker rule.

Split out of ``hermes_cli.kanban_db``; origin-resident helpers are reached
late-bound via ``_kb`` (import-cycle breaking) so monkeypatching
``kanban_db.<name>`` keeps working.
"""

from __future__ import annotations

import json
import time
from typing import Any
from typing import Optional
from pathlib import Path


def _dir_holds_board(d: Path) -> bool:
    # ``board.json`` is the identity marker: archive/hard-delete both leave the
    # directory without it, and a stale ``connect(board=slug)`` used to leave a
    # ``kanban.db``-only stub that resurfaced in the board list as an empty
    # active board (#43243). A DB-only directory is therefore a stub to ignore —
    # unless it still holds cards (fork): that is a real board whose board.json
    # was lost, and hiding it would stop dispatching somebody's work.
    # ``_board_db_is_empty`` fails closed: a DB it cannot read stays visible.
    if (d / "board.json").exists():
        return True
    db = d / "kanban.db"
    return db.exists() and not _kb._board_db_is_empty(db)


def board_metadata_path(board: Optional[str] = None) -> Path:
    """``board.json`` path — display metadata only; the directory slug is the identity."""
    return _kb.board_dir(_kb._slug_or_default(board)) / "board.json"


def _default_board_display_name(slug: str) -> str:
    """``atm10-server`` -> ``Atm10 Server``."""
    return " ".join(part.capitalize() for part in slug.replace("_", "-").split("-") if part) or slug


def read_board_metadata(board: Optional[str] = None) -> dict:
    """Return ``board.json`` contents (or synthesized defaults).

    Never raises — a missing / malformed ``board.json`` falls back to a
    synthesised entry so the dashboard always has something to render.
    Includes the canonical ``slug`` and ``db_path`` so the caller
    doesn't need to reconstruct them.

    The ``db_path`` resolve is REPORTING where a board's DB would live, not a
    claim to be addressing that board, so it runs inside
    :func:`enumerating_boards`. Without that it trips the pin-contradiction
    refusal and breaks the "never raises" contract above — which matters most
    exactly where it is least expected: this function IS the discovery
    fallback for every board sweep in the fleet (:func:`sweep_boards`). That branch runs when
    ``list_boards()`` itself failed — i.e. already degraded — and it is
    evaluated BEFORE ``enumerating_each()`` can stamp anything, so neither the
    extent nor the value-provenance mark reached it.

    Note what is deliberately NOT done here: the returned ``slug`` is left
    unstamped. Only an enumerator (:func:`list_boards`, :func:`enumerating_each`)
    marks provenance, so a caller that NAMES a board still refuses when it goes
    on to open it.
    """
    slug = _kb._slug_or_default(board)
    meta: dict[str, Any] = {
        "slug": slug,
        "name": _default_board_display_name(slug),
        "description": "",
        "icon": "",
        "color": "",
        "default_workdir": None,
        # Project scope: new tasks inherit it (deterministic worktree + branch).
        "project_id": None,
        # The agent whose projects.db holds project_id. Absent on boards made before it was
        # recorded: those resolve in the requesting agent's store, as they always did.
        "project_profile": None,
        "created_at": None,
        "archived": False,
    }
    try:
        p = board_metadata_path(slug)
        if p.exists():
            raw = json.loads(p.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict):
                # Never let the metadata file claim a different slug than
                # its directory — trust the filesystem.
                raw["slug"] = slug
                meta.update(raw)
    except (OSError, json.JSONDecodeError):
        pass
    with _kb.enumerating_boards():
        meta["db_path"] = str(_kb.kanban_db_path(slug))
    return meta


def write_board_metadata(
    board: Optional[str], *, name: Optional[str] = None, description: Optional[str] = None,
    icon: Optional[str] = None, color: Optional[str] = None, archived: Optional[bool] = None,
    default_workdir: Optional[str] = None, project_id: Optional[str] = None,
    project_profile: Optional[str] = None,
) -> dict:
    """Create/update ``board.json``; unmentioned fields are preserved, ``created_at``
    set on first write. ``project_id``/``project_profile``/``default_workdir``: ``None`` =
    unchanged, "" = clear (not validated here). Setting ``project_id`` without an owner drops it."""
    _kb._assert_not_delegated_child_mutation()
    slug = _kb._slug_or_default(board)
    meta = read_board_metadata(slug)
    # db_path is derived on every read; never persist it into board.json.
    meta.pop("db_path", None)
    if name is not None:
        meta["name"] = str(name).strip() or _default_board_display_name(slug)
    for key, value in (("description", description), ("icon", icon), ("color", color)):
        if value is not None:
            meta[key] = str(value)
    if archived is not None:
        meta["archived"] = bool(archived)
    if project_id is not None and project_profile is None:
        project_profile = ""  # a project set without its owner (or cleared) keeps no stale owner
    for key, value in (("default_workdir", default_workdir), ("project_id", project_id),
                       ("project_profile", project_profile)):
        if value is not None:
            meta[key] = str(value) if value else None
    if not meta.get("created_at"):
        meta["created_at"] = int(time.time())
    path = board_metadata_path(slug)
    _kb._assert_live_board_tree_write_allowed(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8",
    )
    meta["db_path"] = str(_kb.kanban_db_path(slug))
    return meta


def retarget_project_owner(old: str, new: str) -> list[str]:
    """Re-point every board whose project belongs to agent ``old`` at ``new`` (``hermes profile
    rename`` moved that agent's ``projects.db`` with it). Only ``project_profile`` changes; returns
    the slugs rewritten."""
    changed = []
    for meta in [*list_boards(include_archived=True, skip_refused=True), *_kb.refused_boards()]:
        if meta.get("project_profile") == old:
            write_board_metadata(meta["slug"], project_profile=new)
            changed.append(meta["slug"])
    return changed


def create_board(
    slug: str, *, name: Optional[str] = None, description: Optional[str] = None,
    icon: Optional[str] = None, color: Optional[str] = None, default_workdir: Optional[str] = None,
    project_id: Optional[str] = None, project_profile: Optional[str] = None,
) -> dict:
    """Create board dir + DB + metadata (``mkdir -p`` semantics: existing board returns its metadata)."""
    normed = _kb._require_slug(slug)
    # Explicit creation clears any archived tombstone at this slug (left by
    # remove_board(archive=True)) — otherwise _kb.init_db() below would rightly
    # refuse to recreate the archived board's DB (#43243).
    meta = write_board_metadata(
        normed, name=name, description=description, icon=icon, color=color,
        default_workdir=default_workdir, project_id=project_id, project_profile=project_profile,
        archived=False,
    )
    # Touch the DB so list_boards() sees it immediately.
    _kb.init_db(board=normed)
    return meta


def warn_phantom_board(d: Path) -> None:
    """Warn once per process per dir: ``list_boards()`` runs on every watcher/dispatcher tick (~5 s), and an
    unchanged phantom repeating forever buried real errors in the gateway log."""
    if str(d) in _kb._PHANTOM_BOARD_WARNED:
        return
    _kb._PHANTOM_BOARD_WARNED.add(str(d))
    _kb._log.warning(
        "kanban: ignoring phantom board dir %s (kanban.db with 0 "
        "tasks and no board.json). If this slug was renamed, add "
        "it to %s; otherwise remove the directory.",
        d, _kb.board_aliases_path(),
    )


_BAD_ARCHIVED_LOGGED: set[str] = set()


def sweep_boards() -> list[dict]:
    """The live boards a background sweep (dispatch, notify, wake, count) works on. Never raises: one bad
    ``board.json`` costs only its own board, and a listing that fails outright leaves the default board."""
    try:
        return _kb.list_boards(include_archived=False, skip_refused=True)
    except Exception:  # health: allow BLE001 -- a sweep goes on with the default board, as each did on its own
        return [_kb.read_board_metadata(_kb.DEFAULT_BOARD)]


def list_boards(*, include_archived: bool = True, skip_refused: bool = False) -> list[dict]:
    """Enumerate all boards that exist on disk.

    Always includes ``default`` (even when the ``boards/default/``
    metadata dir doesn't exist, because its DB is at the legacy path).
    Other boards are discovered by scanning ``boards/`` for subdirectories
    that hold a board (:func:`_dir_holds_board`). An archived board is listed from its
    tombstone ``board.json`` unless ``include_archived=False``. A ``board.json`` whose
    ``archived`` is not true or false raises (:func:`kanban_db.board_archived`);
    ``skip_refused`` leaves that board out instead, with one error log line per process.

    Returns a list of metadata dicts, sorted with ``default`` first and
    the rest alphabetically.

    The whole scan runs inside :func:`enumerating_boards`: it resolves a DB path
    per board, which under a ``HERMES_KANBAN_DB`` pin would otherwise trip the
    contradiction guard once for every non-active board on disk.
    """
    entries: list[dict] = []
    seen: set[str] = set()

    with _kb.enumerating_boards():
        # Default board is always first.
        entries.append(read_board_metadata(_kb.DEFAULT_BOARD))
        seen.add(_kb.DEFAULT_BOARD)

        root = _kb.boards_root()
        if root.is_dir():
            for child in sorted(root.iterdir(), key=lambda p: p.name.lower()):
                if not child.is_dir():
                    continue
                slug = child.name
                if _kb.skip_reserved_board_dir(child):
                    continue
                # Keep slug normalisation soft for discovery — but skip dirs
                # that don't parse as valid slugs so we don't surface junk.
                try:
                    normed = _kb._normalize_board_slug(slug)
                except ValueError:
                    continue
                if not normed or normed in seen:
                    continue
                # A dir holding a kanban.db but NO board.json was never created
                # through create_board() — it is almost always a phantom: some
                # consumer resolved a stale/typo slug and connect() initialised an
                # empty schema beside the real board. Surfacing it as a board is a
                # silent card-loss path (cards created against the stale slug land
                # in the empty DB, invisible on the real one). ``_dir_holds_board``
                # skips it only when it is genuinely empty; a dir with real cards is
                # someone's data and must stay visible even if board.json was lost.
                if not _dir_holds_board(child):
                    if (child / "kanban.db").exists():
                        warn_phantom_board(child)
                    continue
                meta = read_board_metadata(normed)
                try:
                    archived = _kb.board_archived(normed, meta)
                except _kb.KanbanBoardUnreadable as exc:
                    if not skip_refused:
                        raise
                    if str(exc) not in _BAD_ARCHIVED_LOGGED:
                        _BAD_ARCHIVED_LOGGED.add(str(exc))
                        _kb._log.error("%s Until then sweeps leave it out, unless HERMES_KANBAN_DB pins its database.", exc)
                    continue
                if archived and not include_archived:
                    continue
                entries.append(meta)
                seen.add(normed)
    # Stamp provenance at the SOURCE. Every entry here was discovered by
    # scanning ``boards/``, never named by a caller, so no consumer of this
    # list should ever trip the pin-contradiction guard — including the ones
    # that skip ``enumerating_each`` and the ones that carry a slug out of this
    # frame into another thread or a later tick.
    return [_kb._mark_board_meta(m) for m in entries]


def remove_board(slug: str, *, archive: bool = True) -> dict:
    """Remove or archive a board.

    ``archive=True`` (default) moves the board's directory to
    ``<root>/kanban/boards/_archived/<slug>-<timestamp>/`` so the data
    is recoverable. ``archive=False`` deletes the directory outright.

    **Both** modes are refused while any card on the board is running or
    holds an unexpired claim lock: the board directory contains those
    cards' ``workspaces/``, so either mode takes a live worker's cwd out
    from under it. Both modes also write an audit trail (``ATTEMPT`` then
    ``ARCHIVE`` / ``DELETE`` / ``FAILED``, or ``REFUSED`` for the liveness
    gate) to a log outside the affected tree.

    The ``default`` board cannot be removed — raises :class:`ValueError`; nor
    can a board still enrolled in Linear (``linear-unenrol`` it first).
    Returns a summary dict describing what happened (``{"slug", "action",
    "new_path"}``).
    """
    _kb._assert_not_delegated_child_mutation()
    normed = _kb._require_slug(slug)
    if normed == _kb.DEFAULT_BOARD:
        raise ValueError("the 'default' board cannot be removed")
    d = _kb.board_dir(normed)
    _kb._assert_live_board_tree_write_allowed(d)
    if not d.exists():
        raise ValueError(f"board {normed!r} does not exist")
    if archive and _kb.board_archived(normed, read_board_metadata(normed)) and not (d / "kanban.db").exists():
        # Only the tombstone is left: archiving it again would file an empty archive.
        raise ValueError(f"board {normed!r} is already archived")

    # A board directory CONTAINS that board's workspaces/ -- retiring it
    # takes every card's scratch dir at once, the same blast radius as the
    # 2026-09-20 incident. BOTH branches do that: archive renames the tree
    # away, delete removes it. Round 3 gated only the delete branch, which
    # is the one a user has to opt into (`boards rm --delete`, dashboard
    # `?delete=true`); the DEFAULT archive branch yanked a running worker's
    # cwd with no refusal and no audit line anywhere (card t_63fb42f9,
    # review round 6, measured). The gate is hoisted here so it covers the
    # default path too.
    #
    # Checked BEFORE the cache invalidation below: it opens the board DB
    # (which would re-populate _kb._INITIALIZED_PATHS) and it can abort, so no
    # state may be torn down ahead of it.
    live = _kb._board_has_live_cards(normed)
    if live:
        verb = "archive" if archive else "delete"
        _kb._audit_workspace_deletion(
            d, task_id=live[0], reason="remove_board", outcome=_kb.AUDIT_REFUSED,
            detail=f"board-has-live-cards:{','.join(live[:5])} action={verb}",
            board=normed,
        )
        raise ValueError(
            f"board {normed!r} has {len(live)} card(s) running or holding "
            f"a live claim lock ({', '.join(live[:5])}); refusing to "
            f"{verb} its directory, which contains their workspaces. "
            "Wait for the cards to finish, or stop them first."
        )
    from hermes_cli.kanban_linear_holds import refuse_board_removal
    refuse_board_removal(normed, _kb._board_db_path_ignoring_pin(normed))   # after the gate above: the DB is readable

    # A concurrent connect(board=normed) after the rename/delete recreates
    # an empty sqlite file via mkdir(exist_ok=True); the cache entry must be
    # dropped first so the schema init pass re-runs on that fresh file.
    db_path = d / "kanban.db"
    _kb._INITIALIZED_PATHS.discard(str(db_path.resolve()))

    # Resolver fairness state is process-local except when a live LRU entry
    # has been spilled beside its DB. Retiring the board must remove both so
    # an archived directory does not retain an orphaned swap file.
    _kb._invalidate_pr_state_cache(_kb._pr_state_cache_key(db_path))

    if archive:
        # Capture display metadata before the move so the tombstone below keeps
        # the user's board name instead of falling back to a title-cased slug.
        prior_meta = read_board_metadata(normed)
        archive_root = _kb.boards_root() / "_archived"
        archive_root.mkdir(parents=True, exist_ok=True)
        ts = int(time.time())
        target = archive_root / f"{normed}-{ts}"
        suffix = 1
        while target.exists():  # rapid double-archive
            target = archive_root / f"{normed}-{ts}-{suffix}"
            suffix += 1
        # An archive is a relocation, not an rmtree -- the bytes survive
        # under _archived/ -- but from the point of view of anything holding
        # a path into this board (a worker's cwd, an open workspace) it is
        # indistinguishable from a deletion, which is exactly the symptom
        # the 2026-09-20 incident presented as. Deliverable 2b says log
        # EVERY workspace deletion; round 6 measured `rglob` returning [] on
        # this branch. ATTEMPT goes down before the rename so a process that
        # dies mid-move still names itself, and both records are routed
        # through _durable_audit_log_path, which keeps them OUTSIDE the tree
        # being moved.
        _kb._audit_workspace_deletion(
            d, task_id=None, reason="remove_board", outcome=_kb.AUDIT_ATTEMPT,
            detail=f"board={normed} action=archive dest={target}",
            board=normed,
        )
        try:
            d.rename(target)
        except OSError as exc:
            _kb._audit_workspace_deletion(
                d, task_id=None, reason="remove_board", outcome=_kb.AUDIT_FAILED,
                detail=f"board={normed} action=archive {type(exc).__name__}: {exc}"[:200],
                board=normed,
            )
            raise
        _kb._audit_workspace_deletion(
            d, task_id=None, reason="remove_board", outcome=_kb.AUDIT_ARCHIVE,
            detail=f"board={normed} action=archive dest={target}",
            board=normed,
        )
        # Leave an ``archived`` tombstone at the original slug. Stale dashboard
        # tabs / gateway pollers can keep calling connect(board=slug) after the
        # archive; without a marker the resurrect-guard cannot tell an archived
        # slug from a brand-new one and an empty board would reappear (#43243).
        # Reporting extent: the write re-derives ``db_path``, and under a pin
        # that must not refuse after the move has already happened.
        with _kb.enumerating_boards():
            write_board_metadata(
                normed,
                name=prior_meta.get("name"),
                description=prior_meta.get("description"),
                icon=prior_meta.get("icon"),
                color=prior_meta.get("color"),
                default_workdir=prior_meta.get("default_workdir"),
                project_id=prior_meta.get("project_id"),
                project_profile=prior_meta.get("project_profile"),
                archived=True,
            )
        return {"slug": normed, "action": "archived", "new_path": str(target)}
    else:
        from hermes_cli.kanban_survivor import remove_workspace_dir
        # Two independent refusals now apply to a board hard-delete: the
        # liveness gate above (no card on this board may be running or
        # claim-locked) and their survivor gate inside remove_workspace_dir
        # (the board may not still hold recoverable work). The audit records
        # the ATTEMPT before the removal and the terminal outcome after, to
        # an explicitly-pinned destination OUTSIDE the board being deleted
        # -- card t_63fb42f9 / incident 2026-09-20. Writing DELETE up front
        # to the board's own logs/ meant a success destroyed its own record
        # and a survivor refusal left a DELETE line for a board that still
        # exists (review round 4, measured).
        _kb._audit_workspace_deletion(
            d, task_id=None, reason="remove_board", outcome=_kb.AUDIT_ATTEMPT,
            detail=f"board={normed}", board=normed,
        )
        try:
            removed = bool(remove_workspace_dir(None, None, d, board=True))
        except Exception as exc:
            _kb._audit_workspace_deletion(
                d, task_id=None, reason="remove_board", outcome=_kb.AUDIT_REFUSED,
                detail=f"board={normed} {type(exc).__name__}: {exc}"[:200],
                board=normed,
            )
            raise
        if not removed:
            _kb._audit_workspace_deletion(
                d, task_id=None, reason="remove_board", outcome=_kb.AUDIT_FAILED,
                detail=f"board={normed} survivor-held-or-removal-failed",
                board=normed,
            )
            raise ValueError(
                f"board {normed!r} could not be deleted; it still holds "
                "recoverable work. Archive it instead."
            )
        _kb._audit_workspace_deletion(
            d, task_id=None, reason="remove_board", outcome=_kb.AUDIT_DELETE,
            detail=f"board={normed}", board=normed,
        )
        return {"slug": normed, "action": "deleted", "new_path": ""}


# Late-bound origin namespace (see module docstring); imported LAST so this
# module is fully populated before ``kanban_db`` imports from it.
from hermes_cli import kanban_db as _kb
