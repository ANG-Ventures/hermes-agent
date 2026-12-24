"""Two fork steer paths the merge ledger listed without a guard (slice 3, lanes 04 and 41)."""
import pytest

from gateway import queue_mgmt as qm
from tests.gateway.test_person_first_pick_paths import _run
from tests.gateway.test_steer_order_behind_queue import SK, _photo, _source, _text, rig  # noqa: F401  (rig is a fixture)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [{"failure_reason": "content_policy_blocked"}, {"compression_exhausted": True}],
                         ids=["refused", "exhausted"])
async def test_a_failed_turn_parks_the_queue_and_its_unread_steer_in_order(rig, failure):  # noqa: F811
    """Nothing runs before the failed turn is settled; then the queued message and the steer run once each."""
    runner, adapter, agent, *_ = rig
    adapter.get_pending_message = lambda key: adapter._pending_messages.pop(key, None)
    await runner._busy_queue_command(_text("/queue A", "qA"), SK, _source())
    await runner._busy_steer_command(_text("/steer X", "sX"), SK, _source())
    steer = agent.steered[-1]
    failed = {"final_response": "", "pending_steer": steer, **failure}
    assert await runner._run_agent_drain_pending(failed, adapter, _source(), SK) == (None, None)
    assert [e.text for e in qm.active_items(runner, SK, adapter)] == ["A", steer]
    assert runner._session_state(SK).conversation.inflight_followup is None
    assert await _run(runner, adapter, {"final_response": "ok"}) == ["A", steer]


@pytest.mark.asyncio
async def test_a_photo_steered_with_a_queue_verb_as_caption_is_a_prompt(rig):  # noqa: F811
    """``/steer list`` on a photo queues the photo; it never runs ``/queue list`` and loses the picture."""
    runner, adapter, agent, _stt, _vision, (shot, _) = rig
    await runner._busy_steer_command(_photo(shot, caption="/steer list"), SK, _source())
    assert agent.steered == []
    assert [(e.text, e.media_urls) for e in qm.active_items(runner, SK, adapter)] == [("list", [str(shot)])]
