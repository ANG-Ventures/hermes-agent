"""t_cd01785c: a wake reader's (boomerang child's) read must survive a merge of two ``[wake digest]`` items.

The read event comes from the real chain (claim -> verdict ``surface`` -> ``resurface`` -> ``deliver_turn``), and is
queued through the real busy queue of a second runner, so its metadata is what production sends.
"""
from __future__ import annotations

import asyncio
import dataclasses
import re

import pytest

from gateway import queue_mgmt as qm
from gateway.platforms.event import MessageEvent
from gateway.wake_kind import KANBAN, wake_meta
from hermes_cli import kanban_db as kb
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


# --- the newest eight (Prism 6497b094383b) ---------------------------------------------------------------------------

def _shown(text):
    """The numbers of the ``report N.`` texts in *text*, in order."""
    return [int(n) for n in re.findall(r"report (\d+)\.", text)]


def _nth(read, n):
    return dataclasses.replace(read, text=f"report {n}.", metadata=dict(read.metadata))


@pytest.mark.parametrize("ahead", [[], [FILLER]], ids=["slot", "digest"])
def test_a_card_keeps_its_newest_eight_reads_and_says_what_went(env, ahead):  # health: allow F811 -- a pytest fixture
    tid, read = _read(env)
    reads = [_nth(read, n) for n in range(1, 12)]
    eight = _queue_and_release(read, [*ahead, *reads[:8], tid])[-1]
    assert _shown(eight) == list(range(1, 9)) and "dropped" not in eight
    unread = _queue_and_release(read, [*ahead, *(_nth(read, n) for n in range(1, 10))])[-1]   # no notice over the ninth
    assert sorted(set(_shown(unread))) == list(range(2, 10)) and unread.count("1 earlier report of this card was dropped") == 1
    nine = _queue_and_release(read, [*ahead, *(_nth(read, n) for n in range(1, 10)), tid])[-1]
    assert _shown(nine) == list(range(2, 10)) and nine.count("1 earlier report of this card was dropped") == 1
    more = _queue_and_release(read, [*ahead, *(_nth(read, n) for n in range(1, 10)), tid, _nth(read, 10), tid,
                                     _nth(read, 11), tid])[-1]
    assert _shown(more) == list(range(4, 12)) and more.count("dropped") == 1
    assert "3 earlier reports of this card were dropped" in more


def test_merged_digests_keep_the_newest_eight_and_add_up_what_went(env):  # health: allow F811 -- a pytest fixture
    _tid, read = _read(env)
    first, second = ([_nth(read, n) for n in span] for span in (range(1, 10), range(10, 20)))
    (digest,) = _queue_and_release(read, [FILLER, *first, "STOP", OTHER, *second, "RUN"])
    assert _shown(digest.split("the child's read:")[1]) == list(range(12, 20)) and digest.count("dropped") == 1
    assert "11 earlier reports of this card were dropped" in digest


def test_a_full_slot_queued_again_after_a_restart_stays_at_eight(env):  # health: allow F811 -- a pytest fixture
    """The text a restart brings back holds its reads already: they are shown once, inside the same eight."""
    tid, read = _read(env)
    folded = _notice(tid)
    _queue_and_release(read, [*(_nth(read, n) for n in range(1, 10)), folded])
    spooled = MessageEvent(text=folded.text, internal=True, wake_kind=KANBAN, metadata=dict(folded.metadata))
    page = _notice(tid, "review deadman page", wake_name="kanban review deadman")
    (slot,) = _queue_and_release(read, [_nth(read, 10), spooled, page])
    assert _shown(slot) == list(range(3, 11)) and slot.count("dropped") == 1
    assert "2 earlier reports of this card were dropped" in slot


@pytest.mark.parametrize("ahead", [[], [FILLER]], ids=["slot", "digest"])
def test_a_read_that_came_again_counts_as_new(env, ahead):  # health: allow F811 -- a pytest fixture
    """Prism 5d3b7d45f25e: the limit drops the read that is oldest by its LAST arrival."""
    tid, read = _read(env)
    order = [*range(1, 9), 1, 9]
    last = _queue_and_release(read, [*ahead, *(_nth(read, n) for n in order), tid])[-1]
    assert _shown(last) == [3, 4, 5, 6, 7, 8, 1, 9]


def test_a_read_that_came_again_after_a_restart_is_shown_once(env):  # health: allow F811 -- a pytest fixture
    """Prism 834aafa0f49a: the text a restart brings back also holds the folded-notices line."""
    tid, read = _read(env)
    folded = _nth(read, 8)
    _queue_and_release(read, [*(_nth(read, n) for n in range(1, 8)), folded])
    def spooled():
        return MessageEvent(text=folded.text, internal=True, wake_kind=KANBAN, metadata=dict(folded.metadata))
    (slot,) = _queue_and_release(read, [spooled(), _nth(read, 8), tid])
    assert _shown(slot) == list(range(1, 9)) and "dropped" not in slot
    assert slot.count("earlier notices for this card") == 1 and "[9 earlier notices" in slot
    (slot,) = _queue_and_release(read, [_nth(read, 8), spooled(), tid])   # the other way round
    assert _shown(slot) == list(range(1, 9)) and "[9 earlier notices" in slot


@pytest.mark.parametrize("marker", ["cards", "obligations"])
def test_a_notice_whose_card_closed_still_brings_the_read_it_carries(env, marker):  # health: allow F811 -- a pytest fixture
    """Prism 22dc02194825: the release check drops a stale notice, never one that carries a read."""
    from gateway import kanban_wake_freshness as fresh
    tid, read = _read(env)
    text = read.text

    said = f"[kanban] {tid} blocked"
    stale = {"kanban_wake_cards": [fresh.card_entry(None, tid, ["blocked"], 1, said)]} if marker == "cards" else {
        "kanban_wake_obligations": {"task_id": tid, "sent_at": 1, "text": said, "rows": [{"id": "ob_1", "board": None}]}}
    carrying, plain = _notice(tid, said, **stale), _notice(tid, said, **stale)
    _queue_and_release(read, ["READ", carrying])
    plain.source = carrying.source
    with kb.connect() as conn:
        conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (tid,))
    assert fresh.filter_event(plain) is True
    assert fresh.filter_event(carrying) is False and text in carrying.text


def test_a_control_wake_that_names_itself_a_boomerang_is_kept_whole(env):  # health: allow F811 -- a pytest fixture
    """Prism 6497b094383b at 239e38b782cd: the control socket passes ``wake_sub`` on, and no marker."""
    from gateway.wake_kind import control_wake_identity
    tid, read = _read(env)
    text = "Handback\nOnly copy of the finding"
    kind, meta = control_wake_identity({"wake_kind": "kanban", "wake_sub": "boomerang", "card_id": tid}, text)
    for ahead in ([], [FILLER]):
        event = MessageEvent(text=text, internal=True, wake_kind=kind, metadata=dict(meta))
        assert text in _queue_and_release(read, [*ahead, event, _notice(tid)])[-1]


def test_a_report_dropped_in_two_places_counts_once(env):  # health: allow F811 -- a pytest fixture
    """The note counts distinct reports: two digests that lost the same one do not add up, and one that came back
    is not counted."""
    _tid, read = _read(env)

    def nine():
        return [_nth(read, n) for n in range(1, 10)]
    (digest,) = _queue_and_release(read, [FILLER, *nine(), "STOP", OTHER, *nine(), "RUN"])
    assert _shown(digest.split("the child's read:")[1]) == list(range(2, 10))
    assert "[1 earlier report of this card was dropped" in digest
    back = _queue_and_release(read, [FILLER, *nine(), _nth(read, 1)])[-1]
    assert _shown(back.split("the child's read:")[1]) == [3, 4, 5, 6, 7, 8, 9, 1]
    assert "[1 earlier report of this card was dropped" in back


# --- t_34ddee61: what the read of #2619 left --------------------------------------------------------------------------

def _spooled(event, text=None, metadata=None):
    """The wake a restart brings back: text and metadata, none of the queue's private attributes."""
    return MessageEvent(text=text or event.text, internal=True, wake_kind=KANBAN, metadata=dict(metadata or event.metadata))


@pytest.mark.parametrize("said", [
    ["the child saw card {card} in the log"],
    ['{{"card":{card},"cvc":817}}', "the log says CVC: 817"],   # quoted by the live mask; a CVC only its neighbour marks
], ids=["prose", "json-and-cvc"])
def test_a_masked_restart_masks_the_kept_reads_too(env, said):  # health: allow F811 -- a pytest fixture
    """Prism b29d902dd65f / a13acde3f0e3: the copy in the metadata reads as the text does, or the replay shows it."""
    from gateway import inbound_record
    from tests.agent.test_redact_cards import VISA
    from tests.gateway.test_inbound_record_card_mask import KNOB, _cfg
    tid, read = _read(env)
    folded = _notice(tid)
    reads = [text.format(card=VISA) for text in said]
    _queue_and_release(read, [*(dataclasses.replace(read, text=text, metadata=dict(read.metadata)) for text in reads), folded])
    assert folded.metadata["wake_kept_reads"] == reads
    with _cfg(**{KNOB: True}):
        text, fields = inbound_record.spooled(None, {"metadata": folded.metadata}, folded.source, folded.text)
    for stored in (text, str(fields["metadata"])):
        assert VISA not in stored and "817" not in stored
    (slot,) = _queue_and_release(read, [_spooled(folded, text, fields["metadata"]), tid])
    assert VISA not in slot and slot.count(f"XXXXXXXXXXXX{VISA[-4:]}") == 1
    assert slot.count("the child's read:") == 1 and slot.count("earlier notices for this card") == 1


def test_a_replayed_notice_brings_older_reads_than_the_digest_line_holds(env):  # health: allow F811 -- a pytest fixture
    """Prism abfe63e01daa: at the limit the newest live read stays. A /stop's release keeps the order of the queue."""
    tid, read = _read(env)
    folded = _notice(tid)
    _queue_and_release(read, [*(_nth(read, n) for n in range(1, 10)), folded])
    digest = _queue_and_release(read, [FILLER, _nth(read, 10), _spooled(folded)])[-1]
    assert digest.startswith("[wake digest]") and _shown(digest) == list(range(3, 11))
    (digest,) = _queue_and_release(read, [_nth(read, 1), tid, "STOP", *(_nth(read, n) for n in range(2, 10)), tid, "RUN"])
    assert digest.startswith("[wake digest]") and _shown(digest) == list(range(2, 10))


def test_a_notice_that_says_the_same_as_a_read_does_not_replace_it(env):  # health: allow F811 -- a pytest fixture
    """Prism 37bdb50a70e8: only a read stands for a read; the notice takes over its pin and category too."""
    tid, read = _read(env)
    text, same = read.text, _notice(tid, read.text, notification_category="diagnostic")
    _queue_and_release(read, ["READ", same])
    assert same.metadata["wake_kept_reads"] == [text] and "notification_category" not in same.metadata
    assert same.metadata["gateway_session_id"] == read.metadata["gateway_session_id"]
    (slot,) = _queue_and_release(read, [_spooled(same), tid])
    assert slot.count(text) == 1


@pytest.mark.parametrize("page_first", [False, True], ids=["replaces", "page"])
def test_a_read_that_ends_like_a_folded_line_keeps_that_line(env, page_first):  # health: allow F811 -- a pytest fixture
    """Prism 8ac0f149226e: only a wake that came folded has a folded-notices line to take off."""
    tid, read = _read(env)
    text = "Finding\n\n[1 earlier notice for this card: review]"
    odd = dataclasses.replace(read, text=text, metadata=dict(read.metadata))
    page = _notice(tid, "review deadman page", wake_name="kanban review deadman")
    (slot,) = _queue_and_release(read, [odd, page, tid] if page_first else [tid, odd, tid])
    assert slot.endswith(f"the child's read:\n{text}")


# --- t_94d86102: the other copies of a wake's words in the restart spool ----------------------------------------------

@pytest.mark.parametrize("said", [
    "the child saw card {card} in the log",
    '{{"card":{card},"cvc":817}}',
    "{card} is on the card\n\n[1 earlier notice for this card: handback]",
], ids=["prose", "json", "folded"])
def test_a_masked_restart_masks_the_card_entries_too(env, monkeypatch, said):  # health: allow F811 -- a pytest fixture
    """The entry's text stays equal to the turn's, so a wake that went stale meanwhile is still dropped."""
    from gateway import inbound_record, kanban_wake_freshness as fresh
    from tests.agent.test_redact_cards import VISA
    from tests.gateway.test_inbound_record_card_mask import KNOB, _cfg
    _tid, read = _read(env)
    text = said.format(card=VISA)
    (entry,) = read.metadata["kanban_wake_cards"]
    meta = {**read.metadata, "wake_digest_line": f"o/r#1: {VISA}",
            "kanban_wake_cards": [{**entry, "text": text.split("\n\n[")[0]}]}
    with _cfg(**{KNOB: True}):
        masked, fields = inbound_record.spooled(None, {"metadata": meta}, read.source, text)
    assert VISA not in masked and VISA not in str(fields["metadata"])
    assert '"cvc":817' not in str(fields["metadata"])   # not a bare 817: the metadata holds epoch times
    assert VISA in meta["kanban_wake_cards"][0]["text"]   # the live event is not touched
    monkeypatch.setattr(fresh, "read_status", lambda board, task_id: "archived")
    assert fresh.filter_event(_spooled(read, masked, fields["metadata"]))


def test_a_masked_restart_masks_a_card_entry_the_text_does_not_show(env):  # health: allow F811 -- a pytest fixture
    """A combined message keeps the whole line of an event that went straight to the chat; its own text may be cut."""
    from gateway import inbound_record
    from tests.agent.test_redact_cards import VISA
    from tests.gateway.test_inbound_record_card_mask import KNOB, _cfg
    _tid, read = _read(env)
    (entry,) = read.metadata["kanban_wake_cards"]
    cards = [{**entry, "text": ""}, {**entry, "text": f"card {VISA}"}]
    with _cfg(**{KNOB: True}):
        _text, fields = inbound_record.spooled(None, {"metadata": {"kanban_wake_cards": cards}}, read.source, "[wake digest] 2")
    assert [card["text"] for card in fields["metadata"]["kanban_wake_cards"]] == ["", f"card XXXXXXXXXXXX{VISA[-4:]}"]
    with _cfg(**{KNOB: False}):
        _text, fields = inbound_record.spooled(None, {"metadata": {"kanban_wake_cards": cards}}, read.source, "[wake digest] 2")
    assert fields["metadata"]["kanban_wake_cards"] == cards


def test_a_masked_restart_masks_an_obligation_wake():
    """Its rows repeat the text, and the stale check wants the two equal."""
    from gateway import inbound_record, kanban_wake_freshness as fresh
    from tests.agent.test_redact_cards import VISA
    from tests.gateway.test_inbound_record_card_mask import KNOB, _cfg
    text, meta = fresh.obligation_wake(
        "[obligations] card t_00000001 has 1 open decision(s); claim one to hold it:\n"
        f"- ob_1a2b (x): refund {VISA}?\n  claim: hermes kanban --board default obligation claim ob_1a2b")
    assert meta
    with _cfg(**{KNOB: True}):
        masked, fields = inbound_record.spooled(None, {"metadata": meta}, None, text)
    kept = fields["metadata"]["kanban_wake_obligations"]
    assert VISA not in masked and VISA not in str(kept)
    assert kept["text"] == masked == "\n".join([kept["header"], kept["rows"][0]["text"]])


@pytest.mark.parametrize("dot", ["", "."], ids=["unbroken", "dots"])
def test_a_line_is_not_cut_inside_a_card_number(dot):
    """Prism e430f3a0a9f7: the mask does not know a cut number, and the masked turn shows the four digits it lacks."""
    from gateway import inbound_record, wake_digest
    from tests.agent.test_redact_cards import VISA
    from tests.gateway.test_inbound_record_card_mask import KNOB, _cfg
    number = dot.join(VISA[i:i + 4] for i in range(0, 16, 4))
    for shown in range(1, len(number) + 2):   # how much of the number stands before the cut
        reason = "a" * (wake_digest._ACTION_LINE_MAX - 2 - shown) + f" {number} was declined at the shop"
        meta = wake_digest.mechanical_line_meta([{"trigger": "mechanical_wake", "reason": reason}], str)
        with _cfg(**{KNOB: True}):
            text, fields = inbound_record.spooled(None, {"metadata": meta}, None, reason)
        line = fields["metadata"]["wake_digest_line"]
        assert VISA[-4:] in text and line.endswith("…") and VISA[:4] not in line
