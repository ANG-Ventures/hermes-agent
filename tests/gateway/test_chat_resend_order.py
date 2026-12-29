"""One chat's blocked resend holds only that chat, and that chat's replies keep their order (t_83c41311).

After a reconnect the gateway sends the saved replies again. It walked every chat's rows one after the other,
so a resend that hung in chat X held chat Y's, and a second pass or a new reply could overtake a saved one.
The real runner, delivery ledger and SQLite; the adapter is a stub whose sends block on events.
"""

import asyncio
import sqlite3
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio

from gateway.config import GatewayConfig, Platform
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

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        text = content.split("\n")[-1]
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


# ---- a blocked chat holds no other chat ---------------------------------------------------------

@pytest.mark.asyncio
async def test_y_is_resent_while_x_is_blocked_and_x_keeps_its_order(queue, rig):
    for oid, chat in (("X1", "X"), ("X2", "X"), ("X3", "X"), ("Y1", "Y")):
        failed(oid, chat)
    rig.block("X1")
    rig.sweep()
    await rig.begun("X1")
    await rig.sent("Y1")
    assert rig.wire.begun == ["X1", "Y1"]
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
async def test_hung_chats_are_parked_and_starve_nobody(rig, monkeypatch):
    """Sends that never return in every slot give their slots back at the deadline and are tried again later."""
    from gateway import obligation_resend
    monkeypatch.setattr(obligation_resend, "LINE_DEADLINE_SECONDS", 0.2, raising=False)
    hung = [f"H{i}" for i in range(SLOTS)]
    for oid in hung:
        failed(oid, oid)
    failed("H0-next", "H0")
    failed("Y1", "Y")
    rig.block(*hung)
    rig.sweep()
    await rig.begun(hung[-1])
    live = rig.live("H0-new", "H0")
    await rig.sent("Y1", "H0-new")
    await live
    from gateway.delivery_ledger import pending_retries
    for oid in (*hung, "H0-next"):
        await rig.state(oid, "failed")
    assert rig.wire.open == 0
    assert "H0-next" not in rig.wire.begun, "the rest of a hung chat waits with it"
    assert [r["platform"] for r in await asyncio.to_thread(pending_retries)] == ["telegram"], "a timer owns them"
    assert ("telegram", "default") in rig.runner._flood_redelivery_tasks


@pytest.mark.asyncio
async def test_a_hung_last_attempt_is_not_spent(rig, monkeypatch):
    """The send may only have waited for the adapter's lock (a long upload); a spent last attempt is never sent."""
    from gateway import obligation_resend
    monkeypatch.setattr(obligation_resend, "LINE_DEADLINE_SECONDS", 0.2)
    failed("X1", "X")
    set_attempts("X1", 2)
    rig.block("X1")
    rig.sweep()
    await rig.begun("X1")
    await rig.state("X1", "failed")
    rig.release()
    rig.sweep()
    await rig.state("X1", "delivered")


@pytest.mark.asyncio
async def test_a_hung_last_attempt_of_a_flood_row_keeps_its_timer_and_is_refunded_once(rig, monkeypatch):
    """No reconnect comes on a healthy bot, so its timer must send it; a platform that takes the reply and never
    answers must not get it again and again."""
    import gateway.delivery_ledger as ledger
    from gateway import obligation_resend
    monkeypatch.setattr(obligation_resend, "LINE_DEADLINE_SECONDS", 0.2)
    monkeypatch.setattr(ledger, "FLOOD_RETRY_SLACK_SECONDS", 0.0)
    failed("X1", "X", error="flood_control:0.01")
    set_attempts("X1", 2)
    rig.block("X1")
    rig.runner._schedule_flood_redelivery(TELEGRAM)
    await async_wait_until(lambda: rig.wire.begun == ["X1", "X1"], what="the refunded attempt")
    await rig.state("X1", "failed")
    assert ledger.pending_retries() == []
    assert rig.wire.begun == ["X1", "X1"]


@pytest.mark.asyncio
async def test_a_last_attempt_behind_a_hung_send_is_still_made(rig, monkeypatch):
    """Boot claimed it for its last send and no timer would retry it, so the parked chat sends it next."""
    from gateway import obligation_resend
    monkeypatch.setattr(obligation_resend, "LINE_DEADLINE_SECONDS", 0.2)
    failed("X1", "X")
    failed("X2", "X", error="http 502")
    set_attempts("X2", 2)
    with sqlite3.connect(ledger_path()) as db:
        db.execute("UPDATE delivery_obligations SET owner_pid = NULL, owner_started_at = NULL")
    rig.block("X1")
    assert await rig.runner._redeliver_pending_obligations() == 1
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
