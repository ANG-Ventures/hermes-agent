"""t_cd01785c: a wake reader's (boomerang child's) read must survive a merge of two ``[wake digest]`` items.

The read event comes from the real chain (claim -> verdict ``surface`` -> ``resurface`` -> ``deliver_turn``), and is
queued through the real busy queue of a second runner, so its metadata is what production sends.
"""
from __future__ import annotations

import asyncio
import dataclasses

import pytest

from gateway import queue_mgmt as qm
from gateway.platforms.event import MessageEvent
from gateway.wake_kind import KANBAN, wake_meta
from tests.gateway.test_kanban_boomerang_wake_citation_retry import _raw_event
from tests.gateway.test_kanban_boomerang_wake_dispatch import (  # noqa: F401
    _claimed_entry, _review_card, _run, _verdict, env)
from tests.gateway.test_wake_budget_and_digest import _busy, _queued, _route

EVIDENCE = "gh run view 1 --log-failed: mutate_anchor_lint is red on this head only"


def _read(env, row="own_repo_review_red", kind="review_requested"):  # health: allow F811 -- a pytest fixture
    """``(card, event)``: the turn a surfaced child really puts into its home session."""
    tid = _review_card(env, pr=3130)
    if kind == "review_deadman":
        _raw_event(tid, kind, {})
    entry = _claimed_entry(env, tid, row=row, kind=kind)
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


# --- t_649f0706: a later wake for the card, while the read waits ---------------------------------------------------

ROWS = [("own_repo_review_red", "review_requested", "boomerang"), ("review_deadman", "review_deadman", "deadman")]


def _notice(tid, text="[kanban] newest notice", **meta):
    return MessageEvent(text=text, internal=True, wake_kind=KANBAN, metadata={**wake_meta(sub="handback", card_id=tid), **meta})


@pytest.mark.parametrize("row, kind, sub", ROWS)
@pytest.mark.parametrize("ahead", [[], [FILLER]], ids=["slot", "digest"])
def test_a_later_wake_keeps_the_read_that_waits(env, ahead, row, kind, sub):  # health: allow F811 -- a pytest fixture
    """Prism 43f019f2464f: the read of a deadman page shows ``deadman``, so its producer marks it."""
    tid, read = _read(env, row, kind)
    text = read.text
    assert read.metadata["wake_sub"] == sub
    page = _notice(tid, "review deadman page", wake_name="kanban review deadman")
    last = _queue_and_release(read, [*ahead, "READ", tid, page, tid])[-1]
    assert last.count(text) == 1, last
    assert last.index(f"[kanban] {tid} handback") < last.index(text)   # the newest notice first
    assert f"{sub}, " in last and "review deadman" in last             # and the kinds as before


def test_a_released_slot_takes_its_read_into_the_digest(env):  # health: allow F811 -- a pytest fixture
    tid, read = _read(env)
    text = read.text
    _assert_whole(text, _queue_and_release(read, ["READ", tid, OTHER, "STOP", "RUN"]))


def test_a_read_quoted_by_an_earlier_one_is_kept(env):  # health: allow F811 -- a pytest fixture
    """Prism 91febcf433c4: reads are compared whole."""
    tid, first = _read(env)
    second = dataclasses.replace(first, text="the red is this PR's own", metadata=dict(first.metadata))
    text = first.text
    (slot,) = _queue_and_release(first, ["READ", second, tid])
    assert slot.endswith(f"{text}\n\nthe red is this PR's own")


def test_a_notice_over_a_read_stays_a_result_of_the_reads_conversation(env):  # health: allow F811 -- a pytest fixture
    """Prism c698d7787586: a chat that hides warnings mutes a diagnostic turn whole. The read never follows a /new:
    the turn's route check drops it by this pin, and pages by ``kanban_owner_wake``."""
    tid, read = _read(env)
    pin = {k: read.metadata[k] for k in ("gateway_session_key", "gateway_session_id", "kanban_owner_wake")}
    carrying, plain = (_notice(tid, notification_category="diagnostic") for _ in range(2))
    _queue_and_release(read, ["READ", carrying])
    assert "notification_category" not in carrying.metadata
    assert pin.items() <= carrying.metadata.items()
    _queue_and_release(read, [tid, plain])
    assert plain.metadata["notification_category"] == "diagnostic" and "gateway_session_id" not in plain.metadata


def test_a_folded_wake_queued_again_after_a_restart_keeps_its_read(env):  # health: allow F811 -- a pytest fixture
    """The restart spool carries text and metadata, not the queue's private attributes."""
    tid, read = _read(env)
    text, folded = read.text, _notice(tid)
    _queue_and_release(read, ["READ", folded])
    spooled = MessageEvent(text=folded.text, internal=True, wake_kind=KANBAN, metadata=dict(folded.metadata))
    second = dataclasses.replace(read, text="second read", metadata=dict(read.metadata))
    (slot,) = _queue_and_release(second, ["READ", spooled, tid])
    assert text in slot and "second read" in slot


@pytest.mark.parametrize("ahead", [[], [FILLER]], ids=["slot", "digest"])
def test_a_read_spooled_before_the_marker_is_kept(env, ahead):  # health: allow F811 -- a pytest fixture
    """The restart that loads the marker brings back wakes queued without it."""
    tid, read = _read(env)
    text = read.text
    del read.metadata["wake_child_read"]
    assert text in _queue_and_release(read, [*ahead, "READ", tid])[-1]
