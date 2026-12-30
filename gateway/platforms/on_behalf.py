"""A send this computer makes for another one, whose text it does not trust (t_087e291a).

``hermes cron deliver-run --from HOST`` wraps its delivery in ``sending_for``. While it holds, a text goes out through
``gateway/outbound/send.py::_send_on_behalf``:

* it notifies nobody, whatever it says (Discord ``allowed_mentions``; on Telegram, which has no such switch, one ``pre``
  entity over the message, inside which nothing is a mention or a link);
* ``-# from HOST`` is the last line of every message, and no other line can pass for it. ``-# `` starts Discord's small
  text: a small line of the text starts with a dot, and one that says "from" is not small, however its letters look
  (hermes-home ``scripts/lib/host_mark.py`` has the same rule);
* one delivery posts at most ``MAX_POSTS`` messages, whatever the splitter makes of the text and however many chats it
  has: each chat has its share, and a text longer than that is one file. A chat after the last message is an error.

``posted`` counts the messages that went out.
"""

from __future__ import annotations

import contextlib
import re
import unicodedata
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Iterator, Optional

MAX_POSTS = 10  # pool-notify-receive.py (hermes-home) books this many when it gets no answer
_BREAKS = re.compile("\r\n|[\r\x0b\x0c\x1c-\x1e\x85\u2028\u2029]")
_SMALL = re.compile("-[\\\\\u00ad\u200b-\u200f\u2060-\u2064\ufeff]*#(?=\\W|$)")


def _line(line: str) -> str:
    found = _SMALL.search(line)
    if not found:
        return line
    letters = re.sub(r"[\W_]", "", unicodedata.normalize("NFKC", line[found.end():])).casefold()
    if "from" in letters:
        return _SMALL.sub("-", line)
    return line if line.startswith(" ·", found.end()) else _SMALL.sub("-# ·", line)


def clean(text: str) -> str:
    """``text`` with no line that reads as a mark."""
    return "\n".join(map(_line, _BREAKS.sub("\n", text).split("\n")))


@dataclass
class OnBehalf:
    host: str
    posted: int = 0
    chats: int = 1  # of this delivery

    @property
    def full(self) -> bool:
        return self.posted >= MAX_POSTS

    @property
    def mark(self) -> str:
        return f"-# from {self.host}"

    def messages(self, text: str, max_length: int, *, utf16: bool) -> Optional[list[str]]:
        """``text`` as messages that end in the mark. None: too many for this delivery, or one too long (the splitter
        repeats the first line of a code fence in every part), so it goes out as a file."""
        from gateway.platforms.base import BasePlatformAdapter, utf16_len
        measure = utf16_len if utf16 else len
        parts = BasePlatformAdapter.truncate_message(clean(text), max_length - measure(self.mark) - 1, len_fn=measure)
        signed = [f"{part}\n{self.mark}" for part in parts]
        share = max(1, MAX_POSTS // self.chats)
        fits = len(signed) <= min(share, MAX_POSTS - self.posted) and all(measure(m) <= max_length for m in signed)
        return signed if fits else None

    def filed(self, text: str) -> str:
        """``text`` for the agent inbox or log: the mark comes second, where no length cap cuts it off."""
        head, _, rest = clean(text.strip()).partition("\n")
        return "\n".join([head, self.mark, *([rest] if rest else [])])


_current: ContextVar[Optional[OnBehalf]] = ContextVar("outbound_on_behalf", default=None)


def current() -> Optional[OnBehalf]:
    return _current.get()


@contextlib.contextmanager
def sending_for(host: str) -> Iterator[OnBehalf]:
    behalf = OnBehalf(host)
    token = _current.set(behalf)
    try:
        yield behalf
    finally:
        _current.reset(token)
