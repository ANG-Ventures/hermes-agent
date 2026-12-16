"""Refuse a card body whose Done/close line waits on a green main (t_8236e5d7).

Owner ruling 2026-12-16 (Discord 1582760127491215381): nothing depends on main being green. A card that closes on
"PR merged, next main CI green" waits hours on other sessions' reds; it closes on the PR's own CI plus the change's
regression test instead.

The pattern set is hermes-home's ``scripts/lib/operator_ci_wait.py`` (``close_line_refusal``), the same module
operator-ci-wait-lint reads; it is loaded from the fleet root, never copied here. A fleet root without that module
(or an older one without the function) is inert, and so is a checker that fails to load: this is a wording guard,
so a broken checker never refuses every create. Off switch: ``kanban.main_green_close: off`` in config.yaml.
"""
from __future__ import annotations

import importlib.util
import logging
from pathlib import Path

logger = logging.getLogger(__name__)

CHECKER = "scripts/lib/operator_ci_wait.py"
OFF_HINT = "off switch: kanban.main_green_close: off in config.yaml"
_cache: dict = {}


def _fleet_root() -> Path:
    from hermes_constants import get_default_hermes_root
    return get_default_hermes_root()


def enabled() -> bool:
    """``kanban.main_green_close``: ``refuse`` (default) or ``off``. An unreadable config means refuse."""
    try:
        from hermes_cli.config import load_config

        value = ((load_config() or {}).get("kanban") or {}).get("main_green_close", "refuse")
    except Exception:
        return True
    return str(value).strip().lower() not in ("off", "0", "false", "no")


def _checker():
    path = _fleet_root() / CHECKER
    try:
        key = (str(path), path.stat().st_mtime_ns)
    except OSError:
        return None
    if key not in _cache:
        spec = importlib.util.spec_from_file_location("_kanban_operator_ci_wait", path)
        if spec is None or spec.loader is None:
            return None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _cache.clear()
        _cache[key] = module
    return _cache[key]


def check_body(body, verb: str = "create") -> None:
    """Raise ValueError when *body* has a close line that waits on a green main."""
    if not body or not enabled():
        return
    try:
        module = _checker()
        refusal = getattr(module, "close_line_refusal", None) if module else None
        reason = refusal(body) if refusal else None
    except Exception as exc:  # noqa: BLE001 - a broken wording checker never refuses a create
        logger.warning("kanban %s: close-on-main-green checker unavailable (%s); not checked", verb, exc)
        return
    if reason:
        raise ValueError(f"kanban {verb}: {reason} ({OFF_HINT})")
