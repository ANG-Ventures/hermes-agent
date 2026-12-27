"""One code snapshot per delegation unit (t_1f47915f).

A unit is a fresh process that imports most of its code lazily. When the runtime checkout fast-forwarded while
one was starting, it held old modules and lazily read new ones, and every child died on the same ImportError.

``pin_code`` (before any child exists) imports every first-party module, so none is read from disk later, then
checks that no loaded file was written after this process started. A move after it returns cannot reach the unit.
A move before it starts the unit again in place on the new code (``os.execve``: same pid, card and attempt; nothing
has run yet), at most ``MOVE_RETRIES`` times (t_aaa3b910); then it is one refusal that names both commits.

File times decide, not the commit: git rewrites the files first and moves HEAD last, so a unit can load a
half-updated tree while HEAD still names the old commit. The reflog only names the move.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, Mapping, Optional

import psutil

from hermes_cli._startup_fast import project_root_str

logger = logging.getLogger(__name__)

_ROOT = Path(project_root_str())
HEAD_WAIT_SECONDS = 5.0  # how long a refusal waits for git to move HEAD after the files
_MOVE_SLACK_SECONDS = 60  # git may date the reflog entry when it started, before this process did
# How often a unit whose code moved starts again. On Windows exec starts another process and ends this one: the card
# would lose its worker.
MOVE_RETRIES = 0 if os.name == "nt" else 2
_RESTART_ENV = "_HERMES_DELEGATION_CODE_RESTART"  # a ``_Start`` for the program this process becomes; consumed there


@dataclass(frozen=True)
class _Start:
    """One start of the unit. An exec keeps the pid and the OS start time, so a restarted unit is told its own."""
    pid: int
    since: float  # this start: a file written later is a move
    first: float  # the unit's first start
    number: int = 1
    head: str = ""  # the commit the last move ended on
    move: str = ""  # that move, ``from <commit> to <commit>``


def _this_start() -> _Start:
    """The start a restart left for THIS process (the pid check makes an inherited variable inert), else the first."""
    raw = os.environ.pop(_RESTART_ENV, None)
    if raw:
        try:
            start = _Start(**json.loads(raw))
        except (TypeError, ValueError):
            logger.warning("PHASE=delegation_code_pin unreadable %s ignored", _RESTART_ENV)
        else:
            if start.pid == os.getpid():
                return start
    since = psutil.Process().create_time()
    return _Start(pid=os.getpid(), since=since, first=since)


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


def _name_move(since: float, known_head: str = "") -> tuple[str, str]:
    """``from <commit> to <commit>`` for the checkout's latest move, and the commit it ended on. Waits for git to
    record it: ``known_head`` is where the move before it ended."""
    deadline = time.monotonic() + HEAD_WAIT_SECONDS
    while True:
        try:
            out = subprocess.run(["git", "-C", str(_ROOT), "reflog", "-2", "--date=unix", "--format=%H %gd"],
                                 stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                 encoding="utf-8", errors="replace", timeout=10).stdout
        except (OSError, subprocess.SubprocessError):
            out = ""
        rows = [line.split() for line in out.splitlines()]  # newest first: <sha> HEAD@{<epoch>}
        head = rows[0][0] if rows else ""
        if len(rows) == 2 and head != known_head and int(rows[0][1][6:-1]) >= since - _MOVE_SLACK_SECONDS:
            return f"from {rows[1][0][:11]} to {head[:11]}", head
        if time.monotonic() >= deadline:
            return f"from {head[:11] or 'an unknown commit'} to a commit git has not recorded yet", head
        time.sleep(0.2)


def _load_all() -> dict[str, str]:
    """Import everything; the first-party modules that failed, with their exception types."""
    import gateway.run  # noqa: F401 -- a unit loads it anyway, and ``cli`` rewrites TERMINAL_CWD unless it is loaded

    from gateway.boot_preload import preload_first_party_modules

    env = dict(os.environ)
    errors = preload_first_party_modules()["errors"]
    for name in os.environ.keys() - env.keys():  # ``cli`` exports its config at import; a unit never imported it
        del os.environ[name]
    os.environ.update(env)
    return errors


def _broken_by_move(errors: Mapping[str, str], first: float) -> Optional[str]:
    """The module that a move since ``first`` rewrote and that does not import, if any: the new commit is broken."""
    for name, error in errors.items():
        base = _ROOT.joinpath(*name.split("."))
        for path in (base.with_suffix(".py"), base / "__init__.py"):
            if path.is_file() and path.stat().st_mtime > first:
                return f"{name}: {error}"
    return None


def _restart(start: _Start, env: dict[str, str]) -> None:
    """Become this unit's next start: same pid, same argv, ``env``. Returns only by raising."""
    from cron.scheduler_worker_env import pin_hermes_tree_on_pythonpath  # health: allow PLC0415 -- may fail on a half-moved tree: the caller reports the move
    from hermes_logging import flush_log_queue  # health: allow PLC0415 -- may fail on a half-moved tree too

    # As at the spawn: the dependency boot can drop the checkout from PYTHONPATH, and then another one would load.
    pin_hermes_tree_on_pythonpath(env, _ROOT)
    env[_RESTART_ENV] = json.dumps(asdict(start))
    spawner = sys.modules.get("agent.shell_hook_spawner")
    if spawner is not None:
        spawner.keep_for_exec(env)
    flush_log_queue()
    sys.stdout.flush()
    sys.stderr.flush()
    os.execve(sys.executable, [sys.executable, *sys.orig_argv[1:]], env)


def pin_code(*, restart_env: Optional[Mapping[str, str]] = None,
             on_restart: Optional[Callable[[int], None]] = None) -> Optional[str]:
    """Load all first-party code. None: the unit holds one snapshot. Else the one line to fail the unit with.

    Does not return when the code moved and a retry is left: the unit starts again. ``restart_env``: the environment
    for that, when the caller changed its own since it started. ``on_restart`` is told the number of the coming start."""
    start = _this_start()
    env = dict(os.environ if restart_env is None else restart_env)
    from hermes_cli.plugins import _join_background_discovery

    _join_background_discovery()  # two threads inside one import cycle can deadlock
    allowed = 1 + MOVE_RETRIES
    # Off the main thread, as the gateway does: tui_gateway.entry replaces signal handlers when imported there.
    died: list[BaseException] = []
    errors: dict[str, str] = {}

    def load() -> None:
        try:
            errors.update(_load_all())
        except BaseException as exc:  # noqa: BLE001 -- handed to the caller's thread, which refuses the unit
            died.append(exc)

    loader = threading.Thread(target=load, name="delegation-code-pin")
    loader.start()
    loader.join()
    changed = _written_since(start.since)
    if changed is not None:
        move, head = _name_move(start.since, start.head)
        what = f"the Hermes checkout moved {move} while the unit was loading its code ({changed} was rewritten)"
        if start.number < allowed:
            logger.warning("PHASE=delegation_code_pin try=%d/%d %s; starting again on the new code",
                           start.number, allowed, what)
            try:
                if on_restart is not None:
                    on_restart(start.number + 1)
                _restart(_Start(pid=os.getpid(), since=time.time(), first=start.first, number=start.number + 1,
                                head=head, move=move), env)
            except Exception:  # noqa: BLE001 -- a unit that cannot start again reports the move
                logger.exception("PHASE=delegation_code_pin try=%d/%d could not start again", start.number, allowed)
        tries = f" on the last of {start.number} tries" if start.number > 1 else ""
        line = f"Delegation unit stopped before any subagent started: {what}{tries}. Nothing ran; dispatch it again."
    else:
        error = (" ".join(f"{type(died[0]).__name__}: {died[0]}".split()) if died
                 else _broken_by_move(errors, start.first) if start.number > 1 else None)
        if error is None:
            return None
        after = f" on try {start.number}, after the Hermes checkout moved {start.move}" if start.number > 1 else ""
        line = (f"Delegation unit stopped before any subagent started: its code did not load{after} ({error}). "
                "Nothing ran.")
    logger.error("PHASE=delegation_code_pin try=%d/%d %s", start.number, allowed, line)
    return line
