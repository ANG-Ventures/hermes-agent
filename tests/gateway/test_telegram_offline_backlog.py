"""Policy half of the Telegram offline-backlog contract (no network).

The real-polling half lives in ``tests/plugins/test_telegram_offline_backlog_ptb.py``.
Config precedence: ``extra.drop_pending_on_cold_boot`` explicit true drops the cold-boot queue;
unset or false preserves it. A backlog update (dated before the polling session started) is
stale when it is a command older than ``pending_command_max_age_seconds`` (default 0) or any
other message older than ``pending_message_max_age_seconds`` (default 43200; 0 = no limit).
"""

import time
from types import SimpleNamespace

import pytest

from gateway.config import PlatformConfig
from plugins.platforms.telegram.adapter import TelegramAdapter


def _adapter(**extra) -> TelegramAdapter:
    return TelegramAdapter(PlatformConfig(enabled=True, token="test-token", extra=extra))


def _update(age_s: float, text: str = "hi", *, edited_age_s: float | None = None, cutoff_age: float = 10):
    from datetime import datetime, timezone

    now = time.time()
    msg = SimpleNamespace(
        date=datetime.fromtimestamp(now - age_s, tz=timezone.utc),
        edit_date=None if edited_age_s is None else datetime.fromtimestamp(now - edited_age_s, tz=timezone.utc),
        text=text, caption=None)
    return SimpleNamespace(update_id=1, effective_message=msg, message=msg), now - cutoff_age


@pytest.mark.parametrize("extra,age,text,edited,stale", [
    ({}, 60, "hello", None, False),                       # offline text inside the window
    ({}, 13 * 3600, "hello", None, True),                 # past the 12 h default
    ({}, 60, "/restart now", None, True),                 # backlog command
    ({}, 5, "/status", None, False),                      # after the cutoff: live, not backlog
    ({"pending_command_max_age_seconds": 120}, 60, "/status", None, False),
    ({"pending_message_max_age_seconds": 30}, 60, "hello", None, True),
    ({"pending_message_max_age_seconds": 0}, 13 * 3600, "hello", None, False),  # 0 = no age limit
    ({}, 13 * 3600, "hello", 5, False),                   # edited after the cutoff: live
])
def test_stale_backlog_policy(extra, age, text, edited, stale):
    adapter = _adapter(**extra)
    update, cutoff = _update(age, text, edited_age_s=edited)
    adapter._backlog_cutoff = cutoff
    assert adapter._stale_backlog_reason(update) is not None if stale else adapter._stale_backlog_reason(update) is None


@pytest.mark.parametrize("text,stale", [
    ("/ is the root directory", False),   # no command name: the gateway runs it as text
    ("/usr/bin is a path", False),        # get_command rejects names containing '/'
    ("  /stop", True),                    # the gateway strips leading space and runs /stop
    ("/stop@some_bot", True),
])
def test_backlog_command_detection_matches_the_gateway(text, stale):
    adapter = _adapter()
    update, cutoff = _update(60, text)
    adapter._backlog_cutoff = cutoff
    assert (adapter._stale_backlog_reason(update) is not None) is stale


class _Stop(Exception):
    pass


def _dated(uid, sent, text, user_id=7):
    from datetime import datetime, timezone

    msg = SimpleNamespace(date=datetime.fromtimestamp(sent, tz=timezone.utc), edit_date=None,
                          text=text, caption=None, message_id=uid * 10)
    return SimpleNamespace(update_id=uid, effective_message=msg, message=msg,
                           effective_chat=SimpleNamespace(id=123), effective_user=SimpleNamespace(id=user_id))


@pytest.mark.parametrize("sent,text,expect", [
    (1_000_000_100, "/stop", "ambiguous"),   # same second as the cutoff (100.7): skipped, never replayed
    (1_000_000_099, "/stop", "stale"),       # earlier second: plain backlog command
    (1_000_000_101, "/stop", "live"),        # later second: live
    (1_000_000_100, "hello", "live"),        # same-second ordinary text is kept
])
def test_cutoff_second_boundary_with_frozen_clock(monkeypatch, sent, text, expect):
    import plugins.platforms.telegram.adapter as mod

    adapter = _adapter()
    monkeypatch.setattr(mod.time, "time", lambda: 1_000_000_100.7)
    adapter._mark_backlog_cutoff()
    reason = adapter._stale_backlog_reason(_dated(5, sent, text))
    if expect == "live":
        assert reason is None
    else:
        assert reason is not None
        assert reason.startswith(mod._AMBIGUOUS_BACKLOG_COMMAND) is (expect == "ambiguous")


@pytest.mark.parametrize("allowlisted,authorized,sends", [(True, True, 1), (True, False, 0), (False, True, 0)])
def test_ambiguous_command_retry_notice_goes_to_authorized_senders_only(monkeypatch, allowlisted, authorized, sends):
    import asyncio
    import plugins.platforms.telegram.adapter as mod

    adapter = _adapter(**({"allow_from": ["7"]} if allowlisted else {}))
    monkeypatch.setattr(adapter, "_telegram_auth_env_configured", lambda: False)
    monkeypatch.setattr(adapter, "_is_user_authorized_from_message", lambda m: authorized)
    sent = []

    async def fake_send(chat_id, content, reply_to=None, metadata=None):
        sent.append((chat_id, content, reply_to))

    monkeypatch.setattr(adapter, "send", fake_send)
    monkeypatch.setattr(mod.time, "time", lambda: 1_000_000_100.7)
    monkeypatch.setattr(mod, "ApplicationHandlerStop", _Stop)  # conftest may mock telegram.ext
    adapter._mark_backlog_cutoff()
    with pytest.raises(_Stop):
        asyncio.run(adapter._observe_intake_update(_dated(5, 1_000_000_100, "/stop")))
    assert len(sent) == sends
    if sends:
        assert sent[0][0] == "123" and sent[0][2] == "50" and "send it again" in sent[0][1]


def test_plain_stale_command_sends_no_notice(monkeypatch):
    import asyncio
    import plugins.platforms.telegram.adapter as mod

    adapter = _adapter(allow_from=["7"])
    monkeypatch.setattr(adapter, "_is_user_authorized_from_message", lambda m: True)
    sent = []

    async def fake_send(*a, **k):
        sent.append(a)

    monkeypatch.setattr(adapter, "send", fake_send)
    monkeypatch.setattr(mod.time, "time", lambda: 1_000_000_100.7)
    monkeypatch.setattr(mod, "ApplicationHandlerStop", _Stop)  # conftest may mock telegram.ext
    adapter._mark_backlog_cutoff()
    with pytest.raises(_Stop):
        asyncio.run(adapter._observe_intake_update(_dated(5, 1_000_000_050, "/restart")))
    assert sent == []


def test_conflict_retry_keeps_the_cutoff_of_updates_already_fetched(monkeypatch):
    """A live /status fetched by the previous poller but still in PTB's queue when a 409 retry moves
    the cutoff keeps the cutoff it was fetched under; updates fetched after the retry use the new one."""
    from datetime import datetime, timezone
    import plugins.platforms.telegram.adapter as mod

    clock = {"t": 1_000_000_000.5}
    monkeypatch.setattr(mod.time, "time", lambda: clock["t"])
    adapter = _adapter()
    adapter._mark_backlog_cutoff()                       # cold boot at ...000.5
    clock["t"] = 1_000_000_050.0
    adapter._record_updates_received([{"update_id": 41}, {"update_id": 42}])  # live /status fetched at ...050
    clock["t"] = 1_000_000_060.0
    adapter._mark_backlog_cutoff()                       # 409 retry at ...060, update 42 not yet dispatched

    def upd(uid, sent):
        msg = SimpleNamespace(date=datetime.fromtimestamp(sent, tz=timezone.utc), edit_date=None,
                              text="/status", caption=None)
        return SimpleNamespace(update_id=uid, effective_message=msg, message=msg)

    assert adapter._stale_backlog_reason(upd(42, 1_000_000_049)) is None          # fetched live, stays live
    assert adapter._stale_backlog_reason(upd(43, 1_000_000_055)) is not None      # queued during the conflict
    assert adapter._stale_backlog_reason(upd(40, 1_000_000_000)) is not None      # cold-boot backlog stays backlog


def test_no_cutoff_means_nothing_is_backlog():
    adapter = _adapter()
    update, _ = _update(13 * 3600, "/restart")
    assert adapter._backlog_cutoff is None
    assert adapter._stale_backlog_reason(update) is None


@pytest.mark.parametrize("value,drop", [(None, False), (True, True), ("true", True), (False, False), ("off", False)])
def test_cold_boot_config_precedence(value, drop):
    adapter = _adapter() if value is None else _adapter(drop_pending_on_cold_boot=value)
    assert adapter._cold_boot_drop_pending(is_reconnect=False) is drop
    assert adapter._cold_boot_drop_pending(is_reconnect=True) is False
