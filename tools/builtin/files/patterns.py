"""What a content pattern asks of the engine: look-around needs ripgrep's PCRE2, a newline its multiline mode."""

import re
from typing import Optional

from tools.builtin.files.models import SearchResult

_REGEX_NEWLINE_ESCAPE_RE = re.compile(r"(?<!\\)(?:\\\\)*\\n")


# fork (#615, da284c032a): rg's default engine is Rust `regex` (finite automata,
# no look-around/backrefs); a valid PCRE like ``(?<!def )foo`` hard-errors instead
# of searching. rg ships ``--pcre2``, so detect the syntax up front, and retry once
# on rg's PCRE2-only error text for constructs the detector does not know yet.
_LOOKAROUND_RE = re.compile(r"\(\?<[=!]|\(\?<\w+>|\\K|\(\?[=!]")

_PCRE2_ONLY_ERROR_MARKERS = (
    "look-around, including look-ahead and look-behind, is not supported",
    "unrecognized flag",
    "backreferences are not supported",
)


def _pattern_needs_pcre2(pattern: str) -> bool:
    """Return True when a regex uses syntax only rg's PCRE2 engine supports."""
    return bool(_LOOKAROUND_RE.search(pattern))


def _is_pcre2_only_syntax_error(text: Optional[str]) -> bool:
    """Return True for rg's error when a pattern needs the PCRE2 engine."""
    if not text:
        return False
    lowered = text.lower()
    if "regex parse error" not in lowered and "error:" not in lowered:
        return False
    return any(marker in lowered for marker in _PCRE2_ONLY_ERROR_MARKERS)


def _pattern_has_regex_newline(pattern: str) -> bool:
    """True when a content regex wants to match a newline: a literal newline or a
    ``\\n`` escape with an ODD number of backslashes (``\\\\n`` is a literal
    backslash+n and must not count)."""
    return "\n" in pattern or bool(_REGEX_NEWLINE_ESCAPE_RE.search(pattern))


def _is_line_oriented_newline_error(error: Optional[str]) -> bool:
    """Return True for rg's hard error when multiline mode is required."""
    return bool(error) and "literal \"\\n\" is not allowed" in error and "--multiline" in error


def _maybe_warn_line_oriented_newline_pattern(result: SearchResult, pattern: str) -> SearchResult:
    """Attach a newline-regex warning only when search found no usable results."""
    if result.total_count != 0 or not _pattern_has_regex_newline(pattern):
        return result
    if result.error and not _is_line_oriented_newline_error(result.error):
        return result
    result.error = None
    result.skipped_count = 0
    result.warning = (
        "0 results found. Note: search_files content search is line-oriented "
        "and does not run ripgrep with -U/--multiline, so `\\n` in the regex "
        "does not match line breaks. Use context=N to inspect neighboring "
        "lines, or escape as `\\\\n` when searching for a literal backslash+n.")
    return result
