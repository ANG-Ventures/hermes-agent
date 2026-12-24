# fork-only: upstream AGENTS.md forbids source-reading tests; do not port.
"""Ratchet: platform-PLUGIN coroutines must not reach an atomic write.

Card t_eb49443b.  2026-09-24, Apollo: 46 ``PHASE=event_loop_blocked
platform=discord site=utils.py:230 atomic_replace`` events in 40 minutes, up to
20 s each, while 30+ kanban workers contended for the internal SSD::

    gateway/kanban_watchers.py _kanban_notifier_watcher   (async)
      plugins/platforms/discord/adapter.py send           (async)
        _DiscordRestartRecoveryState.mark_channel_active  (plain def)
          _persist_locked                                 (plain def)
            utils.atomic_json_write -> atomic_replace     <- fsync + rename

WHY THE EXISTING GATE WAS GREEN.  ``test_no_atomic_write_reachable_from_loop``
derives its scope by walking the IMPORT graph from ``gateway/run.py``.  Platform
adapters under ``plugins/platforms/`` are loaded by the plugin registry at
runtime, not imported, so ``plugins/platforms/discord/adapter.py`` was never in
the derived set -- the incident chain was invisible to the call-graph walk even
though the engine resolves it trivially.  This module closes that scope gap:
it enumerates every ``plugins/platforms/**.py`` from the FILESYSTEM and runs the
same engine over it (plus the gateway modules, so shared helpers resolve).

Same ratchet semantics as the sibling: a NEW (module, coroutine, sink) pair
fails; a pair that disappears without the baseline being updated also fails.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.gateway._loop_atomic_write_reachability import (
    build_index,
    derive_scanned_modules,
    find_onloop_atomic_write_sites,
    ratchet_key,
)

PLUGIN_ROOT = "plugins/platforms"
MIN_PLUGIN_MODULES = 20


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module", autouse=True)
def _live_index_built_in_setup():
    """Build the live tree's index once, in SETUP: the tests below read the memoized copy.
    20-60 s on a 4-CPU CI slice, outside the per-test wall clock (t_44dcc531)."""
    repo = _repo_root()
    build_index(repo, set(derive_scanned_modules(repo)) | set(plugin_modules(repo)))


def plugin_modules(repo: Path) -> frozenset[str]:
    out = set()
    for p in (repo / PLUGIN_ROOT).rglob("*.py"):
        rel = p.relative_to(repo).as_posix()
        if "/tests/" in rel:
            continue
        out.add(rel)
    return frozenset(out)


def _plugin_sites(repo: Path) -> list[str]:
    modules = set(derive_scanned_modules(repo)) | set(plugin_modules(repo))
    return [
        s
        for s in find_onloop_atomic_write_sites(repo, modules)
        if s.startswith(PLUGIN_ROOT + "/")
    ]


# Pre-existing pairs in OTHER platform plugins, frozen when this gate landed.
# Not endorsed -- each is the same class -- but they sit on connect / startup /
# setup-command / dedup paths outside this incident; tracked for follow-up on
# card t_eb49443b.  Fix one: move it off-loop, then DELETE its line.
PLUGIN_REACHABLE_BASELINE = frozenset({
    # Shrunk 11 -> 5 on 2026-10-02 (parity sync 2026-10-01, CI6-M1-gatewayb). The merge had
    # taken upstream's sync forms at five fork sites (buzz/irc/line connect ->
    # _acquire_platform_lock, buzz connect -> _save_cursors, photon _start_sidecar ->
    # _write_runtime_record, google_chat setup_files -> load_user_credentials); each is back off
    # the loop (await _acquire_platform_lock_async / asyncio.to_thread). feishu
    # _handle_message_event_data and google_chat _handle_setup_files_command no longer reach a
    # sink on upstream's structure. feishu connect -> acquire_scoped_lock is pre-existing (same
    # on fork/main c14e059f8f2).
    "plugins/platforms/google_chat/adapter.py _build_message_event -> os.replace",
    "plugins/platforms/google_chat/adapter.py _create_message -> os.replace",
    "plugins/platforms/google_chat/adapter.py _send_file -> os.replace",
    # Parity slice 3 (t_5e11545a): new upstream coroutines, baselined by operator ruling 4 of 2026-12-23.
    # The first five write the log-hash salt: one small file, created once per profile, then only read.
    "plugins/platforms/email/adapter.py _dispatch_message -> os.fsync",  # salt, logging a refused sender
    "plugins/platforms/email/adapter.py authorize_on_loop -> os.fsync",  # salt, logging a refused sender
    "plugins/platforms/matrix/adapter.py _on_reaction -> os.fsync",  # salt, logging a reaction's sender
    "plugins/platforms/telegram/adapter.py _flush_text_batch -> os.fsync",  # salt, logging a flushed batch
    "plugins/platforms/telegram/adapter.py _handle_update_prompt_callback -> os.fsync",  # salt, logging the tapper
    # Saves the bot's short description once, before the status indicator changes it.
    "plugins/platforms/telegram/telegram_status_indicator.py _capture_original -> atomic_json_write",
    # Clears that saved copy once, when the indicator puts the original back.
    "plugins/platforms/telegram/telegram_status_indicator.py _restore_original -> atomic_json_write",
    # Rotates the bridge log once per connect, before the bridge process starts.
    "plugins/platforms/whatsapp/adapter.py connect -> os.replace",
})


def test_plugin_scope_is_enumerated_from_the_filesystem():
    """The scope gap that hid the incident: the adapter must be IN scope."""
    repo = _repo_root()
    mods = plugin_modules(repo)
    assert len(mods) >= MIN_PLUGIN_MODULES, sorted(mods)
    assert "plugins/platforms/discord/adapter.py" in mods
    # ...and it is exactly the file the import-derived scope does NOT reach,
    # which is why this sibling gate has to exist.
    assert "plugins/platforms/discord/adapter.py" not in derive_scanned_modules(repo)


def test_no_discord_coroutine_reaches_an_atomic_write():
    """The incident class, pinned at zero for the Discord adapter.

    Covers the hot path (``send`` / ``_handle_message`` ->
    ``mark_channel_active``), the non-conversational id tracker
    (``send`` -> ``mark_many``), shutdown (``disconnect`` -> ``flush``) and
    the slash-command sync state (``_run_post_connect_initialization_locked``).
    """
    live = [
        s for s in _plugin_sites(_repo_root())
        if s.startswith("plugins/platforms/discord/")
    ]
    assert not live, (
        "a Discord adapter coroutine can reach a blocking fsync/rename on the "
        "event loop again (2026-09-24: 46 event_loop_blocked in 40 min via "
        "send -> mark_channel_active -> atomic_json_write):\n  "
        + "\n  ".join(live)
    )


def test_platform_plugin_atomic_writes_do_not_grow():
    sites = _plugin_sites(_repo_root())
    chains = {ratchet_key(s): s for s in sites}
    current = set(chains)
    added = sorted(current - PLUGIN_REACHABLE_BASELINE)
    removed = sorted(PLUGIN_REACHABLE_BASELINE - current)
    assert not added, (
        "NEW platform-plugin coroutine(s) can reach a blocking atomic write. "
        "Move the write off-loop (asyncio.to_thread / "
        "gateway.platforms.helpers.CoalescingJsonWriter):\n"
        + "\n".join(f"  {chains[a]}" for a in added)
    )
    assert not removed, (
        "Baseline pair(s) no longer exist -- delete them from "
        "PLUGIN_REACHABLE_BASELINE:\n" + "\n".join(f"  {r}" for r in removed)
    )


def test_arm_the_2026_09_24_shape_is_red(tmp_path):
    """Mutation arm: the exact incident shape in a plugin file is named."""
    src = "\n".join([
        "from utils import atomic_json_write",
        "",
        "class _State:",
        "    def _persist_locked(self):",
        "        atomic_json_write('/tmp/x', {})",
        "",
        "    def mark_channel_active(self, cid):",
        "        self._persist_locked()",
        "",
        "class Adapter:",
        "    async def send(self, chat_id):",
        "        self._restart_recovery.mark_channel_active(chat_id)",
        "",
    ])
    p = tmp_path / "plugins/platforms/fake/adapter.py"
    p.parent.mkdir(parents=True)
    p.write_text(src)
    sites = find_onloop_atomic_write_sites(tmp_path, ["plugins/platforms/fake/adapter.py"])
    assert sites == [
        "plugins/platforms/fake/adapter.py send -> atomic_json_write "
        "via send>mark_channel_active>_persist_locked"
    ], sites


def test_arm_the_fixed_shape_is_green(tmp_path):
    """GREEN arm: schedule-only mark + to_thread flush must not read as the defect."""
    src = "\n".join([
        "import asyncio",
        "",
        "class _State:",
        "    def mark_channel_active(self, cid):",
        "        self._writer.schedule()",
        "",
        "    def flush(self):",
        "        self._writer.flush()",
        "",
        "class Adapter:",
        "    async def send(self, chat_id):",
        "        self._restart_recovery.mark_channel_active(chat_id)",
        "",
        "    async def disconnect(self):",
        "        await asyncio.to_thread(self._restart_recovery.flush)",
        "",
    ])
    p = tmp_path / "plugins/platforms/fake/adapter.py"
    p.parent.mkdir(parents=True)
    p.write_text(src)
    assert find_onloop_atomic_write_sites(tmp_path, ["plugins/platforms/fake/adapter.py"]) == []
