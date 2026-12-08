"""Regression guard for #15218 — external memory sync must skip interrupted turns.

Before this fix, ``run_conversation`` called
``memory_manager.sync_all(original_user_message, final_response)`` at the
end of every turn where both args were present.  That gate didn't check
the ``interrupted`` flag, so an external memory backend received partial
assistant output, aborted tool chains, or mid-stream resets as durable
conversational truth.  Downstream recall then treated that not-yet-real
state as if the user had seen it complete.

The fix is ``AIAgent._sync_external_memory_for_turn`` — a small helper
that replaces the inline block and returns early when ``interrupted``
is True (regardless of whether ``final_response`` and
``original_user_message`` happen to be populated).

These tests exercise the helper directly on a bare ``AIAgent`` built
via ``__new__`` so the full ``run_conversation`` machinery isn't needed
— the method is pure logic and three state arguments.
"""
from unittest.mock import MagicMock


def _bare_agent():
    """Build an ``AIAgent`` with only the attributes
    ``_sync_external_memory_for_turn`` touches — matches the bare-agent
    pattern used across ``tests/agent/test_interrupt_propagation.py``.
    """
    from run_agent import AIAgent

    agent = AIAgent.__new__(AIAgent)
    agent._memory_manager = MagicMock()
    # session_id is now propagated into sync_all / queue_prefetch_all so
    # providers that cache per-session state can update it mid-process
    # (see #6672).
    agent.session_id = "test_session_001"
    return agent


class TestSyncExternalMemoryForTurn:
    # --- Interrupt guard (the #15218 fix) -------------------------------

    def test_interrupted_turn_does_not_sync(self):
        """The whole point of #15218: even with a final_response and a
        user message, an interrupted turn must NOT reach the memory
        backend."""
        agent = _bare_agent()
        agent._sync_external_memory_for_turn(
            original_user_message="What time is it?",
            final_response="It is 3pm.",  # looks complete — but partial
            interrupted=True,
        )
        agent._memory_manager.sync_all.assert_not_called()
        agent._memory_manager.queue_prefetch_all.assert_not_called()

    # --- Per-turn author (stashed by build_turn_context) -----------------

    def test_stashed_bot_author_reaches_sync_all(self):
        agent = _bare_agent()
        agent._turn_author = {"id": "bot:alpha", "name": "Alpha", "is_bot": True}

        agent._sync_external_memory_for_turn(
            original_user_message="Message from Alpha: status?", final_response="All green.", interrupted=False,
        )

        kwargs = agent._memory_manager.sync_all.call_args.kwargs
        assert kwargs["turn_author"] == {"id": "bot:alpha", "name": "Alpha", "is_bot": True}
        assert kwargs["session_id"] == "test_session_001"

    # --- The turn's own user message (mem0 capture_provenance) ----------

    def test_persist_anchor_reaches_sync_all_as_turn_user_message(self):
        agent = _bare_agent()
        turn_user = {"role": "user", "content": "What changed?", "message_uid": "u" * 32, "timestamp": 1.0}
        # The LAST user message in the list is a later steer, not this turn's opener.
        messages = [{"role": "user", "content": "old"}, {"role": "assistant", "content": "a"},
                    turn_user, {"role": "assistant", "content": "b"}, {"role": "user", "content": "steer"}]
        agent._persist_user_message_idx = 2
        agent._sync_external_memory_for_turn(
            original_user_message="What changed?", final_response="Nothing.", interrupted=False,
            messages=messages,
        )
        assert agent._memory_manager.sync_all.call_args.kwargs["turn_user_message"] is turn_user

    def test_no_valid_anchor_sends_no_turn_user_message(self):
        for idx, messages in ((None, [{"role": "user", "content": "x"}]),      # bare agent: no anchor
                              (5, [{"role": "user", "content": "x"}]),          # out of range
                              (0, [{"role": "assistant", "content": "x"}]),     # not a user row
                              (0, None)):                                       # no transcript
            agent = _bare_agent()
            if idx is not None:
                agent._persist_user_message_idx = idx
            agent._sync_external_memory_for_turn(
                original_user_message="What changed?", final_response="Nothing.", interrupted=False,
                messages=messages,
            )
            assert "turn_user_message" not in agent._memory_manager.sync_all.call_args.kwargs
