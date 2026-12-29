"""What file name the text of a ``MEDIA:`` tag spells: as written first, then without the sentence's punctuation."""

import re
from collections.abc import Callable, Iterator
from typing import Any

# Full-width punctuation ends a path (``早报.pdf（782.6 KB）``).
MEDIA_CJK_TERMINATORS = "（）〈〉《》：，。；！？、\u201c\u201d\u2018\u2019【】"

_QUOTES = "`\"'"
_CLOSERS = _QUOTES + ",.;:)}]"
_AROUND_TAG = _QUOTES + "*_"
# What may still belong to a name after its match: the rest of the word, then up to 8 more words of the line.
_WORD = rf"""(?:(?!MEDIA:)[^\s`"'{MEDIA_CJK_TERMINATORS}])"""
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
    end of the word, any closing mark in it, or a closing bracket later in the line (``report.pdf [final]``).
    Without such a file it is what the pattern matched. Quotes or emphasis around the tag go with it."""
    raw, (start, end) = match.group("path"), match.span("path")
    tag = match.group()
    closing = tag[:len(tag) - len(tag.lstrip(_AROUND_TAG))][::-1]

    def past_marks(stop: int) -> int:
        return stop + len(closing) if text.startswith(closing, stop) else stop

    if raw[0] not in _QUOTES and (rest := _NAME_GOES_ON_RE.match(text, end)):
        word_end = rest.end(1)
        for stop in range(rest.end(), end, -1):
            ends_here = stop == word_end or text[stop - 1] in (_CLOSERS if stop < word_end else ")]}")
            if ends_here and ask("exists", text[start:stop]):
                return text[start:stop], past_marks(stop)
    plain = normalize_media_tag_path(raw)
    name = next((name for name in media_path_readings(raw) if name != plain and ask("exists", name)), plain)
    return name, past_marks(end)
