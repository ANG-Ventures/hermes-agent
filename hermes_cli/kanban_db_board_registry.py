"""Which board a card or a DB pin belongs to (S7 D1 + D3), read-only and never guessing.

``pinned_board()`` names the board a ``HERMES_KANBAN_DB`` pin points at; ``board_of_task()``
finds the ONE board holding a card id. Both probe each board's LAYOUT path
(``_board_db_path_ignoring_pin``), never ``kanban_db_path``: under a pin that returns the pin for
every slug and would make every card AMBIGUOUS. ``hermes kanban locate`` is the CLI encoding of
``board_of_task`` (S7 Q2); ``scripts/kanban_board_resolve.py`` in hermes-home wraps that verb.
Spec: hermes-home plans/2026-10-21_sdlc-simplification/S7-boards-no-global-pointer-SPEC.md.
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
import time
from pathlib import Path
from typing import Optional


def _facade():
    # Late: the facade imports this module at its tail, so a module-level import would be
    # circular whichever of the two is imported first.
    from hermes_cli import kanban_db

    return kanban_db

_log = logging.getLogger(__name__)

# A ``HERMES_KANBAN_DB`` pin that agrees with no board's layout path still IS the DB every open
# uses; only its NAME is unknown. One encoding of that name, shared with hermes-home's
# scripts/kanban_board_resolve.py ``'override'`` (S7 D1, RC-7).
PINNED_SLUG = "override"

_PINNED_BOARD_ERROR_LOGGED: set[str] = set()
# raw pin -> why naming it failed. Not memoised (the next call retries); the surface reads it to
# refuse the verb with the next command instead of acting under a pin it could not name (RC-11).
_PINNED_BOARD_ERRORS: dict[str, str] = {}


class KanbanBoardDerivationError(ValueError):
    """A card id could not be mapped to exactly one board (S7 D3). ``code`` is M8's code."""

    code = "BOARD_DERIVATION"


class KanbanCardNotFound(KanbanBoardDerivationError):
    code = "CARD_NOT_FOUND"


class KanbanCardAmbiguous(KanbanBoardDerivationError):
    code = "CARD_AMBIGUOUS"


class KanbanBoardUnreadable(KanbanBoardDerivationError):
    code = "BOARD_UNREADABLE"


def raw_db_pin() -> str:
    """The ``HERMES_KANBAN_DB`` pin as set; ``""`` when absent or sandboxed. Never raises."""
    _kb = _facade()
    return _kb._kanban_path_override("HERMES_KANBAN_DB").strip()


def board_db_layout(home: Optional[Path] = None) -> list[tuple[str, Path]]:
    """``(slug, layout DB path)`` for every board on disk, archived included, ``default`` first.

    The set :func:`kanban_db.list_boards` enumerates, resolved from ONE root read: per-board
    ``kanban_home()`` resolution costs ~4 ms a board at the live count (S7 RC-2). A dir named for
    a slug IS that board's dir; aliases redirect retired names, which have no dir. ``home`` names
    another Hermes root's registry (an env snapshot of a worker under that root); default: ours.
    """
    _kb = _facade()
    if home is None:
        home = _kb.kanban_home()
    out: list[tuple[str, Path]] = [(_kb.DEFAULT_BOARD, home / "kanban.db")]
    root = home / "kanban" / "boards"
    if not root.is_dir():
        return out
    for child in sorted(root.iterdir(), key=lambda p: p.name.lower()):
        if child.is_dir() and _kb.skip_reserved_board_dir(child):
            continue
        try:
            slug = _kb._normalize_board_slug(child.name)
        except ValueError:
            continue
        if not slug or slug == _kb.DEFAULT_BOARD or not child.is_dir():
            continue
        if (child / "kanban.db").exists() or (child / "board.json").exists():
            out.append((slug, child / "kanban.db"))
    return out


def board_archived(slug: str, meta: dict) -> bool:
    """THE reader of ``board.json``'s ``archived`` flag. Missing is not archived; anything but JSON ``true`` /
    ``false`` refuses, because a hand-written ``"false"`` is truthy and would hide a live board."""
    value = meta.get("archived", False)
    if value is True or value is False:
        return value
    raise KanbanBoardUnreadable(
        f"kanban: board {slug} is unreadable (its board.json has \"archived\": {json.dumps(value)[:80]}); "
        f"set it to true or false.")


def _board_archived(board_path: Path, slug: str) -> bool:
    _kb = _facade()
    if slug == _kb.DEFAULT_BOARD:
        return False   # it cannot be archived, so no reader acts on a flag there, good or bad
    try:
        meta = json.loads((board_path / "board.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return False
    return isinstance(meta, dict) and board_archived(slug, meta)


def refused_boards() -> list[dict]:
    """The boards :func:`sweep_boards` leaves out for a bad ``archived`` flag. Nothing new starts on one, but its
    workers still run on this host and its project still has an owner. Empty when the boards dir cannot be listed."""
    _kb = _facade()
    out: list[dict] = []
    try:
        layout = board_db_layout()
    except OSError:
        return out
    for slug, path in layout:
        try:
            _board_archived(path.parent, slug)
        except KanbanBoardUnreadable:
            out.append(_kb.read_board_metadata(slug))
    return out


def lapsed_dead_claims(conn: sqlite3.Connection) -> frozenset[str]:
    """Running cards whose claim ran out and whose worker is not alive on this host: what ``release_stale_claims``
    would reclaim. No dispatcher tick reclaims on a refused board, so the host counts leave these out there, or a
    dead worker would hold a slot until the flag is repaired. Reads only."""
    from hermes_cli.kanban_terminal_pending import NOT_EXTENDED_LEASE_SQL

    _kb = _facade()
    rows = conn.execute(
        "SELECT id, claim_lock, worker_pid FROM tasks WHERE status = 'running' AND claim_expires < ? "
        f"AND {NOT_EXTENDED_LEASE_SQL}", (int(time.time()),)).fetchall()
    return frozenset(
        r["id"] for r in rows
        if not ((r["claim_lock"] or "").startswith(_kb._host_prefix()) and r["worker_pid"]
                and _kb._recorded_worker_alive(conn, r["id"], r["worker_pid"])))


def searched_boards(keep: Optional[str] = None) -> tuple[list[tuple[str, Path]], int, list[Path]]:
    """``(boards, archived, leftovers)``: the boards a search over every board reads, how many archived ones it
    leaves out, and the leftover dirs it ignores. ``keep`` (the board a DB pin names) is never left out, but a bad
    ``archived`` flag on it refuses like on any other.

    * An archived board is not opened, whatever its DB looks like.
    * A dir with a zero-byte ``kanban.db`` and NO ``board.json`` is a leftover (a bare ``sqlite3 <path>`` makes
      one), not a lost board: ``list_boards`` and ``board_exists`` already say it is no board. It is ignored with
      a warning. With a ``board.json`` that is not archived, a zero-byte DB is a lost DB and stays in, so the
      search refuses.
    """
    from hermes_cli.kanban_db_boards import warn_phantom_board

    _kb = _facade()
    boards: list[tuple[str, Path]] = []
    archived, leftovers = 0, []
    for slug, path in board_db_layout():
        is_archived = _board_archived(path.parent, slug)
        if slug not in (_kb.DEFAULT_BOARD, keep):
            if is_archived:
                archived += 1
                continue
            if not (path.parent / "board.json").exists() and path.stat().st_size == 0:
                warn_phantom_board(path.parent)
                leftovers.append(path.parent)
                continue
        boards.append((slug, path))
    return boards, archived, leftovers


def pinned_board() -> Optional[str]:
    """Slug of the board ``HERMES_KANBAN_DB`` names; ``None`` only when there is no pin.

    Total (RC-11): an error while naming the pin returns :data:`PINNED_SLUG` and records the
    reason in ``_PINNED_BOARD_ERRORS``; :func:`pinned_board_error` hands it to the surface, which
    refuses the verb with the next command.
    """
    raw = raw_db_pin()
    return board_named_by_pin(raw) if raw else None


def pinned_board_error() -> Optional[str]:
    """Why the current pin could not be named, or ``None`` (no pin, or it was named)."""
    raw = raw_db_pin()
    return _PINNED_BOARD_ERRORS.get(raw) if raw else None


def board_named_by_pin(raw: str, *, home: Optional[Path] = None) -> str:
    """The board whose layout DB path is the file ``raw`` names, else :data:`PINNED_SLUG`.

    Spelling-blind inverse of ``_board_db_path_ignoring_pin`` (RC-7): compared through
    ``_pin_file_agrees``, the contradiction guard's own predicate, so a firmlink / symlinked /
    case-variant spelling of a board's DB names that board. Not memoised (Prism fde771bf9eaa):
    the answer is about which file the pin names NOW, and a pin alias swapped from a hard link of
    a board to an independent snapshot changes that without moving any cheap key.
    ``home`` is the Hermes root whose registry names the pin (Prism f984ec16d458); default: ours.
    """
    _kb = _facade()
    try:
        foreign = home is not None
        pin = Path(raw).expanduser()
        found = PINNED_SLUG
        for slug, path in (board_db_layout(home) if foreign else board_db_layout()):
            if _kb._pin_file_agrees(path, pin):
                found = slug
                break
        _PINNED_BOARD_ERRORS.pop(raw, None)
        return found
    except Exception as exc:  # RC-11: total; the pin still routes every open.
        _PINNED_BOARD_ERRORS[raw] = f"{type(exc).__name__}: {exc}"
        if raw not in _PINNED_BOARD_ERROR_LOGGED:
            _PINNED_BOARD_ERROR_LOGGED.add(raw)
            _log.warning("kanban: could not name the board HERMES_KANBAN_DB=%s pins (%s: %s); "
                         "using %r", raw, type(exc).__name__, exc, PINNED_SLUG)
        return PINNED_SLUG


def _conn_main_file(conn: sqlite3.Connection) -> str:
    for row in conn.execute("PRAGMA database_list").fetchall():
        if row[1] == "main":
            return row[2] or ""
    return ""


def board_for_conn(conn: sqlite3.Connection) -> Optional[str]:
    """The board whose database file ``conn`` is open on, or ``None`` when no board owns it.

    THE one answer to "which board does a journal record for this connection belong to"
    (Prism 826db72bcf2d): a layout board's DB names that board; the ``HERMES_KANBAN_DB`` pin's
    file, when no layout board owns it, is ``PINNED_SLUG``. Anything else (a
    snapshot, a forensics copy, ``:memory:``) is ``None``: journaling it under the ambient board
    would replay its writes into the live one (Prism 77b7e56c0d2c). Compared by filesystem
    identity on every call, never memoised (Prism 25e888cf0c09, fde771bf9eaa): a retargeted board
    symlink or a swapped pin alias changes the answer without moving any cheap key. Never raises.

    Judged by the OPEN file's identity when the kanban layer opened ``conn`` (``_sqlite_connect``
    records it), so an alias replaced under an open connection still names the board of the file
    it writes (Prism 1cb3ded18c44). A foreign connection falls back to the current path of its
    filename (``PRAGMA database_list``).
    """
    _kb = _facade()
    try:
        actual = _conn_main_file(conn)
        if not actual:
            return None
        raw = raw_db_pin()
        here = Path(actual)
        opened = getattr(conn, "_hermes_open_identity", None)
        if opened is None and _kb._path_identity(here) is None:
            return None

        def owns(path: Path) -> bool:
            if opened is not None:
                return _kb._path_identity(path) == opened
            return _kb._same_path(here, path)

        found: Optional[str] = None
        for slug, path in board_db_layout():
            if owns(path):
                found = slug
                break
        if found is None and raw and owns(Path(raw).expanduser()):
            # No layout board owns ``here`` and ``here`` IS the pin's file, so it is the pinned
            # board. Never re-resolve ``raw``: a pin alias swapped since the compare would name a
            # layout board that does not own ``conn`` (Prism 88ae868bb7c2).
            found = PINNED_SLUG
        return found
    except Exception:
        return None


def _unreadable(slug: str, exc: BaseException) -> KanbanBoardUnreadable:
    return KanbanBoardUnreadable(
        f"kanban: board {slug} is unreadable ({type(exc).__name__}: {exc}); fix it or "
        f"pass --board <slug> to bypass derivation."
    )


# What the unblock_when sweep reads of a parked card: its latest park, the comments since, and a scheduled card's body.
# ``+kind`` keeps SQLite on the card's own events; on (kind, created_at) it walks every park of the board per card.
_PARK_TEXT_SQL = """
SELECT t.id, e.payload, CASE t.status WHEN 'scheduled' THEN t.body END,
       (SELECT group_concat(c.body, char(10)) FROM task_comments c
        WHERE c.task_id = t.id AND c.created_at >= COALESCE(e.created_at, 0))
FROM tasks t LEFT JOIN task_events e ON e.id = (
    SELECT MAX(id) FROM task_events WHERE task_id = t.id AND +kind = t.status)
WHERE t.status IN ('blocked', 'scheduled') ORDER BY t.id"""


def parked_on(kind: str, target: str) -> list[str]:
    """The parked cards of every live board whose park names ``<kind>:<target>`` (``card_done`` or ``obligation_resolved``
    and an id); one of another board than the default as ``board:id``. Which of several predicates is in force is the sweep's to say (hermes-home
    ``kanban-unblock-when-sweep.py``). Any mention counts here: a park that waits on it is never missed, and one that
    was re-pointed can be named too. An unreadable board raises :class:`KanbanBoardUnreadable`."""
    from hermes_cli import kanban_db_waits as waits
    from hermes_cli.kanban_records import _layout

    _kb = _facade()
    names = re.compile(rf"{kind}:(?:[\w-]+:)?{re.escape(target)}(?!\w)", re.IGNORECASE)
    found: list[str] = []
    for slug, path in _layout():
        try:
            with _kb.connect_closing(path, readonly=True) as conn:
                rows = waits.find_open(conn, kind=kind, scope="park") if waits.mode() != "off" else ()
                typed = {w.task_id for w in rows if names.fullmatch(f"{kind}:{w.target}")}
                found += [tid if slug == _kb.DEFAULT_BOARD else f"{slug}:{tid}"
                          for tid, *texts in conn.execute(_PARK_TEXT_SQL)
                          if tid in typed or any(names.search(text or "") for text in texts)]
        except Exception as exc:
            raise _unreadable(slug, exc) from exc
    return found


def board_of_task(task_id: str) -> str:
    """The ONE board holding ``task_id``, probed read-only across every board on disk.

    Never guesses (S7 D3, GT6): zero hits -> :class:`KanbanCardNotFound`; two or more ->
    :class:`KanbanCardAmbiguous`; any unreadable board -> :class:`KanbanBoardUnreadable` (fail
    closed: the card might be on it). Archived boards and leftover dirs are not opened
    (:func:`searched_boards`). A live board dir with no ``kanban.db`` holds no cards. Each probe
    is a ``mode=ro`` open (no init, no migration, no mkdir) on the board's layout path.
    """
    _kb = _facade()
    tid = str(task_id or "").strip()
    if not tid:
        raise KanbanCardNotFound("kanban: a card id is required to derive its board.")
    hits: list[str] = []
    boards, archived, leftovers = searched_boards()
    for slug, path in boards:
        if not path.exists():
            continue
        # One indexed SELECT per board on a ``mode=ro`` open (never creates, never migrates).
        # A file without a ``tasks`` table (0-byte phantom, foreign sqlite) fails it with
        # ``no such table``: the same not-a-board verdict as ``connect_readonly``'s
        # ``assert_is_board_db``, without its second query per board (RC-2 cost).
        try:
            conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        except Exception as exc:
            raise _unreadable(slug, exc) from exc
        try:
            row = conn.execute("SELECT 1 FROM tasks WHERE id = ? LIMIT 1", (tid,)).fetchone()
        except sqlite3.Error as exc:
            raise _unreadable(slug, exc) from exc
        finally:
            conn.close()
        if row is not None:
            hits.append(slug)
    if not hits:
        skipped = f"; skipped {archived} archived, pass --board <slug> to read one" if archived else ""
        skipped += "".join(f"; ignored {d}: empty kanban.db, no board.json" for d in leftovers)
        raise KanbanCardNotFound(
            f"kanban: {tid} is on no board (checked {len(boards)} boards{skipped}).")
    if len(hits) > 1:
        raise KanbanCardAmbiguous(f"kanban: {tid} exists on {', '.join(hits)}; pass --board <slug>.")
    return hits[0]


def locate(task_id: str) -> tuple[str, str]:
    """``(slug, db_path)`` for ``hermes kanban locate``. Under a pin: the pin's board and the pin
    itself (a pinned process addresses that DB whatever the card says; D2 step 2)."""
    _kb = _facade()
    raw = raw_db_pin()
    if raw:
        return board_named_by_pin(raw), raw
    slug = board_of_task(task_id)
    return slug, str(_kb._board_db_path_ignoring_pin(slug))


def worker_scope_refusal(own_task: str, target: str) -> str:
    """The refusal a dispatcher-spawned worker gets for mutating a card that is not its own.

    One text for the tool and CLI paths. It names the card's board when it is somewhere else
    and the next step, because the bare "refusing to mutate" left a worker dispatched to close
    cards (often on other boards) with no route (pc-bee29201). A worker closes only its own
    card; closing another is the orchestrator's, so the card goes to the operator lane.
    """
    try:
        where = board_of_task(target)
    except Exception:
        where = None
    on = f" (on board {where})" if where else ""
    verb = f"hermes kanban --board {where} complete {target}" if where else f"hermes kanban complete {target}"
    return (
        f"worker is scoped to task {own_task}; refusing to mutate {target}{on}. A worker closes "
        f"only its own card. To get {target} closed, block your card for the operator: "
        f"kanban_block(kind='needs_input', reason='operator: close {target}{on}: <evidence>'); "
        f"the orchestrator runs `{verb}`. To pass information instead, kanban_comment {target}, "
        "or list it under `follow-ups:` in your handback."
    )
