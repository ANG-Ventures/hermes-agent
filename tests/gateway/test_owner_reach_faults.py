"""Owner reach when something under it stalls or breaks: nothing is sent, and the chat keeps working.

The stall tests run the real ``owner_reach.watch`` over real adapters whose transport is a stand-in, on a fake clock.
"""

import asyncio
import errno
import json
import multiprocessing
import os
import threading
import time
from types import SimpleNamespace

import pytest

from gateway import owner_reach
from gateway.config import Platform, PlatformConfig
from gateway.owner_reach import CALL_AFTER_TEXT_S, TEXT_AFTER_S, TICK_S
from tests.gateway.test_clarify_delivery_fallback import _CardAdapter, _runner as clarify_runner
from tests.gateway.test_owner_reach import IDS, OWNER, SOURCE, Fleet, _peer_state
from tests.waiting import async_wait_until

HIM = "@owner:x"
ALL_IDS = {**IDS, "matrix": frozenset({HIM})}


@pytest.fixture
def fleet(tmp_path, monkeypatch):
    monkeypatch.setattr("gateway.status.runtime_status_pid_is_live", lambda state: state.get("alive", True))
    return Fleet(tmp_path)


@pytest.fixture
def loop():
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    yield loop
    loop.call_soon_threadsafe(loop.stop)
    thread.join(timeout=5)


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.setattr(owner_reach, "_active", None)
    monkeypatch.setattr(owner_reach, "_failed", set(), raising=False)


async def _spin():
    for _ in range(40):
        await asyncio.sleep(0)


def _fake_time(monkeypatch, module, clock):
    monkeypatch.setattr(module, "time", SimpleNamespace(
        **{**vars(time), "time": clock, "monotonic": clock.monotonic, "perf_counter": clock.monotonic}))


# ── transports that can stall ───────────────────────────────────────────────────────────────────


class MatrixWire:
    """The real ``_sync_loop``. ``how``: the poll hangs, or a slow handler keeps the next poll from being sent."""

    def __init__(self, monkeypatch, clock, how):
        from plugins.platforms.matrix import adapter as module, adapter_sync
        from tests.gateway.test_matrix import _make_adapter
        for m in (module, adapter_sync):
            _fake_time(monkeypatch, m, clock)
        self.how, self.platform, self.adapter = how, Platform.MATRIX, _make_adapter()
        self.server, self.polls, self.stalled = [], asyncio.Queue(), False
        self.handlers_free = asyncio.Event()
        self.handlers_free.set()
        self.adapter._running = True

        async def sync(**kwargs):
            await self.polls.get()
            events, self.server[:] = list(self.server), []
            joined = {"!r": {"timeline": {"events": events}}} if events else {}
            return {"next_batch": "s", "rooms": {"join": joined}}

        async def cursor(*args):  # the initial sync left one, so every answer holds only what is new
            return "s"

        self.adapter._client = SimpleNamespace(
            sync=sync, crypto=object(), sync_store=SimpleNamespace(get_next_batch=cursor, put_next_batch=cursor),
            handle_sync=lambda data: [asyncio.ensure_future(self.handlers_free.wait())])
        self.loop = asyncio.create_task(self.adapter._sync_loop())

    async def answer(self):
        if not (self.stalled and self.how == "poll hangs"):
            self.polls.put_nowait(None)
        await _spin()

    async def stall(self):
        if self.how == "handler blocks":
            self.handlers_free.clear()
            self.server.append({"type": "m.room.message", "sender": "@other:x", "event_id": "$1"})
            await self.answer()
        self.stalled = True

    async def he_writes(self):
        self.server.append({"type": "m.room.message", "sender": HIM, "event_id": "$2"})

    async def recover(self):
        self.stalled = False
        self.handlers_free.set()
        await self.answer()

    def close(self):
        self.loop.cancel()


class TelegramWire:
    """The real instrumented getUpdates request."""

    def __init__(self, monkeypatch, clock, how):
        from plugins.platforms.telegram import adapter as module, telegram_intake, telegram_polling_request
        for m in (module, telegram_intake, telegram_polling_request):
            _fake_time(monkeypatch, m, clock)
        self.platform, self.stalled, self.waiting = Platform.TELEGRAM, False, []
        self.adapter = module.TelegramAdapter(PlatformConfig(enabled=True, token="t"))
        self.adapter._begin_polling_generation()
        self.adapter._running = True
        wire = self

        class Request:
            async def do_request(self, *args):
                await wire.polls.get()
                return 200, b"{}"

            def parse_json_payload(self, payload):
                return {"ok": True, "result": []}

        self.polls = asyncio.Queue()
        request = self.adapter._instrument_polling_request(Request())

        async def poll():
            module._POLLING_GENERATION_CONTEXT.set(self.adapter._polling_generation)
            while True:
                await request.do_request("getUpdates")

        self.loop = asyncio.create_task(poll())

    async def answer(self):
        if not self.stalled:
            self.polls.put_nowait(None)
        await _spin()

    async def stall(self):
        self.stalled = True

    async def he_writes(self):
        self.waiting.append(SimpleNamespace(effective_user=SimpleNamespace(id=OWNER), effective_message=None))

    async def recover(self):
        self.stalled = False
        await self.answer()
        for update in self.waiting:
            self.adapter.note_update(update)

    def close(self):
        self.loop.cancel()


class DiscordWire:
    """The real health check over a socket whose heartbeats stop being answered."""

    def __init__(self, monkeypatch, clock, how):
        from plugins.platforms.discord import adapter as module, adapter_owner_intake
        _fake_time(monkeypatch, module, clock)
        if hasattr(adapter_owner_intake, "time"):
            _fake_time(monkeypatch, adapter_owner_intake, clock)
        self.platform, self.clock, self.stalled, self.waiting = Platform.DISCORD, clock, False, []
        self.adapter = module.DiscordAdapter(PlatformConfig(enabled=True, token="t"))
        self.adapter._intake_session_open = True
        self.beat = SimpleNamespace(_last_ack=clock.monotonic())
        self.adapter._client = SimpleNamespace(
            is_ready=lambda: True, is_closed=lambda: False, latency=0.1,
            ws=SimpleNamespace(open=True, _keep_alive=self.beat))

    async def answer(self):
        if not self.stalled:
            self.beat._last_ack = self.clock.monotonic()

    async def stall(self):
        self.stalled = True

    async def he_writes(self):
        self.waiting.append(json.dumps({"op": 0, "t": "MESSAGE_CREATE", "d": {"author": {"id": OWNER}}}))

    async def recover(self):
        self.stalled = False
        await self.answer()
        for frame in self.waiting:
            self.adapter._note_frame(frame)

    def close(self):
        pass


def _gateway(adapters):
    return SimpleNamespace(
        _running=True, adapters=adapters, _profile_adapters={}, _profile_failed_platforms={}, _profile_configs={},
        _served_profile_homes=None, _unreadable_signatures=None, _primary_profile_name="default",
        _primary_platform_states=lambda: {p.value: "connected" for p in adapters})


class Watchers:
    """Real ``watch()`` tasks, one per gateway, that tick only when told to."""

    def __init__(self, fleet, monkeypatch):
        self.fleet, self.sleeping, self.tasks = fleet, {}, []
        reaches = self.reaches = []

        async def sleep(seconds):
            task = asyncio.current_task()
            self.sleeping[task] = asyncio.Event()
            await self.sleeping[task].wait()

        module = SimpleNamespace(**{**vars(asyncio), "sleep": sleep})
        monkeypatch.setattr(owner_reach, "asyncio", module)
        monkeypatch.setattr(owner_reach, "OwnerReach", lambda *args, **kwargs: reaches[-1])
        monkeypatch.setattr(owner_reach, "configured_owner_ids", lambda: ALL_IDS)

    async def start(self, runner, name="default"):
        reach = self.fleet.start(name)
        reach.owner_ids = ALL_IDS
        self.reaches.append(reach)
        self.tasks.append(asyncio.create_task(owner_reach.watch(runner)))
        await self._until_idle()
        return reach

    async def _until_idle(self):
        async with asyncio.timeout(10):
            while len(self.sleeping) < len(self.tasks):
                for task in self.tasks:
                    if task.done():
                        task.result()
                await asyncio.sleep(0)
        await self.fleet.settle()

    async def tick(self):
        for task in self.tasks:
            self.sleeping.pop(task).set()
            await self._until_idle()

    def close(self):
        for task in self.tasks:
            task.cancel()


# ── a stall is not silence ──────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["asking gateway", "peer gateway"])
@pytest.mark.parametrize("stage", ["text", "call"])
@pytest.mark.parametrize("wire_class,how", [
    (MatrixWire, "poll hangs"), (MatrixWire, "handler blocks"), (TelegramWire, "poll hangs"),
    (DiscordWire, "no heartbeat answer"), (MatrixWire, ""), (TelegramWire, ""), (DiscordWire, "")])
async def test_what_he_wrote_during_a_stall_counts(fleet, monkeypatch, wire_class, how, stage, where):
    """He writes just before the text or call is due, while his platform is not being read. ``how == ""``: no stall
    and no message, so the same rig does send."""
    wire, watchers = wire_class(monkeypatch, fleet.clock, how), Watchers(fleet, monkeypatch)
    try:
        asking = _gateway({wire.platform: wire.adapter} if where == "asking gateway" else {})
        reach = await watchers.start(asking)
        hears = reach
        if where == "peer gateway":
            _peer_state(fleet, "aegis")
            hears = await watchers.start(_gateway({wire.platform: wire.adapter}), "aegis")
        monkeypatch.setattr(owner_reach, "_active", hears)

        async def step(seconds=TICK_S):
            fleet.clock.now += seconds
            await wire.answer()
            await watchers.tick()

        for _ in range(8):
            await step()
        await fleet.ask()
        (question,) = reach.questions.values()
        before = []
        if stage == "call":
            while not question.texted:
                assert reach.questions and fleet.clock() < question.since + TEXT_AFTER_S + 120, fleet.ledger()
                await step()
            before = ["text"]
        while fleet.clock() + TICK_S < question.due:
            await step()
        assert reach.questions and [kind for kind, *_ in fleet.sent] == before
        if how:
            await wire.stall()
            fleet.clock.now += 5
            await wire.he_writes()
            for _ in range(3):
                await step()
            assert [kind for kind, *_ in fleet.sent] == before
            await wire.recover()
            await fleet.settle()
        for _ in range(CALL_AFTER_TEXT_S // TICK_S if how else 8):
            await step()
        assert [kind for kind, *_ in fleet.sent] == (before if how else [*before, stage])
        if how:
            assert fleet.why()[0].startswith(f"owner event: {wire.platform.value} ")
    finally:
        watchers.close()
        wire.close()


# ── a fault of ours stays ours ──────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("on", [False, True])
@pytest.mark.parametrize("bad", [
    {"type": "m.room.message", "sender": "@eve:x", "content": {"msgtype": "m.text", "body": "hi", "user_ids": 5}},
    {"type": "m.receipt", "content": {"a": "b"}}])
async def test_a_malformed_matrix_event_does_not_stop_the_sync(fleet, monkeypatch, bad, on):
    from tests.gateway.test_matrix import _make_adapter
    reach = fleet.start()
    if on:
        monkeypatch.setattr(owner_reach, "_active", reach)
        await fleet.run(60)
    his = {"type": "m.room.message", "sender": HIM, "event_id": "$2", "content": {"msgtype": "m.text", "body": "yes"}}
    batches = {None: ("s1", bad), "s1": ("s2", his)}
    asked_since, handled, done = [], [], asyncio.Event()

    async def sync(*, since, **kwargs):
        asked_since.append(since)
        if since == "s2":
            done.set()
            await asyncio.Event().wait()
        token, event = batches[since]
        return {"next_batch": token, "rooms": {"join": {"!r": {"timeline": {"events": [event]}}}}}

    async def nothing(*args):
        return None

    adapter = _make_adapter()
    adapter._client = SimpleNamespace(
        sync=sync, crypto=object(), sync_store=SimpleNamespace(get_next_batch=nothing, put_next_batch=nothing),
        handle_sync=lambda data: handled.append(data["rooms"]["join"]["!r"]["timeline"]["events"][0]) or [])
    loop_task = asyncio.create_task(adapter._sync_loop())
    try:
        await asyncio.wait_for(done.wait(), 3)
    finally:
        loop_task.cancel()
    assert handled == [bad, his] and asked_since == [None, "s1", "s2"]
    if on:
        assert reach.listening_since is None and "failed" in reach.deaf


def test_a_full_disk_does_not_cost_the_agent_his_answer(fleet, loop, monkeypatch):
    from approval import clarify_gateway
    reach = fleet.start()
    reach.last_event = None
    monkeypatch.setattr(owner_reach, "_active", reach)
    monkeypatch.setattr(owner_reach.time, "time", time.time)
    reach.clock = time.time

    def full(fd, data):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(owner_reach, "os", SimpleNamespace(**{**vars(os), "write": full}))
    armed = []

    async def card():
        from gateway.platforms.base import SendResult
        return SendResult(success=True, message_id="1")

    def answer():
        for _ in range(500):
            if reach.questions:
                armed.append(True)
                entry = clarify_gateway.get_pending_for_session("sk-fallback", include_choice_prompts=True)
                clarify_gateway.resolve_gateway_clarify(entry.clarify_id, "yes, ship")
                return
            time.sleep(0.01)

    runner = clarify_runner(_CardAdapter(card), loop, monkeypatch)
    runner._ctx.source, runner._approval_owner = SOURCE, None
    thread = threading.Thread(target=answer)
    thread.start()
    reply = runner._clarify_callback_sync(
        [{"qid": "q0", "question": "Ship?", "choices": [], "multi_select": False, "blocking": True}])
    thread.join()
    assert armed and reply == {"answers": {"q0": "yes, ship"}, "outcome": "submitted"}
    assert reach.questions == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("end,outcome,sent", [
    ("still waiting", "timed_out", ["text", "call"]),
    ("timeout", "timed_out", ["text", "call"]), ("timeout, then he writes", "timed_out", []),
    ("answer", "submitted", []), ("withdrawn", "cancelled", [])])
async def test_a_question_whose_wait_times_out_is_still_texted_and_called(fleet, monkeypatch, end, outcome, sent):
    """The turn's real wait of 10 minutes on the fleet's clock; an answer or a withdrawal comes at 9. "still waiting":
    a wait of 1 hour, so text and call go out while the buttons work."""
    from approval import clarify_gateway
    from gateway.platforms.base import SendResult
    reach = fleet.start()
    monkeypatch.setattr(owner_reach, "_active", reach)
    monkeypatch.setattr(owner_reach.time, "time", fleet.clock)
    _fake_time(monkeypatch, clarify_gateway, fleet.clock)
    await fleet.run(60)

    async def card():
        return SendResult(success=True, message_id="55")

    runner = clarify_runner(_CardAdapter(card), asyncio.get_running_loop(), monkeypatch, timeout=3600 if end == "still waiting" else 600)
    runner._ctx.source, runner._approval_owner = SOURCE, None
    turn = asyncio.create_task(asyncio.to_thread(runner._clarify_callback_sync, [
        {"qid": "q0", "question": "Ship?", "choices": ["yes", "no"], "multi_select": False, "blocking": True}]))

    def waiting():
        entry = clarify_gateway.get_pending_for_session("sk-fallback", include_choice_prompts=True)
        return entry if entry and entry.wait_window and reach.questions else None

    await async_wait_until(waiting, timeout=30)
    await fleet.run(9 * 60)
    if end == "answer":
        clarify_gateway.resolve_gateway_clarify(waiting().clarify_id, "yes")
    elif end == "withdrawn":
        clarify_gateway.clear_session("sk-fallback")
    else:
        assert not turn.done()
        await fleet.run(51 * 60 if end == "still waiting" else 60)
    assert (await asyncio.wait_for(turn, 30))["outcome"] == outcome
    if end != "still waiting":
        assert fleet.sent == []
    if end == "timeout, then he writes":
        reach.saw("discord", "message")
    await fleet.run(TEXT_AFTER_S + CALL_AFTER_TEXT_S)
    expired = {"text": " The buttons have expired.", "call": " The buttons have expired: type your answer in the chat."}
    assert fleet.sent == [(kind, "Ship?" + (expired[kind] if end == "timeout" else ""), "https://discord.com/channels/9/7/55") for kind in sent]


@pytest.mark.parametrize("kind", ["text", "call"])
def test_a_long_question_does_not_push_out_that_its_buttons_expired(kind):
    question = owner_reach._Question("k", "x" * 500, "", "", 0.0, 0.0, expired=True)
    words = owner_reach._worded(question, "", kind)
    assert words.endswith("x…" + owner_reach._EXPIRED[kind])
    assert len(words) == owner_reach.MAX_CHARS[kind]


@pytest.mark.asyncio
async def test_a_row_cut_short_by_a_full_disk_is_an_error_and_costs_no_question(fleet, monkeypatch):
    reach = fleet.start()
    await fleet.run(60)
    await fleet.ask()
    before = reach.ledger.read_bytes()
    with monkeypatch.context() as full:  # the disk takes 30 more bytes, which is no error to the kernel
        full.setattr(owner_reach, "os", SimpleNamespace(**{**vars(os), "write": lambda fd, data: os.write(fd, data[:30])}))
        with pytest.raises(OSError, match="cut short"):
            reach._append("cancelled", "other", why="x")
    assert reach.ledger.read_bytes()[:-30] == before
    await fleet.run(TEXT_AFTER_S + CALL_AFTER_TEXT_S + 120)
    assert [kind for kind, *_ in fleet.sent] == ["text", "call"]


@pytest.mark.asyncio
@pytest.mark.parametrize("cut,kept", [(1, 0), (30, 0), (-2, 0), (-1, 1)])  # -1: only the line end is missing
async def test_a_row_whose_writer_died_does_not_spoil_the_next_one(fleet, cut, kept):
    reach = fleet.start()
    await fleet.run(60)
    await fleet.ask()
    row = (json.dumps({"at": 1, "local": "2020-01-01 00:00:00", "event": "asked", "id": "dead"}) + "\n").encode()
    with reach.ledger.open("ab") as fh:
        fh.write(row[:cut])
    before = reach.ledger.read_bytes()
    await fleet.ask(key="k2", text="Pay?")
    assert reach.ledger.read_bytes().startswith(before + b"\n{")
    assert [r["id"] for r in owner_reach._rows(reach.ledger)] == ["k1", *["dead"] * kept, "k2"]
    await fleet.run(TEXT_AFTER_S + CALL_AFTER_TEXT_S + 120)
    assert sorted(kind for kind, *_ in fleet.sent) == ["call", "call", "text", "text"]


def _write_rows(root, name, count):
    reach = owner_reach.OwnerReach(root, root, {})
    for n in range(count):
        reach._append("asked", f"{name}-{n}", why="é" * 40)


def test_no_row_of_four_writers_is_lost_beside_one_that_leaves_torn_rows(fleet):
    reach, spawn, torn = fleet.start(), multiprocessing.get_context("spawn"), 0
    reach._append("asked", "first")
    writers = [spawn.Process(target=_write_rows, args=(fleet.root, name, 5000)) for name in "abcd"]
    for writer in writers:
        writer.start()
    fd = os.open(reach.ledger, os.O_WRONLY | os.O_APPEND)
    try:
        while any(writer.is_alive() for writer in writers):
            size = os.fstat(fd).st_size
            os.write(fd, b'{"at": 1, "id": "dead')
            torn += 1
            while os.fstat(fd).st_size < size + 1000 and any(writer.is_alive() for writer in writers):
                pass  # torn rows only among good ones, not a file full of them
    finally:
        os.close(fd)
        for writer in writers:
            writer.join()
    assert [writer.exitcode for writer in writers] == [0] * 4 and torn > 100
    ids = [row["id"] for row in owner_reach._rows(reach.ledger)]
    assert len(ids) == 20_001 and set(ids) == {"first", *(f"{name}-{n}" for name in "abcd" for n in range(5000))}


@pytest.mark.asyncio
async def test_a_busy_ledger_lock_during_the_text_does_not_cost_the_call(fleet):
    from pm.filesystem import lock_path
    reach, held = fleet.start(), []
    door = reach._door

    async def door_while_locked(kind, *args):
        if kind == "text":
            held.append(lock_path(reach.dir / "lock", timeout=0))
        return await door(kind, *args)

    reach._door = door_while_locked
    await fleet.run(60)
    await fleet.ask()
    while not held:
        await fleet.run(TICK_S)  # returns once the ``texted`` row is written, or was given up
    os.close(held[0])
    await fleet.run(CALL_AFTER_TEXT_S + 60)
    assert [kind for kind, *_ in fleet.sent] == ["text", "call"]


@pytest.mark.asyncio
async def test_closing_a_chat_does_not_wait_for_the_ledger_lock(fleet):
    from pm.filesystem import lock_path
    reach = fleet.start()
    for n in range(20):
        await reach.arm(f"k{n}", "Ship it?", SOURCE, since=fleet.clock(), message_id="55", asks=[], session_key="s")
    fd = lock_path(reach.dir / "lock", timeout=0)
    try:
        began = time.monotonic()
        reach.close("s")
        assert time.monotonic() - began < 1
    finally:
        os.close(fd)
    assert reach.questions == {} and fleet.why() == ["the question was closed"] * 20


def test_an_append_does_not_read_the_whole_ledger(fleet):
    reach = fleet.start()
    reach.dir.mkdir(parents=True)
    line, best = b'{"x": "' + b"x" * 1000 + b'"}\n', []
    for size in (1_000_000, 50_000_000):
        reach.ledger.write_bytes(line * (size // len(line)))
        took = []
        for _ in range(30):
            began = time.perf_counter()
            reach._append("asked", "k1")
            took.append(time.perf_counter() - began)
        best.append(min(took))
    assert best[1] < 10 * best[0]


@pytest.mark.asyncio
async def test_a_failed_beat_keeps_the_questions(fleet, monkeypatch):
    """Raised out of ``tick``, it would end ``watch``; the supervisor's next one starts without questions."""
    write, failed = owner_reach.atomic_json_write, []

    def full_once(*args, **kwargs):
        if fleet.sent == [] and reach.questions and not failed:
            failed.append(True)
            raise OSError(errno.ENOSPC, "No space left on device")
        write(*args, **kwargs)

    watchers = Watchers(fleet, monkeypatch)
    try:
        reach = await watchers.start(_gateway({Platform.DISCORD: SimpleNamespace(intake_age=0.0)}))
        monkeypatch.setattr(owner_reach, "atomic_json_write", full_once)
        await fleet.ask()
        for _ in range((TEXT_AFTER_S + CALL_AFTER_TEXT_S) // TICK_S + 8):
            fleet.clock.now += TICK_S
            await watchers.tick()
        assert failed and [kind for kind, *_ in fleet.sent] == ["text", "call"]
    finally:
        watchers.close()


@pytest.mark.asyncio
async def test_a_failed_beat_after_his_answer_still_records_the_answer(fleet, monkeypatch):
    def full(*args, **kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    reach = fleet.start()
    await fleet.run(60)
    await fleet.ask()
    monkeypatch.setattr(owner_reach, "atomic_json_write", full)
    reach.saw("discord", "message")
    await fleet.settle()
    assert reach.questions == {} and fleet.why() == ["owner event: discord message on default"]


def test_no_hook_raises_into_its_caller_and_each_logs_once(monkeypatch, caplog):
    from gateway.platforms.base_owner_intake import OwnerIntakeMixin

    def boom(*args, **kwargs):
        raise OSError("boom")

    monkeypatch.setattr(owner_reach, "_active", SimpleNamespace(
        is_owner=boom, saw=boom, gap=boom, withdraw=boom, arm=boom, owner_ids=None))
    adapter = OwnerIntakeMixin()
    adapter.platform = Platform.DISCORD
    result = SimpleNamespace(success=True, message_id="1", continuation_message_ids=())
    for _ in range(2):
        adapter.note_intake_gap("why")
        adapter.note_inbound(OWNER, "message")
        adapter.read_intake(boom)
        owner_reach.saw_somebody("local", "message")
        owner_reach.saw_request({"method": "prompt.submit", "params": {}})
        assert owner_reach.watch_listener({}, boom) is boom
        asked = owner_reach.Asked([{"question": "Ship?", "blocking": True}])
        asyncio.run(asked.posted(SOURCE, result))
        asked.closed()
        owner_reach.Asked([{"blocking": True}]).closed()
    messages = [r.getMessage() for r in caplog.records if "owner reach" in r.getMessage()]
    assert messages and len(messages) == len(set(messages))


# ── in doubt, unknown ───────────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [True, False])
async def test_a_served_profile_whose_config_did_not_load_is_unknown(tmp_path, monkeypatch, fleet, fails):
    from tests.gateway.test_multiplex_secondary_connect_parallel import _drain_background_tasks, _make_runner, _mkprofile
    runner, home = _make_runner(tmp_path, monkeypatch)
    _mkprofile(home, "alpha")
    runner._profile_configs = {}
    if fails:
        async def unreadable(*args):
            raise RuntimeError("config.yaml")
        monkeypatch.setattr(runner, "_load_secondary_profile_config", unreadable)
    await runner._start_secondary_profile_adapters()
    assert "alpha" in runner._served_profile_homes
    runner._running, watchers = True, Watchers(fleet, monkeypatch)
    try:
        reach = await watchers.start(runner)
        assert (reach.listening_since is None) is fails
        assert not fails or "alpha" in reach.deaf
    finally:
        watchers.close()
        await _drain_background_tasks(runner)


@pytest.mark.asyncio
@pytest.mark.parametrize("on_peer", [False, True])
async def test_a_clock_set_back_does_not_hide_his_answer(fleet, on_peer):
    hears = fleet.start()
    if on_peer:
        hears = fleet.start("aegis")
        _peer_state(fleet, "aegis")
    await fleet.run(60)
    await fleet.ask()
    await fleet.run(15)
    fleet.clock.set_back = 30
    fleet.clock.now += 5
    hears.saw("discord", "message")
    await fleet.run(2 * 3600)
    assert fleet.sent == []
    await fleet.ask(key="later")  # and the gateway recovers
    await fleet.run(TEXT_AFTER_S + 60)
    assert [kind for kind, *_ in fleet.sent] == ["text"]


@pytest.mark.asyncio
@pytest.mark.parametrize("evidence", ["beat", "process", None])
async def test_a_live_gateway_without_a_state_file_is_unknown(fleet, monkeypatch, evidence):
    fleet.start()
    home = fleet.root / "profiles" / "aegis"
    home.mkdir(parents=True)
    if evidence == "beat":
        fleet.start("aegis")
    monkeypatch.setattr("gateway.status.live_gateway_pid_for_home", lambda h: 77 if evidence == "process" else None)
    await fleet.run(60)
    await fleet.ask()
    await fleet.run(TEXT_AFTER_S + 60)
    assert [kind for kind, *_ in fleet.sent] == ([] if evidence else ["text"])
    assert fleet.why() == (["unknown: aegis runs without a state file"] if evidence else [])
