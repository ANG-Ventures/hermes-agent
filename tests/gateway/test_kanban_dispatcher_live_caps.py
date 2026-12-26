"""The embedded dispatcher re-reads its concurrency caps every tick.

Editing ``kanban.max_in_progress`` (or ``max_in_progress_per_profile`` /
``max_spawn``) used to need a gateway restart, and a restart strands every
in-flight worker. These drive the real loader against a real config.yaml.
"""

from __future__ import annotations

import asyncio
import logging
import os
from unittest.mock import MagicMock

import pytest

from gateway import kanban_watchers_dispatcher as kwd
from hermes_cli import kanban_db as kb
from hermes_cli.config import load_config

from tests.gateway.test_kanban_dispatcher_standby import cancel, harness, runner  # noqa: F401  (fixture)


def _write(cfg_path, text):
    cfg_path.write_text(text, encoding="utf-8")
    st = os.stat(cfg_path)
    os.utime(cfg_path, (st.st_atime, st.st_mtime + 5))  # loaders may cache by mtime


def _home(tmp_path, monkeypatch, text):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    cfg_path = home / "config.yaml"
    cfg_path.write_text(text, encoding="utf-8")
    return cfg_path


def test_cap_edits_apply_without_a_restart_and_a_bad_read_keeps_them(tmp_path, monkeypatch):
    cfg_path = _home(tmp_path, monkeypatch, "kanban:\n  max_in_progress: 3\n  max_in_progress_per_profile: 2\n")
    settings = kwd._resolve_dispatcher_settings(load_config().get("kanban", {}), kb)
    dispatcher = kwd._KanbanDispatcher(MagicMock(), settings)

    _write(cfg_path, "kanban:\n  max_in_progress: 12\n  max_in_progress_per_profile: 5\n  max_spawn: 4\n")
    dispatcher.refresh_caps(load_config)
    assert (settings.max_in_progress, settings.max_in_progress_per_profile, settings.max_spawn) == (12, 5, 4)

    # Tightening obeys too, and dropping a key returns it to its boot meaning.
    _write(cfg_path, "kanban:\n  max_in_progress: 1\n")
    dispatcher.refresh_caps(load_config)
    assert (settings.max_in_progress, settings.max_in_progress_per_profile, settings.max_spawn) == (1, None, None)

    def boom():
        raise RuntimeError("config.yaml is mid-write")

    dispatcher.refresh_caps(boom)
    assert settings.max_in_progress == 1


def test_a_per_profile_mapping_is_re_read_live_and_a_bad_entry_keeps_it(tmp_path, monkeypatch):
    """Fork: ``max_in_progress_per_profile`` may be ``{default: N, <profile>: M}``; the re-read keeps that form."""
    mapping = "kanban:\n  max_in_progress_per_profile:\n    default: 2\n    coder: {}\n"
    cfg_path = _home(tmp_path, monkeypatch, mapping.format(4))
    settings = kwd._resolve_dispatcher_settings(load_config().get("kanban", {}), kb)
    dispatcher = kwd._KanbanDispatcher(MagicMock(), settings)

    _write(cfg_path, mapping.format(7))
    dispatcher.refresh_caps(load_config)
    assert settings.max_in_progress_per_profile == {"default": 2, "coder": 7}

    for untrusted in ("many", ""):
        _write(cfg_path, mapping.format(untrusted))
        dispatcher.refresh_caps(load_config)
        assert settings.max_in_progress_per_profile == {"default": 2, "coder": 7}, untrusted


def test_a_paused_board_stays_paused_through_a_half_saved_or_typod_config(tmp_path, monkeypatch):
    """An editor mid-save leaves an empty or cut-off file; the loader's defaults must not lift a pause."""
    paused = "kanban:\n  max_spawn: 0\n  max_in_progress: 1\n  max_in_progress_per_profile: 1\n"
    cfg_path = _home(tmp_path, monkeypatch, paused)
    settings = kwd._resolve_dispatcher_settings(load_config().get("kanban", {}), kb)
    dispatcher = kwd._KanbanDispatcher(MagicMock(), settings)
    caps = lambda: (settings.max_spawn, settings.max_in_progress, settings.max_in_progress_per_profile)

    for untrusted in ("", "kanban:\n", paused.replace("max_spawn: 0", "max_spawn: zero"),
                      paused.replace("max_in_progress: 1\n", "max_in_progress: one\n")):
        _write(cfg_path, untrusted)
        dispatcher.refresh_caps(load_config)
        assert caps() == (0, 1, 1), untrusted

    # A save that lands while the tick is reading: the caps read the empty file, the file is whole again after.
    _write(cfg_path, paused)

    def load_during_a_save():
        _write(cfg_path, "")
        cfg = load_config()
        _write(cfg_path, paused)
        return cfg

    dispatcher.refresh_caps(load_during_a_save)
    assert caps() == (0, 1, 1)

    # The restored file can carry the signature it had before the save (same bytes, and the
    # kernel's coarse timestamp clock gives both writes one mtime/ctime), so the read itself
    # must notice it paired a truncated load with the whole file.
    from hermes_cli import config_backend
    with monkeypatch.context() as same_tick:
        same_tick.setattr(config_backend, "config_cache_version_or_none", lambda _path: ("same-tick",))
        dispatcher.refresh_caps(load_during_a_save)
    assert caps() == (0, 1, 1)

    # The next good save applies as usual.
    _write(cfg_path, "kanban:\n  max_spawn: 2\n  max_in_progress: 4\n")
    dispatcher.refresh_caps(load_config)
    assert caps() == (2, 4, None)


@pytest.mark.asyncio
async def test_the_gateway_loop_applies_a_cap_edit_and_stays_quiet_otherwise(harness, monkeypatch, caplog):
    """Drives the real watcher loop against a real config.yaml: the caps each tick hands ``dispatch_once``."""
    h = harness
    monkeypatch.setattr("hermes_cli.config.load_config", load_config)  # the real loader, not the harness's dict
    base = "kanban:\n  dispatch_interval_seconds: 1\n  auto_decompose: false\n  max_in_progress: "
    cfg_path = kb.kanban_home() / "config.yaml"
    _write(cfg_path, base + "3\n")
    caps = []

    def dispatch(*_args, **kwargs):
        assert kwargs["lock_wait_s"] == 15  # the gateway tick waits its turn for the board lock (t_3e5a3881)
        caps.append(kwargs["max_in_progress"])
        if len(caps) == 1:
            _write(cfg_path, base + "9\n")

    h.dispatch.side_effect = dispatch
    caplog.set_level(logging.INFO, logger=kwd.logger.name)
    watcher = runner()
    task = asyncio.create_task(watcher._kanban_dispatcher_watcher())
    try:
        for _ in range(20):
            _, resume = await h.clock.paused(task)
            if len(caps) >= 3:
                break
            resume.set_result(None)
    finally:
        await cancel(task, watcher)

    assert caps == [3, 9, 9]
    cap_lines = [r.getMessage() for r in caplog.records if "max_in_progress" in r.getMessage()]
    # One boot line and one change line; unchanged ticks log nothing.
    assert cap_lines == [
        "kanban dispatcher: max_in_progress=3",
        "kanban dispatcher: max_in_progress 3 -> 9 (config changed; applies without a restart)",
    ]


def test_a_managed_null_override_does_not_block_a_later_pause(tmp_path, monkeypatch):
    """A managed ``max_in_progress: null`` legitimately replaces the file's value; reading that as
    a half-saved load would reject every later refresh, so a new ``max_spawn: 0`` pause never lands."""
    managed = tmp_path / "managed"
    managed.mkdir()
    (managed / "config.yaml").write_text("kanban:\n  max_in_progress: null\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    cfg_path = _home(tmp_path, monkeypatch, "kanban:\n  max_in_progress: 3\n")
    settings = kwd._resolve_dispatcher_settings(load_config().get("kanban", {}), kb)
    dispatcher = kwd._KanbanDispatcher(MagicMock(), settings)

    _write(cfg_path, "kanban:\n  max_in_progress: 3\n  max_spawn: 0\n")
    dispatcher.refresh_caps(load_config)
    assert settings.max_spawn == 0
