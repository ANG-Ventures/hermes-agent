"""Watch-pattern notifications vs a busy session's pending queue (t_469a7ef8). Since t_fae510f4 wakes
(watch notices included) fill their own budget, _BUSY_QUEUE_MAX_SYSTEM, not the person's cap.

2026-11-18: a busy Discord session sat at its 32-item queue cap for hours. Its one refused
watch event was requeued and re-injected every ~2 s watcher tick (524 "injecting" lines, each
followed by a drop), and kanban failsafe wakes were dropped at the cap with WakeNotAccepted.
"""

import queue
import re
from types import SimpleNamespace

import pytest

import gateway.run_notifications as rn
from gateway.config import GatewayConfig, Platform
from gateway.platforms.event import MessageEvent
from gateway.run import GatewayRunner
from gateway.run_busy import WATCH_NOTIFICATION_META
from gateway.session import SessionSource, build_session_key

SOURCE = SessionSource(platform=Platform.TELEGRAM, chat_id="123", user_id="123", chat_type="dm")
KEY = build_session_key(SOURCE)


def _runner(monkeypatch, tmp_path):
    (tmp_path / "config.yaml").write_text("display:\n  background_process_notifications: all\n")
    import gateway.run as gateway_run
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    runner = GatewayRunner(GatewayConfig())
    runner.session_store._entries[KEY] = SimpleNamespace(origin=SOURCE)
    injected = []

    async def handle_message(event):  # the session is mid-turn: every event takes the busy queue
        injected.append(event)
        runner._queue_or_replace_pending_event(KEY, event)

    adapter = SimpleNamespace(_pending_messages={}, handle_message=handle_message, send=None)
    runner.adapters[Platform.TELEGRAM] = adapter
    runner._delivery_adapter_for = lambda source: adapter
    return runner, adapter, injected


def _queued(runner, adapter):
    return [e for e in [adapter._pending_messages.get(KEY), *(runner._overflow_queue(KEY) or ())] if e is not None]


def _watch(proc="proc_a", n=0):
    return {"type": "watch_match", "session_id": proc, "session_key": KEY, "pattern": "MATCH",
            "command": "chatty", "output": f"MATCH {n}\n", "suppressed": 0}


def _event(text, *, internal=True, watch=False):
    meta = {WATCH_NOTIFICATION_META: True} if watch else {}
    return MessageEvent(text=text, source=SOURCE, internal=internal, metadata=meta)


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.mark.asyncio
async def test_process_emitting_500_matches_in_10s_queues_a_bounded_number(monkeypatch, tmp_path):
    """Real producer (ProcessRegistry._check_watch_patterns) + real gateway drain, 2 s ticks."""
    import terminal_backends.process_registry as pr
    registry = pr.ProcessRegistry()
    session = pr.ProcessSession(id="proc_chatty", command="chatty", session_key=KEY, watch_patterns=["MATCH"])
    clock = _Clock()
    monkeypatch.setattr(pr.time, "time", clock)
    monkeypatch.setattr(rn.time, "monotonic", clock)
    runner, adapter, injected = _runner(monkeypatch, tmp_path)
    for i in range(500):  # 500 matching lines over 10 s, drained every 2 s like the watcher loop
        registry._check_watch_patterns(session, f"MATCH line {i}\n")
        clock.now += 0.02
        if i % 100 == 99:
            await runner._drain_watch_notifications(registry.completion_queue)
    watch_queued = [e for e in _queued(runner, adapter) if e.metadata.get(WATCH_NOTIFICATION_META)]
    assert 1 <= len(watch_queued) <= runner._BUSY_QUEUE_MAX_WATCH
    assert len(injected) <= runner._WATCH_ROUTE_MAX_PER_WINDOW


@pytest.mark.asyncio
async def test_watch_flood_from_many_processes_is_rate_limited_and_folded(monkeypatch, tmp_path):
    clock = _Clock()
    monkeypatch.setattr(rn.time, "monotonic", clock)
    runner, adapter, injected = _runner(monkeypatch, tmp_path)
    q = queue.Queue()
    for n in range(500):
        q.put(_watch(f"proc_{n % 50}", n))
    for _ in range(5):  # 10 s of 2 s ticks
        await runner._drain_watch_notifications(q)
        clock.now += 2
    assert len(injected) == runner._WATCH_ROUTE_MAX_PER_WINDOW
    assert q.qsize() == 50 - runner._WATCH_ROUTE_MAX_PER_WINDOW  # one folded event per held process
    held = [q.get_nowait() for _ in range(q.qsize())]
    injected_folds = sum(int(m) for e in injected for m in re.findall(r"\((\d+) earlier matches", e.text))
    assert sum(e["suppressed"] for e in held) + len(held) + injected_folds + len(injected) == 500


@pytest.mark.asyncio
async def test_refused_watch_event_is_not_retried_every_tick(monkeypatch, tmp_path):
    """The 2026-11-18 shape: queue full of other wakes, the same watch event re-injected each tick."""
    clock = _Clock()
    monkeypatch.setattr(rn.time, "monotonic", clock)
    runner, adapter, injected = _runner(monkeypatch, tmp_path)
    for n in range(runner._BUSY_QUEUE_MAX_SYSTEM):
        runner._queue_or_replace_pending_event(KEY, _event(f"[kanban wake] t_{n}"))
    q = queue.Queue()
    q.put(_watch())
    for _ in range(30):  # 60 s of 2 s ticks
        await runner._drain_watch_notifications(q)
        clock.now += 2
    assert len(injected) <= 3  # t=0, 30, 60 at most -- not 30
    assert q.qsize() == 1  # still held for when the queue drains, not lost


@pytest.mark.asyncio
async def test_refused_completion_logs_once_per_minute_with_a_count(monkeypatch, tmp_path, caplog):
    """t_b3a7666c (2026-12-07): one completion refused at the cap was re-offered at the producer's 2 s
    poll, 305 "injecting" + "Dropping busy-mode follow-up" pairs in 24 min. Only the log is limited:
    every lap still attempts admission and is refused exactly as before, and it delivers once the
    queue has room."""
    import logging
    clock = _Clock()
    monkeypatch.setattr(rn.time, "monotonic", clock)
    runner, adapter, injected = _runner(monkeypatch, tmp_path)
    for n in range(runner._BUSY_QUEUE_MAX_SYSTEM):
        runner._queue_or_replace_pending_event(KEY, _event(f"[kanban wake] t_{n}"))
    evt = {"type": "completion", "session_id": "proc_a", "session_key": KEY, "exit_code": 0, "output": "done"}
    caplog.set_level(logging.INFO, logger="gateway.run")
    # t_fae510f4: a full wake budget folds a completion into the wake digest; this test needs a wake the
    # digest cannot hold, so the fold is forced off.
    monkeypatch.setattr(runner, "_fold_into_wake_digest", lambda *_a: False)
    results = []
    for _ in range(31):  # 60 simulated seconds of 2 s producer polls (t=0..60) with the queue at the cap
        results.append(await runner._deliver_completion_notification("[done]", evt))
        clock.now += 2
    drops = [r.getMessage() for r in caplog.records if "Dropping busy-mode follow-up" in r.getMessage()]
    injects = [r.getMessage() for r in caplog.records if "Watch pattern notification — injecting" in r.getMessage()]
    assert len(drops) <= 2 and len(injects) <= 2, (len(drops), len(injects))
    assert drops[-1].endswith("(29 more refusals in 60 s)") and injects[-1].endswith("(29 more refusals in 60 s)")
    # Delivery decisions are the base ones: every lap tried and was refused, nothing dropped.
    assert len(injected) == 31 and set(results) == {False}
    adapter._pending_messages.pop(KEY, None)  # the queue drains
    (runner._overflow_queue(KEY) or []).clear()
    caplog.clear()
    assert await runner._deliver_completion_notification("[done]", evt) is True
    assert [e.text for e in _queued(runner, adapter)].count(injected[-1].text) == 1
    assert sum("Watch pattern notification — injecting" in r.getMessage() for r in caplog.records) == 1


def test_watch_notifications_never_take_the_reserved_slots(monkeypatch, tmp_path):
    runner, adapter, _ = _runner(monkeypatch, tmp_path)
    for n in range(40):
        runner._queue_or_replace_pending_event(KEY, _event(f"watch {n}", watch=True))
    assert len(_queued(runner, adapter)) == runner._BUSY_QUEUE_MAX_WATCH
    for n in range(runner._BUSY_QUEUE_MAX_SYSTEM - runner._BUSY_QUEUE_MAX_WATCH):
        event = _event(f"[kanban wake] t_{n}")
        runner._queue_or_replace_pending_event(KEY, event)
        assert event._gateway_accepted is True
    assert len(_queued(runner, adapter)) == runner._BUSY_QUEUE_MAX_SYSTEM
    late_watch = _event("watch late", watch=True)
    runner._queue_or_replace_pending_event(KEY, late_watch)
    assert getattr(late_watch, "_gateway_accepted", False) is False


def test_watch_notifications_stay_capped_when_the_queue_has_room(monkeypatch, tmp_path):
    runner, adapter, _ = _runner(monkeypatch, tmp_path)
    runner._BUSY_QUEUE_MAX_SYSTEM = 40  # so the reserved slots are not what stops them
    for n in range(10):
        runner._queue_or_replace_pending_event(KEY, _event(f"watch {n}", watch=True))
    assert len(_queued(runner, adapter)) == runner._BUSY_QUEUE_MAX_WATCH


@pytest.mark.parametrize("internal", [True, False], ids=["kanban-wake", "user-message"])
def test_full_queue_of_watch_notifications_still_admits_a_wake_or_user_message(monkeypatch, tmp_path, internal):
    runner, adapter, _ = _runner(monkeypatch, tmp_path)
    runner._BUSY_QUEUE_MAX_WATCH = runner._BUSY_QUEUE_MAX_SYSTEM  # a queue filled by watch notices
    runner._BUSY_QUEUE_RESERVED_SLOTS = 0
    for n in range(runner._BUSY_QUEUE_MAX_SYSTEM):
        runner._queue_or_replace_pending_event(KEY, _event(f"watch {n}", watch=True))
    assert len(_queued(runner, adapter)) == runner._BUSY_QUEUE_MAX_SYSTEM
    event = _event("[kanban wake] failsafe t_430e157f" if internal else "hello", internal=internal)
    runner._queue_or_replace_pending_event(KEY, event)
    assert event._gateway_accepted is True
    queued = _queued(runner, adapter)
    assert queued[-1] is event
    if not internal:   # t_fae510f4: a person's message has its own budget; no watch notice is evicted
        assert len(queued) == runner._BUSY_QUEUE_MAX_SYSTEM + 1
        return
    assert len(queued) == runner._BUSY_QUEUE_MAX_SYSTEM
    # The oldest OVERFLOW watch was evicted; the head slot is never evicted.
    assert [e.text for e in queued[:2]] == ["watch 0", "watch 2"]


def test_human_input_merged_into_a_head_watch_notice_is_never_evicted(monkeypatch, tmp_path):
    """Prism cbbd6b0a5f80: busy text debounce can merge a same-sender human follow-up into the head
    slot's watch notice. A wake at the cap must not evict that slot and drop the human's text."""
    runner, adapter, _ = _runner(monkeypatch, tmp_path)
    runner._queue_or_replace_pending_event(KEY, _event("watch 0", watch=True))
    head = adapter._pending_messages[KEY]
    from gateway.platforms.base import merge_pending_message_event
    merge_pending_message_event(adapter._pending_messages, KEY, _event("please also check the logs", internal=False),
                                merge_text=True)   # the busy text debounce merge
    assert adapter._pending_messages[KEY] is head and "please also check the logs" in head.text
    for n in range(runner._BUSY_QUEUE_MAX_SYSTEM - 1):
        runner._queue_or_replace_pending_event(KEY, _event(f"[kanban wake] t_{n}"))
    late = _event("another user message", internal=False)
    runner._queue_or_replace_pending_event(KEY, late)
    # t_fae510f4: admitted on the person's own budget, never by evicting the head.
    assert late._gateway_accepted is True
    assert adapter._pending_messages[KEY] is head and "please also check the logs" in head.text
    assert len(_queued(runner, adapter)) == runner._BUSY_QUEUE_MAX_SYSTEM + 1


@pytest.mark.parametrize("internal", [True, False], ids=["kanban-wake", "user-message"])
def test_an_unmerged_head_watch_notice_is_evicted_when_it_is_the_only_one(monkeypatch, tmp_path, internal):
    """Prism cbbd6b0a5f80 round 2: a head watch notice that absorbed no human input holds nothing but
    the notice, so a full queue evicts it rather than refusing a user message or a distinct-card wake."""
    runner, adapter, _ = _runner(monkeypatch, tmp_path)
    runner._queue_or_replace_pending_event(KEY, _event("watch 0", watch=True))
    for n in range(runner._BUSY_QUEUE_MAX_SYSTEM - 1):
        runner._queue_or_replace_pending_event(KEY, _event(f"[kanban wake] t_{n}"))
    late = _event("[kanban wake] t_new" if internal else "a user message", internal=internal)
    runner._queue_or_replace_pending_event(KEY, late)
    assert late._gateway_accepted is True
    queued = _queued(runner, adapter)
    if not internal:   # t_fae510f4: a person's message has its own budget; the watch notice stays
        assert len(queued) == runner._BUSY_QUEUE_MAX_SYSTEM + 1 and queued[-1] is late
        return
    assert len(queued) == runner._BUSY_QUEUE_MAX_SYSTEM
    assert [e.text for e in queued[:1]] == ["[kanban wake] t_0"] and queued[-1] is late
    assert not any(e.metadata.get(WATCH_NOTIFICATION_META) for e in queued)


def test_fold_keeps_the_newest_match_when_an_older_retry_sits_behind_it():
    """Prism e0a50dc0c587: a retried match is requeued at the tail, behind a newer match from the
    same process. Folding must keep the newer output, not the retried older one."""
    first = rn._fold_watch_matches([_watch(n=1)])            # drained once: MATCH 1 is stamped
    retried = first[0]                                       # its injection failed: requeued at the tail
    folded = rn._fold_watch_matches([_watch(n=2), retried])
    assert len(folded) == 1
    assert folded[0]["output"] == "MATCH 2\n" and folded[0]["suppressed"] == 1


def test_user_message_at_cap_with_no_watch_notification_is_still_dropped(monkeypatch, tmp_path):
    """t_fae510f4: wakes no longer fill the person's slots, so a full wake budget admits the message;
    the person's OWN cap still refuses."""
    runner, adapter, _ = _runner(monkeypatch, tmp_path)
    for n in range(runner._BUSY_QUEUE_MAX_SYSTEM):
        runner._queue_or_replace_pending_event(KEY, _event(f"[kanban wake] t_{n}"))
    for n in range(runner._BUSY_QUEUE_MAX_PENDING):
        event = _event(f"hello {n}", internal=False)
        runner._queue_or_replace_pending_event(KEY, event)
        assert event._gateway_accepted is True
    event = _event("hello", internal=False)
    runner._queue_or_replace_pending_event(KEY, event)
    assert getattr(event, "_gateway_accepted", False) is False
    assert len(_queued(runner, adapter)) == runner._BUSY_QUEUE_MAX_SYSTEM + runner._BUSY_QUEUE_MAX_PENDING


@pytest.mark.asyncio
async def test_injected_watch_event_carries_the_watch_flag_and_a_completion_does_not(monkeypatch, tmp_path):
    runner, adapter, injected = _runner(monkeypatch, tmp_path)
    await runner._inject_watch_notification("[IMPORTANT: matched]", _watch())
    await runner._inject_watch_notification("[done]", {"type": "completion", "session_id": "p", "session_key": KEY})
    assert [bool(e.metadata.get(WATCH_NOTIFICATION_META)) for e in injected] == [True, False]


@pytest.mark.asyncio
async def test_watch_notice_admitted_to_an_empty_head_slot_by_the_base_adapter_is_evictable():
    """Prism 47043c6e828d (t_270034fa): with the pending slot empty, the busy handler leaves an internal
    wake to the base adapter, which stores the watch notice in the head slot itself. That notice
    must still be evictable: the wake for a 32nd distinct card evicts it, not WakeNotAccepted."""
    from gateway.wake import admit_internal_event, deliver_wake
    from tests.gateway.test_busy_wake_admission import busy_gateway
    adapter, runner, source, key = busy_gateway()
    watch = MessageEvent(text="[watch] MATCH 0", source=source, internal=True,
                         metadata={WATCH_NOTIFICATION_META: True})
    await admit_internal_event(adapter, watch)
    assert adapter._pending_messages[key] is watch     # the base adapter's head-slot admission
    for n in range(runner._BUSY_QUEUE_MAX_SYSTEM - 1):
        await deliver_wake(adapter, text=f"wake t_{n:08x}", source=source, wake_kind="kanban",
                           metadata={"card_id": f"t_{n:08x}"})
    await deliver_wake(adapter, text="wake t_ffffffff", source=source, wake_kind="kanban",
                       metadata={"card_id": "t_ffffffff"})
    queued = [adapter._pending_messages.get(key), *(runner._overflow_queue(key) or ())]
    assert len(queued) == runner._BUSY_QUEUE_MAX_SYSTEM
    assert queued[0].text == "wake t_00000000" and queued[-1].text == "wake t_ffffffff"
    assert not any(e.metadata.get(WATCH_NOTIFICATION_META) for e in queued)


@pytest.mark.asyncio
async def test_kanban_failsafe_wake_is_admitted_through_deliver_wake_while_watches_hold_slots(monkeypatch, tmp_path):
    """Replay of the review-deadman casualty: ``deliver_wake`` raised WakeNotAccepted at the cap."""
    from gateway.wake import deliver_wake
    runner, adapter, _ = _runner(monkeypatch, tmp_path)
    for n in range(10):
        runner._queue_or_replace_pending_event(KEY, _event(f"watch {n}", watch=True))
    for n in range(runner._BUSY_QUEUE_MAX_SYSTEM - runner._BUSY_QUEUE_MAX_WATCH):
        runner._queue_or_replace_pending_event(KEY, _event(f"[kanban wake] t_{n}"))
    assert len(_queued(runner, adapter)) == runner._BUSY_QUEUE_MAX_SYSTEM
    for card in ("t_430e157f", "t_718e6208"):  # both at the cap: each evicts one watch notice
        await deliver_wake(adapter, text=f"FAILSAFE wake {card}", source=SOURCE, wake_kind="kanban")
    queued = _queued(runner, adapter)
    assert len(queued) == runner._BUSY_QUEUE_MAX_SYSTEM
    assert [e.text for e in queued[-2:]] == ["FAILSAFE wake t_430e157f", "FAILSAFE wake t_718e6208"]
