"""Card wakes for one chat wait together and leave as one ``[wake digest]`` (t_554dea85).

Every wake goes through the real admission path (``deliver_wake`` -> the adapter's ``handle_message``) and every timed
release through the notifier's own step (``kanban_wake_defer.tick``), on a clock the test turns.
"""
from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace

import pytest
import yaml

from gateway import kanban_wake_defer as defer
from gateway import kanban_wake_freshness as fresh
from gateway.config import Platform
from gateway.run import GatewayRunner
from gateway.session import SessionSource
from gateway.wake import deliver_wake
from gateway.wake_kind import KANBAN, WATCHER, wake_meta
from hermes_constants import get_hermes_home

CHAT, OTHER = "1553876718639390760", "1502228850338435153"


class Adapter:
    def __init__(self) -> None:
        self.handled: list = []
        self.refuse = False

    async def handle_message(self, event):
        if not self.refuse:
            self.handled.append(event)
            event._gateway_accepted = True

    @property
    def texts(self):
        return [e.text for e in self.handled]


def _runner(adapter):
    runner = object.__new__(GatewayRunner)
    runner._running_agents = {}
    runner.adapters = {Platform.DISCORD: adapter}
    runner._delivery_adapter_for = lambda source: adapter
    adapter.gateway_runner = runner
    return runner


def _window(**numbers):
    path = get_hermes_home() / "config.yaml"
    cfg = (yaml.safe_load(path.read_text()) if path.exists() else {}) or {}
    cfg.setdefault("kanban", {}).setdefault("wake_window", {}).update(numbers)
    path.write_text(yaml.safe_dump(cfg))


@pytest.fixture
def rig(monkeypatch):
    now = [1_000_000.0]
    monkeypatch.setattr("time.time", lambda: now[0])
    monkeypatch.setattr(fresh, "read_status", lambda board, tid: None)   # unread: every card counts as live
    adapter = Adapter()
    out = SimpleNamespace(adapter=adapter, runner=_runner(adapter), now=now)

    async def at(seconds):
        now[0] = 1_000_000.0 + seconds
        await defer.tick(out.runner)
        return adapter.texts

    async def wake(card, text=None, *, sub="handback", chat=CHAT, kinds=("completed",), kind=KANBAN, pin=None):
        text = text or f"{card} news"
        source = SessionSource(platform=Platform.DISCORD, chat_id=chat, user_id="117431298246705156", chat_type="group")
        await deliver_wake(adapter, text=text, source=source, wake_kind=kind, metadata={
            **wake_meta(sub=sub, card_id=card), **({"gateway_session_id": pin} if pin else {}),
            fresh.META_KEY: [fresh.card_entry(None, card, kinds, now[0], text)]})

    async def blocked(card, text=None):
        await wake(card, text, sub="needs-input", kinds=("blocked",))

    out.at, out.wake, out.blocked = at, wake, blocked
    return out


def _releases(caplog):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("kanban_wake_window release")]


@pytest.mark.asyncio
async def test_three_events_for_one_chat_leave_as_one_message(rig, caplog):
    caplog.set_level(logging.INFO)
    _window(min_wait=120, per_event=60, max_wait=600)
    await rig.wake("t_aaaaaaa1")
    await rig.at(30)
    await rig.wake("t_aaaaaaa2")
    await rig.at(60)
    await rig.wake("t_aaaaaaa3")
    assert await rig.at(119) == []
    (text,) = await rig.at(120)
    assert text.startswith("[wake digest] 3 more cards need you: t_aaaaaaa1, t_aaaaaaa2, t_aaaaaaa3")
    assert all(f"- t_aaaaaaa{n} (handback): t_aaaaaaa{n} news" in text for n in (1, 2, 3))
    assert "wake budget" not in text   # these did not overflow a budget: they waited for one message
    (line,) = _releases(caplog)
    assert CHAT in line and "events=3 cards=3 oldest_s=120 rule=min " in line


@pytest.mark.asyncio
async def test_min_wait_holds_a_lone_event_and_keeps_its_whole_text(rig):
    _window(min_wait=120, max_wait=600)
    await rig.wake("t_aaaaaaa1", "first line\nsecond line")
    assert await rig.at(119) == []
    assert await rig.at(120) == ["first line\nsecond line"]
    assert await rig.at(900) == ["first line\nsecond line"]


@pytest.mark.asyncio
async def test_a_joining_event_moves_the_release(rig, caplog):
    caplog.set_level(logging.INFO)
    _window(min_wait=120, per_event=60, max_wait=600)
    await rig.wake("t_aaaaaaa1")
    await rig.at(100)
    await rig.wake("t_aaaaaaa2")
    assert await rig.at(159) == []
    assert len(await rig.at(160)) == 1
    assert "rule=per_event " in _releases(caplog)[0]


@pytest.mark.asyncio
async def test_max_wait_ends_a_window_that_events_keep_joining(rig, caplog):
    caplog.set_level(logging.INFO)
    _window(min_wait=120, per_event=60, max_wait=600)
    for n in range(12):   # one every 50 s: per_event alone would never let the message go
        assert await rig.at(n * 50) == []
        await rig.wake(f"t_aaaaaa{n:02d}")
    assert await rig.at(599) == []
    (text,) = await rig.at(600)
    assert text.startswith("[wake digest] 12 more cards")
    assert "events=12 cards=12 oldest_s=600 rule=max " in _releases(caplog)[0]


@pytest.mark.asyncio
async def test_quiet_first_sends_the_first_event_at_once_and_holds_the_next(rig, caplog):
    caplog.set_level(logging.INFO)
    _window(min_wait=120, max_wait=600, quiet_first=600)
    await rig.wake("t_aaaaaaa1")
    assert rig.adapter.texts == ["t_aaaaaaa1 news"]
    await rig.at(30)
    await rig.wake("t_aaaaaaa2")
    assert len(await rig.at(149)) == 1
    assert len(await rig.at(150)) == 2           # the last card message left at 150
    await rig.at(749)
    await rig.wake("t_aaaaaaa3")                 # 599 s quiet: not yet
    assert len(rig.adapter.texts) == 2
    assert len(await rig.at(869)) == 3
    await rig.at(1469)
    await rig.wake("t_aaaaaaa4")                 # 600 s quiet
    assert len(rig.adapter.texts) == 4
    assert [line.split("rule=")[1].split()[0] for line in _releases(caplog)] == [
        "quiet_first", "min", "min", "quiet_first"]


@pytest.mark.asyncio
async def test_a_blocked_worker_goes_at_once_and_takes_the_waiting_with_it(rig, caplog):
    caplog.set_level(logging.INFO)
    _window(min_wait=120, max_wait=600)
    await rig.wake("t_aaaaaaa1")
    await rig.at(10)
    await rig.blocked("t_bbbbbbb1", "worker asks: A or B?")
    (text,) = rig.adapter.texts
    assert "t_aaaaaaa1 news" in text and "worker asks: A or B?" in text
    assert "events=2 cards=2 oldest_s=10 rule=blocked " in _releases(caplog)[0]
    await rig.blocked("t_bbbbbbb2", "worker asks: C?")   # nothing waits: it goes alone, whole
    assert rig.adapter.texts[1:] == ["worker asks: C?"]
    assert len(await rig.at(900)) == 2


@pytest.mark.asyncio
async def test_all_zero_is_the_path_without_a_window(rig, caplog):
    caplog.set_level(logging.INFO)
    _window(min_wait=0, per_event=0, max_wait=0, quiet_first=0)
    for card in ("t_aaaaaaa1", "t_aaaaaaa2", "t_aaaaaaa1"):
        await rig.wake(card)
    assert rig.adapter.texts == ["t_aaaaaaa1 news", "t_aaaaaaa2 news", "t_aaaaaaa1 news"]
    assert not _releases(caplog) and not defer.state_path().exists()


@pytest.mark.asyncio
async def test_a_restart_keeps_the_held_wakes(rig):
    _window(min_wait=120, max_wait=600)
    await rig.wake("t_aaaaaaa1", pin="sess-1")
    await rig.wake("t_aaaaaaa2", pin="sess-1")
    assert rig.adapter.texts == []
    after = Adapter()                            # the next process: only the file is left
    rig.runner, rig.adapter = _runner(after), after
    rig.now[0] += 119
    await defer.tick(rig.runner)
    assert after.texts == []
    rig.now[0] += 1
    await defer.tick(rig.runner)
    (event,) = after.handled
    assert "t_aaaaaaa1 news" in event.text and "t_aaaaaaa2 news" in event.text
    assert event.metadata["gateway_session_id"] == "sess-1" and event.source.chat_id == CHAT
    assert "window" not in json.loads(defer.state_path().read_text())


@pytest.mark.asyncio
async def test_thirteen_cards_leave_as_twelve_and_one_with_no_new_wait(rig, caplog):
    caplog.set_level(logging.INFO)
    _window(min_wait=120, max_wait=600)
    for n in range(13):
        await rig.wake(f"t_aaaaaa{n:02d}")
    await rig.wake("t_aaaaaa00", "t_aaaaaa00 later news")   # a card's events stay on its one line
    first, second = await rig.at(120)
    assert first.startswith("[wake digest] 12 more cards") and "t_aaaaaa00 later news" in first
    assert second == "t_aaaaaa12 news"
    assert ["events=13 cards=12 " in _releases(caplog)[0], "events=1 cards=1 " in _releases(caplog)[1]] == [True, True]


@pytest.mark.asyncio
async def test_a_blocked_card_is_in_the_first_message_of_a_split(rig):
    _window(min_wait=120, max_wait=600, max_cards=2)
    for n in range(3):
        await rig.wake(f"t_aaaaaa{n:02d}")
    await rig.blocked("t_bbbbbbb1", "worker asks")
    first, second = rig.adapter.texts
    assert "worker asks" in first and "2 more cards" in first and "2 more cards" in second


@pytest.mark.asyncio
async def test_one_line_per_card_newest_first_then_also(rig):
    _window(min_wait=120, max_wait=600)
    await rig.wake("t_aaaaaaa1", "oldest", sub="review")
    await rig.wake("t_aaaaaaa1", "older")
    await rig.wake("t_aaaaaaa1", "newest")
    (text,) = await rig.at(120)
    assert [ln for ln in text.splitlines() if ln.startswith("- ")] == [
        "- t_aaaaaaa1 (review, handback, handback): newest; also: older; also: oldest"]


@pytest.mark.asyncio
async def test_a_card_that_closed_while_its_wake_waited_is_dropped(rig, monkeypatch):
    _window(min_wait=120, max_wait=600)
    await rig.wake("t_aaaaaaa1", kinds=("stalled",))
    await rig.wake("t_aaaaaaa2", kinds=("stalled",))
    monkeypatch.setattr(fresh, "read_status", lambda board, tid: "done" if tid == "t_aaaaaaa1" else "running")
    assert await rig.at(120) == ["t_aaaaaaa2 news"]


@pytest.mark.asyncio
async def test_each_chat_has_its_own_window(rig):
    _window(min_wait=120, max_wait=600)
    await rig.wake("t_aaaaaaa1")
    await rig.at(60)
    await rig.wake("t_aaaaaaa2", chat=OTHER)
    assert await rig.at(120) == ["t_aaaaaaa1 news"]
    assert await rig.at(180) == ["t_aaaaaaa1 news", "t_aaaaaaa2 news"]


@pytest.mark.asyncio
async def test_wakes_pinned_to_two_conversations_never_share_a_message(rig):
    """A pinned wake follows its conversation, never a /new; an unpinned one goes with the newest."""
    _window(min_wait=120, max_wait=600)
    await rig.wake("t_aaaaaaa1", pin="before-new")
    await rig.wake("t_aaaaaaa2")
    await rig.wake("t_aaaaaaa3", pin="after-new")
    old, new = await rig.at(120)
    assert old == "t_aaaaaaa1 news"
    assert "t_aaaaaaa2 news" in new and "t_aaaaaaa3 news" in new
    assert [e.metadata["gateway_session_id"] for e in rig.adapter.handled] == ["before-new", "after-new"]


@pytest.mark.asyncio
async def test_a_wake_that_names_no_card_does_not_wait(rig):
    _window(min_wait=120, max_wait=600)
    await deliver_wake(rig.adapter, text="cron result", wake_kind=WATCHER, metadata=wake_meta(name="cron"),
                       source=SessionSource(platform=Platform.DISCORD, chat_id=CHAT, chat_type="group"))
    assert rig.adapter.texts == ["cron result"]


@pytest.mark.asyncio
async def test_a_new_number_counts_at_the_next_release_without_a_restart(rig, caplog):
    caplog.set_level(logging.INFO)
    _window(min_wait=600, max_wait=600)
    await rig.wake("t_aaaaaaa1")
    assert await rig.at(60) == []
    _window(min_wait=45)
    assert len(await rig.at(61)) == 1
    assert " min_wait=45 " in _releases(caplog)[0]
    await rig.wake("t_aaaaaaa2")
    _window(min_wait=0, max_wait=0)             # switched off: what waits goes out
    assert len(await rig.at(62)) == 2


@pytest.mark.asyncio
async def test_a_refused_release_keeps_the_wakes_and_retries(rig):
    _window(min_wait=120, max_wait=600)
    await rig.wake("t_aaaaaaa1")
    rig.adapter.refuse = True
    assert await rig.at(120) == []
    rig.adapter.refuse = False
    assert await rig.at(131) == ["t_aaaaaaa1 news"]


@pytest.mark.asyncio
async def test_a_wake_that_cannot_be_stored_goes_out_at_once(rig, monkeypatch):
    _window(min_wait=120, max_wait=600)

    def full(self):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(defer.PendingWakes, "write", full)
    await rig.wake("t_aaaaaaa1")
    assert rig.adapter.texts == ["t_aaaaaaa1 news"]


@pytest.mark.asyncio
async def test_a_number_that_cannot_be_used_is_its_default(rig):
    _window(min_wait="soon", max_wait=-5, max_cards=0)
    await rig.wake("t_aaaaaaa1")
    assert rig.adapter.texts == ["t_aaaaaaa1 news"]
