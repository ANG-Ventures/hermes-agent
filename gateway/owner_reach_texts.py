"""The owner's own iMessages and SMS, for ``owner_reach``. No gateway platform carries them.

They are read from the text store ``<root>/var/text-portal/text.db``. A job of the host copies the Mac's Messages and
the host's other phone lines into it every minute. His addresses are ``owner_ids.imessage``: phone numbers with
country code, and the e-mail address of his Apple account.
"""

from __future__ import annotations

import re
import sqlite3
from contextlib import closing
from pathlib import Path

from hermes_cli.sqlite_safe_read import connect_tracked

PLATFORM = "imessage"
STALE_S = 300  # the store is filled once a minute

# A Mac signed in to his Apple account stores two kinds of row that look like the opposite of what they are:
# - what an agent sends to him from it comes back at once as an incoming copy (the twin has the same words);
# - what he sends from his phone to his own other address can be there only as a sent row. An agent never sends from
#   the phone number, so that sender is him.
_HIS = """
SELECT m.source FROM messages m WHERE m.sent_at >= :since AND (
    (m.direction = 'in' AND m.peer IN ({ids}) AND NOT EXISTS (
        SELECT 1 FROM messages o WHERE o.source = m.source AND o.direction = 'out' AND o.conversation = m.conversation
        AND o.body = m.body AND o.sent_at BETWEEN m.sent_at - 10 AND m.sent_at + 10))
    OR (m.direction = 'out' AND m.own_address LIKE '+%' AND m.own_address IN ({ids})
        AND m.conversation IN ({ids}) AND m.conversation <> m.own_address))
UNION ALL
SELECT source FROM reactions WHERE sent_at >= :since AND direction = 'in' AND sender IN ({ids})
LIMIT 1
"""


def _address(value: str) -> str:
    """As the store has it. YAML reads an unquoted +1713... as a number, without the plus."""
    return value.strip().lower() if "@" in value else "+" + re.sub(r"\D", "", value)


def survey(root: Path, ids: frozenset[str], since: float, now: float) -> tuple[float | str | None, list[str]]:
    """Up to when his texts were read, a reason to drop a question asked at ``since``, or None: this host has no
    text store. With it, the lines that are not read any more. Raises ``sqlite3.Error`` when the store cannot be read."""
    folder = root / "var" / "text-portal"
    if not ids:
        return f"unknown: no owner id for {PLATFORM}" if (folder / "text.db").exists() else None, []
    his = {f"id{n}": _address(value) for n, value in enumerate(sorted(ids))}
    with closing(connect_tracked((folder / "text.db").as_uri() + "?mode=ro", tracking_path=folder / "text.db",
                                 uri=True, timeout=5)) as db:
        # Before the messages: a copy that ends in between then only makes this answer older than it is.
        lines = dict(db.execute("SELECT source, last_ok_at FROM source_health WHERE last_ok_at IS NOT NULL"))
        stale = sorted(source for source, read in lines.items() if abs(now - read) > STALE_S)
        # Only the Mac's own Messages must be fresh. He can answer our text on another line, but one that stopped for
        # hours must not silence every question: at worst he gets a text or call too many.
        if "iphone" not in lines or "iphone" in stale:
            return "unknown: the text store is not up to date", stale
        read_until = min(read for source, read in lines.items() if source not in stale)
        row = db.execute(_HIS.format(ids=", ".join(f":{name}" for name in his)), {"since": since, **his}).fetchone()
    return f"owner event: {PLATFORM} text ({row[0]})" if row else float(read_until), stale
