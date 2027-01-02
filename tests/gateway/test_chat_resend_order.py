"""One chat's blocked resend holds only that chat, and that chat's replies keep their order (t_83c41311).

After a reconnect the gateway sends the saved replies again. It walked every chat's rows one after the other,
so a resend that hung in chat X held chat Y's, and a second pass or a new reply could overtake a saved one.
The real runner, delivery ledger and SQLite; the adapter is a stub whose sends block on events.
"""

import asyncio
import sqlite3
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.base import SendResult
from gateway.platforms.event import MessageEvent
from tests.gateway.test_shared_busy_receive_loop import Adapter
from tests.waiting import async_wait_until

TELEGRAM = Platform.TELEGRAM
SLOTS = 2  # resends one bot may have open; not imported, so that the file also runs against the code before them


@pytest.fixture(params=["in-process", "durable"])
def queue(request):
    """Both chat queues: the default one and the session authority's durable FIFO."""
    if request.param == "durable":
        request.getfixturevalue("durable_chat_queue")
    return request.param


class Wire(Adapter):
    """``hold[text]`` blocks that text's send until its event is set; ``begun``/``sent`` record both ends."""

    def __init__(self, runner=None):
        super().__init__()
        self.gateway_runner = runner
        self._running = True
        self.hold, self.refuse, self.begun, self.open, self.peak = {}, {}, [], 0, 0
        self.at_start = None  # called with the text in the slice that starts its request

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        text = content.split("\n")[-1]
        if self.at_start is not None:
            self.at_start(text)
        self.begun.append(text)
        self.open += 1
        self.peak = max(self.peak, self.open)
        try:
            if text in self.hold:
                await self.hold[text].wait()
        finally:
            self.open -= 1
        if text in self.refuse:
            return SendResult(success=False, error=self.refuse.pop(text))
        return await super().send(chat_id, text)


class Rig:
    def __init__(self, runner, wire, turns, ran):
        self.runner, self.wire, self.turns, self.ran = runner, wire, turns, ran

    def block(self, *texts):
        for text in texts:
            self.wire.hold[text] = asyncio.Event()

    def release(self, *texts):
        for text in texts or list(self.wire.hold):
            self.wire.hold[text].set()

    def sweep(self, **kwargs):
        return asyncio.create_task(self.runner._redeliver_failed_obligations_for_platform(TELEGRAM, **kwargs))

    async def begun(self, text):
        await async_wait_until(lambda: text in self.wire.begun, what=f"the send of {text} to start")

    async def sent(self, *texts):
        await async_wait_until(lambda: set(texts) <= set(self.wire.sent), what=f"{texts} to be sent")

    async def state(self, oid, *wanted):
        await async_wait_until(lambda: states().get(oid) in wanted, what=f"{oid} to be {wanted}")

    async def quiet(self, rounds=60):
        """Let everything runnable run: loop turns and the ledger's thread hops, not a clock."""
        for _ in range(rounds):
            await asyncio.to_thread(lambda: None)

    def message(self, text, chat):
        source = self.wire.build_source(chat_id=chat, chat_type="dm", user_id="fixture-user")
        return MessageEvent(text=text, source=source, message_id="m-" + text)

    def live(self, text, chat="X"):
        """A new final reply on the path every plain final takes."""
        return asyncio.create_task(self.wire.send_final_ledgered(
            self.message("q " + text, chat), "k-" + chat, text, {}, reply_to=None))

    async def live_waiting(self, text, monkeypatch):
        """A new reply in chat X that is already waiting for the older ones. No pass may be running."""
        resends, waiting = self.runner._chat_resends, asyncio.Event()
        older_first = resends.older_first

        async def seen(*args):
            waiting.set()
            await older_first(*args)
        monkeypatch.setattr(resends, "older_first", seen)
        task = self.live(text)
        await waiting.wait()
        await self.quiet()
        return task


def failed(oid, chat, *, error="send_path_degraded", thread=None):
    """A reply this process tried and the platform refused."""
    from gateway.delivery_ledger import mark_attempting, mark_failed, record_obligation
    record_obligation(obligation_id=oid, session_key="k-" + chat, platform="telegram", chat_id=chat,
                      thread_id=thread, content=oid)
    mark_attempting(oid)
    mark_failed(oid, error)


def ledger_path():
    from hermes_constants import get_hermes_home
    return get_hermes_home() / "state.db"


def execute(sql, *params):
    with sqlite3.connect(ledger_path()) as db:
        db.execute(sql, params)


def set_attempts(oid, attempts):
    execute("UPDATE delivery_obligations SET attempts = ? WHERE obligation_id = ?", attempts, oid)


def states():
    with sqlite3.connect(f"file:{ledger_path()}?mode=ro", uri=True) as db:
        return dict(db.execute("SELECT obligation_id, state FROM delivery_obligations"))


@pytest_asyncio.fixture
async def rig(monkeypatch):
    from gateway.run import GatewayRunner
    from gateway.session_authority import initialize_session_authority

    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", "fixture-user")
    runner = GatewayRunner(GatewayConfig())
    runner._running = True
    wire = Wire(runner)
    runner.adapters = {TELEGRAM: wire}
    await initialize_session_authority(runner, profile_id="default", instance_id="owner")
    runner._wire_adapter_handlers(wire)
    turns, ran = {}, []

    async def turn(event, source, quick_key, run_generation):
        from gateway.session_results import execution_result
        ran.append(event.text)
        if event.text in turns:
            await turns[event.text].wait()
        reply = "reply to " + event.text
        captured = execution_result.get()
        if captured is not None:  # None on the in-process queue
            captured["result"] = {"final_response": reply, "messages": []}
        return reply
    monkeypatch.setattr(runner, "_handle_message_with_agent", turn)
    env = Rig(runner, wire, turns, ran)
    yield env
    env.release()
    tasks = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_a_reply_cut_in_the_middle_is_resent_from_the_cut(rig, monkeypatch):
    """The whole reply was sent again, so its first messages were shown twice (t_309adf95)."""
    async def cut(*_args, **_kwargs):
        return SendResult(success=False, error="send_path_degraded", raw_response={
            "partial_overflow": True, "undelivered_chunks": ("the rest",), "delivered_message_ids": ("1",)})

    async def resume(_chat_id, result, *, reply_to, metadata):
        rig.wire.sent.extend(result.raw_response["undelivered_chunks"])
        return SendResult(success=True)
    monkeypatch.setattr(rig.wire, "_send_with_retry", cut)
    monkeypatch.setattr(rig.wire, "_resume_partial_send", resume)
    await rig.live("the beginning, the rest")
    rig.sweep()
    await async_wait_until(lambda: rig.wire.sent, what="the resend")
    assert rig.wire.sent == ["the rest"]


@pytest.mark.asyncio
async def test_a_resend_cut_by_a_teardown_still_goes_on_from_the_part_that_is_missing(rig, monkeypatch):
    """The replacement adapter sent the whole reply: what had arrived was forgotten when the cut resend began."""
    async def cut(*_args, **_kwargs):
        return SendResult(success=False, error="send_path_degraded", raw_response={
            "partial_overflow": True, "undelivered_chunks": ("the rest",), "delivered_message_ids": ("1",)})
    began = asyncio.Event()

    async def hang(*_args, **_kwargs):
        began.set()
        await asyncio.Event().wait()

    async def resume(_chat_id, result, *, reply_to, metadata):
        new.sent.extend(result.raw_response["undelivered_chunks"])
        return SendResult(success=True)
    old, new = rig.wire, Wire(rig.runner)
    monkeypatch.setattr(old, "_send_with_retry", cut)
    monkeypatch.setattr(old, "_resume_partial_send", hang)
    monkeypatch.setattr(new, "_resume_partial_send", resume)
    await rig.live("the beginning, the rest")
    rig.sweep()
    await began.wait()
    rig.runner.adapters[TELEGRAM] = new
    for task in [t for t in old._background_tasks if t.get_name() == "resend-send"]:
        task.cancel()
    await async_wait_until(lambda: new.sent, what="the resend by the new adapter")
    assert new.sent == ["the rest"]


# ---- a blocked chat holds no other chat ---------------------------------------------------------

@pytest.mark.asyncio
async def test_y_is_resent_while_x_is_blocked_and_x_keeps_its_order(queue, rig):
    for oid, chat in (("X1", "X"), ("X2", "X"), ("X3", "X"), ("Y1", "Y")):
        failed(oid, chat)
    rig.block("X1")
    rig.sweep()
    await rig.begun("X1")
    await rig.sent("Y1")
    assert sorted(rig.wire.begun) == ["X1", "Y1"]
    rig.release("X1")
    await rig.sent("X1", "X2", "X3")
    assert [t for t in rig.wire.sent if t[0] == "X"] == ["X1", "X2", "X3"]


@pytest.mark.asyncio
async def test_a_row_of_y_that_falls_due_later_is_not_held_by_x(rig, monkeypatch):
    import gateway.delivery_ledger as ledger
    monkeypatch.setattr(ledger, "_RETRY_BACKOFF_SECONDS", (0.0, 0.0))
    monkeypatch.setattr(ledger, "FLOOD_RETRY_SLACK_SECONDS", 0.0)
    rig.block("X1")
    failed("X1", "X", error="http 502")
    rig.runner._schedule_flood_redelivery(TELEGRAM)
    await rig.begun("X1")
    failed("Y1", "Y", error="http 502")
    rig.runner._schedule_flood_redelivery(TELEGRAM)
    await rig.sent("Y1")


@pytest.mark.asyncio
async def test_xs_next_reply_does_not_wait_for_y(queue, rig, monkeypatch):
    """X's reply is refused by an adapter that was just replaced, so X's own sender starts the resends."""
    failed("Y1", "Y")
    new, old = Wire(rig.runner), rig.wire
    rig.runner._wire_adapter_handlers(new)
    new.hold["Y1"] = asyncio.Event()

    send = old._send_with_retry

    async def refused_and_replaced(chat_id, content, reply_to=None, metadata=None, **kwargs):
        if content != "reply to one":  # the notice that the second message is queued
            return await send(chat_id, content, reply_to, metadata, **kwargs)
        rig.runner.adapters[TELEGRAM] = new
        return SendResult(success=False, error="send_path_degraded")
    monkeypatch.setattr(old, "_send_with_retry", refused_and_replaced)
    rig.turns["one"] = asyncio.Event()
    await old.handle_message(rig.message("one", "X"))
    await async_wait_until(lambda: rig.ran == ["one"])
    second = asyncio.create_task(old.handle_message(rig.message("two", "X")))
    await rig.quiet()
    rig.turns["one"].set()
    await async_wait_until(lambda: "reply to two" in new.sent, what="X's next reply")
    assert new.sent == ["reply to one", "reply to two"]
    await second
    rig.wire = new


@pytest.mark.asyncio
async def test_cancelling_xs_sender_drops_nobodys_resend(rig):
    """/stop cancels the sender that started the resends: every row still goes out, once."""
    failed("X1", "X")
    failed("Y1", "Y")
    rig.block("X1", "Y1")
    sender = rig.sweep()
    await rig.begun("X1")
    sender.cancel()
    await asyncio.wait([sender])
    rig.release()
    await rig.sent("X1", "Y1")
    assert sorted(rig.wire.begun) == ["X1", "Y1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_at", ["claim", "resume_flags"])
async def test_a_caller_cancelled_before_the_sends_drops_nobodys_resend(rig, monkeypatch, stop_at):
    import threading

    import gateway.delivery_ledger as ledger
    failed("X1", "X")
    failed("Y1", "Y")
    reached, go, claimed = asyncio.Event(), asyncio.Event(), threading.Event()
    loop, sweep, clear = asyncio.get_running_loop(), ledger.sweep_failed_for_runtime, \
        rig.runner._clear_resume_pending_for_claimed_obligations

    def slow_sweep(*args, **kwargs):
        rows = sweep(*args, **kwargs)
        if stop_at == "claim":
            loop.call_soon_threadsafe(reached.set)
            claimed.wait(10)
        return rows

    async def slow_clear(rows, **kwargs):
        if stop_at == "resume_flags":
            reached.set()
            await go.wait()
        return await clear(rows, **kwargs)
    monkeypatch.setattr(ledger, "sweep_failed_for_runtime", slow_sweep)
    monkeypatch.setattr(rig.runner, "_clear_resume_pending_for_claimed_obligations", slow_clear)
    caller = rig.sweep()
    await reached.wait()
    caller.cancel()
    claimed.set()
    await asyncio.wait([caller])
    go.set()
    await rig.sent("X1", "Y1")


# ---- one chat keeps its order -------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_second_pass_does_not_overtake_the_first(rig):
    rig.block("X1")
    failed("X1", "X")
    rig.sweep()
    await rig.begun("X1")
    failed("X2", "X")
    rig.sweep()
    await rig.state("X2", "attempting", "delivered")
    await rig.quiet()
    assert rig.wire.begun == ["X1"]
    rig.release()
    await rig.sent("X1", "X2")
    assert rig.wire.sent == ["X1", "X2"]


@pytest.mark.asyncio
async def test_a_second_pass_waits_for_a_first_that_is_still_clearing_resume_flags(rig, monkeypatch):
    clear, paused, go = rig.runner._clear_resume_pending_for_claimed_obligations, asyncio.Event(), asyncio.Event()

    async def slow_clear(rows, **kwargs):
        if rows[0]["obligation_id"] == "X1":
            paused.set()
            await go.wait()
        return await clear(rows, **kwargs)
    monkeypatch.setattr(rig.runner, "_clear_resume_pending_for_claimed_obligations", slow_clear)
    failed("X1", "X")
    rig.sweep()
    await paused.wait()
    failed("X2", "X")
    rig.sweep()
    live = rig.live("X3")
    await rig.quiet()
    begun = list(rig.wire.begun)
    go.set()
    await live
    await rig.sent("X1", "X2", "X3")
    assert begun == []
    assert rig.wire.sent[0] == "X1"


@pytest.mark.asyncio
async def test_a_new_reply_does_not_overtake_a_waiting_resend(queue, rig):
    failed("X1", "X")
    failed("X2", "X")
    rig.block("X1")
    rig.sweep()
    await rig.begun("X1")
    await rig.wire.handle_message(rig.message("three", "X"))
    await async_wait_until(lambda: rig.ran == ["three"])
    await rig.wire.handle_message(rig.message("other", "Y"))
    await rig.sent("reply to other")
    await rig.quiet()
    assert rig.wire.begun == ["X1", "reply to other"]
    rig.release()
    await rig.sent("X1", "X2", "reply to three")
    assert rig.wire.sent == ["reply to other", "X1", "X2", "reply to three"]


@pytest.mark.asyncio
async def test_a_new_reply_sends_its_chats_waiting_rows_when_every_slot_is_blocked(rig):
    """The bound holds resends of other chats; it never makes a new reply wait for a stranger's hung send."""
    hung = [f"H{i}" for i in range(SLOTS)]
    for oid in hung:
        failed(oid, oid)
    failed("X1", "X")
    rig.block(*hung)
    rig.sweep()
    await rig.begun(hung[-1])
    await asyncio.wait_for(rig.live("X2"), 10)
    assert rig.wire.sent == ["X1", "X2"]


@pytest.mark.asyncio
async def test_a_cancelled_waiter_lets_nobody_past_the_head(rig):
    import inspect
    redeliver = rig.runner._redeliver_failed_obligations_for_platform
    kwargs = {"wait_chat": "X"} if "wait_chat" in inspect.signature(redeliver).parameters else {}
    rig.block("X1")
    failed("X1", "X")
    rig.sweep()
    await rig.begun("X1")
    failed("X2", "X")
    waiter = rig.sweep(**kwargs)
    await rig.state("X2", "attempting")
    await rig.quiet()
    waiter.cancel()
    live = rig.live("X4")
    await rig.quiet()
    live.cancel()
    await asyncio.wait([waiter, live])
    failed("X3", "X")
    rig.sweep()
    await rig.state("X3", "attempting", "delivered")
    await rig.quiet()
    assert rig.wire.begun == ["X1"]
    rig.release()
    await rig.sent("X1", "X2", "X3")
    assert rig.wire.sent == ["X1", "X2", "X3"]


@pytest.mark.asyncio
async def test_a_new_reply_waits_for_an_older_one_claimed_while_it_waits(rig, monkeypatch):
    """A second pass claims X2 while X3 waits for X1; it is still clearing resume flags when X1 is out."""
    clear, paused, go = rig.runner._clear_resume_pending_for_claimed_obligations, asyncio.Event(), asyncio.Event()

    async def slow_clear(rows, **kwargs):
        if rows[0]["obligation_id"] == "X2":
            paused.set()
            await go.wait()
        return await clear(rows, **kwargs)
    monkeypatch.setattr(rig.runner, "_clear_resume_pending_for_claimed_obligations", slow_clear)
    failed("X1", "X")
    failed("X2", "X", error="http 502")  # in its backoff
    rig.block("X1")
    await rig.sweep()
    await rig.begun("X1")
    live = await rig.live_waiting("X3", monkeypatch)
    execute("UPDATE delivery_obligations SET updated_at = updated_at - 3600 WHERE obligation_id = 'X2'")
    rig.sweep()
    await paused.wait()
    rig.release()
    await rig.state("X1", "delivered")
    await rig.quiet()
    begun = list(rig.wire.begun)
    go.set()
    await live
    assert begun == ["X1"]
    assert rig.wire.sent == ["X1", "X2", "X3"]


@pytest.mark.asyncio
@pytest.mark.parametrize("cut_by", ["teardown", "user"])
async def test_a_waiting_reply_cut_by_a_teardown_is_sent_later(rig, monkeypatch, cut_by):
    """The adapter that owns its sender is replaced: the reply was never sent, so a timer sends it. One that a
    user's /stop cut must not come back in this process."""
    import gateway.delivery_ledger as ledger
    monkeypatch.setattr(ledger, "_RETRY_BACKOFF_SECONDS", (0.0, 0.0))
    monkeypatch.setattr(ledger, "FLOOD_RETRY_SLACK_SECONDS", 0.0)
    failed("X1", "X")
    rig.block("X1")
    await rig.sweep()
    await rig.begun("X1")
    old, live = rig.wire, await rig.live_waiting("X2", monkeypatch)
    old._background_tasks.add(live)
    if cut_by == "user":
        old._session_tasks["k-X"] = live
        await old.cancel_session_processing("k-X")
        rig.release()
        await rig.sent("X1")
        await rig.quiet()
        assert rig.wire.sent == ["X1"] and not rig.runner.__dict__.get("_flood_redelivery_tasks")
        return
    rig.wire = rig.runner.adapters[TELEGRAM] = Wire(rig.runner)
    await old.cancel_background_tasks()
    assert live.cancelled()
    await rig.sent("X1", "X2")
    assert rig.wire.sent == ["X1", "X2"] and old.sent == []
    await async_wait_until(lambda: set(states().values()) == {"delivered"})


@pytest.mark.asyncio
async def test_a_new_reply_in_another_topic_is_not_held(rig):
    failed("X1", "X", thread="7")
    rig.block("X1")
    rig.sweep()
    await rig.begun("X1")
    await asyncio.wait_for(rig.live("X2"), 10)
    assert rig.wire.sent == ["X2"]


@pytest.mark.asyncio
async def test_a_new_reply_waits_for_a_reply_boot_has_claimed_but_not_sent(rig, monkeypatch):
    """Boot claims first and sends after its restart notices; a hung notice opens the inbound gate."""
    failed("X1", "X")
    with sqlite3.connect(ledger_path()) as db:
        db.execute("UPDATE delivery_obligations SET owner_pid = NULL, owner_started_at = NULL")
    noticing, notice = asyncio.Event(), asyncio.Event()

    async def hung_notice():
        noticing.set()
        await notice.wait()
    monkeypatch.setattr(rig.runner, "_send_restart_notification", hung_notice)
    boot = asyncio.create_task(rig.runner._await_startup_boot_sends(planned_restart_notification_pending=False))
    await noticing.wait()
    await asyncio.wait_for(rig.live("X2"), 10)
    assert rig.wire.sent == ["X1", "X2"]
    notice.set()
    await boot
    await rig.quiet()
    assert rig.wire.begun == ["X1", "X2"], "boot does not send X1 a second time"


# ---- the bound and the deadline -----------------------------------------------------------------

@pytest.mark.asyncio
async def test_many_chats_start_few_tasks_and_few_sends(rig):
    count = 120
    for i in range(count):
        failed(f"C{i:03}", f"c{i}")
    rig.block(*(f"C{i:03}" for i in range(count)))
    before = len(asyncio.all_tasks())
    rig.sweep()
    await async_wait_until(lambda: rig.wire.open >= SLOTS)
    await rig.quiet()
    assert rig.wire.open == SLOTS
    assert len(asyncio.all_tasks()) - before <= 12
    rig.release()
    await async_wait_until(lambda: len(rig.wire.sent) == count, timeout=60)
    assert rig.wire.peak == SLOTS


@pytest.mark.asyncio
async def test_hung_chats_are_parked_and_starve_nobody(rig, pass_time):
    """Sends that never return in every slot give their slots back at the deadline and are tried again later."""
    hung = [f"H{i}" for i in range(SLOTS)]
    for oid in hung:
        failed(oid, oid)
    failed("H0-next", "H0")
    failed("Y1", "Y")
    rig.block(*hung)
    rig.sweep()
    for oid in hung:
        await rig.begun(oid)
    live = rig.live("H0-new", "H0")
    await pass_time(DEADLINE + 1)
    await rig.sent("Y1", "H0-new")
    await live
    from gateway.delivery_ledger import pending_retries
    for oid in hung:
        await rig.state(oid, "failed")
    await rig.sent("H0-next")
    assert rig.wire.open == 0
    assert rig.wire.sent.index("H0-new") < rig.wire.sent.index("H0-next")
    assert [r["platform"] for r in await asyncio.to_thread(pending_retries)] == ["telegram"], "a timer owns them"
    assert ("telegram", "default") in rig.runner._flood_redelivery_tasks


@pytest.mark.asyncio
async def test_a_hung_last_attempt_is_not_spent(rig, pass_time):
    """The send may only have waited for the adapter's lock (a long upload); a spent last attempt is never sent."""
    failed("X1", "X")
    set_attempts("X1", 2)
    rig.block("X1")
    rig.sweep()
    await rig.begun("X1")
    await pass_time(DEADLINE + 1)
    await rig.state("X1", "failed")
    rig.release()
    rig.sweep()
    await rig.state("X1", "delivered")


@pytest.mark.asyncio
async def test_a_hung_last_attempt_of_a_flood_row_keeps_its_timer_and_is_refunded_once(rig, pass_time, monkeypatch):
    """No reconnect comes on a healthy bot, so its timer must send it; a platform that takes the reply and never
    answers must not get it again and again."""
    import gateway.delivery_ledger as ledger
    monkeypatch.setattr(ledger, "FLOOD_RETRY_SLACK_SECONDS", 0.0)
    failed("X1", "X", error="flood_control:0.01")
    set_attempts("X1", 2)
    rig.block("X1")
    rig.runner._schedule_flood_redelivery(TELEGRAM)
    await rig.begun("X1")
    await pass_time(DEADLINE + 1)
    await async_wait_until(lambda: rig.wire.begun == ["X1", "X1"], what="the refunded attempt")
    await pass_time(DEADLINE + 1)
    await rig.state("X1", "failed")
    assert ledger.pending_retries() == []
    assert rig.wire.begun == ["X1", "X1"]


@pytest.mark.asyncio
async def test_a_last_attempt_behind_a_hung_send_is_still_made(rig, pass_time):
    """Boot claimed it for its last send and no timer would retry it, so the parked chat sends it next."""
    failed("X1", "X")
    failed("X2", "X", error="http 502")
    set_attempts("X2", 2)
    with sqlite3.connect(ledger_path()) as db:
        db.execute("UPDATE delivery_obligations SET owner_pid = NULL, owner_started_at = NULL")
    rig.block("X1")
    boot = asyncio.create_task(rig.runner._redeliver_pending_obligations())
    await rig.begun("X1")
    await pass_time(DEADLINE + 1)
    assert await boot == 1
    assert states() == {"X1": "failed", "X2": "delivered"}


@pytest.mark.asyncio
async def test_a_refused_row_lets_the_next_one_go(rig):
    """The same as before: a row the platform refused waits out its backoff; the chat does not wait with it."""
    failed("X1", "X")
    failed("X2", "X")
    rig.wire.refuse["X1"] = "http 502"
    rig.sweep()
    await rig.sent("X2")
    await rig.state("X1", "failed")


@pytest.mark.asyncio
async def test_a_failing_adapter_lookup_strands_no_row(rig, monkeypatch):
    from gateway import obligation_resend as seam
    lookup = seam.resolve_obligation_adapter

    async def fails_for_x1(runner, row, **kwargs):
        if row["obligation_id"] == "X1":
            raise RuntimeError("lookup")
        return await lookup(runner, row, **kwargs)
    monkeypatch.setattr(seam, "resolve_obligation_adapter", fails_for_x1)
    failed("X1", "X")
    failed("X2", "X")
    failed("Y1", "Y")
    rig.sweep()
    await rig.sent("Y1")
    await rig.state("X1", "failed")
    await rig.state("X2", "failed")
    await async_wait_until(lambda: ("telegram", "default") in (rig.runner.__dict__.get("_flood_redelivery_tasks") or {}))


# ---- adapter replacement and shutdown ------------------------------------------------------------

@pytest.mark.asyncio
async def test_the_old_adapters_teardown_does_not_cut_a_send_of_the_new_one(rig):
    failed("X1", "X")
    failed("X2", "X")
    old = rig.wire
    rig.block("X1")
    rig.sweep()
    await rig.begun("X1")
    new = rig.wire = Wire(rig.runner)
    rig.block("X2")
    rig.runner.adapters[TELEGRAM] = new
    old.hold["X1"].set()
    await rig.begun("X2")
    await old.cancel_background_tasks()
    rig.release("X2")
    await rig.sent("X2")
    await rig.state("X2", "delivered")
    assert new.begun == ["X2"]


@pytest.mark.asyncio
async def test_teardown_of_the_sending_adapter_hands_the_chat_to_a_timer(rig):
    failed("X1", "X")
    failed("X2", "X")
    rig.block("X1")
    rig.sweep()
    await rig.begun("X1")
    await rig.wire.cancel_background_tasks()
    await rig.state("X1", "failed")
    await rig.state("X2", "failed")
    await async_wait_until(lambda: ("telegram", "default") in (rig.runner.__dict__.get("_flood_redelivery_tasks") or {}))


@pytest.mark.asyncio
async def test_a_send_cut_by_a_teardown_goes_on_through_the_replacement(rig):
    """The cut one may have arrived, so the second carries the marker even if boot never saw it sent."""
    failed("X1", "X")
    failed("X2", "X")
    rig.block("X1")
    rig.sweep()
    await rig.begun("X1")
    old, new = rig.wire, Wire(rig.runner)
    rig.runner.adapters[TELEGRAM] = new
    await old.cancel_background_tasks()
    rig.wire = new
    await rig.sent("X1", "X2")
    assert new.sent == ["X1", "X2"]


@pytest.mark.asyncio
async def test_a_plain_boot_resend_cut_by_a_teardown_is_marked_the_second_time(rig):
    from gateway.delivery_ledger import RECOVERED_MARKER, record_obligation
    record_obligation(obligation_id="X1", session_key="k-X", platform="telegram", chat_id="X", thread_id=None,
                      content="X1")
    with sqlite3.connect(ledger_path()) as db:
        db.execute("UPDATE delivery_obligations SET owner_pid = NULL, owner_started_at = NULL")
    raw, new = [], Wire(rig.runner)
    for wire in (rig.wire, new):
        def record(chat_id, content, reply_to=None, metadata=None, _send=wire.send):
            raw.append(content)
            return _send(chat_id, content, reply_to, metadata)
        wire.send = record
    rig.block("X1")
    boot = asyncio.create_task(rig.runner._redeliver_pending_obligations())
    await rig.begun("X1")
    rig.runner.adapters[TELEGRAM] = new
    await rig.wire.cancel_background_tasks()
    assert await boot == 1
    assert raw == ["X1", RECOVERED_MARKER + "X1"]


@pytest.mark.asyncio
async def test_shutdown_joins_the_resends_and_keeps_every_row(monkeypatch, tmp_path):
    """The real ``stop()``: an open send unwinds before it returns, and no row stays ``attempting``."""
    from gateway import run_exit_backstop as backstop
    from tests.gateway.restart_test_helpers import make_restart_runner

    for name in ("_exit_deadline", "_kill_deadline"):  # the real stop sets them for the whole process
        monkeypatch.setattr(backstop, name, None)
    unwound = []

    class SlowToUnwind(Wire):
        async def send(self, chat_id, content, reply_to=None, metadata=None):
            try:
                return await super().send(chat_id, content, reply_to, metadata)
            except asyncio.CancelledError:
                for _ in range(5):
                    await asyncio.sleep(0)
                unwound.append(chat_id)
                raise
    runner, wire = make_restart_runner(SlowToUnwind())
    runner._async_session_store = MagicMock(_store=None, clear_resume_pending=AsyncMock())
    runner._profile_adapters, runner._restart_drain_timeout = {}, 0.05
    runner._arm_flood_timers_for_waiting_rows = AsyncMock()
    wire.gateway_runner = runner
    oids = ["X1", "X2", *(f"C{i}" for i in range(6))]
    for oid in oids:
        failed(oid, oid[0] if oid[0] == "X" else oid)
        wire.hold[oid] = asyncio.Event()
    sweep = asyncio.create_task(runner._redeliver_failed_obligations_for_platform(TELEGRAM))
    await async_wait_until(lambda: wire.open == SLOTS)
    with patch("gateway.status.remove_pid_file"), patch("gateway.status.publish_runtime_status"):
        await runner.stop()
    assert len(unwound) == SLOTS and wire.open == 0
    assert states() == dict.fromkeys(oids, "failed")
    assert not [t for t in asyncio.all_tasks() if t.get_name().startswith("resend")]
    await asyncio.wait([sweep])


# ---- how long a resend may take, and how long a new reply waits (t_b5619f2b) ----------------------
# ``pass_time`` moves the loop's clock, so the real 120 s deadline is under test and nothing here waits for it.

DEADLINE = 120


class Telling(Wire):
    """A wire that says when its request starts, as Telegram does. ``locked``: chats whose send lock is taken.
    ``offline``: it refuses before any request."""

    tells_request_start = True

    def __init__(self, runner=None):
        super().__init__(runner)
        self.locked, self.offline = {}, False

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        from gateway.platforms._shared import note_send, request_starts
        note_send(waiting=True)
        if self.offline:
            return SendResult(success=False, error="Not connected")
        if chat_id in self.locked:
            await self.locked[chat_id].wait()
        await request_starts()
        return await super().send(chat_id, content, reply_to, metadata)


def telling(rig):
    rig.wire = rig.runner.adapters[TELEGRAM] = Telling(rig.runner)
    return rig.wire


@pytest_asyncio.fixture
async def pass_time(rig, later, monkeypatch):
    """Moves the clock while nothing runs. A claiming pass has a deadline too: on a slow host the clock ran out on
    one that was still in its store calls, so every thread hop must be back first."""
    later(0.001)  # in place before a send reads the clock
    loop, hops = asyncio.get_running_loop(), set()
    run_in_executor = loop.run_in_executor

    def counted(*args):
        hop = run_in_executor(*args)
        hops.add(hop)
        hop.add_done_callback(hops.discard)
        return hop
    monkeypatch.setattr(loop, "run_in_executor", counted, raising=False)

    async def settled():
        idle = 0
        while idle < 60:  # loop turns in a row without a hop
            await asyncio.wait(hops) if hops else await asyncio.sleep(0)
            idle = 0 if hops else idle + 1

    async def move(seconds):
        await settled()
        later(seconds)
        await settled()
    return move


def attempts(oid):
    with sqlite3.connect(f"file:{ledger_path()}?mode=ro", uri=True) as db:
        return db.execute("SELECT attempts FROM delivery_obligations WHERE obligation_id = ?", (oid,)).fetchone()[0]


async def attempts_are(count, *oids):
    await async_wait_until(lambda: [attempts(oid) for oid in oids] == [count] * len(oids),
                           what=f"{oids} to have spent {count}")


# ---- a resend that started no request ------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_last_attempt_behind_a_long_telegram_upload_is_sent_when_the_upload_ends(rig, pass_time, monkeypatch):
    """The real Telegram adapter and its real per-chat send lock, held for five minutes."""
    import gateway.delivery_ledger as ledger
    from plugins.platforms.telegram.adapter import TelegramAdapter
    monkeypatch.setattr(ledger, "FLOOD_RETRY_SLACK_SECONDS", 0.0)
    telegram = TelegramAdapter(PlatformConfig(enabled=True, token="test-token"))
    telegram.gateway_runner = rig.runner
    spent = []

    async def send_message(**kwargs):
        spent.append(attempts("X1"))
        return MagicMock(message_id=1)
    telegram._bot = MagicMock(send_message=AsyncMock(side_effect=send_message))
    rig.runner.adapters[TELEGRAM] = telegram
    failed("X1", "12345", error="flood_control:0.01")
    set_attempts("X1", 2)
    async with telegram._chat_send_lock("12345"):
        rig.runner._schedule_flood_redelivery(TELEGRAM)
        await rig.state("X1", "attempting")
        for _ in range(3):
            await pass_time(DEADLINE + 1)
        assert telegram._bot.send_message.await_count == 0
        assert attempts("X1") == 2, "nothing is spent while it waits"
    await rig.state("X1", "delivered")
    assert spent == [3], "one request, and its attempt was saved before it"


@pytest.mark.asyncio
async def test_a_wait_for_the_lock_spends_no_attempt(rig, pass_time):
    """Not on its last attempt: the row stays queued as if it had not been claimed."""
    telling(rig).locked["X"] = asyncio.Event()
    failed("X1", "X")
    rig.sweep()
    await rig.state("X1", "attempting")
    await rig.quiet()
    await pass_time(DEADLINE + 1)
    await attempts_are(0, "X1")
    rig.wire.locked["X"].set()
    await rig.state("X1", "delivered")
    assert rig.wire.begun == ["X1"]


@pytest.mark.asyncio
async def test_the_deadline_runs_from_the_start_of_the_request(rig, pass_time):
    wire = telling(rig)
    wire.locked["X"] = asyncio.Event()
    failed("X1", "X")
    rig.block("X1")
    rig.sweep()
    await rig.state("X1", "attempting")
    await rig.quiet()
    await pass_time(DEADLINE - 10)
    wire.locked["X"].set()
    await rig.begun("X1")
    await pass_time(DEADLINE - 10)
    rig.release()
    await rig.state("X1", "delivered")
    assert wire.begun == ["X1"]


@pytest.mark.asyncio
async def test_chats_that_wait_for_their_lock_starve_no_other_chat(rig, pass_time):
    """Last attempts stay queued through the wait, so they must give their slots to the others in between."""
    wire = telling(rig)
    for i in range(SLOTS):
        wire.locked[f"L{i}"] = asyncio.Event()
        failed(f"L{i}", f"L{i}")
        set_attempts(f"L{i}", 2)
    failed("Y1", "Y")
    rig.sweep()
    await rig.state("Y1", "attempting")
    await rig.quiet()
    await pass_time(DEADLINE + 1)
    await rig.sent("Y1")
    for lock in wire.locked.values():
        lock.set()
    await rig.sent(*wire.locked)
    assert sorted(wire.begun) == ["L0", "L1", "Y1"]


# ---- a new reply behind older ones ---------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("resending_for", [0, 30], ids=["same-time", "resend-began-first"])
async def test_a_new_reply_waits_one_deadline_behind_three_hung_last_attempts(rig, pass_time, resending_for):
    """The person sees the new reply first, then the older ones in their order. The one that was hanging was cut,
    so it comes last: at the next reconnect or start, since it was on its last attempt."""
    older = ["X1", "X2", "X3"]
    for oid in older:
        failed(oid, "X")
        set_attempts(oid, 2)
    rig.block(*older)
    rig.sweep()
    await rig.begun("X1")
    await pass_time(resending_for)
    live, waited = rig.live("X4"), 0
    await rig.quiet()
    while not live.done() and waited < 10 * DEADLINE:
        await pass_time(10)
        waited += 10
    assert rig.wire.sent == ["X4"]
    assert waited <= DEADLINE + 10, f"the new reply waited {waited} s"
    await attempts_are(2, "X1", "X3")  # none lost its last attempt; X2 is being sent again already
    rig.release()
    await rig.sent("X4", "X2", "X3")
    await rig.sweep()
    await rig.sent(*older)
    assert rig.wire.sent == ["X4", "X2", "X3", "X1"]


@pytest.mark.asyncio
async def test_no_resend_starts_just_before_a_new_reply_stops_waiting(rig, pass_time, monkeypatch):
    """It would be cut at once and arrive twice."""
    failed("X1", "X")
    failed("X2", "X")
    rig.block("X1", "X2")
    rig.sweep()
    await rig.begun("X1")
    live = await rig.live_waiting("X3", monkeypatch)
    await pass_time(DEADLINE - 10)
    rig.release("X1")
    await live
    await rig.begun("X2")
    assert rig.wire.begun == ["X1", "X3", "X2"]


# ---- rows a new reply went past: kept by this process, saved for the next one ----------------------

DAY = 24 * 3600


def age(oid, *, created, refused):
    """The reply is ``created`` seconds old and the platform refused it ``refused`` seconds ago."""
    execute("UPDATE delivery_obligations SET created_at = created_at - ?, updated_at = updated_at - ?"
            " WHERE obligation_id = ?", created, refused, oid)


@pytest.mark.asyncio
@pytest.mark.parametrize("spent, older_ends", [(2, False), (0, True)], ids=["last-attempt", "first-attempt"])
async def test_a_served_flood_wait_is_not_served_again_behind_a_new_reply(
        rig, pass_time, monkeypatch, spent, older_ends):
    """X2 has ten minutes left of its 24 hours and has waited out its hour. A second hour would drop it."""
    failed("X1", "X")
    failed("X2", "X", error="flood_control:3600")
    age("X1", created=DAY - 300, refused=0)
    age("X2", created=DAY - 600, refused=3700)
    set_attempts("X2", spent)
    rig.block("X1")
    rig.sweep()
    await rig.begun("X1")
    live = await rig.live_waiting("X3", monkeypatch)
    await pass_time(DEADLINE - 20)
    if older_ends:
        rig.release()
    await pass_time(21)
    await live
    await rig.state("X2", "delivered")
    assert rig.wire.sent == [*(["X1"] if older_ends else []), "X3", "X2"]


@pytest.mark.asyncio
@pytest.mark.parametrize("ends", ["sent", "stopped", "hung"])
async def test_an_older_reply_does_not_overtake_the_new_one_that_went_past_it(rig, pass_time, monkeypatch, ends):
    """It waits until the new one is out or stopped, for one deadline at most."""
    import gateway.delivery_ledger as ledger
    monkeypatch.setattr(ledger, "_RETRY_BACKOFF_SECONDS", (0.0, 0.0))
    monkeypatch.setattr(ledger, "FLOOD_RETRY_SLACK_SECONDS", 0.0)
    failed("X1", "X")
    failed("X2", "X", error="http 502")
    rig.block("X1", "X3")
    rig.sweep()
    await rig.begun("X1")
    live = await rig.live_waiting("X3", monkeypatch)
    await pass_time(DEADLINE - 20)
    rig.release("X1")
    await rig.begun("X3")
    await pass_time(DEADLINE - 20)
    assert rig.wire.begun == ["X1", "X3"]
    if ends == "sent":
        rig.release("X3")
    elif ends == "stopped":
        live.cancel()
    else:
        await pass_time(21)
    await rig.sent("X2")
    assert rig.wire.sent == ["X1", *(["X3"] if ends == "sent" else []), "X2"]


@pytest.mark.asyncio
async def test_a_crash_while_a_last_attempt_waits_for_the_lock_loses_nothing(rig, pass_time):
    """The gateway dies 150 s into the wait, so the next boot has only the ledger."""
    from gateway.delivery_ledger import sweep_recoverable
    telling(rig).locked["X"] = asyncio.Event()
    failed("X1", "X")
    set_attempts("X1", 2)
    rig.sweep()
    await rig.state("X1", "attempting")
    await rig.quiet()
    await pass_time(DEADLINE + 1)
    await attempts_are(2, "X1")
    await pass_time(29)
    assert rig.wire.begun == []
    execute("UPDATE delivery_obligations SET owner_pid = NULL, owner_started_at = NULL")
    assert [row["obligation_id"] for row in sweep_recoverable()] == ["X1"]


@pytest.mark.asyncio
async def test_a_last_attempt_that_waited_and_was_then_refused_is_spent(rig, pass_time):
    wire = telling(rig)
    wire.locked["X"] = asyncio.Event()
    failed("X1", "X", error="flood_control:0.01")
    execute("UPDATE delivery_obligations SET updated_at = updated_at - 60")
    set_attempts("X1", 2)
    rig.sweep()
    await rig.state("X1", "attempting")
    await rig.quiet()
    await pass_time(DEADLINE + 1)
    await attempts_are(2, "X1")
    wire.refuse["X1"] = "http 502"
    wire.locked["X"].set()
    await rig.state("X1", "failed")
    assert attempts("X1") == 3


@pytest.mark.asyncio
async def test_a_held_last_attempt_is_given_back_once_when_the_gateway_stops(rig, pass_time):
    from gateway.obligation_resend import close_resends
    telling(rig).locked["X"] = asyncio.Event()
    failed("X1", "X")
    set_attempts("X1", 2)
    rig.sweep()
    await rig.state("X1", "attempting")
    await rig.quiet()
    await pass_time(DEADLINE + 1)
    await attempts_are(2, "X1")
    await close_resends(rig.runner)
    assert (states()["X1"], attempts("X1")) == ("failed", 2)


@pytest.mark.asyncio
async def test_a_held_first_attempt_is_not_charged_when_the_gateway_stops(rig, pass_time):
    from gateway.obligation_resend import close_resends
    telling(rig).locked["X"] = asyncio.Event()
    failed("X1", "X")
    rig.sweep()
    await rig.state("X1", "attempting")
    await rig.quiet()
    await pass_time(DEADLINE + 1)
    await close_resends(rig.runner)
    assert (states()["X1"], attempts("X1")) == ("failed", 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("held_by", ["lock", "new-reply"])
async def test_a_crash_before_the_first_deadline_loses_no_unsent_last_attempt(rig, pass_time, monkeypatch, held_by):
    """X1 waits for Telegram's lock, or is claimed while a new reply goes first. No request was made for it."""
    from gateway.delivery_ledger import sweep_recoverable
    if held_by == "lock":
        telling(rig).locked["X"] = asyncio.Event()
    else:
        failed("X0", "X")
        rig.block("X0", "X3")
        rig.sweep()
        await rig.begun("X0")
        await rig.live_waiting("X3", monkeypatch)
        rig.release("X0")
        await rig.begun("X3")
    failed("X1", "X")
    set_attempts("X1", 2)
    rig.sweep()
    await rig.state("X1", "attempting")
    await rig.quiet()
    await pass_time(60)
    assert "X1" not in rig.wire.begun
    execute("UPDATE delivery_obligations SET owner_pid = NULL, owner_started_at = NULL WHERE obligation_id = 'X1'")
    assert [row["obligation_id"] for row in sweep_recoverable()] == ["X1"]


TELLS = pytest.mark.parametrize("tells", [True, False], ids=["telling", "silent"])


@pytest.mark.asyncio
@TELLS
@pytest.mark.parametrize("spent", [0, 2], ids=["first-attempt", "last-attempt"])
async def test_an_attempt_is_saved_before_its_request_starts(rig, tells, spent):
    """A reply whose send kills the gateway must reach the cap, not be sent again at every start."""
    from gateway.delivery_ledger import sweep_recoverable
    if tells:
        telling(rig)
    saved = []
    rig.wire.at_start = lambda oid: saved.append(attempts(oid))
    failed("X1", "X")
    set_attempts("X1", spent)
    rig.block("X1")
    rig.sweep()
    await rig.begun("X1")
    assert saved == [spent + 1]
    await rig.quiet()
    assert attempts("X1") == spent + 1, "spent once"
    execute("UPDATE delivery_obligations SET owner_pid = NULL, owner_started_at = NULL")
    assert [row["obligation_id"] for row in sweep_recoverable()] == ([] if spent == 2 else ["X1"])


def owed_file(oid, path, *, gone=False):
    """A reply's file of chat X that failed on its first attempt."""
    from gateway.delivery_ledger import mark_attempting, mark_failed, record_obligation
    if not gone:
        path.write_bytes(b"content")
    record_obligation(obligation_id=oid, session_key="k-X", platform="telegram", chat_id="X", thread_id=None,
                      content=f"MEDIA:{path.name}", routing_metadata={
                          "attachment": {"path": str(path), "voice": False, "media_tag": True}})
    mark_attempting(oid)
    mark_failed(oid, "send_path_degraded")
    set_attempts(oid, 1)


@pytest.mark.asyncio
@TELLS
@pytest.mark.parametrize("gone", [False, True], ids=["uploaded", "file-gone"])
async def test_a_files_attempt_is_saved_once_before_its_upload(rig, monkeypatch, tmp_path, tells, gone):
    """Only ``send()`` tells when its request starts. A file goes out through another method, which may fall back
    to ``send()``; a file that is gone is a text from the start."""
    monkeypatch.setenv("HERMES_MEDIA_ALLOW_DIRS", str(tmp_path))
    wire, saved = telling(rig) if tells else rig.wire, []

    async def upload(chat_id, file_path, caption=None, metadata=None, **_kwargs):
        saved.append(attempts("X1"))
        return await wire.send(chat_id, "as text", metadata=metadata)
    wire.send_document = upload
    wire.at_start = lambda _text: saved.append(attempts("X1"))
    owed_file("X1", tmp_path / "one.pdf", gone=gone)
    rig.sweep()
    await rig.state("X1", "delivered")
    assert saved == ([2] if gone else [2, 2])
    assert attempts("X1") == 2


@pytest.mark.asyncio
async def test_a_file_whose_fallback_waits_for_the_lock_counts_as_sent(rig, pass_time, monkeypatch, tmp_path):
    """The upload may have landed, so the row must not stay queued as one that made no request: it would be sent
    again at every deadline, without end."""
    monkeypatch.setenv("HERMES_MEDIA_ALLOW_DIRS", str(tmp_path))
    wire, uploads = telling(rig), []
    wire.locked["X"] = asyncio.Event()

    async def upload(chat_id, file_path, caption=None, metadata=None, **_kwargs):
        uploads.append(file_path)
        return await wire.send(chat_id, "as text", metadata=metadata)
    wire.send_document = upload
    owed_file("X1", tmp_path / "one.pdf")
    rig.sweep()
    await async_wait_until(lambda: uploads)
    await rig.quiet()
    await pass_time(DEADLINE + 1)
    await rig.state("X1", "failed")
    assert (len(uploads), attempts("X1")) == (1, 2)


@pytest.mark.asyncio
@TELLS
async def test_no_request_starts_when_its_attempt_cannot_be_saved(rig, monkeypatch, tells):
    """The store refuses the write: the reply is not sent, and its last attempt is still there afterwards."""
    import gateway.delivery_ledger as ledger
    if tells:
        telling(rig)
    failed("X1", "X")
    set_attempts("X1", 2)

    refused = []

    def refuse(oid):
        refused.append(oid)
        raise sqlite3.OperationalError("database is locked")
    with monkeypatch.context() as broken:
        broken.setattr(ledger, "spend_claim", refuse)
        await rig.sweep()
        await async_wait_until(lambda: refused)
        await rig.state("X1", "failed")
    assert (rig.wire.begun, attempts("X1"), refused) == ([], 2, ["X1"])
    rig.sweep()
    await rig.state("X1", "delivered")
    assert rig.wire.begun == ["X1"]


@pytest.mark.asyncio
async def test_a_claim_to_queue_never_reads_as_spent(rig, monkeypatch):
    """The gateway may die right after the claim is committed, before anything else is written."""
    import gateway.delivery_ledger as ledger
    sweep, saved = ledger.sweep_failed_for_runtime, []

    def seen(*args, **kwargs):
        rows = sweep(*args, **kwargs)
        saved.append((states()["X1"], attempts("X1")))
        return rows
    monkeypatch.setattr(ledger, "sweep_failed_for_runtime", seen)
    failed("X1", "X")
    set_attempts("X1", 2)
    await rig.sweep()
    assert saved == [("attempting", 2)]


@pytest.mark.asyncio
async def test_a_refusal_before_the_request_spends_one_attempt(rig):
    """As before: a bot that is not connected backs off, it is not asked again at once."""
    telling(rig).offline = True
    failed("X1", "X")
    rig.sweep()
    await rig.state("X1", "failed")
    await attempts_are(1, "X1")


@pytest.mark.asyncio
async def test_the_rest_of_a_reply_waits_for_the_send_path_with_its_last_attempt(rig, monkeypatch):
    """``send()`` refuses on a path not proven yet, and the attempt is given back. The rest of a cut reply was asked of
    the platform all the same, and the attempt was gone when the path was proven."""
    wire, asked = telling(rig), []
    monkeypatch.setattr(Telling, "send_path_degraded", True, raising=False)

    async def resume(_chat_id, result, *, reply_to, metadata):
        asked.extend(result.raw_response["undelivered_chunks"])
        return SendResult(success=not wire.send_path_degraded, error="flood_control:1")
    monkeypatch.setattr(wire, "_resume_partial_send", resume)
    failed("X1", "X")
    set_attempts("X1", 2)
    rig.runner.__dict__["_failed_sends"] = {"X1": {"undelivered_chunks": ("the rest",)}}
    await rig.sweep()
    await rig.state("X1", "failed")
    assert (asked, attempts("X1")) == ([], 2)
    monkeypatch.setattr(Telling, "send_path_degraded", False)
    await rig.sweep()
    await rig.state("X1", "delivered")
    assert asked == ["the rest"]


@pytest.mark.parametrize("module", ["gateway.platforms", "gateway.obligation_resend"])
def test_importing_the_resends_leaves_the_adapters_shared_helpers_alone(module):
    """The platforms package imports the resends while it is still being imported itself. When they ask it for
    ``_shared`` then, plugin discovery's thread, which imports that module too, deadlocks with it; and whoever
    imports the resends first gets a circular import."""
    code = f"import sys, {module}; print('gateway.platforms._shared' in sys.modules)"
    run = subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).resolve().parents[2],
                         capture_output=True, text=True, timeout=120)
    assert run.returncode == 0, run.stderr
    assert run.stdout.split() == ["False"]
