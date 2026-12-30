"""Run the fleet-owned citation predicate before core kanban writes.

The checker ships in hermes-home, not upstream Hermes. A missing checker is
inert; a present but broken checker refuses writes rather than silently
allowing uncited attributions. Deploy the checker before this runtime seat.
"""
from __future__ import annotations

import contextlib
import importlib.util
import os
from collections.abc import Iterator
from contextvars import ContextVar
from pathlib import Path
from types import ModuleType
from typing import Optional

# The checker :func:`checker_loaded` has loaded: ``(its path, the module)``.
_LOADED: ContextVar[Optional[tuple[Path, ModuleType]]] = ContextVar("kanban_citation_checker", default=None)


def _fleet_root() -> Path:
    from hermes_constants import get_default_hermes_root
    return get_default_hermes_root()


def _checker_path() -> Path:
    return _fleet_root() / "scripts/lints/ruling-citation-lint.py"


def _load(path: Path) -> ModuleType:
    loaded = _LOADED.get()
    if loaded is not None and loaded[0] == path:
        return loaded[1]
    spec = importlib.util.spec_from_file_location("_kanban_ruling_citation", path)
    if spec is None or spec.loader is None:
        raise ImportError("no citation checker loader")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@contextlib.contextmanager
def checker_loaded() -> Iterator[None]:
    """Load the checker now, for every check until this closes. Put it around a board write that comments under its
    lock (t_de07374d). One that does not load is left to the check, which refuses."""
    path = _checker_path()
    loaded = None
    if path.is_file():
        with contextlib.suppress(Exception):
            loaded = (path, _load(path))
    token = _LOADED.set(loaded)
    try:
        yield
    finally:
        _LOADED.reset(token)


def body_now(conn, task_id: str) -> str:
    """The card's body before an edit, for ``validate_fields(previous_body=...)``."""
    from hermes_cli import kanban_db as kb
    task = kb.get_task(conn, task_id)
    return (task.body if task else None) or ""


def validate_fields(conn, fields, *, previous_body: Optional[str] = None) -> None:
    """Raise ValueError with the checker's refusal of ``fields``. ``previous_body``: the body an edit replaces; the
    checker's operator-read-mint rule judges only an edit that adds the line (t_6f7520dd)."""
    # RULING_CITATION_LINT=0 turns off the citation rule and the broken-checker
    # refusal, not the checker's merge-hold-body rule (own off switch in
    # hermes-home: state/merge-hold-body.off; t_d478320e).
    disabled = os.environ.get("RULING_CITATION_LINT", "").strip().lower() in ("0", "off", "false", "no")
    fields = [(name, text) for name, text in fields if text]
    if disabled:
        fields = [(name, text) for name, text in fields if name == "body"]
    if not fields:
        return
    path = _checker_path()
    if not path.is_file():
        return
    try:
        module = _load(path)

        def comment_cites(cid):
            row = conn.execute("SELECT body FROM task_comments WHERE id=?", (cid,)).fetchone()
            return bool(row) and module.direct_citation(row[0] or "")

        if disabled:
            rule = getattr(module, "merge_hold_body", None)
            reason = next((r for _, text in fields if rule and (r := rule(text))), None)
        else:
            # a checker from before t_6f7520dd has neither the constant nor the parameter
            extra = {"previous_body": previous_body} if getattr(module, "TAKES_PREVIOUS_BODY", False) else {}
            reason = module.check_fields(fields, comment_cites, **extra)
    except Exception as exc:
        if disabled:
            return
        raise ValueError(
            "BLOCKED by ruling-citation: checker unavailable; repair the checker "
            "or set RULING_CITATION_LINT=0."
        ) from exc
    if reason:
        raise ValueError(reason)
