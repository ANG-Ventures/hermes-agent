"""Mid-turn /boomerang TASK queues the idle seed text as one ordinary prompt (card t_eb473980, note r3).

T1-T4, T6, T7 drive the real busy dispatch (``_dispatch_busy_slash_command`` with the registry's
CommandDef) against a real ``GatewayRunner`` shell and a real ``BasePlatformAdapter`` subclass. T5
(main's case N8) runs through the real adapter door and real turns, reusing the /queue release rig.
"""

import asyncio
import importlib
from types import SimpleNamespace

import pytest

from gateway import queue_mgmt as qm
from gateway.platforms.base import MessageEvent, MessageType
from hermes_cli.commands import resolve_command

from tests.gateway import test_queue_release_real_adapter as real
from tests.gateway.test_gateway_queue_mgmt import KEY, _Adapter, _source

BOOM = resolve_command("boomerang")


@pytest.fixture
def rig():
    gateway_run = importlib.import_module("gateway.run")
    runner = object.__new__(gateway_run.GatewayRunner)
    adapter = _Adapter()
    runner.adapters = {adapter.platform: adapter}
    runner._running_agents = {}
    runner._session_run_generation = {}
    runner.config = SimpleNamespace(thread_sessions_per_user=False, group_sessions_per_user=False)
    runner._delivery_adapter_for = lambda source: adapter
    return runner, adapter


def _cmd(text):
    return MessageEvent(text=text, message_type=MessageType.TEXT, source=_source(), message_id=text)


async def _busy(runner, text):
    return await runner._dispatch_busy_slash_command(_cmd(text), BOOM, KEY, _source())


async def _idle_text(runner, text):
    event = _cmd(text)
    handled, reply = await runner._hm_cmd_boomerang(event, _source(), KEY)
    assert (handled, reply) == (False, None)
    return event.text


def _queued(runner, adapter):
    return [e.text for e in qm.active_items(runner, KEY, adapter)]


def test_registry_routes_boomerang_to_its_busy_handler():
    assert BOOM.busy_policy == "dispatch" and BOOM.busy_handler == "boomerang"


@pytest.mark.asyncio
async def test_t1_busy_boomerang_queues_the_idle_seed_once_and_leaves_the_event(rig):
    runner, adapter = rig
    event = _cmd("/boomerang audit the cron table")
    reply = await runner._dispatch_busy_slash_command(event, BOOM, KEY, _source())
    assert event.text == "/boomerang audit the cron table"                  # not mutated
    assert _queued(runner, adapter) == [await _idle_text(runner, "/boomerang audit the cron table")]
    assert _queued(runner, adapter)[0].startswith("Boomerang this task: audit the cron table\n\n")
    assert reply.startswith("⏳ Queued")
    assert runner._session_state(KEY).conversation.deferred_settings == []


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["/boomerang", "/boomerang --fork", "/boomerang --summary do x"])
async def test_t2_usage_and_removed_flag_answer_as_idle_and_queue_nothing(rig, text):
    runner, adapter = rig
    handled, idle_reply = await runner._hm_cmd_boomerang(_cmd(text), _source(), KEY)
    assert handled is True
    assert await _busy(runner, text) == idle_reply
    assert _queued(runner, adapter) == []


@pytest.mark.asyncio
async def test_t2_prepare_failure_answers_as_idle_and_queues_nothing(rig, monkeypatch):
    import hermes_cli.boomerang_command as bc

    def boom(*a, **k):
        raise RuntimeError("seed")
    monkeypatch.setattr(bc, "build_boomerang_seed", boom)
    runner, adapter = rig
    assert await runner._hm_cmd_boomerang(_cmd("/boomerang x"), _source(), KEY) == (
        True, "Failed to prepare the boomerang turn.")
    assert await _busy(runner, "/boomerang x") == "Failed to prepare the boomerang turn."
    assert _queued(runner, adapter) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("task", ["list the open PRs", "clear the cache", "run the suite"])
async def test_t3_task_starting_with_a_queue_verb_is_queued_as_a_task(rig, task):
    runner, adapter = rig
    await _busy(runner, f"/boomerang {task}")
    assert _queued(runner, adapter) == [await _idle_text(runner, f"/boomerang {task}")]
    assert runner._session_state(KEY).conversation.held_queue == []


@pytest.mark.asyncio
async def test_t4_at_the_cap_the_cap_reply_and_nothing_queued(rig):
    runner, adapter = rig
    runner._BUSY_QUEUE_MAX_PENDING = 1
    await _busy(runner, "/boomerang one")
    reply = await _busy(runner, "/boomerang two")
    assert reply == qm.cap_reply(runner, KEY, adapter) and "queue is full (1 items)" in reply
    assert len(_queued(runner, adapter)) == 1


@pytest.mark.asyncio
async def test_idle_and_mid_turn_seed_are_the_same_text_for_the_same_task(rig):
    """t_c0d70ff1: one seed for both paths, and it carries both ruled sentences."""
    from hermes_cli.boomerang_command import build_boomerang_seed
    runner, adapter = rig
    idle = await _idle_text(runner, "/boomerang rotate the logs")
    await _busy(runner, "/boomerang rotate the logs")
    assert _queued(runner, adapter) == [idle] == [build_boomerang_seed("fork", "rotate the logs")]
    assert "'fork refused:' line, report that line and do not dispatch this task again" in idle
    assert "the fork cannot see this turn." in idle


@pytest.mark.asyncio
async def test_t6_idle_boomerang_text_unchanged(rig):
    runner, _adapter = rig
    text = await _idle_text(runner, "/boomerang do the thing")
    assert text.startswith('Boomerang this task: do the thing\n\nUse delegate_task with inherit_context=true and '
                           'inherit_mode="fork" so the subagent')


@pytest.mark.asyncio
async def test_t6_busy_queue_text_and_ack_unchanged(rig):
    runner, adapter = rig
    reply = await runner._busy_queue_command(_cmd("/queue plain text"), KEY, _source())
    assert _queued(runner, adapter) == ["plain text"]
    assert reply == "⏳ Queued: you're next after the running turn."


@pytest.mark.asyncio
async def test_t7_person_reset_drops_and_counts_the_queued_boomerang(rig):
    runner, adapter = rig
    await _busy(runner, "/boomerang one")
    qm.hold_user_items(runner, KEY, adapter)            # what /new's interrupt does before the reset
    runner._clear_conversation_scope(KEY, reason="session_reset")
    assert _queued(runner, adapter) == [] and runner._session_state(KEY).conversation.held_queue == []
    assert qm.take_reset_drop_suffix(runner, KEY) == "\nDropped 1 queued prompt(s) with the old conversation."


# --------------------------------------------------------------------------- T5 (N8), real door


def _boom_rig(monkeypatch, tmp_path, mode):
    rig = real._Rig(monkeypatch, tmp_path)
    rig.runner._queue_release_mode = mode
    rig.runner._stop_releases_queue = False
    inner = rig.adapter._message_handler

    async def handler(event):
        text = event.text or ""
        if text.startswith("/boomerang"):
            if rig.turn_running:   # the busy branch _handle_message takes for an adapter-bypass command
                return await rig.runner._dispatch_busy_slash_command(event, BOOM, real.KEY, real._source())
            handled, reply = await rig.runner._hm_cmd_boomerang(event, real._source(), real.KEY)
            if handled:
                return reply
        return await inner(event)

    rig.adapter.set_message_handler(handler)
    return rig


async def _two_boomerangs_stop_run(rig):
    await rig.start_first_turn()
    for text in ("/boomerang task A", "/boomerang task B"):
        await rig.adapter.handle_message(real._msg(text))
    await rig.adapter.handle_message(real._msg("/stop"))
    await rig.settle(expect=1)
    await asyncio.sleep(0.2)
    assert rig.calls == ["first"]                                       # held, not started
    await rig.adapter.handle_message(real._msg("/queue run"))


@pytest.mark.asyncio
async def test_t5a_per_item_two_held_boomerangs_each_start_as_own_turn_in_order(monkeypatch, tmp_path):
    rig = _boom_rig(monkeypatch, tmp_path, "per_item")
    await _two_boomerangs_stop_run(rig)
    await rig.settle(expect=3)
    await asyncio.sleep(0.2)
    assert len(rig.calls) == 3 and rig.max_live == 1
    assert rig.calls[1].startswith("Boomerang this task: task A\n\n")
    assert rig.calls[2].startswith("Boomerang this task: task B\n\n")


@pytest.mark.asyncio
async def test_t5b_merged_two_held_boomerangs_start_as_one_turn_in_order(monkeypatch, tmp_path):
    rig = _boom_rig(monkeypatch, tmp_path, "merged")
    await _two_boomerangs_stop_run(rig)
    await rig.settle(expect=2)
    await asyncio.sleep(0.2)
    assert len(rig.calls) == 2 and rig.max_live == 1
    merged = rig.calls[1]
    assert merged.count("Boomerang this task: task A") == 1 and merged.count("Boomerang this task: task B") == 1
    assert merged.index("task A") < merged.index("task B")
