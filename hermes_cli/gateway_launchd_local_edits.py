"""Keep a copy of a gateway plist that someone edited by hand before Hermes regenerates it.

The generated plist is the whole file, so a rewrite drops any key it does not know (an extra environment variable,
``KeepAlive`` set to true). The digest of the text Hermes last wrote tells an edited file from one that is only
out of date.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from contextlib import suppress
from pathlib import Path

from hermes_cli.gateway_service_file import publish_service_definition


def _record() -> Path:
    from hermes_cli.gateway import get_hermes_home
    return get_hermes_home() / ".gateway-launchd-written.json"


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _last_written(plist: Path) -> str | None:
    try:
        return json.loads(_record().read_text(encoding="utf-8-sig"))[plist.name]
    except (OSError, ValueError, KeyError, TypeError):
        return None


def remember(plist: Path, text: str) -> None:
    """*text* is what Hermes wrote to *plist*. Without the record the next rewrite only keeps a copy it did not need."""
    with suppress(OSError):
        _record().write_text(json.dumps({plist.name: _digest(text.encode("utf-8"))}), encoding="utf-8")


def _keep_copy(plist: Path, data: bytes) -> Path:
    from hermes_cli.gateway import get_hermes_home
    folder = get_hermes_home() / "service-file-copies"
    folder.mkdir(mode=0o700, exist_ok=True)
    # mkstemp: a new file each time, mode 0600 (it can hold secrets).
    handle, copy = tempfile.mkstemp(prefix=f"{plist.stem}.{time.strftime('%Y%m%d-%H%M%S')}.", suffix=".plist", dir=folder)
    with os.fdopen(handle, "wb") as out:
        out.write(data)
    return Path(copy)


def rewrite(plist: Path, text: str, prepare_launcher) -> None:
    """``publish_service_definition`` over an installed *plist*. A copy that cannot be kept fails the write."""
    installed, last = plist.read_bytes(), _last_written(plist)
    copies: list[Path] = []

    def prepare() -> None:
        prepare_launcher()
        if last != _digest(installed):
            copies.append(_keep_copy(plist, installed))
    try:
        publish_service_definition(plist, text, prepare)
    except OSError:
        for copy in copies:  # the file is as it was
            with suppress(OSError):
                copy.unlink()
        raise
    remember(plist, text)
    for copy in copies:
        print(f"  ⚠ the service file had local changes; a copy is at {copy}" if last else
              f"  ℹ Hermes has no record of how it last wrote the service file; a copy of the old one is at {copy}")
