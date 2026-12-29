"""What file name the text of a ``MEDIA:`` tag spells: as written first, then without the sentence's punctuation."""

import re
from collections.abc import Callable, Iterator
from typing import Any

# Full-width punctuation ends a path (``早报.pdf（782.6 KB）``).
MEDIA_CJK_TERMINATORS = "（）〈〉《》：，。；！？、\u201c\u201d\u2018\u2019【】"

_QUOTES = "`\"'"
_NOT_BRACKETS = _QUOTES + ",.;:"
_CLOSERS = _NOT_BRACKETS + ")}]"
_AROUND_TAG = _QUOTES + "*_"
# What may still belong to a name after its match: the rest of the word, then up to 8 more words of the line.
# An apostrophe between letters (``team's``) is part of the word, not a closing quote.
_WORD = rf"""(?:(?!MEDIA:)[^\s`"'{MEDIA_CJK_TERMINATORS}]|(?<=\w)['\u2019](?=\w))"""
_NAME_GOES_ON_RE = re.compile(rf"({_WORD}*)(?:[^\S\n]+{_WORD}+){{0,8}}", re.IGNORECASE)


def written_media_path(raw: str) -> str:
    """``raw`` without the quotes around it; its closing punctuation stays."""
    path = str(raw or "").strip()
    if len(path) >= 2 and path[0] == path[-1] and path[0] in _QUOTES:
        path = path[1:-1].strip()
    return path.lstrip(_QUOTES)


def normalize_media_tag_path(raw: str) -> str:
    """``raw`` without its quotes and all closing punctuation: the reading for a path no file on disk settles."""
    return written_media_path(raw).rstrip(_CLOSERS)


def media_path_readings(raw: str) -> Iterator[str]:
    """The names ``raw`` can mean, best first: as written, then with one closing mark fewer each time. The first
    that is a file is the one meant, so ``plan [final]`` is never read as its neighbour ``plan [final``."""
    path = written_media_path(raw)
    while path:
        yield path
        if path[-1] not in _CLOSERS:
            return
        path = path[:-1]


def tagged_name(text: str, match: re.Match[str], ask: Callable[[str, str], Any]) -> tuple[str, int]:
    """``(path, end offset)`` of the file a tag match names. An unquoted match stops where closing punctuation or,
    after a known extension, a space follows. So a name that goes on is looked for first, longest first: up to the
    end of the word, any closing mark in it, or a closing bracket later in the line (``report.pdf [final].``).
    Without such a file it is what the pattern matched. Quotes or emphasis around the tag go with it."""
    raw, (start, end) = match.group("path"), match.span("path")
    tag = match.group()
    closing = tag[:len(tag) - len(tag.lstrip(_AROUND_TAG))][::-1]

    def past_marks(stop: int) -> int:
        return stop + len(closing) if text.startswith(closing, stop) else stop

    if raw[0] not in _QUOTES and (rest := _NAME_GOES_ON_RE.match(text, end)):
        word_end = rest.end(1)
        for stop in range(rest.end(), end, -1):
            name = text[start:stop]
            closed = name[-1] in _CLOSERS and (stop < word_end or name.rstrip(_NOT_BRACKETS)[-1] in ")]}")
            if (closed or stop == word_end) and ask("exists", name):
                return name, past_marks(stop)
    plain = normalize_media_tag_path(raw)
    name = next((name for name in media_path_readings(raw) if name != plain and ask("exists", name)), plain)
    return name, past_marks(end)


def name_may_go_on(text: str, match: re.Match[str]) -> bool:
    """True when text follows a tag match and all of it, to the end of ``text``, can still become part of the name
    ``tagged_name`` looks for. A live draft waits: shown now, that text would be taken back with the full name."""
    end = match.end("path")
    if match.group("path")[0] in _QUOTES or not text[end:].strip():
        return False
    rest = _NAME_GOES_ON_RE.match(text, end)
    return rest is not None and text[rest.end():].strip() in ("", "'", "\u2019")
