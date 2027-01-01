"""Whether an ``lcm.db`` is this home's own (fork-only; t_a031365f). Every path that deletes a chat's rows asks here.

Several homes can use one file, two of them can have a chat of the same id, and a row does not say whose it is. Which
homes use a file cannot be known: one is renamed, copied, or not started for a year. So only the file at the place the
engine uses without ``LCM_DATABASE_PATH`` counts as this home's own, and nothing is deleted from any other.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)

STORE_NAME, ARCHIVE_NAME = "lcm.db", "lcm-archive.db"


def is_own_store(store_path: str | Path, hermes_home: str | Path) -> bool:
    """Whether *store_path*, with every link followed, is the ``lcm.db`` directly in *hermes_home*, and the
    ``lcm-archive.db`` beside it, if any, is no link to elsewhere. Whatever cannot be found out means no, a missing file
    too. The log says so: a caller that gets no deletes nothing, from neither file."""
    own = False
    try:
        env = Path(hermes_home) / ".env"  # it may set LCM_DATABASE_PATH; not opened, because it can be a pipe
        if hermes_home and (not os.path.lexists(env) or (not env.is_dir() and os.access(env, os.R_OK))):
            home = Path(hermes_home).resolve(strict=True)
            archive = home / ARCHIVE_NAME
            own = (Path(store_path).resolve(strict=True) == home / STORE_NAME
                   and (not os.path.lexists(archive) or archive.resolve(strict=True) == archive))
    except Exception:  # health: allow BLE001 -- the safe answer: nothing is deleted
        own = False
    if not own:
        logger.info("LCM deletes nothing from %s: it may not be the own store of %s alone. See \"When lcm.db is shared\" "
                    "in the sessions guide", store_path, hermes_home or "this home")
    return own
