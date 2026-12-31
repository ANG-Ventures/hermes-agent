"""Quote-aware reads of a shell text for the gateway lifecycle guard: the command substitutions it runs, the quote
it leaves open, and whether a refusal may quote it."""

import functools
import logging
import re
from typing import Callable, Optional

from agent.redact import redact_sensitive_text, redact_terminal_output
from approval.detection.shell_heredoc import _find_heredoc_close, _parse_heredoc_operator

logger = logging.getLogger(__name__)


_NOT_QUOTED = "a lifecycle command, not quoted because its text may hold a secret"


def quotes_only_secret_free(describe: Callable[..., Optional[str]]) -> Callable[..., Optional[str]]:
    """*describe* names what in a text is refused; ``quotable_hit`` decides whether its words may quote that text."""

    @functools.wraps(describe)
    def describe_quotable(text: str, *args: bool) -> Optional[str]:
        return quotable_hit(describe(text, *args), text)

    return describe_quotable


def quotable_hit(hit: Optional[str], source: str) -> Optional[str]:
    """*hit* names a refused call and quotes it from *source*, the WHOLE enclosing text. It is kept only when masking
    *source* changes nothing: what marks a secret (quotes, an ``@``, a ``host=`` on the line) can sit outside the call.

    The cost, accepted: a source that holds any secret anywhere, or only an assignment that looks like one
    (``API_TOKEN=$X``), gets the unquoted wording, even when the refused line itself is harmless. The verdict never
    depends on this."""
    return hit if hit is None or _masked(source) == source else _NOT_QUOTED


def _masked(text: str) -> Optional[str]:
    """*text* as terminal output would show it, with every assignment masked too, as when the file read is an ``.env``
    or a shell rc: the guard does not say which file *text* came from. None when masking it fails."""
    try:
        return redact_sensitive_text(redact_terminal_output(text), secret_file=True)
    except Exception:  # health: allow BLE001 -- wording only: raising here would drop a verdict already reached
        logger.warning("lifecycle guard could not mask the text it refused", exc_info=True)
        return None


def _local_substitution_bodies(text: str, quotes: bool = True) -> list[str]:
    """Bodies of the `$( … )` and backtick command substitutions the LOCAL shell runs in *text*:
    outside single quotes (a double-quoted one still executes), not escaped, not in a `#` comment.
    Top level only; the caller rescans each body, which reaches nested ones. Without *quotes* the text
    is a heredoc body, where a quote or a `#` is an ordinary character."""
    bodies: list[str] = []
    in_double = not quotes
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
            in_double = not (in_double and quotes)
        elif char == "#" and not in_double and (position == 0 or text[position - 1] in " \t\n;&|("):
            close = text.find("\n", position)
            position = len(text) if close < 0 else close
            continue
        elif char == "`":
            close = position + 1
            while close < len(text) and text[close] != "`":
                close += 2 if text[close] == "\\" else 1
            # Inside backticks a backslash quotes these three, so a nested pair is written \`...\`.
            bodies.append(re.sub(r"\\([\\`$])", r"\1", text[position + 1:close]))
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
    unbalanced body is scanned to the end rather than dropped). A quote or a `)` in a comment or a heredoc
    body, as in `"$(cat <<'EOF' … don't … EOF)"`, is text."""
    depth = 1
    in_double = False
    heredocs: list[tuple[str, bool]] = []
    arithmetic = text.startswith("(", start)  # `$((`, where `<<` is a shift
    position = start
    while position < len(text):
        char = text[position]
        if char == "\\":
            position += 2
            continue
        if text.startswith("$(", position):
            position = _substitution_end(text, position + 2) + 1
            continue
        if not in_double and not arithmetic:
            if char == "#" and text[position - 1] in " \t\n;&|(":
                newline = text.find("\n", position)
                position = len(text) if newline < 0 else newline
                continue
            opener = _parse_heredoc_operator(text, position) if char == "<" else None
            if opener is not None:
                position, delimiter, strip_tabs, _quoted = opener
                heredocs.append((delimiter, strip_tabs))
                continue
            if char == "\n" and heredocs:
                position += 1
                for delimiter, strip_tabs in heredocs:  # one that never closes is no heredoc we can skip
                    position = _find_heredoc_close(text, position, delimiter, strip_tabs) or position
                heredocs = []
                continue
            if text.startswith("<<<", position):
                position += 3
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
