"""The one check `hermes backup`, a quick snapshot, `hermes import`, a snapshot restore, the automatic backup and
the update's ``state.db`` guard make before they touch anything: none of them handles session files, so each
refuses on a profile whose config says ``persistence.provider: sqlite-sessions``. The config decides and nothing
else: ``config.yaml`` is read (``persistence_assembly.persistence_provider_now``) and no other file, and the
process's config is not loaded for it, so a profile on the default provider runs these as before.
`hermes sessions leave` is the one way back to the default provider.
"""
from __future__ import annotations

import functools
import logging
import sys
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

logger = logging.getLogger("hermes_cli.backup")


def profile_homes(root: Path) -> list[Path]:
    """``root`` and every profile directory under it: the homes a full backup reads and an import writes. A
    ``profiles/`` that cannot be listed names none."""
    try:
        return [root, *sorted(path for path in (root / "profiles").iterdir() if path.is_dir())]
    except OSError:
        return [root]


def session_files_refusal(homes: Iterable[Path]) -> Optional[str]:
    """The message to refuse with, naming the first home whose profile is on ``sqlite-sessions``; None when none is."""
    from persistence_assembly import persistence_provider_now

    for home in homes:
        if persistence_provider_now(home) == "sqlite-sessions":
            return (f"Refused, nothing was changed: the profile at {home} has `persistence.provider: sqlite-sessions`, "
                    "and this command does not handle session files. In that profile run `hermes sessions fold "
                    "--all`, `hermes sessions purge`, then `hermes sessions leave` (it sets the provider back to "
                    "sqlite once no session is left in a file), then run this again.")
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
    """A snapshot or an automatic backup: say it, and answer that none was made. An update goes on without one."""
    message += (" No snapshot or backup of this profile was made: an update that goes on has none to fall back on, "
                "and its state.db guard refuses on this profile the same way.")
    print(f"  ⚠ {message}")
    logger.warning("%s", message)


def refuse_false(message: str) -> bool:
    """A snapshot restore: answer that nothing was restored."""
    logger.error("%s", message)
    return False
