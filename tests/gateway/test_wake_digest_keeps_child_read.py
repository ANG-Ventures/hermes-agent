"""t_cd01785c: a wake reader's (boomerang child's) read must survive a merge of two ``[wake digest]`` items.

The read event comes from the real chain (claim -> verdict ``surface`` -> ``resurface`` -> ``deliver_turn``), and is
queued through the real busy queue of a second runner, so its metadata is what production sends.
"""
from __future__ import annotations

import asyncio
import dataclasses

from gateway import queue_mgmt as qm
from gateway.platforms.event import MessageEvent
from gateway.wake_kind import KANBAN, wake_meta
from tests.gateway.test_kanban_boomerang_wake_dispatch import (  # noqa: F401
    _claimed_entry, _review_card, _run, _verdict, env)
from tests.gateway.test_wake_budget_and_digest import _busy, _queued, _route

EVIDENCE = "gh run view 1 --log-failed: mutate_anchor_lint is red on this head only"


def _read(env):  # health: allow F811 -- a pytest fixture
    """``(card, event)``: the turn a surfaced child really puts into its home session."""
    tid = _review_card(env, pr=3130)
    entry = _claimed_entry(env, tid, row="own_repo_review_red", kind="review_requested")
    _run(env, entry, "completed", _verdict(entry, "surface", summary="the red is this PR's own", evidence=[EVIDENCE]))
    (event,) = env["adapter"].handled
    assert EVIDENCE in event.text
    return tid, event


def _queue_and_release(read, steps):
    """Queue *steps* behind a running turn with a wake budget of 1; returns the queued texts. A step is a card id
    (a plain handback for it), an event, ``"READ"``, ``"STOP"`` (/stop's hold) or ``"RUN"`` (/queue run's release)."""
    async def go():
        runner, adapter, source, key = _route()
        release = await _busy(runner, adapter, source)
        runner._BUSY_QUEUE_MAX_SYSTEM = 1
        binding = {k: v for k, v in read.metadata.items() if k.startswith("gateway_session")}
        try:
            for step in steps:
                if step == "STOP":
                    runner._session_state(key).conversation.automatic_turns_paused = True
                    qm.hold_user_items(runner, key, adapter)
                elif step == "RUN":
                    qm.restage_held(runner, key, adapter)
                else:
                    event = read if step == "READ" else step if isinstance(step, MessageEvent) else MessageEvent(
                        text=f"[kanban] {step} handback", internal=True, wake_kind=KANBAN,
                        metadata={**wake_meta(sub="handback", card_id=step), **binding})
                    event.source = source
                    runner._queue_or_replace_pending_event(key, event)
                    assert event._gateway_accepted is True
            return [e.text for e in _queued(runner, adapter, key)]
        finally:
            release.set()
            await adapter.disconnect()
    return asyncio.run(go())


def _assert_whole(read_text, texts):
    assert any(t.startswith("[wake digest]") for t in texts), texts
    assert any(read_text in t for t in texts), "the child's read is not in the queue whole:\n" + "\n=====\n".join(texts)


FILLER, OTHER = "t_0000000a", "t_0000000b"


def test_case1_a_card_in_two_merged_digests_keeps_its_read(env):  # health: allow F811 -- a pytest fixture
    """Digest 1 (held by /stop) names the card for a plain handback; digest 2 carries its read; /queue run merges."""
    tid, read = _read(env)
    text = read.text
    _assert_whole(text, _queue_and_release(read, [FILLER, tid, "STOP", OTHER, "READ", "RUN"]))


def test_case1b_one_digest_behind_a_queued_wake_keeps_its_read(env):  # health: allow F811 -- a pytest fixture
    """No second digest and no shared card: one queued wake, then the budget digest with the read; /stop, /queue run."""
    _tid, read = _read(env)
    text = read.text
    _assert_whole(text, _queue_and_release(read, [FILLER, "READ", "STOP", "RUN"]))


def test_two_digests_with_different_reads_of_one_card_keep_both(env):  # health: allow F811 -- a pytest fixture
    """Prism 4fbb1ac36284: the merge used to put the second read in place of the first, unread one."""
    tid, first = _read(env)
    second = dataclasses.replace(first, text=first.text.replace(EVIDENCE, "shard 4 is red too"),
                                 metadata=dict(first.metadata))
    texts = (first.text, second.text)
    assert texts[0] != texts[1]
    (digest,) = _queue_and_release(first, [FILLER, "READ", "STOP", OTHER, second, "RUN"])
    assert "\n\n".join(texts) in digest
    assert digest.count(f"\n- {tid} (") == 1   # still one line for the card
