"""Hold-back check for attachments still being streamed: ``MEDIA:<path>``, ``[[…]]`` flags and
markdown/HTML image tags (the display cleaner hides each one only once it is complete)."""

from __future__ import annotations

import asyncio
import re
from typing import Any, Optional

from gateway.platforms.base import (
    HTML_IMAGE_TAG_PATTERN, MD_IMAGE_TAG_PATTERN, MEDIA_EXTENSIONLESS_TAG_RE, MEDIA_TAG_CLEANUP_RE,
    BasePlatformAdapter, _has_media_directives, ask_host)
from gateway.platforms.media_tag_names import name_may_go_on

# A delivery directive still being typed on the open (last) line: "MEDIA:" the cleaner has not
# stripped yet whose remainder can still become a path (MEDIA_TAG_CLEANUP_RE's openers: a quote,
# ~/, /, a drive letter), or a prefix of "MEDIA" not glued to a preceding letter or digit. A
# complete tag has no left boundary, so a prefix after punctuation ("图片：MED") is held too.
# Prose such as "social media: Twitter" is not a path, so it never holds the line back.
_PENDING_MEDIA_RE = re.compile(
    r"""MEDIA:\s*(?:$|[`"'~/\\]|[A-Za-z](?::|$))"""
    r"""|(?<![A-Za-z0-9])[`"'*_]{0,3}M(?:E(?:D(?:I(?:A)?)?)?)?$""",
    re.IGNORECASE)
_PENDING_FLAG_RE = re.compile(r"\[\[?[A-Za-z_]*\]?$")
_STREAM_FLAGS = ("[[audio_as_voice]]", "[[as_document]]")
# The end of the text is still a prefix of an image tag ``extract_images`` could hide: ``!``,
# ``![alt`` (the alt may span lines), ``![alt](https://ho``, ``<img src="…``, a closing ``</img``.
# The extractor has no left boundary, so "chart:!" waits for the next delta too; only a "!" right
# after a word, closing bracket/quote or another "!"/"?"/"." streams on, because that is how prose
# ends a sentence ("world!"), and holding it would keep every exclamation off the live draft.
# Anything that leaves the tag's grammar (whitespace in the URL, ``<img alt``) ends the hold: that
# text is never extracted, so it stays visible either way.
_PENDING_IMAGE_RE = re.compile(
    r"""!\[[^\]]*(?:\](?:\([^)\s]*)?)?\Z|(?<![\w)\]"'”’!?.*_~`])!\Z"""
    r"""|<(?:i(?:m(?:g(?:\s+(?:s(?:r(?:c(?:=["']?[^\s"'<>]*["']?\s*/?)?)?)?)?)?)?)?)?\Z"""
    r"""|</(?:i(?:m(?:g)?)?)?\Z""")


class SettledMediaPaths:
    """What the filesystem said about the paths in a stream's ``MEDIA:`` tags.

    The display hides a tag only when its file will be delivered (hiding any other would drop reply
    text), and asking that can hold a thread for seconds. The run loop awaits :meth:`settle` on
    everything a tick can show; the display helpers then only look answers up. A path nobody asked
    about reads as undeliverable, so its tag stays visible. Only a "yes" is kept between looks, so a
    streaming tag stays hidden; a "no" is asked again, because the file may since have been written.
    """

    def __init__(self) -> None:
        self._answers: dict[tuple[str, str], Any] = {}
        self._settled: frozenset[str] = frozenset()

    def answer(self, question: str, path: str) -> Any:
        return self._answers.get((question, path))

    async def settle(self, *texts: Optional[str], refresh: bool = False) -> bool:
        """Ask, on a worker thread, all that displaying ``texts`` needs. ``refresh`` asks again
        about a "yes" too: the file may be gone. True when it awaited, so the caller re-checks its turn."""
        wanted = frozenset(t for t in texts if t and _has_media_directives(t))
        if not wanted or (wanted <= self._settled and not refresh):
            return False
        answers = {} if refresh else {asked: yes for asked, yes in self._answers.items() if yes}

        def look() -> None:
            def ask(question: str, path: str) -> Any:
                if (question, path) not in answers:
                    answers[question, path] = ask_host(question, path)
                return answers[question, path]
            for text in wanted:  # the display's own scan, so exactly what it looks up gets asked
                BasePlatformAdapter.strip_media_directives_for_display(text, ask=ask)

        await asyncio.to_thread(look)
        self._answers = {**self._answers, **answers}
        self._settled = wanted if all(answers.values()) else frozenset()
        return True


def strip_image_tags_for_display(text: str) -> str:
    """Hide the image tags ``extract_images`` delivers as attachments post-stream.

    Each tag goes with up to two line breaks after it, and nothing else is trimmed
    or collapsed: an interim frame must stay a prefix of the next one, so text in front of the tag
    (already shown) is never rewritten.
    """
    if "![" not in text and "<img" not in text:
        return text
    images, _ = BasePlatformAdapter.extract_images(text)
    if not images:
        return text
    urls = {url for url, _ in images}
    for pattern, url_group in ((MD_IMAGE_TAG_PATTERN, 2), (HTML_IMAGE_TAG_PATTERN, 1)):
        text = re.sub(f"(?:{pattern})(?:\\r?\\n){{0,2}}",
                      lambda m, g=url_group: "" if m.group(g) in urls else m.group(0), text)
    return text


def has_pending_media_directive(cleaned: str, raw: str) -> bool:
    """True while the end of streamed text may still become a hidden attachment. *cleaned* is what the
    display shows of *raw*; only *raw* still has the tag whose file name the last words may belong to.

    Complete deliverable tags are already gone from *cleaned*, so a ``MEDIA:`` or image tag left
    there is unfinished or undeliverable; the final (non-interim) flush still shows the latter.
    Showing the unfinished part and hiding it later would break prefix-stable draft frames.
    Directives live on one line; an image tag's alt text may span several.
    """
    line = cleaned.rsplit("\n", 1)[-1]
    if _PENDING_MEDIA_RE.search(line) or _PENDING_IMAGE_RE.search(cleaned):
        return True
    raw_line = raw.rsplit("\n", 1)[-1]
    if "MEDIA:" in raw_line and any(name_may_go_on(raw_line, tag) for pattern in (
            MEDIA_TAG_CLEANUP_RE, MEDIA_EXTENSIONLESS_TAG_RE) for tag in pattern.finditer(raw_line)):
        return True
    flag = _PENDING_FLAG_RE.search(line)
    return bool(flag) and any(f.startswith(flag.group(0)) for f in _STREAM_FLAGS)
