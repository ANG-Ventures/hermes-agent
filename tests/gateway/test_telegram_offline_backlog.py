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


def _dated(uid, sent, text, user_id=7, chat_type="private"):
    from datetime import datetime, timezone

    msg = SimpleNamespace(date=datetime.fromtimestamp(sent, tz=timezone.utc), edit_date=None,
                          text=text, caption=None, message_id=uid * 10, chat=SimpleNamespace(id=123, type=chat_type))
    return SimpleNamespace(update_id=uid, effective_message=msg, message=msg,
                           effective_chat=msg.chat, effective_user=SimpleNamespace(id=user_id))


@pytest.mark.parametrize("text,chat_type,stale", [
    ("restart gateway", "private", True),                  # the gateway rewrites this DM text to /restart
    ("Please restart the hermes gateway.", "private", True),
    ("restart hermes", "private", True),
    ("restart gateway", "supergroup", False),              # the rewrite is DM-only: plain text in a group
    ("restart gateway when you can", "private", False),    # not an exact match: plain text
])
def test_natural_language_restart_alias_is_a_backlog_command(text, chat_type, stale):
    adapter = _adapter()
    adapter._backlog_cutoff = time.time() - 10
    assert (adapter._stale_backlog_reason(_dated(1, time.time() - 60, text, chat_type=chat_type)) is not None) is stale


@pytest.mark.parametrize("text,chat_type,stale", [
    ("@MyBot /status", "private", True),        # the dispatch path strips our own handle: a command
    ("@mybot restart gateway", "private", True),
    ("@mybot /stop", "supergroup", True),
    ("@mybot hello there", "supergroup", False),
    ("@otherbot /stop", "supergroup", False),   # someone else's handle is not stripped: plain text
])
def test_own_mention_is_stripped_before_command_classification(text, chat_type, stale):
    adapter = _adapter()
    adapter._bot_username_observed = "mybot"
    adapter._backlog_cutoff = time.time() - 10
    upd = _dated(1, time.time() - 60, text, chat_type=chat_type)
    upd.effective_message.entities = []
    assert (adapter._stale_backlog_reason(upd) is not None) is stale


def test_command_routing_parity_with_the_gateway():
    """The adapter's command decision is the gateway's own: coerce_plaintext_gateway_command, then
    MessageEvent.get_command, over the same texts."""
    from gateway.platforms.base import coerce_plaintext_gateway_command
    from gateway.platforms.event import MessageEvent
    from plugins.platforms.telegram.adapter import _gateway_routes_as_command

    texts = ["/stop", "  /stop", "/stop@bot now", "/ is the root", "/usr/bin x", "restart gateway",
             "Restart the gateway!", "restart hermes", "please restart gateway", "hello", "", "restart gateway now"]
    for text in texts:
        for tg_type, src_type in (("private", "dm"), ("supergroup", "group")):
            ev = MessageEvent(text=text, source=SimpleNamespace(chat_type=src_type))
            coerce_plaintext_gateway_command(ev)
            assert _gateway_routes_as_command(text, tg_type) is bool(ev.get_command()), (text, tg_type)


@pytest.mark.parametrize("sent,text,extra,now,stale", [
    (1_000_000_100, "/stop", {}, 100.9, True),          # same second as the cutoff, default age 0: skipped
    (1_000_000_099, "/stop", {}, 100.9, True),          # earlier second: backlog command
    (1_000_000_101, "/stop", {}, 101.2, False),         # later second: live
    (1_000_000_100, "hello", {}, 100.9, False),         # same-second ordinary text stays live
    (1_000_000_100, "restart gateway", {}, 100.9, True),
    # Positive command age also applies in the cutoff second (Prism c709c7d0b4f8 repro).
    (1_000_000_100, "/stop", {"pending_command_max_age_seconds": 1}, 102.0, True),
    (1_000_000_100, "/stop", {"pending_command_max_age_seconds": 1}, 100.9, False),
    (1_000_000_099, "/stop", {"pending_command_max_age_seconds": 5}, 102.0, False),
])
def test_cutoff_second_boundary_with_frozen_clock(monkeypatch, sent, text, extra, now, stale):
    import plugins.platforms.telegram.adapter as mod

    adapter = _adapter(**extra)
    monkeypatch.setattr(mod.time, "time", lambda: 1_000_000_100.7)
    adapter._mark_backlog_cutoff()
    monkeypatch.setattr(mod.time, "time", lambda: 1_000_000_000 + now)
    assert (adapter._stale_backlog_reason(_dated(5, sent, text)) is not None) is stale


def test_skipped_backlog_command_sends_nothing(monkeypatch):
    """No retry notice: a skipped backlog command (same-second or older) is logged and dropped, never answered."""
    import asyncio
    import plugins.platforms.telegram.adapter as mod

    adapter = _adapter(allow_from=["7"])
    sent = []

    async def fake_send(*a, **k):
        sent.append(a)

    monkeypatch.setattr(adapter, "send", fake_send)
    monkeypatch.setattr(mod.time, "time", lambda: 1_000_000_100.7)
    adapter._mark_backlog_cutoff()
    for uid, at in ((5, 1_000_000_100), (6, 1_000_000_050)):
        assert asyncio.run(adapter._skip_stale_backlog_update(_dated(uid, at, "/restart"))) is True
    assert asyncio.run(adapter._skip_stale_backlog_update(_dated(7, 1_000_000_050, "offline text"))) is False
    assert sent == []
    assert adapter._intake_last_update_id == 6     # skipped updates still feed intake gap tracking
    assert not hasattr(adapter, "_notify_ambiguous_backlog_command")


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


def test_reset_update_ids_after_a_retry_use_the_cutoff_they_were_fetched_under(monkeypatch):
    """Telegram may restart update_ids after a week of no updates: a low id fetched after a 409 retry
    must not inherit an older poller's cutoff because some earlier id was higher."""
    from datetime import datetime, timezone
    import plugins.platforms.telegram.adapter as mod

    clock = {"t": 100.5}
    monkeypatch.setattr(mod.time, "time", lambda: clock["t"])
    adapter = _adapter()
    adapter._mark_backlog_cutoff()                                  # old cutoff 100.5
    adapter._record_updates_received([{"update_id": 900_000}])      # consumed long ago
    adapter._backlog_cutoff_for(900_000)
    clock["t"] = 700_010.5
    adapter._mark_backlog_cutoff()                                  # 409 retry a week later
    adapter._record_updates_received([{"update_id": 100}])          # ids reset; fetched by the new poller
    msg = SimpleNamespace(date=datetime.fromtimestamp(700_000, tz=timezone.utc), edit_date=None,
                          text="/stop", caption=None)
    assert adapter._stale_backlog_reason(SimpleNamespace(update_id=100, effective_message=msg, message=msg)) is not None
    # Unrecorded (e.g. webhook) low id after the reset: the current cutoff, not a range guess.
    assert adapter._stale_backlog_reason(SimpleNamespace(update_id=99, effective_message=msg, message=msg)) is not None


def test_fetch_cutoffs_survive_a_queue_beyond_4096_until_consumed(monkeypatch):
    """Prism dbbedc8b96f8: 5000 live updates fetched under the old cutoff, then a 409 retry moves the
    cutoff. Every one of them keeps its fetch-time cutoff when it is finally dispatched."""
    from datetime import datetime, timezone
    import plugins.platforms.telegram.adapter as mod

    clock = {"t": 100.5}
    monkeypatch.setattr(mod.time, "time", lambda: clock["t"])
    adapter = _adapter(pending_message_max_age_seconds=5)
    adapter._mark_backlog_cutoff()
    clock["t"] = 101.0
    n = 5000
    adapter._record_updates_received([{"update_id": i} for i in range(1, n + 1)])
    clock["t"] = 110.5
    adapter._mark_backlog_cutoff()                       # 409 retry while all 5000 are still queued
    clock["t"] = 111.0
    msg = SimpleNamespace(date=datetime.fromtimestamp(101, tz=timezone.utc), edit_date=None,
                          text="live text", caption=None, chat=SimpleNamespace(type="private"))
    cmd = SimpleNamespace(date=datetime.fromtimestamp(101, tz=timezone.utc), edit_date=None,
                          text="/status", caption=None, chat=SimpleNamespace(type="private"))
    for i in range(1, n + 1):
        m = cmd if i % 2 else msg
        assert adapter._stale_backlog_reason(SimpleNamespace(update_id=i, effective_message=m, message=m)) is None, i
    assert adapter._fetch_cutoffs == {}                  # consumed, nothing left behind


def test_redelivered_update_keeps_its_first_fetch_cutoff(monkeypatch):
    from datetime import datetime, timezone
    import plugins.platforms.telegram.adapter as mod

    clock = {"t": 100.5}
    monkeypatch.setattr(mod.time, "time", lambda: clock["t"])
    adapter = _adapter()
    adapter._mark_backlog_cutoff()
    adapter._record_updates_received([{"update_id": 7}])     # live /status fetched at 105
    clock["t"] = 110.5
    adapter._mark_backlog_cutoff()                            # 409 retry; Telegram serves 7 again
    adapter._record_updates_received([{"update_id": 7}])
    msg = SimpleNamespace(date=datetime.fromtimestamp(105, tz=timezone.utc), edit_date=None,
                          text="/status", caption=None, chat=SimpleNamespace(type="private"))
    assert adapter._stale_backlog_reason(SimpleNamespace(update_id=7, effective_message=msg, message=msg)) is None
    # A later repeat is recorded afresh and consumed by its own dispatch (the stale check runs first).
    adapter._record_updates_received([{"update_id": 7}])
    adapter._stale_backlog_reason(SimpleNamespace(update_id=7, effective_message=msg, message=msg))
    assert adapter._fetch_cutoffs == {}


def test_watcher_adapter_after_a_failed_cold_boot_inherits_the_cutoff(monkeypatch):
    """Startup 409: the cold-boot adapter never polls, and the reconnect watcher builds a fresh adapter with
    is_reconnect=True. It must still treat the offline backlog as backlog, keyed per bot token."""
    from datetime import datetime, timezone
    import plugins.platforms.telegram.adapter as mod

    monkeypatch.setattr(mod, "_PROCESS_COLD_BOOT_CUTOFFS", {}, raising=False)
    clock = {"t": 1000.5}
    monkeypatch.setattr(mod.time, "time", lambda: clock["t"])
    cold = TelegramAdapter(PlatformConfig(enabled=True, token="tok-a", extra={}))
    assert cold._cold_boot_drop_pending(is_reconnect=False) is False
    clock["t"] = 1100.0
    fresh = TelegramAdapter(PlatformConfig(enabled=True, token="tok-a", extra={}))
    assert fresh._cold_boot_drop_pending(is_reconnect=True) is False
    other = TelegramAdapter(PlatformConfig(enabled=True, token="tok-b", extra={}))
    other._cold_boot_drop_pending(is_reconnect=True)

    def upd(sent, text):
        m = SimpleNamespace(date=datetime.fromtimestamp(sent, tz=timezone.utc), edit_date=None,
                            text=text, caption=None, chat=SimpleNamespace(type="private"))
        return SimpleNamespace(update_id=None, effective_message=m, message=m)

    assert fresh._stale_backlog_reason(upd(990, "/restart")) is not None     # offline: not executed
    assert fresh._stale_backlog_reason(upd(990, "offline text")) is None     # offline text still delivered
    assert fresh._stale_backlog_reason(upd(1050, "/status")) is None         # after the cold boot: live
    assert other._stale_backlog_reason(upd(990, "/restart")) is None         # another bot: no inherited cutoff
    assert "tok-a" not in repr(mod._PROCESS_COLD_BOOT_CUTOFFS)


def test_same_second_live_text_is_not_expired_by_a_short_message_age(monkeypatch):
    """Polling starts at 100.8; live text sent at 100.9 is dated 100 and dispatched at 101.1 with a 1 s
    message age limit. It must stay on the live path."""
    from datetime import datetime, timezone
    import plugins.platforms.telegram.adapter as mod

    clock = {"t": 100.8}
    monkeypatch.setattr(mod.time, "time", lambda: clock["t"])
    adapter = _adapter(pending_message_max_age_seconds=1)
    adapter._mark_backlog_cutoff()
    clock["t"] = 101.1
    msg = SimpleNamespace(date=datetime.fromtimestamp(100, tz=timezone.utc), edit_date=None, text="hello", caption=None)
    assert adapter._stale_backlog_reason(SimpleNamespace(update_id=1, effective_message=msg, message=msg)) is None
    old = SimpleNamespace(date=datetime.fromtimestamp(98, tz=timezone.utc), edit_date=None, text="hello", caption=None)
    assert adapter._stale_backlog_reason(SimpleNamespace(update_id=2, effective_message=old, message=old)) is not None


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
