"""Contract cases for the claim order and what admission facts change: people before wakes, a moved place, one queued row per coalesce key, separate limits for people and wakes, and a stopped queue that stays held whatever the order."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from persistence import AuthorityRefusal
from persistence.authority.admissions import AdmissionFacts, AdmissionHold, QueuedFold, QueuedReplacement
from persistence.authority.vocabulary import ADMISSION_QUEUE_MAX, ADMISSION_WAKE_MAX
from persistence.conversation.sessions import NewSession

SESSION = "sess-order"
PRINCIPAL = "principal-order"
PERSON = AdmissionFacts("person")
WAKE = AdmissionFacts("wake", wake_kind="kanban")


def _card(key: str) -> AdmissionFacts:
    return AdmissionFacts("wake", wake_kind="kanban", coalesce_key=key)


@pytest.fixture
def queue(backend, scope_a):
    store = backend.open(scope_a)
    store.sessions.create(NewSession(session_id=SESSION, source="contract"))
    return _Queue(store, store.runtime.begin_epoch(instance_id="instance-order"))


class _Queue:
    def __init__(self, store, epoch):
        self.store, self.epoch = store, epoch

    def admit(self, request_id, facts=None, **extras):
        return self.store.admissions.admit(epoch=self.epoch, principal_id=PRINCIPAL, session_id=SESSION, request_id=request_id,
                                           payload={"text": extras.pop("text", request_id)}, facts=facts, **extras)[0]

    def refused(self, request_id, facts=None):
        with pytest.raises(AuthorityRefusal) as refused:
            self.admit(request_id, facts)
        return refused.value.reason

    def move(self, row, before=None):
        return self.store.turn_facts.move(admission_id=row.admission_id, before=before and before.admission_id)

    def claim(self, session_id=SESSION, **kwargs):
        return self.store.admissions.claim(epoch=self.epoch, session_id=session_id, **kwargs)

    def pending(self, session_id=SESSION):
        return self.store.admissions.list(session_id=session_id)

    def view(self, session_id):
        """The queue as the gateway orders it from the same rows."""
        from gateway.session_authority import admission_row
        from gateway.session_queue_hold import queue_order
        return [row["request_id"] for row in sorted(map(admission_row, self.pending(session_id)), key=queue_order)]

    def drain(self, session_id=SESSION):
        """The request ids in the order the store claims them, checked against the gateway's own order."""
        expected, order = self.view(session_id), []
        while claimed := self.claim(session_id):
            order.append(claimed.request_id)
            self.store.admissions.settle(epoch=self.epoch, admission_id=claimed.admission_id, generation=claimed.generation, outcome="completed")
        assert order == expected
        return order


# ── order ─────────────────────────────────────────────────────────────────────


def test_rows_without_facts_keep_admission_order_behind_redirects(queue):
    for request_id, intent in (("a", "queue"), ("b", "steer"), ("r1", "redirect"), ("c", "queue"), ("r2", "redirect")):
        queue.admit(request_id, intent=intent)
    assert queue.drain() == ["r1", "r2", "a", "b", "c"]


def test_a_person_admitted_after_two_wakes_is_claimed_first(queue):
    queue.admit("w1", WAKE)
    queue.admit("goal", AdmissionFacts("goal"))
    queue.admit("p1", PERSON)
    queue.admit("p2", PERSON)
    queue.admit("fix", PERSON, intent="redirect")
    # CONTRACT: redirects, then people, then the rest, each in admission order.
    assert queue.drain() == ["fix", "p1", "p2", "w1", "goal"]


def test_a_row_from_before_the_facts_is_never_overtaken_by_a_later_person(queue):
    queue.admit("w1", WAKE)
    queue.admit("old")
    queue.admit("p1", PERSON)
    assert queue.drain() == ["old", "p1", "w1"]


def test_a_moved_row_keeps_its_place_after_the_store_is_reopened(backend, scope_a, queue):
    _w1, _w2, w3 = (queue.admit(name, WAKE) for name in ("w1", "w2", "w3"))
    p1, _p2, p3 = (queue.admit(name, PERSON) for name in ("p1", "p2", "p3"))
    assert queue.move(p3, before=p1)
    # CONTRACT: a wake moved before a person goes to the front of the wakes, never ahead of the people.
    assert queue.move(w3, before=p1)
    if backend.capabilities.reopen_durability:
        backend.reopen()
    queue.store = backend.open(scope_a)
    queue.epoch = queue.store.runtime.begin_epoch(instance_id="restarted")
    queue.store.admissions.recover(epoch=queue.epoch)
    queue.admit("late", WAKE)
    assert queue.drain() == ["p3", "p1", "p2", "w3", "w1", "w2", "late"]


def test_a_move_changes_no_place_outside_its_group(queue):
    w1 = queue.admit("w1", WAKE)
    queue.admit("old1")
    queue.admit("old2")
    p1, p2, w2 = queue.admit("p1", PERSON), queue.admit("p2", PERSON), queue.admit("w2", WAKE)
    # The rows without facts were admitted before both people, and no move names them.
    assert queue.move(w2, before=w1) and queue.move(p2, before=p1)
    assert queue.drain() == ["old1", "old2", "p2", "p1", "w2", "w1"]


def test_moved_rows_carried_to_another_session_stay_behind_what_waits_there(queue):
    queue.store.sessions.create(NewSession(session_id="sess-next", source="contract"))
    for name in ("n1", "n2"):
        queue.store.admissions.admit(epoch=queue.epoch, principal_id=PRINCIPAL, session_id="sess-next", request_id=name,
                                     payload={"text": name}, facts=PERSON)
    p1, p2 = queue.admit("p1", PERSON), queue.admit("p2", PERSON)
    assert queue.move(p2, before=p1)
    queue.store.admissions.rehome_queued(epoch=queue.epoch, old_session_id=SESSION, new_session_id="sess-next", principal_prefix=PRINCIPAL)
    assert queue.drain("sess-next") == ["n1", "n2", "p2", "p1"]


# ── batches ───────────────────────────────────────────────────────────────────


def test_a_batch_is_the_rows_after_the_head_in_claim_order(queue):
    w1, p1, p2 = queue.admit("w1", WAKE), queue.admit("p1", PERSON), queue.admit("p2", PERSON)
    assert queue.move(p2, before=p1)
    # CONTRACT: the order before the move no longer names the head's siblings.
    assert queue.claim(head=p2.admission_id, batch=(w1.admission_id,)) is False
    claimed = queue.claim(head=p2.admission_id, batch=(p1.admission_id,))
    assert [claimed.request_id, *(row.request_id for row in claimed.batch)] == ["p2", "p1"]
    # A returned claim gives every member its own place back.
    queue.store.admissions.return_claim(epoch=queue.epoch, admission_id=claimed.admission_id, generation=claimed.generation,
                                        queued_owner_epoch=claimed.queued_owner_epoch, batch={p1.admission_id: queue.epoch})
    assert queue.drain() == ["p2", "p1", "w1"]


@pytest.mark.parametrize("facts", [(PERSON, PERSON), (None, PERSON), (PERSON, None)])
def test_a_redirect_starts_alone(queue, facts):
    redirect, follower = queue.admit("r1", facts[0], intent="redirect"), queue.admit("a", facts[1])
    assert queue.claim(head=redirect.admission_id, batch=(follower.admission_id,)) is False
    assert queue.claim(head=redirect.admission_id).batch == ()


def test_without_facts_a_redirect_starts_with_the_rows_admitted_after_it(queue):
    queue.admit("earlier")
    redirect, a, r2 = queue.admit("r1", intent="redirect"), queue.admit("a"), queue.admit("r2", intent="redirect")
    # CONTRACT: the rule from before facts: the followers are the later rows by admission, whatever their intent.
    assert queue.claim(head=redirect.admission_id, batch=(r2.admission_id,)) is False
    claimed = queue.claim(head=redirect.admission_id, batch=(a.admission_id, r2.admission_id))
    assert [claimed.request_id, *(row.request_id for row in claimed.batch)] == ["r1", "a", "r2"]
    assert [row.request_id for row in queue.pending() if row.status == "queued"] == ["earlier"]


def test_the_claim_refuses_a_batch_that_joins_a_person_with_a_wake_they_overtook(queue):
    w1, p1, w2 = queue.admit("w1", WAKE), queue.admit("p1", PERSON), queue.admit("w2", WAKE)
    assert queue.claim(head=p1.admission_id, batch=(w1.admission_id,)) is False
    assert queue.claim(head=p1.admission_id, batch=(w1.admission_id, w2.admission_id)) is False
    assert [row.status for row in queue.pending()] == ["queued"] * 3
    # A wake admitted after the person still starts with them.
    queue.store.admissions.cancel(epoch=queue.epoch, admission_id=w1.admission_id)
    assert [row.request_id for row in queue.claim(head=p1.admission_id, batch=(w2.admission_id,)).batch] == ["w2"]


def _picked(queue, monkeypatch):
    """The batch the gateway's drain picks from the store's rows, for a LOCAL session a viewer watches."""
    from gateway import session_queue_batch
    from gateway.config import Platform
    from gateway.session_authority import admission_row

    async def validate(*_args):  # the submitter checks need a live authority; the order is the subject
        return None

    def automation(payload):
        return {"identity": "process:1", "wakes_parent": True} if payload["text"].startswith("w") else None

    monkeypatch.setattr(session_queue_batch, "_validate", validate)
    monkeypatch.setattr(session_queue_batch, "automation_descriptor", automation)
    monkeypatch.setattr(session_queue_batch, "_producer", lambda _identity: next(iter(session_queue_batch._NOTED_PRODUCERS)))
    live = SimpleNamespace(source=SimpleNamespace(platform=Platform.LOCAL), held_requests=set(), hold_successors={}, subscribers={"v": 1})
    batch = asyncio.run(session_queue_batch.ready_batch(None, None, live, [admission_row(row) for row in queue.pending()]))
    if batch:
        assert queue.claim(head=batch[0]["admission_id"], batch=tuple(row["admission_id"] for row in batch[1:]))
    return [row["request_id"] for row in batch]


def test_a_batch_never_joins_a_person_with_a_wake_they_overtook(queue, monkeypatch):
    for name, facts in (("w1", WAKE), ("p1", PERSON), ("p2", PERSON), ("w2", WAKE)):
        queue.admit(name, facts)
    assert _picked(queue, monkeypatch) == ["p1", "p2"]


@pytest.mark.parametrize("person,wake", [(None, None), (PERSON, WAKE)])
def test_a_wake_that_arrived_after_the_person_still_joins(queue, monkeypatch, person, wake):
    queue.admit("p1", person)
    queue.admit("w1", wake)
    assert _picked(queue, monkeypatch) == ["p1", "w1"]


def test_an_unknown_group_starts_with_the_head_its_claim_named(queue):
    from gateway.session_queue_batch import unknown_group

    async def rows(*, session_id):
        return queue.store.admissions.list(session_id=session_id)

    p1, p2 = queue.admit("p1", PERSON), queue.admit("p2", PERSON)
    assert queue.move(p2, before=p1)
    claimed = queue.claim(head=p2.admission_id, batch=(p1.admission_id,))
    queue.store.admissions.mark_unknown(epoch=queue.epoch, admission_id=p2.admission_id, generation=claimed.generation)
    store = SimpleNamespace(aio=SimpleNamespace(admissions=SimpleNamespace(list=rows)))
    group = asyncio.run(unknown_group(store, SimpleNamespace(session_id=SESSION), p1.admission_id, claimed.generation))
    assert [row.request_id for row in group] == ["p2", "p1"]


# ── one queued row per key ────────────────────────────────────────────────────


def test_two_wakes_for_one_card_leave_one_row_in_the_first_place(queue):
    first = queue.admit("w1", _card("card:a"), text="old")
    queue.admit("w2", _card("card:b"))
    outcome = AdmissionHold()
    second = queue.admit("w3", _card("card:a"), text="new", hold_result=outcome)
    assert [(row.request_id, row.payload["text"]) for row in queue.pending()] == [("w2", "w2"), ("w3", "new")]
    # CONTRACT: the second sender holds its own queued receipt, the first a cancelled one; the caller learns which row went.
    assert second.status == "queued" and outcome.coalesced == (first.admission_id,)
    replaced = queue.store.admissions.get(admission_id=first.admission_id)
    assert (replaced.status, replaced.outcome) == ("terminal", "cancelled")
    # CONTRACT: an exact retry of either replays its own row and queues nothing.
    for request_id, text, row in (("w1", "old", first), ("w3", "new", second)):
        assert queue.admit(request_id, _card("card:a"), text=text).admission_id == row.admission_id
    assert queue.drain() == ["w3", "w2"]
    # CONTRACT: a retry after the turn ran does not run it again.
    assert queue.admit("w3", _card("card:a"), text="new").status == "terminal"
    assert queue.pending() == []


def test_a_key_joins_only_queued_rows_of_its_own_session(queue):
    queue.store.sessions.create(NewSession(session_id="sess-other", source="contract"))
    queue.store.admissions.admit(epoch=queue.epoch, principal_id=PRINCIPAL, session_id="sess-other", request_id="other",
                                 payload={"text": "other"}, facts=_card("card:a"))
    queue.admit("w1", _card("card:a"))
    running = queue.claim()
    queue.admit("w2", _card("card:a"))
    assert [(row.request_id, row.status) for row in queue.pending()] == [("w1", "started"), ("w2", "queued")]
    # A returned claim waits beside the row admitted meanwhile; the next wake for the card joins both.
    queue.store.admissions.return_claim(epoch=queue.epoch, admission_id=running.admission_id, generation=running.generation,
                                        queued_owner_epoch=running.queued_owner_epoch)
    queue.admit("w3", _card("card:a"))
    assert queue.drain() == ["w3"]
    assert len(queue.store.admissions.list(session_id="sess-other")) == 1


@pytest.mark.parametrize("facts", [
    ("nobody", None, None), (None, None, None), (7, None, None), (["wake"], None, None), ({}, None, None),
    ("person", None, "card:a"), ("wake", None, ""), ("wake", None, "k" * 1025), ("wake", None, 7), ("wake", None, ["k"]),
    ("wake", 7, None), ("wake", "", None), ("wake", "k" * 100_000, None), ("wake", ["kanban"], None),
    ("wake", "\ud800", None), ("wake", None, "\ud800")])
def test_facts_outside_the_vocabulary_are_invalid_params(facts):
    with pytest.raises(AuthorityRefusal) as refused:
        AdmissionFacts(*facts)
    assert refused.value.reason == "invalid_params"


@pytest.mark.parametrize("facts", ["wake", 7, {"author_kind": "wake"}, ("wake", None, None), AdmissionFacts, False])
def test_facts_of_another_type_are_invalid_params_and_queue_nothing(queue, facts):
    assert queue.refused("w1", facts) == "invalid_params"
    assert queue.pending() == []


# ── limits ────────────────────────────────────────────────────────────────────


def test_a_full_wake_side_refuses_wakes_and_nobody_else(queue):
    for n in range(ADMISSION_WAKE_MAX):
        queue.admit(f"w{n}", _card(f"card:{n}"))
    assert queue.refused("w-ninth", WAKE) == queue.refused("goal", AdmissionFacts("goal")) == "queue_full"
    # CONTRACT: a digest fits when every wake place is taken, and takes none.
    queue.admit("d1", _card("digest:chat"))
    queue.admit("d2", _card("digest:chat"))
    # CONTRACT: a wake that replaces a queued one needs no place of its own.
    queue.admit("w-again", _card("card:3"))
    for n in range(ADMISSION_QUEUE_MAX):
        queue.admit(f"p{n}", PERSON)
    assert queue.refused("p-over", PERSON) == queue.refused("plain") == "queue_full"
    assert len(queue.pending()) == ADMISSION_QUEUE_MAX + ADMISSION_WAKE_MAX + 1


def test_a_returned_claim_over_the_limit_does_not_refuse_a_replacement(queue):
    for n in range(ADMISSION_WAKE_MAX):
        queue.admit(f"w{n}", _card(f"card:{n}"))
    running = queue.claim()
    queue.admit("w0-again", _card("card:0"))
    queue.store.admissions.return_claim(epoch=queue.epoch, admission_id=running.admission_id, generation=running.generation,
                                        queued_owner_epoch=running.queued_owner_epoch)
    assert len(queue.pending()) == ADMISSION_WAKE_MAX + 1
    # CONTRACT: a wake that replaces a queued one adds no row, so it is never refused; a new one still is.
    queue.admit("w3-again", _card("card:3"))
    assert queue.refused("new", _card("card:new")) == "queue_full"
    assert len(queue.pending()) == ADMISSION_WAKE_MAX + 1


def test_a_digest_leaves_the_wake_places_free(queue):
    queue.admit("d", _card("digest:chat"))
    for n in range(ADMISSION_WAKE_MAX):
        queue.admit(f"w{n}", WAKE)
    assert queue.refused("w-ninth", WAKE) == "queue_full"


def test_people_and_rows_without_facts_share_the_present_limit(queue):
    for n in range(ADMISSION_QUEUE_MAX):
        queue.admit(f"r{n}", (None, PERSON, AdmissionFacts("api"))[n % 3])
    assert queue.refused("over") == queue.refused("person", PERSON) == "queue_full"
    # CONTRACT: a full people's side leaves the wakes theirs.
    queue.admit("w1", WAKE)


# ── a stopped queue ───────────────────────────────────────────────────────────


def _stopped(queue, *names):
    rows = [queue.admit(name, WAKE) for name in names]
    queue.store.admissions.hold_queue(epoch=queue.epoch, session_id=SESSION, request_ids=names)
    return rows


def _assert_held(queue):
    with pytest.raises(AuthorityRefusal) as refused:
        queue.claim()
    assert refused.value.reason == "queue_held"


def test_a_row_that_sorts_ahead_of_a_held_one_is_held_too(queue):
    _stopped(queue, "w1")
    outcome = AdmissionHold()
    queue.admit("p1", PERSON, hold_result=outcome)
    assert outcome.held
    _assert_held(queue)
    # CONTRACT: a person's new input that resumes the queue frees it all, as today.
    queue.admit("p2", PERSON, resumes_hold=True, hold_result=outcome)
    assert not outcome.held
    assert queue.drain() == ["p1", "p2", "w1"]


def test_a_row_without_facts_that_sorts_ahead_of_a_held_wake_is_held_too(queue):
    _stopped(queue, "w1")
    outcome = AdmissionHold()
    queue.admit("plain", hold_result=outcome)
    assert outcome.held
    _assert_held(queue)


def test_rows_without_facts_wait_behind_a_held_one_unheld(queue):
    queue.admit("a")
    queue.store.admissions.hold_queue(epoch=queue.epoch, session_id=SESSION, request_ids=["a"])
    outcome = AdmissionHold()
    queue.admit("b", hold_result=outcome)
    # CONTRACT: as today, the later row is not held; it waits behind the held one.
    assert not outcome.held and queue.store.admissions.queue_hold(session_id=SESSION) == {"a"}
    _assert_held(queue)


@pytest.mark.parametrize("move_the_held_row", [False, True])
def test_a_move_past_the_replacement_of_a_held_wake_is_held(queue, move_the_held_row):
    queue.admit("a", _card("card:a"))
    queue.store.admissions.hold_queue(epoch=queue.epoch, session_id=SESSION, request_ids=["a"])
    waiting = queue.admit("b", WAKE)
    # The replacement is admitted after b but stands in a's place, ahead of it.
    replacement = queue.admit("a-new", _card("card:a"))
    assert queue.move(replacement) if move_the_held_row else queue.move(waiting, before=replacement)
    _assert_held(queue)


def test_a_move_holds_only_what_it_puts_ahead_of_a_held_row(queue):
    first, second, _held, later = (queue.admit(name, WAKE) for name in ("w1", "w2", "w3", "w4"))
    queue.store.admissions.hold_queue(epoch=queue.epoch, session_id=SESSION, request_ids=["w3"])
    # w1 and w2 stood ahead of the held row before each move and still do.
    assert queue.move(second, before=first)
    assert queue.store.admissions.queue_hold(session_id=SESSION) == {"w3"}
    assert queue.move(later, before=first)
    assert queue.store.admissions.queue_hold(session_id=SESSION) == {"w3", "w4"}


def test_a_move_never_starts_a_stopped_queue(queue):
    first, second = _stopped(queue, "w1", "w2")
    later = queue.admit("w3", WAKE)
    assert queue.store.admissions.queue_hold(session_id=SESSION) == {"w1", "w2"}  # it waits behind them, not held
    assert queue.move(later, before=first)
    _assert_held(queue)
    assert queue.move(first) and queue.move(second)
    _assert_held(queue)


@pytest.mark.parametrize("move_the_held_row", [False, True])
def test_a_redirect_moved_ahead_of_a_held_redirect_is_held(queue, move_the_held_row):
    held = queue.admit("r1", PERSON, intent="redirect")
    queue.store.admissions.hold_queue(epoch=queue.epoch, session_id=SESSION, request_ids=["r1"])
    later = queue.admit("r2", PERSON, intent="redirect")
    # CONTRACT: an admission holds no redirect; it waits behind the held one until a move puts it ahead.
    assert queue.store.admissions.queue_hold(session_id=SESSION) == {"r1"}
    assert queue.move(held) if move_the_held_row else queue.move(later, before=held)
    _assert_held(queue)


def test_a_move_does_not_hold_a_redirect_that_already_stood_ahead(queue):
    queue.admit("p1", PERSON)
    queue.store.admissions.hold_queue(epoch=queue.epoch, session_id=SESSION, request_ids=["p1"])
    first, second = (queue.admit(name, PERSON, intent="redirect") for name in ("r1", "r2"))
    assert queue.move(second, before=first)
    assert queue.store.admissions.queue_hold(session_id=SESSION) == {"p1"}
    assert queue.claim().request_id == "r2"


def test_a_wake_that_replaces_a_held_one_is_held(queue):
    queue.admit("w1", _card("card:a"))
    queue.store.admissions.hold_queue(epoch=queue.epoch, session_id=SESSION, request_ids=["w1"])
    outcome = AdmissionHold()
    queue.admit("w2", _card("card:a"), hold_result=outcome)
    assert outcome.held
    _assert_held(queue)


@pytest.mark.parametrize("way", ["edited", "superseded", "same key"])
def test_replacing_a_held_row_holds_nothing_else(queue, way):
    facts = _card("card:a") if way == "same key" else None
    queue.admit("ahead", facts and WAKE)
    held = queue.admit("held", facts)
    queue.store.admissions.hold_queue(epoch=queue.epoch, session_id=SESSION, request_ids=["held"])
    extras = {"edited": {"replaces": QueuedReplacement(held.admission_id)}, "superseded": {"supersedes": held.admission_id}}
    queue.admit("held-new", facts, **extras.get(way, {}))
    # CONTRACT: the row ahead overtook nothing, so it still runs; the replacement stays held.
    assert queue.store.admissions.queue_hold(session_id=SESSION) == {"held", "held-new"}
    first = queue.claim()
    assert first.request_id == "ahead"
    queue.store.admissions.settle(epoch=queue.epoch, admission_id=first.admission_id, generation=first.generation, outcome="completed")
    _assert_held(queue)


def _extras(way, row):
    return {"edited": {"replaces": QueuedReplacement(row.admission_id)}, "superseded": {"supersedes": row.admission_id},
            "folded": {"fold": QueuedFold(row.admission_id, frozenset())}}.get(way, {})


@pytest.mark.parametrize("way", ["same key", "edited", "superseded"])
def test_a_replacement_that_also_names_the_held_wake_takes_its_place(queue, way):
    held = queue.admit("w1", _card("card:a"))
    queue.store.admissions.hold_queue(epoch=queue.epoch, session_id=SESSION, request_ids=["w1"])
    queue.admit("later", WAKE)
    outcome = AdmissionHold()
    queue.admit("w1-new", _card("card:a"), hold_result=outcome, **_extras(way, held))
    # CONTRACT: ``coalesced`` leaves out the row the caller named: it already knows that one is gone.
    assert outcome.held and outcome.coalesced == ((held.admission_id,) if way == "same key" else ())
    _assert_held(queue)
    queue.store.admissions.release_queue_hold(epoch=queue.epoch, session_id=SESSION)
    assert queue.drain() == ["w1-new", "later"]


@pytest.mark.parametrize("new", [None, PERSON, WAKE, _card("card:b"), AdmissionFacts("goal")])
@pytest.mark.parametrize("old", [PERSON, WAKE, _card("card:a")])
@pytest.mark.parametrize("way", ["edited", "superseded"])
def test_a_stopped_place_stays_stopped_whatever_replaces_the_row_in_it(queue, way, old, new):
    held = queue.admit("held", old)
    queue.store.admissions.hold_queue(epoch=queue.epoch, session_id=SESSION, request_ids=["held"])
    queue.admit("later", PERSON if old is PERSON else WAKE)
    queue.admit("card-b", _card("card:b"))
    queue.admit("held-new", new, **_extras(way, held))
    _assert_held(queue)


def test_the_first_row_with_facts_keeps_the_place_it_replaces_stopped(queue):
    held = queue.admit("held")
    queue.store.admissions.hold_queue(epoch=queue.epoch, session_id=SESSION, request_ids=["held"])
    queue.admit("later")
    queue.admit("held-new", PERSON, **_extras("edited", held))
    _assert_held(queue)


def test_a_stopped_redirects_place_stays_stopped(queue):
    held = queue.admit("r1", PERSON, intent="redirect")
    queue.store.admissions.hold_queue(epoch=queue.epoch, session_id=SESSION, request_ids=["r1"])
    queue.admit("r2", PERSON, intent="redirect")
    queue.admit("r1-new", PERSON, supersedes=held.admission_id)
    _assert_held(queue)


def test_a_fold_of_a_held_wake_keeps_its_place_stopped(queue):
    payload = {"text": "done", "local_automation_v1": {"owner": SESSION, "identities": [["completion", "done"]]}}
    held = queue.store.admissions.admit(epoch=queue.epoch, principal_id=PRINCIPAL, session_id=SESSION, request_id="done",
                                        payload=payload, facts=_card("card:a"))[0]
    queue.store.admissions.hold_queue(epoch=queue.epoch, session_id=SESSION, request_ids=["done"])
    queue.admit("batch", _card("card:a"), **_extras("folded", held))
    _assert_held(queue)


@pytest.mark.parametrize("extras", [{}, {"intent": "redirect"}])
def test_without_facts_an_edit_of_a_held_row_leaves_the_later_rows_as_they_were(queue, extras):
    held = queue.admit("held", **extras)
    queue.store.admissions.hold_queue(epoch=queue.epoch, session_id=SESSION, request_ids=["held"])
    queue.admit("later", **extras)
    queue.admit("held-new", **extras, **_extras("edited", held))
    # CONTRACT: as before facts, the edited row goes to the back and the row that waited behind it runs.
    assert queue.store.admissions.queue_hold(session_id=SESSION) == {"held", "held-new"}
    assert queue.claim().request_id == "later"


# ── a move into another session ───────────────────────────────────────────────


NEXT = "sess-next"


@pytest.fixture
def moving(queue):
    """``queue`` with a second session: ``moving(name, facts)`` admits there, ``moving()`` moves SESSION's rows there."""
    queue.store.sessions.create(NewSession(session_id=NEXT, source="contract"))

    def act(name=None, facts=None, **extras):
        if name is None:
            return queue.store.admissions.rehome_queued(epoch=queue.epoch, old_session_id=SESSION, new_session_id=NEXT, principal_prefix=PRINCIPAL)
        return queue.store.admissions.admit(epoch=queue.epoch, principal_id=PRINCIPAL, session_id=NEXT, request_id=name,
                                            payload={"text": name}, facts=facts, **extras)[0]
    return act


def _stop_next(queue, *names):
    queue.store.admissions.hold_queue(epoch=queue.epoch, session_id=NEXT, request_ids=names)


def _next_held(queue):
    with pytest.raises(AuthorityRefusal) as refused:
        queue.claim(NEXT)
    return refused.value.reason == "queue_held"


@pytest.mark.parametrize("facts,extras", [(PERSON, {}), (None, {}), (WAKE, {}), (PERSON, {"intent": "redirect"})])
def test_a_row_moved_into_a_stopped_session_is_held_there(queue, moving, facts, extras):
    queue.admit("moved", facts, **extras)  # older than the held row, so it sorts ahead of it even as a wake
    moving("w1", WAKE)
    _stop_next(queue, "w1")
    assert len(moving()) == 1
    assert queue.store.admissions.queue_hold(session_id=NEXT) == {"w1", "moved"}
    assert _next_held(queue)


def test_a_held_row_moved_in_holds_no_row_that_waits_there(queue, moving):
    moving("p1", PERSON)
    queue.admit("w1", WAKE)
    queue.store.admissions.hold_queue(epoch=queue.epoch, session_id=SESSION, request_ids=["w1"])
    moving()
    assert queue.store.admissions.queue_hold(session_id=NEXT) == {"w1"}
    assert queue.claim(NEXT).request_id == "p1"


@pytest.mark.parametrize("moved_is_newer", [False, True])
@pytest.mark.parametrize("stopped", [None, "here", "there"])
def test_a_move_leaves_one_row_per_key_the_newest_in_the_first_place(queue, moving, moved_is_newer, stopped):
    steps = [lambda: queue.admit("moved", _card("card:a")), lambda: moving("waiting", _card("card:a"))]
    steps[moved_is_newer]()
    moving("later", WAKE)
    steps[not moved_is_newer]()
    if stopped == "there":
        _stop_next(queue, "waiting")
    elif stopped == "here":
        queue.store.admissions.hold_queue(epoch=queue.epoch, session_id=SESSION, request_ids=["moved"])
    ids = moving()
    kept, gone = ("moved", "waiting") if moved_is_newer else ("waiting", "moved")
    assert [row.request_id for row in queue.pending(NEXT)] == (["later", kept])
    # CONTRACT: the moved ids include one another row replaced there; its receipt shows a cancelled row.
    replaced = queue.store.admissions.find(principal_id=PRINCIPAL, session_id=NEXT, request_id=gone)
    assert (replaced.status, replaced.outcome) == ("terminal", "cancelled") and len(ids) == 1
    if stopped:
        assert _next_held(queue)
        queue.store.admissions.release_queue_hold(epoch=queue.epoch, session_id=NEXT)
    assert queue.drain(NEXT) == [kept, "later"]


def test_without_facts_a_move_into_a_stopped_session_keeps_the_admission_order(queue, moving):
    queue.admit("moved")
    moving("waiting")
    _stop_next(queue, "waiting")
    moving()
    # CONTRACT: as before facts, the older moved row runs and the held one stays.
    assert queue.store.admissions.queue_hold(session_id=NEXT) == {"waiting"}
    assert queue.claim(NEXT).request_id == "moved"


def test_a_wake_whose_merge_fails_leaves_the_waiting_one_queued(queue):
    def admit(request_id, merge):
        return queue.store.admissions.admit_wake(
            epoch=queue.epoch, principal_id=PRINCIPAL, session_id=SESSION, request_id=request_id,
            payload={"text": request_id}, facts=_card("card:K"), gate=None, hold_result=AdmissionHold(), merge=merge)

    admit("b", lambda payload, previous: payload)
    before = queue.pending()
    with pytest.raises(ZeroDivisionError):
        admit("c", lambda payload, previous: 1 / 0)
    assert queue.pending() == before
    # CONTRACT: the retry is a new admission, so it merges.
    row, created = admit("c", lambda payload, previous: {"text": previous["text"] + payload["text"]})
    assert created and row.payload == {"text": "bc"}
    assert [r.request_id for r in queue.pending()] == ["c"]


def test_a_moved_wake_can_keep_its_key(queue):
    def admit(session_id, request_id, **extras):
        return queue.store.admissions.admit_wake(
            epoch=queue.epoch, principal_id=PRINCIPAL, session_id=session_id, request_id=request_id,
            payload={"text": request_id}, facts=_card("card:K"), gate=None, hold_result=AdmissionHold(),
            merge=lambda payload, previous: {"text": (previous or {"text": ""})["text"] + payload["text"]}, **extras)

    queue.store.sessions.create(NewSession(session_id="sess-fresh", source="contract"))
    old, _ = admit(SESSION, "b")
    admit("sess-fresh", "b", moves=old.admission_id)
    assert queue.pending() == []
    # CONTRACT: the card's next wake finds the moved one.
    admit("sess-fresh", "c")
    assert [r.payload["text"] for r in queue.pending("sess-fresh")] == ["bc"]
