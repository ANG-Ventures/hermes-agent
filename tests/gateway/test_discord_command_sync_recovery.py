"""Regression guards for the Discord slash-command sync loss/no-recovery class.

Measured incident (2026-09-20): an app whose tree defines ``/stop`` and
``/restart`` had BOTH commands absent from Discord's live global registry while
every sync attempt that day was rate-limited (8 attempts, zero successes). Three
defects compose into that outcome:

1. ``_safe_sync_slash_commands`` handled a "recreated" command as
   ``delete_global_command`` FOLLOWED BY ``upsert_global_command``. A 429
   landing between the two removes the command from Discord with nothing left
   to restore it (inferred mechanism for the two lost commands).
2. A 429 aborted the whole sync and persisted ``retry_after_until``, but
   NOTHING re-ran the sync when that deadline elapsed — recovery depended on
   the next reconnect.
3. Each reconnect restarted the full diff and burned Discord's small per-app
   command-management bucket again.

Plus: nothing ever compared the tree's desired command names against Discord's
live registry, so a missing command was only discoverable by a user typing it.
"""

import asyncio
import json
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import PlatformConfig


def _ensure_discord_mock():
    if "discord" in sys.modules and hasattr(sys.modules["discord"], "__file__"):
        return
    if sys.modules.get("discord") is None:
        discord_mod = MagicMock()
        discord_mod.Intents.default.return_value = MagicMock()
        sys.modules["discord"] = discord_mod
        sys.modules.setdefault("discord.ext", MagicMock())
        sys.modules.setdefault("discord.ext.commands", MagicMock())


_ensure_discord_mock()

import plugins.platforms.discord.adapter as discord_platform  # noqa: E402
from plugins.platforms.discord.adapter import DiscordAdapter  # noqa: E402


class _RateLimited(Exception):
    """Duck-typed stand-in for discord.py's RateLimited (429)."""

    def __init__(self, retry_after: float):
        super().__init__(f"rate limited, retry in {retry_after}s")
        self.retry_after = retry_after
        self.status = 429


class _DesiredCommand:
    def __init__(self, payload):
        self._payload = payload

    def to_dict(self, tree):
        return dict(self._payload)


class _ExistingCommand:
    def __init__(self, command_id, payload):
        self.id = command_id
        self.name = payload["name"]
        self.type = SimpleNamespace(value=payload.get("type", 1))
        self._payload = payload

    def to_dict(self):
        return {
            "id": self.id,
            "application_id": 999,
            **self._payload,
            "name_localizations": {},
            "description_localizations": {},
        }


def _payload(name, **overrides):
    base = {
        "name": name,
        "description": f"{name} command",
        "type": 1,
        "options": [],
        "nsfw": False,
        "dm_permission": True,
        "default_member_permissions": None,
    }
    base.update(overrides)
    return base


@pytest.fixture(autouse=True)
def _no_mutation_pacing(monkeypatch):
    monkeypatch.setattr(
        DiscordAdapter,
        "_command_sync_mutation_interval_seconds",
        lambda self: 0.0,
    )


@pytest.fixture
def adapter(tmp_path, monkeypatch):
    monkeypatch.setattr("hermes_constants.get_hermes_home", lambda: tmp_path)
    return DiscordAdapter(PlatformConfig(enabled=True, token="test-token"))


# ---------------------------------------------------------------------------
# (a) A 429 on a "recreated" command must never leave the command deleted.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rate_limited_recreate_never_deletes_the_command(adapter):
    """A 429 during the sync must not vacate a live command.

    ``/stop`` exists on Discord but needs a metadata-only replace (the payload
    is patch-identical, so the old code took the delete-then-upsert
    "recreated" branch). We fail the mutation with a 429. The command must
    still be present in Discord's registry afterwards — i.e. the sync must
    never open a delete-before-create window.
    """
    live = {"stop": {**_payload("stop"), "id": "11"}}
    desired = _payload("stop", nsfw=True)  # patch-identical, canonical differs

    async def _delete(app_id, command_id):
        live.pop("stop", None)

    async def _upsert(app_id, payload):
        raise _RateLimited(120.0)

    async def _bulk_sync():
        # Discord's PUT bulk-overwrite is atomic: a 429 changes nothing.
        raise _RateLimited(120.0)

    fake_tree = SimpleNamespace(
        get_commands=lambda: [_DesiredCommand(desired)],
        sync=AsyncMock(side_effect=_bulk_sync),
    )
    adapter._client = SimpleNamespace(
        tree=fake_tree,
        http=SimpleNamespace(
            get_global_commands=AsyncMock(return_value=list(live.values())),
            upsert_global_command=AsyncMock(side_effect=_upsert),
            edit_global_command=AsyncMock(),
            delete_global_command=AsyncMock(side_effect=_delete),
        ),
        application_id=999,
        user=SimpleNamespace(id=999),
    )

    with pytest.raises(Exception):
        await adapter._safe_sync_slash_commands()

    assert "stop" in live, (
        "a rate-limited sync deleted /stop and never restored it — the "
        "delete-then-create window is exactly how a live command vanishes"
    )


@pytest.mark.asyncio
async def test_sync_with_a_recreate_uses_one_atomic_bulk_overwrite(adapter):
    """Under the 100-command cap, any create/recreate goes through one PUT."""
    existing = {**_payload("stop"), "id": "11"}
    desired = _payload("stop", nsfw=True)

    fake_tree = SimpleNamespace(
        get_commands=lambda: [_DesiredCommand(desired)],
        sync=AsyncMock(return_value=[]),
    )
    fake_http = SimpleNamespace(
        get_global_commands=AsyncMock(return_value=[existing]),
        upsert_global_command=AsyncMock(),
        edit_global_command=AsyncMock(),
        delete_global_command=AsyncMock(),
    )
    adapter._client = SimpleNamespace(
        tree=fake_tree,
        http=fake_http,
        application_id=999,
        user=SimpleNamespace(id=999),
    )

    summary = await adapter._safe_sync_slash_commands()

    fake_tree.sync.assert_awaited_once()
    fake_http.delete_global_command.assert_not_awaited()
    fake_http.upsert_global_command.assert_not_awaited()
    assert summary["recreated"] == 1
    assert summary["total"] == 1


# ---------------------------------------------------------------------------
# (b) After a 429 the sync re-runs itself — no reconnect required.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rate_limit_schedules_an_in_process_retry(adapter, monkeypatch):
    """A 429 must arm an asyncio timer that re-runs the sync on its own."""
    adapter._client = SimpleNamespace(
        tree=SimpleNamespace(get_commands=lambda: [_DesiredCommand(_payload("stop"))]),
        application_id=999,
        user=SimpleNamespace(id=999),
    )

    summary = {
        "total": 1,
        "unchanged": 1,
        "updated": 0,
        "recreated": 0,
        "created": 0,
        "deleted": 0,
    }
    sync = AsyncMock(side_effect=[_RateLimited(90.0), summary])
    monkeypatch.setattr(adapter, "_safe_sync_slash_commands", sync)

    slept = []

    async def _fast_sleep(delay):
        slept.append(delay)

    monkeypatch.setattr(discord_platform.asyncio, "sleep", _fast_sleep)

    await adapter._run_post_connect_initialization()

    task = adapter._command_sync_retry_task
    assert task is not None, "a 429 must schedule an in-process sync retry"
    await task

    assert sync.await_count == 2, (
        "the scheduled retry must re-run the sync without waiting for a reconnect"
    )
    assert slept and slept[0] >= 90.0, (
        f"retry must not fire before Discord's retry_after (slept={slept})"
    )

    state_path = (
        adapter._command_sync_state_path()
    )
    entry = json.loads(state_path.read_text(encoding="utf-8"))["999"]
    assert entry.get("last_success_at"), "the retry's success must be persisted"


@pytest.mark.asyncio
async def test_retry_backoff_is_bounded_and_persisted(adapter, monkeypatch):
    """Repeated 429s escalate the backoff and stop at the attempt cap."""
    adapter._client = SimpleNamespace(
        tree=SimpleNamespace(get_commands=lambda: [_DesiredCommand(_payload("stop"))]),
        application_id=999,
        user=SimpleNamespace(id=999),
    )
    monkeypatch.setattr(
        adapter,
        "_safe_sync_slash_commands",
        AsyncMock(side_effect=_RateLimited(1.0)),
    )

    async def _fast_sleep(delay):
        return None

    monkeypatch.setattr(discord_platform.asyncio, "sleep", _fast_sleep)

    await adapter._run_post_connect_initialization()
    for _ in range(discord_platform._DISCORD_COMMAND_SYNC_RETRY_MAX_ATTEMPTS + 2):
        task = adapter._command_sync_retry_task
        if task is None:
            break
        await task

    entry = json.loads(
        adapter._command_sync_state_path().read_text(encoding="utf-8")
    )["999"]
    attempts = entry.get("retry_attempts", 0)
    assert attempts <= discord_platform._DISCORD_COMMAND_SYNC_RETRY_MAX_ATTEMPTS, (
        f"retries must be bounded; got {attempts}"
    )
    assert adapter._command_sync_retry_task is None, (
        "the retry chain must stop once the attempt cap is reached"
    )
    assert entry.get("retry_backoff_seconds", 0) > 1.0, (
        "the backoff must escalate and be persisted across attempts"
    )


# ---------------------------------------------------------------------------
# (c) A reconnect inside the backoff window must not burn the bucket.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reconnect_inside_backoff_window_skips_the_sync(adapter, monkeypatch, caplog):
    """A reconnect shortly after a rate-limited attempt must skip, not re-diff.

    ``retry_after_until`` has already elapsed, but the escalating backoff window
    has not. Apollo reconnected 5+ times in one day; each reconnect restarted
    the diff and re-burned Discord's per-app command bucket.
    """
    adapter._client = SimpleNamespace(
        tree=SimpleNamespace(get_commands=lambda: [_DesiredCommand(_payload("stop"))]),
        application_id=999,
        user=SimpleNamespace(id=999),
    )
    fingerprint = adapter._desired_command_sync_fingerprint()

    import time as _time

    now = _time.time()
    state_path = adapter._command_sync_state_path()
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "999": {
                    "fingerprint": fingerprint,
                    "last_attempt_at": now - 10,
                    "retry_after_until": now - 5,  # elapsed
                    "retry_after": 5.0,
                    "retry_attempts": 2,
                    "retry_backoff_seconds": 300.0,
                    "backoff_until": now + 290,  # still inside the window
                }
            }
        ),
        encoding="utf-8",
    )

    sync = AsyncMock()
    monkeypatch.setattr(adapter, "_safe_sync_slash_commands", sync)

    with caplog.at_level("INFO"):
        await adapter._run_post_connect_initialization()

    sync.assert_not_awaited()
    assert any(
        "backoff" in record.getMessage().lower() for record in caplog.records
    ), f"the skip must log WHY; got {[r.getMessage() for r in caplog.records]}"


# ---------------------------------------------------------------------------
# (d) Drift detector.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_registry_drift_detector_logs_missing_commands(adapter, caplog):
    """A desired command absent from Discord's live registry must WARN."""
    desired = [
        _DesiredCommand(_payload("stop")),
        _DesiredCommand(_payload("restart")),
        _DesiredCommand(_payload("status")),
    ]
    live = [
        _ExistingCommand(1, _payload("status")),
        _ExistingCommand(2, _payload("ghost")),
    ]
    adapter._client = SimpleNamespace(
        tree=SimpleNamespace(
            get_commands=lambda: desired,
            fetch_commands=AsyncMock(return_value=live),
        ),
        http=SimpleNamespace(),
        application_id=999,
        user=SimpleNamespace(id=999),
    )

    with caplog.at_level("WARNING"):
        drift = await adapter._check_command_registry_drift()

    assert drift is not None
    assert drift["missing"] == ["restart", "stop"]
    assert drift["extra"] == ["ghost"]

    messages = [r.getMessage() for r in caplog.records]
    assert any("PHASE=discord_command_registry_drift" in m for m in messages), (
        f"drift must be emitted as a greppable PHASE line; got {messages}"
    )
    phase_line = next(m for m in messages if "PHASE=discord_command_registry_drift" in m)
    assert "missing=['restart', 'stop']" in phase_line
    assert "extra=['ghost']" in phase_line


@pytest.mark.asyncio
async def test_registry_drift_detector_silent_when_in_sync(adapter, caplog):
    """No drift → no warning (the detector must not become noise)."""
    desired = [_DesiredCommand(_payload("stop"))]
    live = [_ExistingCommand(1, _payload("stop"))]
    adapter._client = SimpleNamespace(
        tree=SimpleNamespace(
            get_commands=lambda: desired,
            fetch_commands=AsyncMock(return_value=live),
        ),
        http=SimpleNamespace(),
        application_id=999,
        user=SimpleNamespace(id=999),
    )

    with caplog.at_level("WARNING"):
        drift = await adapter._check_command_registry_drift()

    assert drift == {"missing": [], "extra": []}
    assert not [
        r for r in caplog.records if "discord_command_registry_drift" in r.getMessage()
    ]


@pytest.mark.asyncio
async def test_successful_sync_runs_the_drift_check(adapter, monkeypatch):
    """The detector must run right after a successful sync, not only hourly."""
    adapter._client = SimpleNamespace(
        tree=SimpleNamespace(get_commands=lambda: [_DesiredCommand(_payload("stop"))]),
        application_id=999,
        user=SimpleNamespace(id=999),
    )
    summary = {
        "total": 1,
        "unchanged": 1,
        "updated": 0,
        "recreated": 0,
        "created": 0,
        "deleted": 0,
    }
    monkeypatch.setattr(
        adapter, "_safe_sync_slash_commands", AsyncMock(return_value=summary)
    )
    drift_check = AsyncMock(return_value={"missing": [], "extra": []})
    monkeypatch.setattr(adapter, "_check_command_registry_drift", drift_check)

    await adapter._run_post_connect_initialization()

    drift_check.assert_awaited()


def _seed_retry_state(adapter, **fields):
    adapter._client = SimpleNamespace(
        tree=SimpleNamespace(get_commands=lambda: [_DesiredCommand(_payload("stop"))]),
        application_id=999,
        user=SimpleNamespace(id=999),
    )
    fingerprint = adapter._desired_command_sync_fingerprint()
    adapter._write_command_sync_state({"999": {"fingerprint": fingerprint, **fields}})
    return fingerprint


@pytest.mark.parametrize("retry_after,backoff,expected", [(1005, 1300, 300), (1500, 1300, 500), (995, 990, 0)])
def test_retry_delay_honours_both_deadlines(adapter, monkeypatch, retry_after, backoff, expected):
    monkeypatch.setattr(discord_platform.time, "time", lambda: 1000)
    monkeypatch.setattr(discord_platform.random, "uniform", lambda *args: 0)
    _seed_retry_state(adapter, retry_after_until=retry_after, backoff_until=backoff, retry_attempts=1)
    assert adapter._command_sync_retry_delay(999) == expected


def test_changed_fingerprint_ignores_only_stale_backoff(adapter, monkeypatch):
    monkeypatch.setattr(discord_platform.time, "time", lambda: 1000)
    fingerprint = _seed_retry_state(adapter, retry_after_until=995, backoff_until=4000, retry_attempts=5)
    assert "backoff" in adapter._command_sync_skip_reason(999, fingerprint)
    assert adapter._command_sync_skip_reason(999, "new-fingerprint") is None
    _seed_retry_state(adapter, retry_after_until=1005, backoff_until=4000, retry_attempts=5)
    assert "Discord asked us to wait" in adapter._command_sync_skip_reason(999, "new-fingerprint")


@pytest.mark.asyncio
async def test_failed_drift_attempt_is_throttled(adapter, monkeypatch):
    now = 10000
    monkeypatch.setattr(discord_platform.time, "time", lambda: now)
    _seed_retry_state(adapter)
    fetch = adapter._client.tree.fetch_commands = AsyncMock(side_effect=_RateLimited(30))
    await adapter._maybe_check_command_registry_drift()
    fetch.assert_awaited_once()
    now += 15
    await adapter._maybe_check_command_registry_drift()
    fetch.assert_awaited_once()
    now += discord_platform._DISCORD_COMMAND_DRIFT_CHECK_INTERVAL_SECONDS
    await adapter._maybe_check_command_registry_drift()
    assert fetch.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", ["off", "bulk"])
async def test_drift_check_respects_sync_policy(adapter, monkeypatch, policy):
    _seed_retry_state(adapter)
    fetch = adapter._client.tree.fetch_commands = AsyncMock(return_value=[])
    monkeypatch.setattr(adapter, "_get_discord_command_sync_policy", lambda: policy)
    await adapter._maybe_check_command_registry_drift()
    fetch.assert_not_awaited()


@pytest.mark.asyncio
async def test_concurrent_initializations_sync_once(adapter, monkeypatch):
    _seed_retry_state(adapter)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def sync():
        entered.set()
        await release.wait()
        return {"total": 1, "unchanged": 1, "updated": 0, "recreated": 0, "created": 0, "deleted": 0}

    sync_mock = AsyncMock(side_effect=sync)
    monkeypatch.setattr(adapter, "_safe_sync_slash_commands", sync_mock)
    monkeypatch.setattr(adapter, "_check_command_registry_drift", AsyncMock())
    first = asyncio.create_task(adapter._run_post_connect_initialization())
    await asyncio.wait_for(entered.wait(), timeout=2)
    second = asyncio.create_task(adapter._run_post_connect_initialization(is_rate_limit_retry=True))
    # Let the second initialization reach its first suspension (lock or sync).
    await asyncio.sleep(0)
    release.set()
    try:
        await asyncio.wait_for(asyncio.gather(first, second), timeout=2)
        sync_mock.assert_awaited_once()
    finally:
        for task in (first, second):
            task.cancel()
        await asyncio.gather(first, second, return_exceptions=True)
