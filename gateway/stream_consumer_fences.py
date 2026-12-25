"""Code-fence helpers shared by the stream consumer and the gateway final send."""

from __future__ import annotations

import re


def escape_code_fences_for_display(text: str) -> str:
    """Replace each ``` with \\`\\`\\` so text can be wrapped in an outer ``` block.

    Reasoning content that quotes code would otherwise break the outer fence.
    """
    return text.replace("```", "\\`\\`\\`") if isinstance(text, str) else text


def open_code_fence_span(text: str, upto: int) -> tuple[int, int] | None:
    """(start, end) of the opening ``` line of a code block ``text[:upto]`` leaves open. The line
    is read from the whole ``text``: a cut inside the language tag still yields the full tag."""
    head = text[:upto]
    if head.count("```") % 2 == 0:
        return None
    start = head.rfind("```")
    end = text.find("\n", start)
    return start, len(text) if end < 0 else end


# A code block's opening line and at most an unfinished first line of code.
_ONLY_AN_OPENER_RE = re.compile(r"\s*(?:`{1,2}|```[^`\n]*(?:\n[^`\n]*)?)")


def only_opens_code(text: str) -> bool:
    """No line of ``text`` is complete yet, so after a refused edit all of it would be sent again."""
    return _ONLY_AN_OPENER_RE.fullmatch(text) is not None


def resumable_cut(text: str, at: int) -> int:
    """The last place up to ``at`` where shown text can stop and a second message can go on without repeating
    any of it: the start of the word or inline code, or in a code block of the line (of the block, on its first)."""
    span, line = open_code_fence_span(text, at), text.rfind("\n", 0, at) + 1
    if span is None:
        if text.count("`", line, at) % 2:
            at = text.rfind("`", line, at)
        return max(text.rfind(c, 0, at) for c in " \t\r\n") + 1
    return line if line > span[1] + 1 else span[0]


def without_display_close(shown: str, text: str) -> str:
    """``shown`` without the marker ``ensure_closed_code_fences`` added to it, when that is a prefix of ``text``."""
    if not text.startswith(shown):
        for marker in ("\n```", "`"):
            raw = shown.removesuffix(marker)
            if raw and text.startswith(raw) and ensure_closed_code_fences(raw) == shown:
                return raw
    return shown


def ensure_closed_code_fences(text: str) -> str:
    """Append a closing ``` and/or ` if the text has orphaned code markers.

    Output truncated mid-code-block (finish_reason="length") would otherwise render
    everything after the orphan as one code block / inline span; a spurious close is
    far less harmful.  Odd ``` count → fence on its own line; then, with complete
    ```…``` regions stripped, odd ` count → a backtick.
    """
    if not isinstance(text, str) or not text:
        return text

    if text.count("```") % 2 == 1:
        text = text.rstrip("\n") + "\n```"

    # Strip complete fenced regions (and any trailing unclosed ``` that leaks
    # through) so their internal backticks don't pollute the standalone count.
    without_fences = re.sub(r"```.*?```", "", text, flags=re.DOTALL)
    without_fences = re.sub(r"```[^`]*$", "", without_fences)

    if without_fences.count("`") % 2 == 1:
        text = text + "`"

    return text
