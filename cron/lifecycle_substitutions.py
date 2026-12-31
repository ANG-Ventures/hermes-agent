"""Quote-aware reads of a shell text for the gateway lifecycle guard: the command substitutions it runs, the quote
it leaves open, and the masked view of it that a refusal quotes."""

import functools
import logging
from typing import Callable, Optional

from agent.redact import redact_terminal_output

logger = logging.getLogger(__name__)


_NOT_QUOTED = "a lifecycle command, not quoted because its text may hold a secret"


def quotes_masked_text(describe: Callable[..., Optional[str]]) -> Callable[..., Optional[str]]:
    """*describe* names what in a text is refused. The text decides; the words quote its masked form.

    The quotes or the ``@`` that mark a secret are lost once a part is cut out, so masking that part is too late."""

    @functools.wraps(describe)
    def describe_masked(text: str, *args: bool) -> Optional[str]:
        hit = describe(text, *args)
        if hit is None:
            return None
        masked = _masked(text)
        if masked == text:
            return hit
        try:
            return (masked and describe(masked, *args)) or _NOT_QUOTED
        except Exception:  # health: allow BLE001 -- wording only: raising here would drop a verdict already reached
            logger.warning("lifecycle guard could not describe the masked text", exc_info=True)
            return _NOT_QUOTED

    return describe_masked


def quotable_hit(hit: Optional[str], part: str, source: str) -> Optional[str]:
    """*hit* names a refused call in *part*, which was read out of *source*. Shell quoting removed on the way can have
    marked a secret, so a *part* that *source* does not hold word for word is not quoted when *source* holds one."""
    return hit if hit is None or part in source or _masked(source) == source else _NOT_QUOTED


def _masked(text: str) -> Optional[str]:
    """*text* as terminal output would show it; None when masking it fails."""
    try:
        return redact_terminal_output(text)
    except Exception:  # health: allow BLE001 -- wording only: raising here would drop a verdict already reached
        logger.warning("lifecycle guard could not mask the text it refused", exc_info=True)
        return None


def _local_substitution_bodies(text: str) -> list[str]:
    """Bodies of the `$( … )` and backtick command substitutions the LOCAL shell runs in *text*:
    outside single quotes (a double-quoted one still executes), not escaped, not in a `#` comment.
    Top level only; the caller rescans each body, which reaches nested ones."""
    bodies: list[str] = []
    in_double = False
    position = 0
    while position < len(text):
        char = text[position]
        if char == "\\":
            position += 2
            continue
        if char == "'" and not in_double:
            close = text.find("'", position + 1)
            position = len(text) if close < 0 else close + 1
            continue
        if char == '"':
            in_double = not in_double
        elif char == "#" and not in_double and (position == 0 or text[position - 1] in " \t\n;&|("):
            close = text.find("\n", position)
            position = len(text) if close < 0 else close
            continue
        elif char == "`":
            close = position + 1
            while close < len(text) and text[close] != "`":
                close += 2 if text[close] == "\\" else 1
            bodies.append(text[position + 1:close])
            position = close + 1
            continue
        elif char == "$" and text.startswith("(", position + 1):
            close = _substitution_end(text, position + 2)
            bodies.append(text[position + 2:close])
            position = close + 1
            continue
        position += 1
    return bodies


def _substitution_end(text: str, start: int) -> int:
    """Index of the `)` closing a `$(` whose body starts at *start* (len(text) when unclosed, so an
    unbalanced body is scanned to the end rather than dropped)."""
    depth = 1
    in_double = False
    position = start
    while position < len(text):
        char = text[position]
        if char == "\\":
            position += 2
            continue
        if char == "'" and not in_double:
            close = text.find("'", position + 1)
            position = len(text) if close < 0 else close + 1
            continue
        if char == '"':
            in_double = not in_double
        elif not in_double and char == "(":
            depth += 1
        elif not in_double and char == ")":
            depth -= 1
            if depth == 0:
                return position
        position += 1
    return len(text)


# Shell quote chars that open a data region. A `'` or `"` region makes the
# OTHER quote char (and backticks) literal until it closes — so we track the
# active region with a left-to-right scan rather than naive per-char counting
# (which mis-reads a backtick nested inside a single-quoted string).
_OPENING_QUOTES = ("'", '"')


def _open_quote_start(s: str) -> Optional[int]:
    """Index of the quote char that opens the region still OPEN at the end
    of *s*, or None when all quotes are balanced. Inside an active region
    the other quote char is literal."""
    active: Optional[str] = None
    start: Optional[int] = None
    for i, ch in enumerate(s):
        if active is None:
            if ch in _OPENING_QUOTES:
                active, start = ch, i
        elif ch == active:
            active, start = None, None
    return start
