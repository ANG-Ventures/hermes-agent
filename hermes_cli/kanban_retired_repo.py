"""``kanban create`` / ``kanban edit --body`` refuse a ``Repo:`` line naming a retired repo (t_40cfe0c3).

Measured 2026-12-14 (repo-registry-doctor, inbox 509e4f7bf62f): 15 Actions runs on the retired
``Kyzcreig/hermes-agent`` since the move of 2026-11-07. Two cards carried ``Repo: Kyzcreig/hermes-agent``
(t_cbd32f4c, t_58a4be06); their workers opened PRs #2 and #3 there and the lander merged #3. The fleet's
list of retired slugs is ``fleet/repo-registry.json`` (hermes-home): a ``retired_aliases`` entry is a separate
repo nobody may PR or land into. A ``redirect_aliases`` entry is not refused: GitHub forwards it to the live repo.

:func:`refusal` names the live repo. The only way past is the operator CLI flag ``--retired-repo-ok "<reason>"``
(a deliberate upstream-fork card), recorded as :data:`OVERRIDE_EVENT` on the card. ``kanban edit --body`` runs the
same check, but only on an edit that ADDS such a line: a card whose old body already names one keeps editing.

FAIL OPEN: no registry on this host (a pool host without the hermes-home checkout), or an unreadable one, never
refuses a create. Registry path: ``$FLEET_REPO_REGISTRY``, else ``<hermes root>/fleet/repo-registry.json``.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Optional

OVERRIDE_EVENT = "retired_repo_override"
OVERRIDE_FLAG = "--retired-repo-ok"
REGISTRY_REL = Path("fleet") / "repo-registry.json"


def registry_path() -> Path:
    env = (os.environ.get("FLEET_REPO_REGISTRY") or "").strip()
    if env:
        return Path(env)
    from hermes_constants import get_default_hermes_root
    return get_default_hermes_root() / REGISTRY_REL


def dead_aliases(path: Optional[Path] = None) -> dict:
    """``{retired alias, lower-cased: canonical}`` from the registry's ``retired_aliases``; ``{}`` when unreadable."""
    try:
        doc = json.loads(Path(path or registry_path()).read_text(encoding="utf-8"))
        out = {}
        for row in (doc.get("repos") or {}).values():
            canon = str(row.get("canonical") or "")
            for alias in row.get("retired_aliases") or []:
                if isinstance(alias, str) and "/" in alias and "/" in canon:
                    out[alias.lower()] = canon
        return out
    except Exception:  # noqa: BLE001 - fail open: a missing/malformed registry never refuses a create
        return {}


def hits(body: Optional[str]) -> list:
    """``[(named slug, canonical)]`` for each ``Repo:`` line of BODY that names a retired alias."""
    if not body:
        return []
    from hermes_cli.kanban_mint_scratch import _repo_line_slugs
    dead = dead_aliases()
    if not dead:
        return []
    out = []
    for slug in _repo_line_slugs(body):
        if slug and slug in dead and (slug, dead[slug]) not in out:
            out.append((slug, dead[slug]))
    return out


def refusal(body: Optional[str]) -> Optional[str]:
    """The refusal text for this body, or None."""
    found = hits(body)
    if not found:
        return None
    named = ", ".join(f"`Repo: {s}`" for s, _ in found)
    live = ", ".join(sorted({c for _, c in found}))
    return (f"retired-repo: {named} is a retired alias in fleet/repo-registry.json; the live repo is {live}. "
            f"Write `Repo: {live}`. Override (operator, recorded on the card, for a deliberate upstream-fork "
            f"card): `hermes kanban create ... {OVERRIDE_FLAG} \"<why this card targets the retired repo>\"`.")


def record_override(conn, task_id: str, body: Optional[str], reason: str, *,
                    actor: Optional[str] = None) -> Optional[dict]:
    """One :data:`OVERRIDE_EVENT` when the body really would have been refused; else nothing."""
    found = hits(body)
    if not found:
        return None
    from hermes_cli import kanban_db as kb
    payload = {"repos": [s for s, _ in found], "canonical": sorted({c for _, c in found}),
               "reason": reason.strip(), "by": actor or "operator"}
    with kb.write_txn(conn):
        kb._append_event(conn, task_id, OVERRIDE_EVENT, payload)
    return payload
