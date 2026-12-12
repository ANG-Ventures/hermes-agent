"""Per-board kanban storage backend setting: ``kanban.backend.boards.<slug>`` (store slice 1, S1-B).

The setting is a BOARD property and is read only from the board owner's file,
``kanban_home()/config.yaml`` (the file shared by every profile using the board), never from a
profile's own config, a default-wide entry or an env var. Shape::

    kanban:
      backend:
        boards:
          <slug>: hermes

Only built backends are values; in this slice that is ``hermes`` (today's SQLite board), so the
effective backend of every board is ``hermes`` whatever is written. Anything else -- a missing
entry, a malformed or wrong-typed section, an unknown or unbuilt value, a default-wide entry
(``backend: <value>`` or ``backend.default``), a profile-only entry or an unreadable file --
resolves to ``hermes`` and is reported in ``BackendSetting.status``; nothing is raised, logged,
written or sent.

Nothing on a kanban verb path imports this module or calls :func:`resolve_backend`: the verbs run
on SQLite with no resolver work. It is for operator diagnostics and the later slices.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

DEFAULT_BACKEND = "hermes"
BUILT_BACKENDS: tuple[str, ...] = (DEFAULT_BACKEND,)

# status values
SET = "set"                                # named entry with a built value
MISSING = "missing"                        # no entry for this board
PROFILE_ONLY = "profile_only"              # only the active profile's own config writes kanban.backend
DISALLOWED_DEFAULT = "disallowed_default"  # a default-wide entry (scalar backend, backend.default)
MALFORMED = "malformed"                    # backend is not a mapping, or has a key other than boards
WRONG_TYPE = "wrong_type"                  # boards is not a mapping, or the board's value is not a string
UNKNOWN = "unknown"                        # a string that is not a built backend (incl. case variants)
INVALID_BOARD = "invalid_board"            # the board slug itself does not normalise
UNREADABLE = "unreadable"                  # the board owner's config.yaml cannot be parsed

_ALLOWED_KEYS = frozenset({"boards"})
_DEFAULT_WIDE_KEYS = frozenset({"default"})


@dataclass(frozen=True)
class BackendSetting:
    board: str
    backend: str               # effective backend: always one of BUILT_BACKENDS
    status: str
    requested: Any = None      # the value as written for this board, when there is one


def _entry(section: Any, board: str) -> tuple[str, Any]:
    """Classify the board owner's ``kanban`` section for ``board`` -> ``(status, requested)``."""
    if not isinstance(section, dict) or "backend" not in section:
        return MISSING, None
    backend = section["backend"]
    if isinstance(backend, str):
        return DISALLOWED_DEFAULT, backend
    if not isinstance(backend, dict):
        return MALFORMED, backend
    extra = {str(key) for key in backend} - _ALLOWED_KEYS
    if extra - _DEFAULT_WIDE_KEYS:
        return MALFORMED, None
    if extra:  # a default-wide entry fails closed even beside a named one
        return DISALLOWED_DEFAULT, backend.get("default")
    if "boards" not in backend:
        return MISSING, None
    boards = backend["boards"]
    if not isinstance(boards, dict):
        return WRONG_TYPE, boards
    if board not in boards:
        return MISSING, None
    value = boards[board]
    if not isinstance(value, str):
        return WRONG_TYPE, value
    if value not in BUILT_BACKENDS:
        return UNKNOWN, value
    return SET, value


def _profile_writes_backend() -> bool:
    """True when the active profile's OWN config.yaml (not the board owner's) writes kanban.backend."""
    try:
        from hermes_cli import kanban_db as kb
        from hermes_cli.config import get_config_path, read_user_config_raw

        path = get_config_path()
        if path.resolve() == (kb.kanban_home() / "config.yaml").resolve():
            return False
        section = read_user_config_raw(path).get("kanban")
        return isinstance(section, dict) and "backend" in section
    except Exception:
        return False


def _board_owner_kanban_section() -> dict:
    """The board owner's ``kanban`` section as written (managed overlay applied, NO ``${VAR}``
    expansion: the value is validated literally, the same in every profile). Raises when unparseable."""
    from hermes_cli import kanban_db as kb

    cfg = kb._board_home_config_raw(kb.kanban_home() / "config.yaml")
    if not isinstance(cfg, dict):
        cfg = {}
    try:
        from hermes_cli import managed_scope

        cfg = managed_scope.apply_managed_overlay(cfg)
    except Exception:
        pass
    section = cfg.get("kanban") if isinstance(cfg, dict) else None
    return section if isinstance(section, dict) else {}


def resolve_backend(board: Optional[str]) -> BackendSetting:
    """Resolve ``kanban.backend.boards.<board>`` from the board owner's config; never raises."""
    from hermes_cli import kanban_db as kb

    try:
        slug = kb._normalize_board_slug(board) or kb.DEFAULT_BOARD
    except ValueError:
        return BackendSetting(str(board), DEFAULT_BACKEND, INVALID_BOARD)
    try:
        section = _board_owner_kanban_section()
    except Exception:
        return BackendSetting(slug, DEFAULT_BACKEND, UNREADABLE)
    status, requested = _entry(section, slug)
    if status == MISSING and _profile_writes_backend():
        status = PROFILE_ONLY
    backend = requested if status == SET else DEFAULT_BACKEND
    return BackendSetting(slug, backend, status, requested)
