"""``kanban create`` / ``kanban edit --body`` refuse a ``Repo:`` line naming a retired repo (t_40cfe0c3).

Measured 2026-12-14 (repo-registry-doctor, inbox 509e4f7bf62f): 15 Actions runs on the retired
``Kyzcreig/hermes-agent`` since the move of 2026-11-07. Two cards carried ``Repo: Kyzcreig/hermes-agent``
(t_cbd32f4c, t_58a4be06); their workers opened PRs #2 and #3 there and the lander merged #3. The fleet's
list of retired slugs is ``fleet/repo-registry.json`` (hermes-home): a ``retired_aliases`` entry is a separate
repo nobody may PR or land into. A ``redirect_aliases`` entry is not refused: GitHub forwards it to the live repo.

:func:`refusal` names the live repo. The only way past is the operator CLI flag ``--retired-repo-ok "<reason>"``
(a deliberate upstream-fork card), recorded as an :data:`OVERRIDE_EVENT` comment on the card. ``kanban edit --body`` runs the
same check, but only on an edit that ADDS such a line: a card whose old body already names one keeps editing.

FAIL OPEN: no registry on this host (a pool host without the hermes-home checkout), or an unreadable one, never
refuses a create. Registry path: ``$FLEET_REPO_REGISTRY``, else ``<hermes root>/fleet/repo-registry.json``.
"""
from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from typing import Optional

from hermes_cli import kanban_db_attrs as attrs, record_switch

_log = logging.getLogger(__name__)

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
        doc = json.loads(Path(path or registry_path()).read_text(encoding="utf-8-sig"))
        out = {}
        for row in (doc.get("repos") or {}).values():
            canon = str(row.get("canonical") or "")
            for alias in row.get("retired_aliases") or []:
                if isinstance(alias, str) and "/" in alias and "/" in canon:
                    out[alias.lower()] = canon
        return out
    except Exception:  # noqa: BLE001 - fail open: a missing/malformed registry never refuses a create
        return {}


_REPO_LINE_RE = re.compile(r"^[ \t]*repo:[ \t]*(.*)$", re.IGNORECASE | re.MULTILINE)
# The capture stops before a trailing `.git` and trailing dots, so the slug needs no affix strip afterwards.
_LINE_SLUG_RE = re.compile(r"(?:github\.com[/:])?\b([A-Za-z0-9._-]+/[A-Za-z0-9._-]+?)(?:\.[Gg][Ii][Tt])?\.*(?![A-Za-z0-9._-])")


def _all_repo_line_slugs(text: str) -> list:
    """Every ``owner/repo`` on every ``Repo:`` line, lower-cased: a line may list several (``a/b, c/d``)."""
    out = []
    for line in _REPO_LINE_RE.finditer(text):
        for m in _LINE_SLUG_RE.finditer(line.group(1)):
            slug = m.group(1)
            out.append(slug.lower())
    return out


def hits(body: Optional[str]) -> list:
    """``[(named slug, canonical)]`` for each ``Repo:`` line of BODY that names a retired alias."""
    if not body:
        return []
    dead = dead_aliases()
    if not dead:
        return []
    out = []
    # P1 sorts and deduplicates repo values and may retain unresolved tokens.
    # Keep the original order and every embedded slug (including URL paths)
    # for this refusal; a projection must never narrow the gate.
    slugs = _all_repo_line_slugs(body)
    mode = record_switch.mode("attrs")
    if mode != "off":
        projected = [a.value for a in attrs.attrs_from_body(body) if a.name == "repo"]
        if mode == "on":
            slugs.extend(projected)
        elif (set(projected) - set(slugs)) & dead.keys():
            _log.warning("records.attrs shadow: retired repo refusal differs")
    for slug in slugs:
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


def refuse_added(old: Optional[str], new: Optional[str], workspace_path: Optional[str]) -> None:
    """Raise when a create's scratch rewrite ADDED a retired ``Repo:`` line, taken from the checkout's push remote.

    The callers checked the body before that line existed (t_40cfe0c3, Prism aa03bd7bacac)."""
    had = {slug for slug, _ in hits(old)}
    if any(slug not in had for slug, _ in hits(new)):
        raise ValueError(f"kanban create: worktree:{workspace_path} pushes to a retired repo; {refusal(new)}")


def override_note(body: Optional[str], reason: str, *, actor: Optional[str] = None) -> Optional[str]:
    """The card comment recording an override, when the body really would have been refused; else None.

    Written by the caller as a comment on the handle it already holds (``SqliteRecordStore.add_comment``), so this
    module never takes a board handle. First line: ``OVERRIDE_EVENT: <json payload>``.
    """
    found = hits(body)
    if not found:
        return None
    payload = {"repos": [s for s, _ in found], "canonical": sorted({c for _, c in found}),
               "reason": reason.strip(), "by": actor or "operator"}
    return f"{OVERRIDE_EVENT}: {json.dumps(payload, sort_keys=True)}"


def parse_override_note(text: Optional[str]) -> Optional[dict]:
    """Inverse of :func:`override_note`; None for any other comment."""
    head = f"{OVERRIDE_EVENT}: "
    if not text or text[:len(head)] != head:
        return None
    try:
        return json.loads(text[len(head):].splitlines()[0])
    except ValueError:
        return None
