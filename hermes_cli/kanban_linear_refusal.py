"""Why a claim was refused over an unsent change: what the ``claim_rejected`` event records and ``show`` prints (t_38512836).

Ids and codes only. A reason of the flush can quote what Linear answered, so its code is kept and never its words.
"""
from __future__ import annotations

import re
import sqlite3
from typing import Any, Iterable, Iterator, Optional

from hermes_cli import kanban_db_capture as cap, kanban_linear_out as lo

UNSENT_NAMED = 10   # the most changes one event names, oldest first: a card stops at its first unsent one
UNCODED = "uncoded"   # the flush gave up with words alone
_CARD = re.compile(r"t_[0-9a-f]+: ")   # a reason without it is the whole board's
_OWNER = re.compile(r"(?:(?:t_[0-9a-f]+|(?:card|comment|link) \S+): )*")   # whose reason it is, before the code
_CODE = re.compile(r"(?:(?:flush_failed|board_unreadable|send_uncertain): [A-Z]\w*(?=$)"   # the class of an exception
                   r"|(?:timeout|egress(?=:)|[a-z]+(?:_[a-z]+)+)(?::[a-z_]+)*"
                   r"|(?:[A-Z][a-z]+){2,}(?: not applied)?)(?=$|[:;]| \()")   # LinearError, or the operation that failed


def _holding(conn: sqlite3.Connection, card: str, real_text: bool) -> Iterator[tuple[int, str]]:
    """``(generation, kind:key)``, oldest first."""
    from hermes_cli.kanban_linear_holds import comment_holds_claim
    return ((generation, f"{kind}:{key}") for kind, key, generation in lo.unconfirmed(conn, card)
            if kind != "comment" or comment_holds_claim(conn, key, real_text))


def holds_claim(conn: sqlite3.Connection, card: str, real_text: bool) -> bool:
    """t_1e895c38: something of ``card`` is ``lo.unconfirmed``, other than a comment that holds no claim.
    ``real_text``: the board's approval, which decides the size cap."""
    return any(_holding(conn, card, real_text))


def flush_code(left: list[tuple[str, str]], cards: Iterable[str]) -> str:
    """The code ``lo._flush_bounded`` gave up with, of ``left``: of the first of ``cards`` that has one, else of the
    whole board (``timeout``). '' when it gave up on neither: what it says of another card explains nothing here."""
    whys = [why for _, why in left]
    found = [why for card in cards for why in whys if why.startswith(f"{card}: ")]
    found += [why for why in whys if not _CARD.match(why)]
    if not found:
        return ""
    code = _CODE.match(_OWNER.sub("", found[0], count=1))
    return code[0][:80] if code else UNCODED


def why(conn: sqlite3.Connection, card: str, refusal: Optional[str], real_text: bool, left: Any = None) -> dict:
    """What a refusal of ``card`` over unsent changes adds to its event, {} for any other: ``unsent`` (``kind:key``, at
    most :data:`UNSENT_NAMED`) of ``unsent_count``, and ``flush``, why ``left`` kept the cards those changes are of
    (None: no flush was asked for)."""
    if refusal not in (lo.REFUSE_PENDING, lo.REFUSE_PARENT_PENDING):
        return {}
    cards = [card] if refusal == lo.REFUSE_PENDING else lo._gating_parents(conn, card)
    held = sorted((generation, ref, c) for c in cards for generation, ref in _holding(conn, c, real_text))
    unsent = list(dict.fromkeys(ref for _, ref, _ in held))   # a link is a change of both its cards
    named = unsent[:UNSENT_NAMED]
    code = flush_code(left or [], dict.fromkeys(c for _, ref, c in held if ref in named))
    return {**({"unsent": named, "unsent_count": len(unsent)} if unsent else {}), **({"flush": code} if code else {})}


def last_claim(conn: sqlite3.Connection, card: str) -> str:
    """What :func:`why` recorded of the card's last claim, for its held line; '' when that claim recorded nothing."""
    from hermes_cli.kanban_linear_say import utc
    event, at = cap.linear_last_claim_refusal(conn, card)
    names, gave_up = event.get("unsent") or [], event.get("flush")
    more = event.get("unsent_count", 0) - len(names)
    said = [f"{', '.join(names)}{f' and {more} more' if more > 0 else ''} unsent"] * bool(names)
    said += [f"flush gave up: {gave_up}"] * bool(gave_up)
    return f"last claim {utc(at)}: {', '.join(said)}" if said else ""
