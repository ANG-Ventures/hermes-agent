"""The board steps of a card-event helper, run where the board is (t_bef1b677).

The helpers (``gateway.kanban_boomerang_wake``) are threads of the gateway and stay on its computer when the board moves to
another one. What the gateway reads and writes on the board for them is in functions of plain arguments; those carry
:func:`on_board_home`. With the board here such a function is called as it always was. With the board away the call goes
to the board's home (``kanban_coordinator.READERS["helper-board"]``, :func:`run`), and never to the copy left here.

The stop files, ``BOOMERANG_*`` variables and row switches of the helpers are the gateway's: they go with each call
(:func:`switches`), so a switch set beside the gateway also holds for the part of the work the home does.
"""
from __future__ import annotations

import contextlib
import importlib
import os
import socket
from contextvars import ContextVar
from functools import wraps
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

_ASKER: ContextVar[Optional[dict]] = ContextVar("kanban_helper_switches", default=None)


def on_board_home(encode: Optional[Callable] = None, decode: Optional[Callable] = None,
                  lost: Optional[Callable] = None) -> Callable:
    """Run the function on the board's home. ``encode`` makes its answer JSON there and ``decode`` reads it here.
    ``lost(exc, *args)``: the answer when the home gives none; without it that raises ``KanbanBoardAway``."""
    def mark(fn: Callable) -> Callable:
        @wraps(fn)
        def call(*args: Any, **kwargs: Any) -> Any:
            from hermes_cli import kanban_coordinator as kco
            pointer = kco.away()
            if pointer is None:
                return fn(*args, **kwargs)
            try:
                got = kco.at_home("helper-board", pointer, op=f"{fn.__module__}:{getattr(fn, '__name__', '')}", args=list(args),
                                  kwargs=kwargs, asker=switches())
            except kco.KanbanBoardAway as exc:
                if lost is None:
                    raise
                return lost(exc, *args)
            return decode(got) if decode else got
        setattr(call, "_board_step", (fn, encode))
        return call
    return mark


def run(op: str, args: list, kwargs: dict, asker: dict) -> Any:
    """On the board's home: one marked function. Any other name is refused."""
    module, _, name = op.partition(":")
    if module.split(".")[0] not in ("gateway", "hermes_cli"):
        raise ValueError(f"{op} is not a board step of a card-event helper")
    fn, encode = getattr(getattr(importlib.import_module(module), name, None), "_board_step", (None, None))
    if fn is None:
        raise ValueError(f"{op} is not a board step of a card-event helper")
    if not rows_on():       # a helper's claim would be in a file of the gateway's computer, which nobody here can read
        raise ValueError("records.owed_wakes is not on here")
    with asked_by(asker):
        got = fn(*args, **kwargs)
    return encode(got) if encode else got


def rows_on() -> bool:
    from hermes_cli import record_switch
    return record_switch.mode("owed_wakes") == "on"


# -- the gateway's switches ---------------------------------------------------------------------------------------------

def switches() -> dict:
    """This computer's switches of the helpers, and whose claims they are (:func:`claims_name`)."""
    from gateway.kanban_watchers_notifier import claimant_id
    from hermes_cli.config import load_config_readonly
    from hermes_constants import get_hermes_home
    try:
        rows = ((load_config_readonly() or {}).get("kanban") or {}).get("boomerang_wake_rows") or {}
    except Exception:  # health: allow BLE001 -- as row_enabled: an unreadable config leaves every row on
        rows = {}
    return {"profile": claims_name(get_hermes_home()), "boot": claimant_id(),
            "stops": sorted(p.name for p in (get_hermes_home() / "state").glob("boomerang*.disabled")),
            "env": {k: v for k, v in os.environ.items() if k.startswith("BOOMERANG_")},
            "rows_off": sorted(k for k, v in rows.items() if v is False) if isinstance(rows, dict) else []}


def claims_name(home: Path) -> str:
    """The name on the board of the helpers' claims of the gateway of ``home``: its profile. The computer a board moved to
    may run a gateway of the same profile, which would take the first computer's open claims for its own, left by a
    restart, and start their helpers again. So there, and not where the board was first, the computer is in the name."""
    from hermes_cli import kanban_coordinator as kco
    from hermes_constants import profile_name_for_home
    name, here = profile_name_for_home(home) or "default", socket.gethostname()
    origin = kco._pointer_file(kco._home()).origin
    return f"{name}@{here}" if origin and not kco.same_host(origin, here) else name


@contextlib.contextmanager
def asked_by(asker: Optional[dict]) -> Iterator[None]:
    """Inside, the helpers' switches are the asking gateway's. None: this computer's own."""
    if asker is None:
        yield
        return
    own = {k: v for k, v in os.environ.items() if k.startswith("BOOMERANG_")}
    token = _ASKER.set(asker)
    try:
        for name in own:
            del os.environ[name]
        os.environ.update({k: v for k, v in asker["env"].items() if k.startswith("BOOMERANG_")})
        yield
    finally:
        _ASKER.reset(token)
        for name in asker["env"]:
            if name.startswith("BOOMERANG_"):
                os.environ.pop(name, None)
        os.environ.update(own)


def asker() -> Optional[dict]:
    """The :func:`switches` of the gateway this home answers, or None."""
    return _ASKER.get()


def stopped(path: Path) -> bool:
    """Whether the stop file ``path`` is there, on the computer whose gateway asks."""
    asker = _ASKER.get()
    return path.exists() if asker is None else path.name in asker["stops"]


def row_off(name: str) -> Optional[bool]:
    """Whether the asking gateway switched the row off; None: nobody asks, read the config here."""
    asker = _ASKER.get()
    return None if asker is None else name in asker["rows_off"]
