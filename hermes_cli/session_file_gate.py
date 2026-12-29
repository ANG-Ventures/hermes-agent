"""The one check `hermes backup`, a quick snapshot, `hermes import`, a snapshot restore and the update's
``state.db`` guard make before they touch anything: none of them handles session files (``sqlite-sessions``), so on
a home where ``state.db`` is not the whole home each refuses with one message. A home that never had a session file
passes on the names under ``sessions/`` alone: its ``state.db`` is not opened.
"""
from __future__ import annotations

import functools
import logging
import sys
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

logger = logging.getLogger("hermes_cli.backup")


def profile_homes(root: Path) -> list[Path]:
    """``root`` and every profile directory under it: the homes a full backup reads and an import writes."""
    profiles = root / "profiles"
    return [root, *(sorted(path for path in profiles.iterdir() if path.is_dir()) if profiles.is_dir() else ())]


def session_files_refusal(homes: Iterable[Path]) -> Optional[str]:
    """The message to refuse with, naming the first home where ``state.db`` is not the whole home
    (``persistence_assembly.session_files_in_the_way``); None when it is in each."""
    from persistence_assembly import session_files_in_the_way

    for home in homes:
        if home.is_dir() and (why := session_files_in_the_way(home)):
            return (f"Refused, nothing was changed: {home} has session files, and this command does not handle them "
                    f"({why[0]}" + (f"; and {len(why) - 1} more" if len(why) > 1 else "") + "). Run `hermes sessions "
                    "fold --all` for that home, then try again.")
    return None


def refusing_session_files(homes: Callable[..., Iterable[Path]], refuse: Callable[[str], Any]):
    """Decorator for a command that does not handle session files: ``homes`` is given the call's arguments and
    answers the homes it is for; on a refusal the command is not entered and ``refuse(message)`` answers for it."""
    def gate(command):
        @functools.wraps(command)
        def gated(*args, **kwargs):
            if (message := session_files_refusal(homes(*args, **kwargs))) is not None:
                return refuse(message)
            return command(*args, **kwargs)
        return gated
    return gate


def refuse_exit(message: str) -> None:
    """A command run from the shell (`hermes backup`, `hermes import`): say it and exit 1."""
    print(f"Error: {message}")
    sys.exit(1)


def refuse_none(message: str) -> None:
    """A snapshot or an automatic backup: say it, and answer that none was made."""
    print(f"  ⚠ {message}")
    logger.warning("%s", message)


def refuse_false(message: str) -> bool:
    """A snapshot restore: answer that nothing was restored."""
    logger.error("%s", message)
    return False
