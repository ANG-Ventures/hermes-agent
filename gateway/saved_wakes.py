"""Kanban wakes that wait in a busy chat's saved queue (``gateway.chat_queue_in_process: false``): how one is admitted,
folded into the wake or digest that waits for its card already, and split at a /new. The rules are the in-process
queue's (``gateway.run_busy``); what differs is that the waiting wake is a committed row, merged inside the store's write.
"""
from __future__ import annotations

import asyncio
import copy
import dataclasses
import functools
import hashlib
import json
from typing import Any, Optional

from gateway import wake_digest
from gateway.kanban_wake_freshness import DIGEST_ID_KEY, META_KEY
from gateway.run_busy import (
    WAKE_FOLDED_KINDS,
    _add_to_wake_digest,
    _is_deadman_wake,
    _is_failsafe,
    _is_pinned,
    _new_wake_digest,
    _render_wake_digest,
    _wake_binding,
    _wake_notice_kind,
    _with_folded_note,
)
from gateway.wake_queue_fold import show_whole


def _keep_envelope(payload, previous):
    """The saved notice's destination and category, under the incoming wake's identity."""
    new, old = payload['native_text_v1'], previous['native_text_v1']
    payload['native_text_v1'] = {**old, 'event': new['event'], 'automation': {
        **old['automation'], 'identity': new['automation']['identity']}}


def _mark_deadman_episode(waiting: str, episode: dict, page: Any) -> tuple[str, dict]:
    """Mark *page* on the saved notice it repeats; what ``_record_deadman_episode`` needs once that is committed."""
    before = episode.get("deadman_suppressed")
    episode["deadman_suppressed"] = "tier2" if before == "tier2" or _is_failsafe(page) else "tier1"
    return waiting, {"deadman_suppressed": before}


def _digest_key(binding: Any) -> str:
    return 'digest:' + hashlib.sha256(json.dumps(binding).encode()).hexdigest()


def saved_wake_key(payload: dict) -> Optional[str]:
    """The coalesce key ``admit_busy_wake`` gave a saved wake: its digest's, else its card's, if it names one."""
    if 'wake_digest' in payload:
        return _digest_key(payload['wake_digest']['binding'])
    return f"card:{payload['wake_card']}" if payload.get('wake_card') else None


def without_pinned_wakes(payload: dict) -> tuple[Optional[dict], list[str]]:
    """A saved wake at a /new: what goes to the fresh conversation (None: nothing), and the cards that stay out
    of it ("?": a wake that names none), because their wake is pinned to the closed one."""
    state = payload.get('wake_digest')
    if state is None:
        return (None, [payload.get('wake_card') or '?']) if payload.get('wake_pinned') else (payload, [])
    dropped = [card for card, line in state['cards'].items() if line.get('pinned')]
    cards = {card: line for card, line in state['cards'].items() if card not in dropped}
    other = state['other']
    if state.get('pinned') and other:
        dropped, other = [*dropped, '?'], []
    if not dropped:
        return payload, []
    if not cards and not other:
        return None, dropped
    state = {**state, 'cards': cards, 'other': other}
    payload = {**payload, 'wake_digest': state, 'text': _render_wake_digest(state)}
    if entries := payload.get('wake_freshness', {}).get(META_KEY):   # no row says a card that stays out was delivered
        payload['wake_freshness'] = {**payload['wake_freshness'], META_KEY: [
            c for c in entries if c['task_id'] in cards or (other and c['task_id'] not in dropped)]}
    return payload, dropped


def _merge_wake(event, payload, previous, *, digest, repeats):
    # The store calls this under its writer lock with ONLY a still-queued predecessor. ``repeats`` receives, for a
    # page about a card that waits here already, what ``_mark_deadman_episode`` returns.
    page = _is_deadman_wake(event)
    card = (event.metadata or {}).get('card_id')
    if digest:
        payload.pop('wake_freshness', None)  # a digest is not the incoming card's text
        item = _new_wake_digest(event)
        if previous:
            item._wake_digest = previous['wake_digest']
            item.metadata.update(previous.get('wake_freshness', {}))
            line = previous['wake_digest']['cards'].get(card)
            result = 'notification_category' not in payload['native_text_v1']['automation']
            _keep_envelope(payload, previous)  # the other cards' too: this wake may carry another binding
            if page and line:
                repeats[:] = _mark_deadman_episode('wake digest', line, event)
            elif result:  # a diagnostic turn's reply may be muted whole: one result makes the digest a result
                payload['native_text_v1']['automation'].pop('notification_category', None)
        event = copy.copy(event)   # the store can call this again
        show_whole(event, past_budget=True)
        _add_to_wake_digest(item, event)
        payload.update(text=item.text, wake_digest=item._wake_digest)
        if META_KEY in item.metadata:   # its cards, without their text: their release-log rows are written at delivery
            payload['wake_freshness'] = {k: item.metadata[k] for k in (META_KEY, DIGEST_ID_KEY)}
    else:
        kind = _wake_notice_kind(event)
        # A folded wake that a restart queued again brings its kinds and its reads: not part of its own text.
        newest, meta = wake_digest.base_text(event), event.metadata or {}
        folded, own = meta.get(WAKE_FOLDED_KINDS) or [], wake_digest.as_reads(meta.get(wake_digest.KEPT_READS_KEY))
        payload.update(wake_kinds=folded, notice_kind=kind, wake_base_text=newest, wake_reads=own,
                       wake_pinned=_is_pinned(event), wake_card=card,
                       wake_child_read=wake_digest.is_child_read(meta))
        if previous:
            old, base = previous['notice_kind'], previous.get('wake_base_text', previous['text'])
            reads = wake_digest.as_reads(previous.get('wake_reads'))
            child_read = wake_digest.is_child_read({'wake_sub': old, **previous})
            kinds = [*previous['wake_kinds'], kind if page else old, *folded]
            if page:
                payload['deadman_suppressed'] = previous.get('deadman_suppressed')
                repeats[:] = _mark_deadman_episode(old, payload, event)
            if page and not (old == 'review deadman' or (old == 'review deadman FAILSAFE' and _is_failsafe(event))):
                _keep_envelope(payload, previous)
                payload.update(notice_kind=old, wake_base_text=base,
                               wake_freshness=previous.get('wake_freshness', {}),
                               wake_pinned=previous.get('wake_pinned', False),
                               wake_child_read=child_read)
            else:
                # Newer text in the slot: the wake stays with its conversation, and a child's read stays whole.
                payload['wake_pinned'] = payload['wake_pinned'] or previous.get('wake_pinned', False)
                reads = wake_digest.join_reads(own, wake_digest.join_reads(reads, [base] if child_read else []),
                                               head=newest if payload['wake_child_read'] else None)
            text = _with_folded_note(payload['wake_base_text'], kinds)
            if reads:
                # As a digest: the notice going stale must not drop the read with it.
                payload['wake_freshness'] = {k: v for k, v in payload.get('wake_freshness', {}).items()
                                             if k not in ('kanban_wake_cards', 'kanban_wake_obligations')}
                # The read is a result: a chat that hides warnings must not mute it (Prism c698d7787586).
                payload['native_text_v1']['automation'].pop('notification_category', None)
            payload.update(wake_kinds=kinds, wake_reads=reads, text=wake_digest.with_reads(text, card, reads))
    return payload


async def admit_busy_wake(authority, key, event, adapter) -> bool:
    """Save a labelled wake for the running chat. False: the route has no committed message whose sender it
    can run as (``admit_route_wake``'s rule), nothing was written and the caller keeps the adapter queue."""
    from agent.redact_cards import mask_card_numbers_deep, mask_user_message_content
    from gateway import session_queue_hold
    from gateway.inbound_record import submitted
    from gateway.session_automation import require_route_owner, route_wake_identity, snapshot_automation, _settle_coalesced
    from gateway.session_authority import LiveSession, admission_row
    from gateway.session_contract import SessionRef
    from gateway.session_envelope import restore_native_source
    from gateway.session_runtime_workers import tracked_write
    from persistence.authority.admissions import AdmissionFacts, AdmissionHold
    from persistence.core.errors import AuthorityRefusal

    runner = authority.runner
    authority._require_admission_open()
    meta = event.metadata or {}
    identity = route_wake_identity(runner, event.source, 'kanban-wake')
    if line := meta.get(wake_digest.DIGEST_LINE_KEY):   # built from the raw reason: a digest shows it, not the text
        meta[wake_digest.DIGEST_LINE_KEY] = mask_user_message_content(line, event.text)
    event.text = mask_user_message_content(event.text)
    if wake_digest.KEPT_READS_KEY in meta:   # the text holds them too, and is masked alike
        meta[wake_digest.KEPT_READS_KEY] = [mask_user_message_content(read) if isinstance(read, str) else read
                                            for read in wake_digest.as_reads(meta[wake_digest.KEPT_READS_KEY])]
    route = {k: meta[k] for k in ('gateway_session_key', 'gateway_session_id', 'notification_category',
                                 'requester_user_id') if k in meta}
    route.setdefault('gateway_session_id', runner.session_store.peek_session_id(key))
    snapshot = dataclasses.replace(event, metadata=route)
    try:
        payload, entry = snapshot_automation(authority, adapter, snapshot, identity)
    except AuthorityRefusal as exc:
        if exc.reason != 'not_found':
            raise
        return False
    markers = {k: meta[k] for k in ('kanban_wake_cards', 'kanban_wake_obligations') if k in meta}
    if meta.get('kanban_owner_wake'):  # a drop at the turn's route check pages by these two
        markers.update({k: meta[k] for k in ('kanban_owner_wake', 'card_id') if k in meta})
    if markers:
        payload['wake_freshness'] = mask_card_numbers_deep(markers)
    ref = SessionRef(authority.profile_id, payload['native_text_v1']['automation']['owner'])
    if (entry.session_key != key
            or (meta.get('gateway_session_strict') and meta.get('gateway_session_id') != entry.session_id)):
        raise AuthorityRefusal('admission_conflict')
    # As in admit_automation: after /new nothing but wakes may have reached the fresh session yet.
    authority.sessions.setdefault(ref.session_id, LiveSession(restore_native_source(payload, runner), key))
    decision = AdmissionHold()
    card = meta.get('card_id')
    repeats = []

    def write():
        require_route_owner(authority, key, ref)

        def admit(digest):
            # As in _coalesce_card_wake, one slot per card whatever its binding: the owner wake is pinned
            # to its session, the notifier's wake and the deadman's page for the same card are not.
            own = _digest_key(_wake_binding(event))
            facts = AdmissionFacts('wake', 'digest' if digest else event.wake_kind,
                                   own if digest else (f'card:{card}' if card else None))
            def select(saved):
                nonlocal digest
                named = next((name for name, old in saved.items() if card and 'wake_digest' in old
                              and card in old['wake_digest']['cards']), None)
                digest = named is not None
                return AdmissionFacts('wake', 'digest', named) if digest else facts

            row, _ = authority.persistence.admissions.admit_wake(
                epoch=authority.epoch, principal_id='automation:' + key, session_id=ref.session_id,
                request_id=identity, payload=submitted(payload, runner, event.source), facts=facts, gate=authority.gate_refusal,
                hold_result=decision, select=None if digest else select,
                merge=lambda incoming, old: _merge_wake(
                    event, incoming, old, digest=digest, repeats=repeats))
            return admission_row(row)
        try:
            return admit(False)
        except AuthorityRefusal as exc:
            if exc.reason != 'queue_full':
                raise
            return admit(True)

    async def committed(row):
        session_queue_hold.inherit_stored(authority, ref, identity, decision.held)
        await _settle_coalesced(authority, ref, decision.coalesced)
        if repeats:
            waiting, episode = repeats
            await asyncio.to_thread(runner._record_deadman_episode, key, card, episode, event, waiting)
        return authority._admitted(ref, event, row)

    await tracked_write(authority, write, then=committed, ordered=True,
                        after=functools.partial(authority._schedule_admitted, ref))
    return True
