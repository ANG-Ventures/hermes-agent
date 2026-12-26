"""``display.tool_progress_early``: one provisional line per started call, replaced or removed, never doubled (t_587d1453)."""

import asyncio
import queue
from contextlib import suppress
from types import SimpleNamespace

import pytest

from gateway import early_tool_line
from gateway.config import Platform
from gateway.display_config import resolve_display_setting
from gateway.platforms.base import SendResult
from gateway.run_turn_runner import TurnRunner
from gateway.turn_context import TurnContext
from tests.gateway.test_run_progress_topics import ProgressCaptureAdapter
from tests.waiting import async_wait_until


class _Screen(ProgressCaptureAdapter):
    """What the chat shows, and every state it ever showed."""

    def __init__(self):
        super().__init__(Platform.DISCORD)
        self.now, self.history, self._n = {}, [], 0

    def _shot(self):
        self.history.append("\n".join(self.now.values()))

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        self._n += 1
        self.now[str(self._n)] = content
        self._shot()
        return SendResult(success=True, message_id=str(self._n))

    async def edit_message(self, chat_id, message_id, content):
        self.now[message_id] = content
        self._shot()
        return SendResult(success=True, message_id=message_id)

    async def delete_message(self, chat_id, message_id):
        self._shot()
        return self.now.pop(message_id, None) is not None


class _NoDelete(ProgressCaptureAdapter):
    pass


def _turn(adapter, *, on=True, **ctx_fields):
    ctx = TurnContext(source=SimpleNamespace(chat_id="c", platform=Platform.DISCORD), progress_queue=queue.Queue(),
                      **{"_run_still_current": lambda: True, "progress_grouping": "accumulate", "progress_mode": "all", "tool_progress_enabled": True, **ctx_fields})
    ctx.agent_holder = [SimpleNamespace(is_interrupted=False)]
    ctx.user_config = {"display": {"tool_progress_early": on}}
    ctx.resolve_display_setting = resolve_display_setting
    runner = TurnRunner(SimpleNamespace(_delivery_adapter_for=lambda source: adapter), ctx)
    return runner, early_tool_line.callback_for(runner)


async def _play(*steps, **turn):
    """Run the real progress loop, then end the turn. A step is a callable(runner, early) or shows()/gone()."""
    screen = _Screen()
    runner, early = _turn(screen, **turn)
    loop = asyncio.create_task(runner.send_progress_messages())
    for step in steps:
        if asyncio.iscoroutinefunction(step):
            await step(screen)
        else:
            step(runner, early)
    loop.cancel()
    with suppress(asyncio.CancelledError):
        await loop
    return screen


def shows(text):
    """Wait until the chat shows *text*, with the turn still running."""
    async def wait(screen):
        await async_wait_until(lambda: text in "".join(screen.now.values()), what=f"{text!r} on screen")
    return wait


def gone(text):
    async def wait(screen):
        await async_wait_until(lambda: text not in "".join(screen.now.values()), what=f"{text!r} off screen")
    return wait


def start(name):
    return lambda runner, early: early(name)


def real(name, preview):
    return lambda runner, early: runner.progress_callback("tool.started", name, preview, {"path": preview})


@pytest.mark.asyncio
async def test_the_real_line_takes_the_place_of_the_early_one():
    """Each real line is painted while the turn runs, although it comes inside the edit throttle of the early one."""
    screen = await _play(start("read_file"), shows("read_file..."), real("read_file", "/a.py"), shows("a.py"),
                         start("read_file"), shows("read_file..."), real("read_file", "/b.py"), shows("b.py"))
    assert len(screen.now) == 1
    final = screen.now["1"].split("\n")
    assert len(final) == 2 and "a.py" in final[0] and "b.py" in final[1]
    assert "read_file..." in screen.history[0], "the early line was the first thing on screen"
    assert all(shot.count("read_file...") <= 1 and len(shot.split("\n")) <= 2 for shot in screen.history)


@pytest.mark.asyncio
async def test_a_retry_that_makes_another_call_or_none_leaves_no_trace():
    other = await _play(start("terminal"), shows("terminal..."), start(None), start("read_file"), shows("read_file..."),
                        gone("terminal"), real("read_file", "/a.py"), shows("a.py"))
    assert len("".join(other.now.values()).split("\n")) == 1
    none = await _play(start("terminal"), shows("terminal..."), start(None), gone("terminal"))
    assert none.now == {}


@pytest.mark.asyncio
async def test_withdrawal_keeps_the_lines_of_earlier_calls():
    screen = await _play(real("read_file", "/a.py"), shows("a.py"), start("terminal"), shows("terminal..."),
                         start(None), gone("terminal"))
    assert len(screen.now) == 1 and "a.py" in screen.now["1"]


@pytest.mark.asyncio
async def test_turn_end_new_text_and_a_superseded_run_remove_a_call_that_never_came():
    assert (await _play(start("terminal"), shows("terminal..."))).now == {}
    await _play(start("terminal"), shows("terminal..."),
                lambda runner, early: runner._ctx.progress_queue.put(("__reset__",)), gone("terminal"))
    current = [True]
    await _play(start("terminal"), shows("terminal..."), lambda runner, early: current.clear(), gone("terminal"),
                _run_still_current=lambda: bool(current))


@pytest.mark.asyncio
@pytest.mark.parametrize("then", ["withdrawn", "real line"])
async def test_an_early_line_that_overflows_into_a_failed_send_costs_no_earlier_line(monkeypatch, then):
    """The bubble is full, the early line needs a new message and that send fails: message 1 is history now."""
    earlier = "e" * 38
    monkeypatch.setattr(_Screen, "MAX_MESSAGE_LENGTH", 40, raising=False)
    failed, send = [], _Screen.send

    async def flaky(self, chat_id, content, **kw):
        if "terminal..." in content:
            failed.append(content)
            return SendResult(success=False, error="Not connected")
        return await send(self, chat_id, content, **kw)

    async def send_failed(screen):
        await async_wait_until(lambda: failed, what="the refused send")

    monkeypatch.setattr(_Screen, "send", flaky)
    follow = [start(None)] if then == "withdrawn" else [
        lambda runner, early: runner._ctx.progress_queue.put("ran ls"), shows("ran ls")]
    screen = await _play(lambda runner, early: runner._ctx.progress_queue.put(earlier), shows(earlier),
                         start("terminal"), send_failed, *follow)
    assert list(screen.now.values()) == ([earlier] if then == "withdrawn" else [earlier, "ran ls"])


@pytest.mark.asyncio
async def test_text_that_lands_as_the_turn_ends_leaves_no_early_line_in_the_bubble_it_closes():
    """The reset is still queued when the loop is cancelled, so the end-of-turn drain handles it."""
    screen = await _play(real("read_file", "/a.py"), shows("a.py"), start("terminal"), shows("terminal..."),
                         lambda runner, early: runner._ctx.progress_queue.put(("__reset__",)))
    assert len(screen.now) == 1 and "a.py" in screen.now["1"] and "terminal" not in screen.now["1"]


def test_calls_without_a_line_of_their_own_get_no_early_line():
    runner, early = _turn(_Screen(), progress_mode="new")
    early("clarify")
    assert runner._ctx.progress_queue.empty()
    runner.progress_callback("tool.started", "terminal", "ls", {"command": "ls"})
    runner._ctx.progress_queue.get_nowait()
    early("terminal")   # "new" mode: a repeat of the same tool posts nothing
    assert runner._ctx.progress_queue.empty()
    early("read_file")
    assert not runner._ctx.progress_queue.empty()


def test_off_by_default_and_only_where_a_line_can_be_taken_back():
    assert resolve_display_setting({}, "discord", "tool_progress_early") is False
    assert _turn(_Screen())[1] is not None
    assert _turn(_Screen(), on=False)[1] is None
    assert _turn(_NoDelete())[1] is None
    assert _turn(_Screen(), progress_grouping="separate")[1] is None
    assert _turn(_Screen(), tool_progress_enabled=False)[1] is None
    assert _turn(_Screen(), _native_slack_task_cards=True)[1] is None
    assert _turn(_Screen(), mute_notification_reply=True)[1] is None
