"""Two fork steer paths the merge ledger listed without a guard (slice 3, lanes 04 and 41)."""
import pytest

from gateway import queue_mgmt as qm
from gateway.session_ingress import executing_admission
from gateway.session_results import execution_result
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
@pytest.mark.parametrize("own", [None, "Y"], ids=["no steer of its own", "its own unread steer"])
async def test_an_earlier_turns_steer_goes_back_on_the_receipt_in_its_own_words(rig, own):  # noqa: F811
    """A client's row: message A waits, steer X is not read. The first turn ends well and A runs next, in the same row;
    A's turn fails with X still queued. No adapter drains a queue behind that row, so X goes back to the client."""
    runner, adapter, agent, *_ = rig
    adapter.get_pending_message = lambda key: adapter._pending_messages.pop(key, None)
    await runner._busy_queue_command(_text("/queue A", "qA"), SK, _source())
    await runner._busy_steer_command(_text("/steer X", "sX"), SK, _source())
    steer, receipt = agent.steered[-1], {}
    tokens = executing_admission.set(True), execution_result.set({"result": receipt})
    try:
        ok = {"final_response": "ok", "pending_steer": steer}
        event, text = await runner._run_agent_drain_pending(ok, adapter, _source(), SK)
        assert text == "A" and qm.claim_inflight(runner, SK, event)
        failed = {"final_response": "", "compression_exhausted": True, **({"pending_steer": own} if own else {})}
        assert await runner._run_agent_drain_pending(failed, adapter, _source(), SK) == (None, None)
    finally:
        execution_result.reset(tokens[1])
        executing_admission.reset(tokens[0])
    assert receipt == {"pending_steer": steer}
    assert [e.text for e in qm.active_items(runner, SK, adapter)] == ([own] if own else [])   # each is in one place


@pytest.mark.asyncio
async def test_a_photo_steered_with_a_queue_verb_as_caption_is_a_prompt(rig):  # noqa: F811
    """``/steer list`` on a photo queues the photo; it never runs ``/queue list`` and loses the picture."""
    runner, adapter, agent, _stt, _vision, (shot, _) = rig
    await runner._busy_steer_command(_photo(shot, caption="/steer list"), SK, _source())
    assert agent.steered == []
    assert [(e.text, e.media_urls) for e in qm.active_items(runner, SK, adapter)] == [("list", [str(shot)])]
