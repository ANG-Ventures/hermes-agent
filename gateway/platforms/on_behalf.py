"""A send this computer makes for another one, whose text it does not trust (t_087e291a).

``hermes cron deliver-run --from HOST`` wraps its delivery in ``sending_for``. While it holds, the standalone Discord and
Telegram senders let the text notify nobody, whatever it says (Discord ``allowed_mentions``; on Telegram, which has no such
switch, one ``pre`` entity over the message, inside which nothing is a mention or a link), and put ``-# from HOST`` last on
every message. ``posted`` counts the messages that went out.
"""

from __future__ import annotations

import contextlib
import re
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Iterator, Optional

# Subtext that reads as this computer's own mark; without its "#" it is plain text.
_FORGED = re.compile(r"^([^\w\n]{0,20}-)#([^\w\n]{0,20}from\b)", re.M | re.I)


@dataclass
class OnBehalf:
    host: str
    posted: int = 0

    @property
    def mark(self) -> str:
        return f"-# from {self.host}"

    def signed(self, message: str) -> str:
        """``message`` with the mark as its last line, and no other such line. At most ``len(mark) + 1`` longer."""
        return _FORGED.sub(r"\1\2", message) + "\n" + self.mark

    def filed(self, text: str) -> str:
        """``text`` for the agent inbox or log: the mark comes second, where no length cap cuts it off."""
        head, _, rest = _FORGED.sub(r"\1\2", text.strip()).partition("\n")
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
