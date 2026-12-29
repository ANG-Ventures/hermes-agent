"""Which board a kanban verb addresses (S7 D2): the verb names it, or the pin or the card does.

``resolve(args)`` is the surface rule. First match wins:

1. an explicit ``--board`` (must exist; under a ``HERMES_KANBAN_DB`` pin that names a board it
   must be that board, else ``KanbanPinDivergenceError``);
2. a DB pin is present -> the board it names (``pinned_board``); a pin that could not be named
   refuses the verb with the next command (RC-11);
3. the verb's card id -> ``board_of_task`` (never guesses);
4. ``create --parent/--continues/--workspace-of <card>`` -> that card's board;
5. otherwise :func:`bare_verb_policy`: ``refuse`` -> :class:`BoardRequired`, whose text names the
   next command; ``default`` -> ``DEFAULT_BOARD``.

Kill switch (S7 D7): ``kanban.bare_verb`` in the ROOT config.yaml, ``refuse`` (absent) or
``default``. ``default`` turns step 5 into ``DEFAULT_BOARD``; it never resurrects a current-board
file or env var, and never relaxes step 1's pin check.
"""
from __future__ import annotations

import argparse
from typing import Iterable, Optional

BARE_VERB_REFUSE = "refuse"
BARE_VERB_DEFAULT = "default"
_POLICIES = frozenset({BARE_VERB_REFUSE, BARE_VERB_DEFAULT})
# What an absent / unreadable / unknown ``kanban.bare_verb`` means. ``refuse`` is the shipped
# answer (S7 D7); the test suite's legacy tests run under ``default`` until C1c rewrites them.
ABSENT_POLICY = BARE_VERB_REFUSE

# Verbs that address no single board: they sweep every board, or touch none.
BOARD_AGNOSTIC_VERBS = frozenset({
    "clone", "base-check", "budget", "home-index", "session-closeout", "notify-status", "locate",
    "dispatch-pause", "dispatch-resume", "session-orchestrator",
})

_POLICY_CACHE: dict[str, tuple[tuple, str]] = {}


class BoardRequired(ValueError):
    """A verb with no derivable board under ``kanban.bare_verb: refuse`` (rc 2)."""


class BoardNotFound(ValueError):
    """An explicit ``--board`` names no board on disk (rc 1)."""


def bare_verb_policy() -> str:
    """``kanban.bare_verb`` from the ROOT ``config.yaml`` (``kanban_home()``), never a profile's.

    ``default`` only when set to exactly that; anything else (absent, unreadable, a typo) is
    ``refuse``. Cached on the config's version.
    """
    from hermes_cli import kanban_db as kb
    from hermes_cli.config_backend import config_version, read_config_doc

    path = kb.kanban_home() / "config.yaml"
    try:
        stamp = config_version(path)
    except OSError:
        return ABSENT_POLICY
    cached = _POLICY_CACHE.get(str(path))
    if cached is not None and cached[0] == stamp:
        return cached[1]
    try:
        cfg = read_config_doc(path) or {}
        kanban = cfg.get("kanban") if isinstance(cfg, dict) else None
        value = str((kanban or {}).get("bare_verb") or "").strip().lower() if isinstance(kanban, dict) else ""
    except Exception:
        value = ""
    policy = value if value in _POLICIES else ABSENT_POLICY
    _POLICY_CACHE[str(path)] = (stamp, policy)
    return policy


def refusal_text(verb: str) -> str:
    tail = " or --parent <card>." if verb == "create" else "."
    return (f"kanban: {verb} needs a board: pass --board <slug> (boards: hermes kanban boards list) "
            f"or a card id this verb can derive it from{tail}")


def unnamed_pin_text(raw: str, why: str) -> str:
    """RC-11: the one next command when a pin's board could not be named."""
    return (f"kanban: could not name the board HERMES_KANBAN_DB={raw} pins ({why}); "
            f"pass --board <the slug that DB belongs to> (boards: hermes kanban boards list).")


def _check_explicit(slug: str) -> str:
    """Rule 1: the named board exists, and agrees with a DB pin when one names a board."""
    from hermes_cli import kanban_db as kb
    from pathlib import Path

    if slug != kb.DEFAULT_BOARD and not kb.board_exists(slug):
        raise BoardNotFound(f"kanban: board {slug!r} does not exist. "
                            f"Create it with `hermes kanban boards create {slug}`.")
    raw = kb.raw_db_pin()
    if raw:
        pinned = kb.pinned_board()
        if pinned and pinned != kb.PINNED_SLUG and pinned != slug:
            raise kb.KanbanPinDivergenceError(
                f"kanban: --board {slug} contradicts HERMES_KANBAN_DB={raw}, which is board "
                f"{pinned!r}'s DB; the pin outranks --board, so this verb would address {pinned!r}. "
                f"Refusing. Pass --board {pinned}, or unset HERMES_KANBAN_DB to address {slug!r}."
            )
        kb._refuse_if_pin_contradicts_board_arg(slug, Path(raw).expanduser())
    return slug


def resolve_selector(raw: Optional[str]) -> Optional[str]:
    """Normalise a caller's board selector; ``None`` when it names no board (omitted, ``""`` or
    whitespace), which every surface treats exactly as omitted. Normalise FIRST, then test for
    blank (Prism b68acd4edf81: ``?board=%20`` checked as non-blank, then normalised to ``None``).
    Raises ``ValueError`` for a malformed slug, :class:`BoardNotFound` for the reserved pin
    sentinel (Prism 39b758962810). Existence is the caller's check."""
    from hermes_cli import kanban_db as kb

    if raw is None:
        return None
    if str(raw).strip().lower() == kb.PINNED_SLUG:
        raise BoardNotFound(
            f"kanban: board {raw!r} does not exist: {kb.PINNED_SLUG!r} is reserved for a "
            f"HERMES_KANBAN_DB pin that names no board and is never a board name. "
            f"Pass the board's real slug (boards: hermes kanban boards list).")
    return kb._normalize_board_slug(raw)


def resolve_slug(board: Optional[str], *, verb: str, card_ids: Iterable[str] = ()) -> str:
    """The board slug for one verb. Raises :class:`BoardRequired`, :class:`BoardNotFound`,
    ``ValueError``, ``KanbanBoardDerivationError`` or ``KanbanPinDivergenceError``, each naming
    the next command."""
    from hermes_cli import kanban_db as kb

    normed = resolve_selector(board)
    if normed is not None:
        return _check_explicit(normed)
    pinned = kb.pinned_board()
    if pinned:
        failed = kb.pinned_board_error()
        if failed:  # RC-11: never act under a pin whose board could not be named
            raise BoardRequired(unnamed_pin_text(kb.raw_db_pin(), failed))
        return pinned
    policy = bare_verb_policy()
    for card in card_ids:
        card = str(card or "").strip()
        if not card:
            continue
        try:
            return kb.board_of_task(card)
        except kb.KanbanCardNotFound:
            # Under ``default`` a card on no board falls to step 5, as before S7, and the verb
            # reports the missing card itself. AMBIGUOUS and UNREADABLE always refuse.
            if policy != BARE_VERB_DEFAULT:
                raise
            break
    if policy == BARE_VERB_DEFAULT:
        return kb.DEFAULT_BOARD
    raise BoardRequired(refusal_text(verb))


def card_ids_of(args: argparse.Namespace) -> list[str]:
    """Card ids a parsed CLI verb names, in derivation order (rules 3 and 4)."""
    ids: list[str] = []
    for name in ("task_id", "parent_id", "child_id"):
        value = getattr(args, name, None)
        if isinstance(value, str):
            ids.append(value)
    for name in ("task_ids", "ids"):
        ids.extend(v for v in (getattr(args, name, None) or []) if isinstance(v, str))
    if getattr(args, "kanban_action", None) == "create":
        parents = getattr(args, "parent", None) or []
        ids.extend(p for p in (parents if isinstance(parents, list) else [parents]) if isinstance(p, str))
        for name in ("continues", "workspace_of"):
            value = getattr(args, name, None)
            if isinstance(value, str):
                ids.append(value)
    return ids


def resolve(args: argparse.Namespace) -> Optional[str]:
    """The board for a parsed ``hermes kanban`` invocation; ``None`` for board-agnostic verbs."""
    verb = getattr(args, "kanban_action", None) or ""
    board = resolve_selector(getattr(args, "board", None))  # blank --board == omitted
    if verb in BOARD_AGNOSTIC_VERBS and board is None:
        return None
    if verb == "notify-repair" and getattr(args, "all_boards", False):
        return None
    if verb == "records" and board is None and getattr(args, "records_all_boards", False):
        from hermes_cli import kanban_db as kb

        if not kb.pinned_board():
            return None
    if verb == "boards" and board is None:
        # `boards list|show` with no --board report the pin's board, else no board (they
        # enumerate); never a bare-verb refusal (Prism 7b28513d644d).
        from hermes_cli import kanban_db as kb

        if not kb.pinned_board():
            return None
        verb = f"boards {getattr(args, 'boards_action', None) or 'list'}"
    return resolve_slug(board, verb=verb, card_ids=card_ids_of(args))
