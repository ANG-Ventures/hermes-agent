"""One code snapshot per delegation unit (t_1f47915f).

A unit is a fresh process that imports most of its code lazily. When the runtime checkout fast-forwarded while
one was starting, it held old modules and lazily read new ones, and every child died on the same ImportError.

``pin_code`` (before any child exists) imports every first-party module, so none is read from disk later, then
checks that no loaded file was written after this process started. A move after it returns cannot reach the unit;
a move before it is one refusal that names both commits.

File times decide, not the commit: git rewrites the files first and moves HEAD last, so a unit can load a
half-updated tree while HEAD still names the old commit. The reflog only names the move.
"""
from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Optional

from hermes_cli._startup_fast import project_root_str

logger = logging.getLogger(__name__)

_ROOT = Path(project_root_str())
HEAD_WAIT_SECONDS = 5.0  # how long a refusal waits for git to move HEAD after the files
_MOVE_SLACK_SECONDS = 60  # git may date the reflog entry when it started, before this process did


def _written_since(since: float) -> Optional[str]:
    """A first-party module whose file was written after ``since``, or a loaded one whose file is gone, if any."""
    from gateway.boot_preload import iter_preload_names

    prefix = str(_ROOT) + os.sep
    for name, module in list(sys.modules.items()):  # by path: bundled plugins also load under private names
        path = getattr(module, "__file__", None)
        if not isinstance(path, str) or not path.startswith(prefix):
            continue
        try:
            if os.stat(path).st_mtime > since:
                return name
        except OSError:
            return name
    for name in iter_preload_names(_ROOT):  # a module whose import failed is not in sys.modules
        if name in sys.modules:
            continue
        base = _ROOT.joinpath(*name.split("."))
        for path in (base.with_suffix(".py"), base / "__init__.py"):
            try:
                if path.stat().st_mtime > since:
                    return name
            except OSError:
                continue
    return None


def _name_move(since: float) -> str:
    """``from <commit> to <commit>`` for the checkout's latest move."""
    deadline = time.monotonic() + HEAD_WAIT_SECONDS
    while True:
        try:
            out = subprocess.run(["git", "-C", str(_ROOT), "reflog", "-2", "--date=unix", "--format=%H %gd"],
                                 stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                 encoding="utf-8", errors="replace", timeout=10).stdout
        except (OSError, subprocess.SubprocessError):
            out = ""
        rows = [line.split() for line in out.splitlines()]  # newest first: <sha> HEAD@{<epoch>}
        if len(rows) == 2 and int(rows[0][1][6:-1]) >= since - _MOVE_SLACK_SECONDS:
            return f"from {rows[1][0][:11]} to {rows[0][0][:11]}"
        if time.monotonic() >= deadline:
            return f"from {rows[0][0][:11] if rows else 'an unknown commit'} to a commit git has not recorded yet"
        time.sleep(0.2)


def _load_all() -> None:
    import gateway.run  # noqa: F401 -- a unit loads it anyway, and ``cli`` rewrites TERMINAL_CWD unless it is loaded

    from gateway.boot_preload import preload_first_party_modules

    env = dict(os.environ)
    preload_first_party_modules()
    for name in os.environ.keys() - env.keys():  # ``cli`` exports its config at import; a unit never imported it
        del os.environ[name]
    os.environ.update(env)


def pin_code() -> Optional[str]:
    """Load all first-party code. None: the unit holds one snapshot. Else the one line to fail the unit with."""
    import psutil

    since = psutil.Process().create_time()
    from hermes_cli.plugins import _join_background_discovery

    _join_background_discovery()  # two threads inside one import cycle can deadlock
    # Off the main thread, as the gateway does: tui_gateway.entry replaces signal handlers when imported there.
    died: list[BaseException] = []

    def load() -> None:
        try:
            _load_all()
        except BaseException as exc:  # noqa: BLE001 -- handed to the caller's thread, which refuses the unit
            died.append(exc)

    loader = threading.Thread(target=load, name="delegation-code-pin")
    loader.start()
    loader.join()
    changed = _written_since(since)
    if changed is not None:
        line = (f"Delegation unit stopped before any subagent started: the Hermes checkout moved {_name_move(since)} "
                f"while the unit was loading its code ({changed} was rewritten). Nothing ran; dispatch it again.")
    elif died:
        error = " ".join(f"{type(died[0]).__name__}: {died[0]}".split())
        line = f"Delegation unit stopped before any subagent started: its code did not load ({error}). Nothing ran."
    else:
        return None
    logger.error("PHASE=delegation_code_pin %s", line)
    return line
