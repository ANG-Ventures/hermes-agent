"""One real tick of the gateway-embedded kanban dispatcher on a temp board (shared by the kanban canaries).

Only the clock is replaced: the watcher takes the real dispatcher lock, opens the real board and runs the
real tick. ``at_boot`` runs at the watcher's start-up delay: leadership is held, no tick has run yet.
"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
from types import SimpleNamespace

from gateway import kanban_watchers as watchers
from hermes_cli import config
from hermes_cli import kanban_db as kb


def empty_home(tmp_path, monkeypatch, *clear: str) -> Path:
    """An empty HERMES_HOME under ``tmp_path``, without the ``HERMES_KANBAN*`` and ``clear`` variables of this shell."""
    home = tmp_path / ".hermes"
    home.mkdir()
    for key in [k for k in os.environ if k.startswith(("HERMES_KANBAN", *clear))]:
        monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    return home


def temp_kanban_home(tmp_path, monkeypatch) -> Path:
    home = empty_home(tmp_path, monkeypatch)
    cfg = {"kanban": {"dispatch_interval_seconds": 1, "auto_decompose": False}}
    monkeypatch.setattr(config, "load_config", lambda: cfg)
    assert kb.kanban_db_path(board="default").is_relative_to(home)
    kb.init_db()
    return home


def one_dispatcher_tick(monkeypatch, *, at_boot=None) -> None:
    gateway = watchers.GatewayKanbanWatchersMixin()
    gateway._running = True

    async def sleep(delay):
        if delay == 5:
            if at_boot is not None:
                await at_boot()
            return
        gateway._running = False  # the pause after the first tick: stop

    monkeypatch.setattr(watchers, "asyncio", SimpleNamespace(
        sleep=sleep, to_thread=asyncio.to_thread, CancelledError=asyncio.CancelledError,
        create_task=asyncio.create_task, shield=asyncio.shield))
    try:
        asyncio.run(gateway._kanban_dispatcher_watcher())
    finally:
        gateway._release_kanban_dispatcher_lock()
