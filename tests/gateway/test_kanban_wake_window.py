"""Card wakes for one chat wait together and leave as one ``[wake digest]`` (t_554dea85).

Every wake goes through the real admission path (``deliver_wake`` -> the adapter's ``handle_message``) and every timed
release through the window's own pass (``kanban_wake_window.release_due``), on a clock the test turns.
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
from types import SimpleNamespace

import pytest
import yaml

from agent.i18n import t
from gateway import kanban_wake_defer as defer
from gateway import kanban_wake_freshness as fresh
from gateway import kanban_wake_window as window
from gateway import turn_error_pager
from gateway.config import GatewayConfig, Platform
from gateway.run import GatewayRunner
from gateway.run_busy import digest_released_wakes
from gateway.session import SessionSource
from gateway.wake import deliver_wake
from gateway.wake_digest import DIGEST_LINE_KEY
from gateway.wake_kind import KANBAN, WATCHER, wake_meta
from tests.waiting import async_wait_until
from hermes_constants import get_hermes_home

CHAT, OTHER = "1553876718639390760", "1502228850338435153"


class Adapter:
    def __init__(self) -> None:
        self.handled: list = []
        self.refuse = False
        self.refuse_pin = None
        self.slow_chat, self.unblock = None, asyncio.Event()

    async def handle_message(self, event):
        if event.source.chat_id == self.slow_chat:
            await self.unblock.wait()
        if not self.refuse and (self.refuse_pin is None or event.metadata.get("gateway_session_id") != self.refuse_pin):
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
    runner.session_store = SimpleNamespace(current=None)               # the chat's conversation now
    runner.session_store.peek_session_id = lambda _key: runner.session_store.current
    adapter.gateway_runner = runner
    return runner


def _window(**numbers):
    path = get_hermes_home() / "config.yaml"
    cfg = (yaml.safe_load(path.read_text()) if path.exists() else {}) or {}
    cfg.setdefault("kanban", {}).setdefault("wake_window", {}).update(numbers)
    path.write_text(yaml.safe_dump(cfg))


async def _pass(runner):
    """One pass of the window's watch, and the sends it started."""
    await asyncio.gather(*await window.release_due(runner))


@pytest.fixture
def rig(monkeypatch):
    now = [1_000_000.0]
    monkeypatch.setattr("time.time", lambda: now[0])
    monkeypatch.setattr(fresh, "read_status", lambda board, tid: None)   # unread: every card counts as live
    adapter = Adapter()
    out = SimpleNamespace(adapter=adapter, runner=_runner(adapter), now=now)

    async def at(seconds):
        now[0] = 1_000_000.0 + seconds
        await _pass(out.runner)
        return out.adapter.texts

    def restart():
        out.adapter = Adapter()                  # the next process: only the file is left
        out.runner = _runner(out.adapter)

    async def wake(card, text=None, *, sub="handback", chat=CHAT, kinds=("completed",), kind=KANBAN, pin=None, meta=None):
        text = text or f"{card} news"
        source = SessionSource(platform=Platform.DISCORD, chat_id=chat, user_id="117431298246705156", chat_type="group")
        await deliver_wake(out.adapter, text=text, source=source, wake_kind=kind, metadata={
            **wake_meta(sub=sub, card_id=card), **(meta or {}), **({"gateway_session_id": pin} if pin else {}),
            fresh.META_KEY: [fresh.card_entry(None, card, kinds, now[0], text)]})

    async def blocked(card, text=None, **kw):
        await wake(card, text, sub="needs-input", kinds=("blocked",), **kw)

    out.at, out.wake, out.blocked, out.restart = at, wake, blocked, restart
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
    rig.restart()
    assert await rig.at(119) == []
    await rig.at(120)
    (event,) = rig.adapter.handled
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
    """A pinned wake follows its conversation, never a /new; an unpinned one goes with the current one's."""
    _window(min_wait=120, max_wait=600)
    rig.runner.session_store.current = "after-new"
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


def _notifier_text(card, status, *facts):
    """A wake's text as the notifier builds it (``kanban_watchers``): the status, what the event says, the guidance."""
    head = t("gateway.kanban.wake.message", task_id=card, status=t(f"gateway.kanban.wake.{status}"), title=f"{card} title",
             assignee="daedalus", board="default")
    return "\n".join([head, *facts]) + "\n\n" + t("gateway.kanban.wake.guidance")


@pytest.mark.asyncio
async def test_a_combined_wake_says_all_it_says_alone(rig):
    """Prism 2af0fa818d3f: the combined line kept the status header and lost the PR, the reason and what to do."""
    review = _notifier_text(
        "t_aaaaaaa1", "review_requested", t("gateway.kanban.wake.review_detail", reason="PR #42: fix the schema mismatch"),
        "Handed back for review but the PR cannot land (checks red: lint). Fix the PR before the merge pass.")
    done = _notifier_text("t_aaaaaaa2", "completed", t("gateway.kanban.wake.handoff", summary="shipped the parser, 14 tests"),
                          "It was the last blocker of t_ccccccc1 [ready]; those children are now unblocked: arm or dispatch them.")
    _window(min_wait=120, max_wait=600)
    await rig.wake("t_aaaaaaa1", review, sub="review", kinds=("review_requested",))
    assert await rig.at(120) == [review]                              # alone
    await rig.wake("t_aaaaaaa1", review, sub="review", kinds=("review_requested",))
    await rig.wake("t_aaaaaaa2", done)
    combined = (await rig.at(240))[1]
    lines = {ln[2:12]: ln for ln in combined.splitlines() if ln.startswith("- ")}
    for card, alone in (("t_aaaaaaa1", review), ("t_aaaaaaa2", done)):
        said = [ln for ln in alone.splitlines() if ln and ln != t("gateway.kanban.wake.guidance")]
        assert [ln for ln in said if ln not in lines[card]] == []
    assert "PR #42: fix the schema mismatch" in lines["t_aaaaaaa1"]


@pytest.mark.asyncio
async def test_a_deadman_page_behind_another_wake_of_its_card_keeps_its_text(rig):
    """Prism dbf3cea496dc: the busy queue drops a repeated page's text; here no other turn carries it."""
    _window(min_wait=120, max_wait=600)
    await rig.wake("t_aaaaaaa1", "handed off for review", sub="review", kinds=("review_requested",))
    await rig.wake("t_aaaaaaa1", "Escalate PR #42 to the operator now", sub="deadman-failsafe",
                   meta={"wake_name": "kanban review deadman"})
    (text,) = await rig.at(120)
    assert "Escalate PR #42 to the operator now" in text and "handed off for review" in text


@pytest.mark.asyncio
async def test_a_line_its_producer_built_leads_and_the_whole_text_follows(rig):
    _window(min_wait=120, max_wait=600)
    await rig.wake("t_aaaaaaa1", "Card one. Reason: held. Rebase it first.", meta={DIGEST_LINE_KEY: "o/r#7: held."})
    await rig.wake("t_aaaaaaa2")
    (text,) = await rig.at(120)
    assert "- t_aaaaaaa1 (handback): o/r#7: held. · Card one. Reason: held. Rebase it first." in text


@pytest.mark.asyncio
async def test_the_give_up_clock_starts_at_the_first_refusal(rig, monkeypatch):
    """Prism cf17701e6bb8: a wake that sat through a stopped gateway was deleted at its first refusal."""
    paged = []
    monkeypatch.setattr(turn_error_pager, "page_dropped_wake", lambda event, *_a: paged.append(event.text))
    day = window.GIVE_UP_S
    _window(min_wait=120, max_wait=600)
    await rig.wake("t_aaaaaaa1")
    rig.restart()
    rig.adapter.refuse = True
    await rig.at(day + 3600)                                          # the first refusal
    rig.restart()                                                     # the clock is on disk
    rig.adapter.refuse = True
    await rig.at(2 * day + 3600)
    assert paged == []
    rig.adapter.refuse = False
    assert await rig.at(2 * day + 3620) == ["t_aaaaaaa1 news"]
    rig.adapter.refuse = True
    await rig.wake("t_aaaaaaa2")
    await rig.at(3 * day)
    await rig.at(4 * day + 1)
    assert paged == ["t_aaaaaaa2 news"]
    rig.adapter.refuse = False
    assert await rig.at(5 * day) == ["t_aaaaaaa1 news"]


@pytest.mark.asyncio
async def test_the_gateway_start_goes_on_with_the_window_when_the_notifier_is_off(rig, monkeypatch):
    """Prism 13575d230fc5: only the notifier's tick resumed the window, and ``notify_in_gateway: false`` ends it."""
    monkeypatch.setattr(window, "POLL_S", 0.01)
    _window(min_wait=120, max_wait=600)
    await rig.wake("t_aaaaaaa1")
    rig.runner._draining = True                                       # the old process's watch ends
    rig.restart()
    runner = rig.runner
    runner.config, runner._failed_platforms = GatewayConfig(), {}
    spawned = []
    monkeypatch.setattr(runner, "_spawn_supervised", lambda _factory, name, **_kw: spawned.append(name))
    monkeypatch.setattr(runner, "_spawn_reconnect_watcher", lambda: None)
    monkeypatch.setattr(runner, "_start_owner_watchers", lambda: None)
    monkeypatch.setattr(runner, "_checkout_admission_gate", lambda: None)
    monkeypatch.setattr("gateway.dependency_generation_exit.arm_dependency_generation_watcher", lambda _runner: None)
    runner._start_spawn_background_watchers()                         # no watcher body runs, the notifier's included
    assert "kanban_notifier_watcher" in spawned
    rig.now[0] += 120
    await async_wait_until(lambda: rig.adapter.texts, timeout=5, what="the held wake")
    assert rig.adapter.texts == ["t_aaaaaaa1 news"]


@pytest.mark.asyncio
async def test_a_conversation_that_refuses_does_not_stop_a_blocked_wake_of_another(rig):
    """Prism 5e70c55eb46f."""
    _window(min_wait=120, max_wait=600)
    rig.adapter.refuse_pin = "A"
    await rig.wake("t_aaaaaaa1", pin="A")
    await rig.wake("t_aaaaaaa2", pin="C")
    await rig.blocked("t_bbbbbbb1", "worker asks", pin="B")
    assert rig.adapter.texts == ["worker asks", "t_aaaaaaa2 news"]    # blocked first, and C is not stopped either
    assert len(await rig.at(9)) == 2
    rig.adapter.refuse_pin = None
    assert (await rig.at(10))[2:] == ["t_aaaaaaa1 news"]


@pytest.mark.asyncio
async def test_a_refused_blocked_wake_is_tried_again_without_a_new_wait(rig):
    _window(min_wait=120, max_wait=600)
    rig.adapter.refuse = True
    await rig.blocked("t_bbbbbbb1", "worker asks")
    rig.adapter.refuse = False
    assert await rig.at(9) == []
    assert await rig.at(10) == ["worker asks"]


@pytest.mark.asyncio
async def test_min_wait_zero_lets_everything_go_whatever_the_other_numbers_say(rig):
    """Prism 78b34076ce2a: the off switch."""
    _window(min_wait=600, per_event=60, max_wait=1200, quiet_first=0)
    await rig.wake("t_aaaaaaa1")
    await rig.wake("t_aaaaaaa2")
    await rig.wake("t_aaaaaaa3", chat=OTHER)
    assert await rig.at(1) == []
    _window(min_wait=0)
    assert len(await rig.at(1)) == 2
    assert not defer._state(rig.runner).window


@pytest.mark.asyncio
async def test_a_wake_delivered_directly_counts_for_quiet_first(rig):
    """Prism 47f99eedc26f."""
    _window(min_wait=0, max_wait=600, quiet_first=600)
    await rig.wake("t_aaaaaaa1")                                      # no window: straight to the chat
    _window(min_wait=120)
    await rig.at(599)
    await rig.wake("t_aaaaaaa2")
    assert rig.adapter.texts == ["t_aaaaaaa1 news"]
    await rig.wake("t_aaaaaaa3", chat=OTHER)                          # this chat got none
    assert rig.adapter.texts == ["t_aaaaaaa1 news", "t_aaaaaaa3 news"]


@pytest.mark.asyncio
async def test_a_slow_chat_does_not_hold_up_another_ones_release(rig, monkeypatch):
    """Prism 2926fe49d191: the watch waited up to 30 s for the slow send."""
    monkeypatch.setattr(window, "POLL_S", 0.01)
    _window(min_wait=120, max_wait=600)
    rig.adapter.slow_chat = CHAT
    await rig.wake("t_aaaaaaa1")
    rig.now[0] += 120
    await async_wait_until(lambda: defer._state(rig.runner).window_sends, timeout=5, what="the slow send")
    await rig.wake("t_aaaaaaa2", chat=OTHER)
    rig.now[0] += 120
    await async_wait_until(lambda: rig.adapter.texts, timeout=5, what="the other chat's release")
    assert rig.adapter.texts == ["t_aaaaaaa2 news"]
    rig.adapter.unblock.set()
    await async_wait_until(lambda: len(rig.adapter.texts) == 2, timeout=5, what="the slow chat's release")


@pytest.mark.asyncio
async def test_the_watch_writes_what_a_full_disk_kept_from_the_file(rig, monkeypatch):
    """With the notifier off no tick does it, and the next boot would send the wake again."""
    monkeypatch.setattr(window, "POLL_S", 0.01)
    _window(min_wait=120, max_wait=600)
    await rig.wake("t_aaaaaaa1")
    replace, full = defer.os.replace, [True]

    def on_a_full_disk(*args):
        if full[0]:
            raise OSError(28, "No space left on device")
        return replace(*args)
    monkeypatch.setattr(defer.os, "replace", on_a_full_disk)
    rig.now[0] += 120
    await async_wait_until(lambda: rig.adapter.texts, timeout=5, what="the release")
    assert "window" in json.loads(defer.state_path().read_text())
    full[0] = False
    await async_wait_until(lambda: "window" not in json.loads(defer.state_path().read_text()), timeout=5, what="the write")


@pytest.mark.asyncio
async def test_the_give_up_and_retry_clocks_start_when_the_chat_refuses(rig, monkeypatch):
    """Prism 6f7fc633b225, 4639a302b787: they started before the attempt, so a slow refusal cut both short."""
    paged = []
    monkeypatch.setattr(turn_error_pager, "page_dropped_wake", lambda event, *_a: paged.append(event.text))
    _window(min_wait=120, max_wait=600)
    await rig.wake("t_aaaaaaa1")
    slow = [60]

    async def refuse_slowly(event):
        rig.now[0] += slow[0]
    take, rig.adapter.handle_message = rig.adapter.handle_message, refuse_slowly
    await rig.at(120)                                                 # refused at 180
    store = defer._state(rig.runner)
    assert store.window[0][window.REFUSED_AT] == 1_000_180.0
    assert store.window[0][window.TRIED_AT] == 1_000_180.0
    slow[0] = 0
    await rig.at(180 + window.GIVE_UP_S)                              # not over: 24 h from 120 are
    assert paged == []
    rig.adapter.handle_message = take
    assert await rig.at(200 + window.GIVE_UP_S) == ["t_aaaaaaa1 news"]


SUB = {"task_id": "t_ddddddd1", "platform": "discord", "chat_id": CHAT}


async def _defer(runner, task):
    await defer.record(runner, board=None, sub={**SUB, "task_id": task}, sub_profile=None, cursor=1, kinds=["blocked"],
                       text="asks", reason="load", owner="human:apollo", home_sid=None, session_key="", event_ts=0)


def _on_disk():
    data = json.loads(defer.state_path().read_text())
    return sorted(r["task_id"] for r in data["pending"].values()), [r["text"] for r in data.get("window", ())]


@pytest.fixture
def unreadable(rig, monkeypatch):
    """A window wake and a deferred wake on disk, and a new gateway process that cannot read them for ``left`` tries."""
    left = [1]
    read = defer.Path.read_text

    def read_text(path, *args, **kwargs):
        if path == defer.state_path() and left[0]:
            left[0] -= 1
            raise OSError(5, "Input/output error")
        return read(path, *args, **kwargs)

    async def boot(tries):
        _window(min_wait=120, max_wait=600)
        await rig.wake("t_aaaaaaa1")
        await _defer(rig.runner, "t_ddddddd1")
        rig.runner._draining = True                                   # the old process's watch ends
        rig.restart()
        monkeypatch.setattr(defer.Path, "read_text", read_text)
        left[0] = tries
        window.resume(rig.runner)                                     # as the gateway's start does
        return left
    return boot


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["window", "deferred"])
async def test_one_failed_read_at_the_start_loses_no_wake(rig, unreadable, first):
    """Prism c0abbb1fb456: the store went on empty, and its next write erased every wake on disk."""
    await unreadable(1)
    if first == "window":
        await rig.wake("t_aaaaaaa2")
        assert _on_disk() == (["t_ddddddd1"], ["t_aaaaaaa1 news", "t_aaaaaaa2 news"])
    await _defer(rig.runner, "t_ddddddd2")
    assert _on_disk() == (["t_ddddddd1", "t_ddddddd2"],
                          ["t_aaaaaaa1 news"] + ["t_aaaaaaa2 news"] * (first == "window"))


@pytest.mark.asyncio
async def test_the_file_is_never_written_while_it_cannot_be_read(rig, unreadable, monkeypatch):
    monkeypatch.setattr(window, "POLL_S", 0.01)
    left = await unreadable(10**9)
    before = defer.state_path().read_bytes()
    await rig.wake("t_aaaaaaa2")
    assert rig.adapter.texts == ["t_aaaaaaa2 news"]                   # it cannot be stored, so it does not wait
    with pytest.raises(OSError):                                      # the notifier keeps the event
        await _defer(rig.runner, "t_ddddddd2")
    with pytest.raises(OSError):
        defer._state(rig.runner).write()
    assert defer.state_path().read_bytes() == before
    left[0] = 0                                                       # the watch reads it, with no notifier and no wake
    rig.now[0] += 120
    await async_wait_until(lambda: len(rig.adapter.texts) == 2, timeout=5, what="the held wake")
    assert rig.adapter.texts[1] == "t_aaaaaaa1 news"
    assert list(defer._state(rig.runner).rows.values())[0]["task_id"] == "t_ddddddd1"


@pytest.mark.asyncio
async def test_a_damaged_file_is_kept_beside_the_new_one(rig):
    path = defer.state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"pending": {"a"')
    _window(min_wait=120, max_wait=600)
    await rig.wake("t_aaaaaaa1")
    assert _on_disk() == ([], ["t_aaaaaaa1 news"])
    (kept,) = path.parent.glob("*.damaged-*")
    assert kept.read_text() == '{"pending": {"a"'
    path.write_text("[")                                              # again, in the same second
    defer.PendingWakes(path)
    assert sorted(p.read_text() for p in path.parent.glob("*.damaged-*")) == ["[", '{"pending": {"a"']


@pytest.mark.asyncio
@pytest.mark.parametrize("at_once", [False, True])
async def test_the_watch_stays_until_the_last_write_is_done(rig, monkeypatch, at_once):
    """Prism 7316d10a06fc: the wake leaves memory before the file, and a watch that looked in between ended."""
    monkeypatch.setattr(window, "POLL_S", 0.01)
    _window(min_wait=120, max_wait=600)
    replace, writing, fail = defer.os.replace, threading.Event(), threading.Event()

    def slow_then_full(*args):
        if not rig.adapter.texts or fail.is_set():
            return replace(*args)
        writing.set()
        fail.wait(5)
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(defer.os, "replace", slow_then_full)
    if at_once:
        sent = asyncio.ensure_future(rig.blocked("t_aaaaaaa1"))
    else:
        await rig.wake("t_aaaaaaa1")
        rig.now[0] += 120
    await async_wait_until(writing.is_set, timeout=5, what="the last write")
    await asyncio.sleep(0.1)                                          # the watch looks many times
    fail.set()
    if at_once:
        await sent
    await async_wait_until(lambda: not _on_disk()[1], timeout=5, what="the write again")
    assert len(rig.adapter.texts) == 1


@pytest.mark.asyncio
async def test_only_the_guidance_paragraph_goes_not_a_quote_of_it(rig):
    """Prism acf325d1617c."""
    guidance = t("gateway.kanban.wake.guidance")
    quoted = _notifier_text("t_aaaaaaa1", "completed", f"Result: the wake says '{guidance}' twice")
    _window(min_wait=120, max_wait=600)
    await rig.wake("t_aaaaaaa1", quoted)
    await rig.wake("t_aaaaaaa2", _notifier_text("t_aaaaaaa2", "blocked") + "\n(deferred 3m under load)")
    (text,) = await rig.at(120)
    one, two = [ln for ln in text.splitlines() if ln.startswith("- ")]
    assert one.endswith(f"Result: the wake says '{guidance}' twice")
    assert guidance not in two and two.endswith("(deferred 3m under load)")


async def _digest(rig, *wakes):
    """The combined message of *wakes* (card, text), as the window releases it now."""
    before = len(rig.adapter.handled)
    for card, text in wakes:
        await rig.wake(card, text)
    await rig.at(rig.now[0] - 1_000_000.0 + 120)
    (event,) = rig.adapter.handled[before:]
    return event


@pytest.mark.asyncio
async def test_two_queued_digests_that_name_one_card_keep_both_its_texts(rig):
    """Prism dce53bd1a16a, its repro: the first digest's text for a shared card erased the later one's."""
    _window(min_wait=120, max_wait=600)
    first = await _digest(rig, ("t_aaaaaaa1", "handed off"), ("t_aaaaaaa2", "b news"))
    second = await _digest(rig, ("t_aaaaaaa1", "Task t_aaaaaaa1\nResult: PR #42 is blocked on lint"), ("t_aaaaaaa3", "c news"))
    third = await _digest(rig, ("t_aaaaaaa1", "handed off"), ("t_aaaaaaa3", "c news"))
    (digest,) = digest_released_wakes([first, second, third])
    assert [ln for ln in digest.text.splitlines() if ln.startswith("- ")] == [
        "- t_aaaaaaa1 (handback, handback, handback): handed off; also: Task t_aaaaaaa1 · Result: PR #42 is blocked on lint",
        "- t_aaaaaaa2 (handback): b news", "- t_aaaaaaa3 (handback, handback): c news"]


@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["filter_event", "_combined"])
async def test_a_release_that_fails_before_the_chat_is_asked_is_a_refusal(rig, monkeypatch, step):
    """Prism af26a584432b: no ``refused_at``, so it waited ``min_wait`` again and was never given up."""
    paged, broken = [], [True]
    monkeypatch.setattr(turn_error_pager, "page_dropped_wake", lambda event, *_a: paged.append(event.text))
    works = getattr(window, step)

    def fails(arg, **kwargs):
        if broken[0] and (step == "_combined" or arg.metadata["card_id"].startswith("t_bbbbbbb")):
            raise RuntimeError("cannot check")
        return works(arg, **kwargs)
    monkeypatch.setattr(window, step, fails)
    _window(min_wait=120, max_wait=600)
    await rig.wake("t_bbbbbbb1")
    await rig.blocked("t_bbbbbbb2", "worker asks")
    assert rig.adapter.texts == []
    assert [r[window.REFUSED_AT] for r in defer._state(rig.runner).window] == [1_000_000.0] * 2
    broken[0] = False
    assert await rig.at(9) == []
    (text,) = await rig.at(10)                                        # not after a new min_wait
    assert "worker asks" in text and "t_bbbbbbb1 news" in text

    broken[0] = True
    await rig.wake("t_bbbbbbb1")
    await rig.blocked("t_bbbbbbb2", "worker asks")
    if step == "filter_event":                                        # it stops no other wake of its chat
        await rig.blocked("t_aaaaaaa1", "another asks")
        assert rig.adapter.texts[1:] == ["another asks"]
    await rig.at(20 + window.GIVE_UP_S)
    assert sorted(paged) == ["t_bbbbbbb1 news", "worker asks"]
    assert not defer._state(rig.runner).window


@pytest.mark.asyncio
@pytest.mark.parametrize("tries", [1, 3])
async def test_a_restart_does_not_cut_the_retry_wait_short(rig, tries):
    """Prism 81c9386d7afe: the deadline was in memory only, so a boot asked the chat again at once."""
    _window(min_wait=120, max_wait=600)
    await rig.wake("t_aaaaaaa1")
    rig.adapter.refuse = True
    for n in range(tries):
        await rig.at(120 + 10 * n)
    last = 120 + 10 * (tries - 1)
    rig.restart()
    assert await rig.at(last + 2) == []
    assert await rig.at(last + 9) == []
    assert await rig.at(last + 10) == ["t_aaaaaaa1 news"]


@pytest.mark.asyncio
async def test_a_stalled_write_holds_up_no_other_chat(rig, monkeypatch):
    """Prism 7f7577fd808c: the watch waited for the write of what left before it looked for more due wakes."""
    monkeypatch.setattr(window, "POLL_S", 0.01)
    monkeypatch.setattr(fresh, "read_status", lambda board, tid: "done" if tid == "t_aaaaaaa2" else "running")
    _window(min_wait=120, max_wait=600)
    await rig.wake("t_aaaaaaa1")
    rig.now[0] += 60
    await rig.wake("t_aaaaaaa2", chat=OTHER, kinds=("stalled",))      # closed: its row leaves the file too
    await rig.wake("t_aaaaaaa3", chat=OTHER)
    replace, tries, stalled, go_on = defer.os.replace, [], threading.Event(), threading.Event()

    def fail_then_stall(*args):
        tries.append(args)
        if len(tries) == 1:
            raise OSError(28, "No space left on device")
        stalled.set()
        go_on.wait(20)
        return replace(*args)
    monkeypatch.setattr(defer.os, "replace", fail_then_stall)
    try:
        rig.now[0] += 60
        await async_wait_until(stalled.is_set, timeout=5, what="the write that stalls")
        assert rig.adapter.texts == ["t_aaaaaaa1 news"]
        rig.now[0] += 60
        await async_wait_until(lambda: len(rig.adapter.texts) == 2, timeout=5, what="the other chat's release")
        assert rig.adapter.texts[1] == "t_aaaaaaa3 news"
    finally:
        go_on.set()
    await async_wait_until(lambda: not _on_disk()[1], timeout=5, what="the write")


@pytest.mark.asyncio
async def test_an_unpinned_wake_does_not_join_a_closed_conversation(rig):
    """Prism 11314b3c5ea3: it went with the newest pin, and was dropped with that pin's message after a /new."""
    _window(min_wait=120, max_wait=600)
    rig.runner.session_store.current = "A"
    await rig.wake("t_aaaaaaa1", pin="A")
    rig.runner.session_store.current = "B"                             # /new
    await rig.wake("t_aaaaaaa2")
    await rig.wake("t_aaaaaaa3")
    await rig.at(120)
    closed, live = rig.adapter.handled
    assert (closed.text, closed.metadata["gateway_session_id"]) == ("t_aaaaaaa1 news", "A")
    assert "t_aaaaaaa2 news" in live.text and "t_aaaaaaa3 news" in live.text
    assert "gateway_session_id" not in live.metadata


@pytest.mark.asyncio
async def test_a_wake_that_cannot_be_rebuilt_is_paged_when_it_is_given_up(rig, monkeypatch):
    """Prism a900f1036acb: its event is what cannot be built, so the page had no chat and was not sent."""
    pages = []
    monkeypatch.setattr(turn_error_pager, "_dispatch", lambda args, _key: pages.append(" ".join(args)))
    monkeypatch.setattr(turn_error_pager, "_open_episodes", {})
    _window(min_wait=120, max_wait=600)
    await rig.wake("t_aaaaaaa1")
    defer._state(rig.runner).window[0]["event"]["message_type"] = "obsolete-type"
    await rig.at(120)
    assert pages == [] and len(defer._state(rig.runner).window) == 1
    await rig.at(121 + window.GIVE_UP_S)
    (page,) = pages
    assert f"discord:{CHAT}" in page and "t_aaaaaaa1" in page
    assert not defer._state(rig.runner).window


@pytest.mark.asyncio
async def test_a_failed_conversation_lookup_stops_no_wake(rig):
    """Prism e572cd5b2bd1: it ended the release before anything was sent, at every retry."""
    def unreadable(_key):
        raise OSError(5, "Input/output error")
    rig.runner.session_store.peek_session_id = unreadable
    _window(min_wait=120, max_wait=600)
    await rig.wake("t_aaaaaaa1", pin="A")
    await rig.wake("t_aaaaaaa2")
    assert await rig.at(120) == ["t_aaaaaaa1 news", "t_aaaaaaa2 news"]


@pytest.mark.asyncio
async def test_any_release_that_fails_is_given_up_after_a_day(rig, monkeypatch):
    paged = []
    monkeypatch.setattr(turn_error_pager, "page_dropped_wake", lambda event, *_a: paged.append(event.text))

    def broken(*_a):
        raise RuntimeError("cannot group")
    monkeypatch.setattr(window, "_batches", broken)
    _window(min_wait=120, max_wait=600)
    await rig.wake("t_aaaaaaa1")
    await rig.at(120)
    await rig.at(121 + window.GIVE_UP_S)
    assert paged == ["t_aaaaaaa1 news"] and not defer._state(rig.runner).window


@pytest.mark.asyncio
async def test_a_wake_refused_before_the_last_try_was_kept_is_not_held_again(rig):
    """Prism e7311aa2f039: a row of the version before has ``refused_at`` only."""
    _window(min_wait=120, max_wait=600)
    rig.adapter.refuse = True
    await rig.blocked("t_bbbbbbb1", "worker asks")
    del defer._state(rig.runner).window[0][window.TRIED_AT]
    rig.adapter.refuse = False
    assert await rig.at(9) == []
    assert await rig.at(10) == ["worker asks"]
