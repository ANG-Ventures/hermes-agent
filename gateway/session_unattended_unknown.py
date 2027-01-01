"""Settle lost executions without dropping their successors.

Desktop, TUI and API keep their explicit pause. Legacy native chats and unattended
jobs close interrupted. A recorded native execution can instead hand off a reply
or a safety-checked continuation while the unknown row still fences the FIFO.
"""
from __future__ import annotations

import logging
from functools import partial

from persistence.authority.vocabulary import CRON_PRINCIPAL_ID, DIGEST_KEY_PREFIX

logger = logging.getLogger(__name__)


def is_unattended(row) -> bool:
    """True for an admission no person submitted (so nobody can be asked to resend it)."""
    principal = row.get('principal_id') or ''
    if principal == CRON_PRINCIPAL_ID or principal.startswith('automation:'):
        return True
    payload = row.get('payload') or {}
    native = payload.get('native_text_v1') or {}
    # A webhook delivery: the provider already got its 202 and nobody can be asked to resend it.
    # A Kanban card attempt (#134889 KB-8): the dispatcher's marker, committed only by
    # ``SessionAuthority.submit(_kanban_card=...)``; a card row main minted without it still pauses.
    return ('local_automation_v1' in payload or 'kanban_card_v1' in payload
            or 'automation' in native or 'webhook_delivery' in native)


def is_chat_message(row) -> bool:
    """True for a person's message a messaging adapter admitted (a native envelope, not a hosted
    room's dispatch): its chat can be told the turn was lost, so it never needs to pause."""
    payload = row.get('payload') or {}
    return 'native_text_v1' in payload and not str(row.get('request_id') or '').startswith('hosted:')


def _settles_itself(row) -> bool:
    return is_unattended(row) or is_chat_message(row)


def _notice(group):
    from agent.turn_failure_copy import AUTOMATION_INTERRUPTED_NOTICE, LOST_CHAT_TURN_NOTICE
    return AUTOMATION_INTERRUPTED_NOTICE if all(map(is_unattended, group)) else LOST_CHAT_TURN_NOTICE


def _chat_text(group, notice):
    """*notice* as the chat reads it: one line for a turn that had several messages says how many."""
    from agent.turn_failure_copy import LOST_CHAT_TURN_NOTICE, lost_chat_turn_text
    return lost_chat_turn_text(sum(map(_messages_in, group))) if notice == LOST_CHAT_TURN_NOTICE else notice


def _messages_in(row) -> int:
    count = (row.get('payload') or {}).get(_MESSAGES)
    return count if type(count) is int and count > 0 else 1


def _self_settling_unknown(records):
    """One group per lost execution that settles itself."""
    from gateway.session_authority import admission_row
    # Resolution settles the whole execution. Even a single Desktop/TUI/API message in a batch
    # requires an explicit decision, regardless of which item came first.
    groups = {}
    for record in records:
        if record.status == 'unknown':
            key = record.target_session_id, record.owner_epoch, record.generation
            groups.setdefault(key, []).append(admission_row(record))
    return [group for group in groups.values() if all(map(_settles_itself, group))]


def settle_recovered_unattended(store, epoch) -> int:
    """Boot recovery, right after ``admissions.recover`` fenced lost turns ``unknown`` and before
    any FIFO is scheduled: settle every unattended one and warn about each person's lost turn that
    stays a barrier. A chat message settles later, in its drain, once its adapter is connected to
    tell the chat (``settle_unattended_unknown``). Synchronous; runs off the owner loop. *store* is
    the profile's storage interface handle."""
    from agent.turn_failure_copy import AUTOMATION_INTERRUPTED_NOTICE
    records = store.admissions.list_unknown()
    # A detached worker this owner could not verify keeps its execution out of every settlement: the
    # owner's re-check names that session and its remedy, and /discard is refused for it.
    held = {hold['admission_id'] for hold in store.worker_executions.detached_holds(epoch=epoch)}
    held_executions = {(r.target_session_id, r.owner_epoch, r.generation) for r in records if r.admission_id in held}
    records = [r for r in records if (r.target_session_id, r.owner_epoch, r.generation) not in held_executions]
    found = _self_settling_unknown(records)
    unattended = [group for group in found if _notice(group) == AUTOMATION_INTERRUPTED_NOTICE]
    executions = {(row['target_session_id'], row['owner_epoch'], row['generation']) for group in found for row in group}
    for record in records:
        if (record.target_session_id, record.owner_epoch, record.generation) not in executions:
            logger.warning('Session %s admission %s (profile=%s) remains unknown_execution; queued input is '
                           'blocked, not replayed. Use /discard (Slack: /hermes discard) to acknowledge the '
                           'lost turn, or /reset', record.target_session_id, record.admission_id,
                           store.scope.hermes_home_key)
    # A recorded native wake needs its adapter, just like a person's turn.
    return sum(_close_unattended(store, epoch, group[0]) for group in unattended
               if not any(_execution(store, member, epoch) for member in group))


def _close_unattended(store, epoch, row) -> bool:
    from agent.turn_failure_copy import AUTOMATION_INTERRUPTED_NOTICE
    from gateway.session_ingress_media import release_admission_media
    from persistence.core.errors import AuthorityRefusal
    try:
        store.admissions.resolve_unknown(epoch=epoch, admission_id=row['admission_id'],
                                         generation=row['generation'], notice=AUTOMATION_INTERRUPTED_NOTICE)
    except AuthorityRefusal as exc:
        logger.warning('Lost automation admission %s left unknown: %s', row['admission_id'], exc.reason)
        return False
    release_admission_media(store, row['admission_id'])
    logger.info('Lost automation admission %s on session %s settled interrupted (not replayed)',
                row['admission_id'], row['target_session_id'])
    return True


def settle_unrouted_wakes(store, epoch, session_ids) -> int:
    """Native recovery found no chat that still names *session_ids* (``/new`` moved it on), so no pass will ever
    hand off a recorded wake lost there: close it as the boot sweep closes an unrecorded one. A wake whose
    platform is only down keeps its route and waits for the pass its connection runs. Off the owner loop."""
    held = {hold['admission_id'] for hold in store.worker_executions.detached_holds(epoch=epoch)}
    return sum(_close_unattended(store, epoch, group[0]) for session_id in sorted(session_ids)
               for group in _self_settling_unknown(store.admissions.list(session_id=session_id))
               if all(map(is_unattended, group)) and any(_execution(store, member, epoch) for member in group)
               and not any(member['admission_id'] in held for member in group))


# A notice send is bounded and runs beside recovery, never inside it: a slow or stalled adapter must
# not hold up the next chat's queue (boot recovery walks every session in one pass).
_NOTICE_SEND_TIMEOUT_S = 60.0


async def _tell_chat(authority, ref, row, notice):
    """Send *notice* to the chat the lost message came from. Best effort: the settlement already
    committed (and its transcript says the same), so a failed send only costs the reminder."""
    from gateway.platforms.event import MessageEvent
    from gateway.session_envelope import restore_native_source
    from gateway.session_ingress import _execution_scope, deliver_response
    live = authority.sessions.get(ref.session_id)
    try:
        source = restore_native_source(row['payload'], authority.runner)
        adapter = authority.runner._adapter_for_source(source)
        if adapter is None or live is None:
            logger.warning('Lost chat turn %s settled, but no connected adapter could tell its chat',
                           row['admission_id'])
            return
        with await _execution_scope(authority, None):
            await deliver_response(adapter, MessageEvent(text='', source=source), live.route, f'⚠️ {notice}')
    except Exception:
        logger.warning('Lost chat turn %s settled, but telling its chat failed', row['admission_id'], exc_info=True)


def _dispatch_notice(authority, ref, row, notice):
    """Tell the chat on a tracked task of its own, bounded by ``_NOTICE_SEND_TIMEOUT_S``."""
    import asyncio
    tasks = getattr(authority, 'lost_turn_notices', None)
    if tasks is None:
        tasks = authority.lost_turn_notices = set()
    task = asyncio.get_running_loop().create_task(
        asyncio.wait_for(_tell_chat(authority, ref, row, notice), _NOTICE_SEND_TIMEOUT_S),
        name=f"lost-turn-notice:{row['admission_id']}")
    tasks.add(task)

    def finished(done):
        tasks.discard(done)
        # Consumes every outcome: an overdue send cancelled at shutdown is never joined (drain_lost_turn_notices).
        if not done.cancelled() and isinstance(done.exception(), TimeoutError):
            logger.warning('Lost chat turn %s settled, but its chat notice timed out after %.0fs',
                           row['admission_id'], _NOTICE_SEND_TIMEOUT_S)
    task.add_done_callback(finished)


#: How long a retiring owner waits for its pending lost-turn notices before its adapters go away.
NOTICE_SHUTDOWN_GRACE_S = 5.0


async def drain_lost_turn_notices(authority, grace: float = NOTICE_SHUTDOWN_GRACE_S) -> int:
    """Give the pending notice sends one absolute deadline (shutdown / unserve, before adapter
    teardown); at it, cancel the overdue ones and log each one, WITHOUT joining them: a send whose
    cancellation blocks (a rate-limit sleep, a cleanup waiting for disconnect) must not hold up the
    teardown. Their tracked done-callbacks consume the results. Returns how many were cancelled."""
    import asyncio
    pending = [task for task in getattr(authority, 'lost_turn_notices', ()) if not task.done()]
    if not pending:
        return 0
    _, late = await asyncio.wait(pending, timeout=grace)
    for task in late:
        task.cancel()
        logger.warning('Lost chat turn notice %s cancelled at shutdown after %.0fs: the chat was not told',
                       task.get_name().removeprefix('lost-turn-notice:'), grace)
    return len(late)


def _notify_committed(authority, ref, row, notice, record) -> None:
    """The winning resolution's commit callback (shielded with its write): tell the chat once."""
    if getattr(record, 'outcome', None) != 'interrupted':
        logger.info('Lost chat turn %s on session %s settled %s without a notice',
                    row['admission_id'], ref.session_id, getattr(record, 'outcome', None))
        return
    logger.info('Lost chat turn %s on session %s settled interrupted (not replayed); telling the chat',
                row['admission_id'], ref.session_id)
    _dispatch_notice(authority, ref, row, notice)


async def unknown_refusal_cleared(authority, ref, rechecked) -> tuple[bool, bool]:
    """A drain refused ``unknown_execution``: ``(retry the claim, rechecked)``. True when a lost turn
    settled here, or when the refusal is already stale (boot or a redelivery settled the turn between
    the claim and this read: no admission is ``unknown`` any more), retried once. A real current hold
    (an unknown row, or an unknown worker, which refuses the retry again) keeps the pause."""
    if await settle_unattended_unknown(authority, ref):
        return True, rechecked
    if not rechecked and not await unknown_admission_current(authority, ref):
        return True, True
    return False, rechecked


async def unknown_admission_current(authority, ref) -> bool:
    """Whether an admission on *ref* is still ``unknown`` right now (re-read before a drain pauses on
    an ``unknown_execution`` refusal that a concurrent settlement may already have made stale)."""
    import asyncio

    from gateway.session_persistence import authority_persistence
    store = authority_persistence(authority)
    rows = await asyncio.to_thread(store.admissions.list, session_id=ref.session_id)
    return any(record.status == 'unknown' for record in rows)


# Native message IDs are supplied by transports. Only the owner's private principal
# can make a recovery request; neither a client ID nor payload metadata is authority.
_RECOVERY = 'gateway:boot-resume'
# On a recovery's payload: the transcript already holds the question, so the turn continues it.
_STORED_QUESTION = 'resume_stored_question_v1'
# How many times the configured attempts a holder's message gets while the model was never asked it (``_handoff``).
_UNASKED_TIMES = 4
# On a recovery's payload: how many messages the cut turn had taken in, when it was more than one.
_MESSAGES = 'resume_messages_v1'


def continues_stored_question(row) -> bool:
    return row.get('principal_id') == _RECOVERY and row['payload'].get(_STORED_QUESTION) is True


def lost_private_lane(authority, row) -> bool:
    """A command still queued from an earlier owner whose reply was for its sender alone: that lane died with the
    process that received it, so a turn now would answer in the channel."""
    return bool(row['payload'].get('native_text_v1', {}).get('reply_private')) and row['owner_epoch'] != authority.epoch


async def close_lost_head(authority, ref, row):
    """A queued row that can never run: the store refused this recovery's parent (gone, or stopped since the
    handoff), or its private reply lane is gone (``lost_private_lane``). Close it, never as a fresh turn, and tell
    the person's chat the lost turn stays lost."""
    if await authority._refuse_head(ref, row['admission_id'], 'invalid_params') and not is_unattended(row):
        _dispatch_notice(authority, ref, row, _chat_text([row], _notice([row])))


def recovery_parent(store, row):
    if not row or row.get('principal_id') != _RECOVERY or row.get('intent') != 'redirect':
        return None
    from persistence.core.errors import AuthorityRefusal
    parent = store.turn_facts.get(row['request_id'])
    if not parent or parent.session_id != row['target_session_id']:
        raise AuthorityRefusal('invalid_params', field='resume_of')
    return parent.turn_id


def _execution(store, row, epoch):
    from gateway.session_results import came_through_holder, turn_facts_mode
    native = row['payload'].get('native_text_v1')
    if (not native or not is_chat_message(row) or row['owner_epoch'] >= epoch
            or 'webhook_delivery' in native or row['principal_id'].startswith('msgraph:')
            or row['principal_id'] == CRON_PRINCIPAL_ID
            or turn_facts_mode(store) != 'on' and not came_through_holder(row)):
        return None
    found = store.turn_facts.execution(session_id=row['target_session_id'], generation=row['generation'],
                                       head_admission_id=row['admission_id'])
    return found if found and found[0].cause in ('person', 'wake', 'resume') else None


def _asked(message) -> bool:
    """A user row the turn was given, not group chatter the adapter only observed."""
    return message.get('role') == 'user' and not message.get('observed')


def _absorbed(stored) -> list[str]:
    """The uids a stored row absorbed. A malformed value names none: one bad row must not stop recovery."""
    import json

    from session_rules.turns import uid_list
    try:
        return uid_list(json.loads(stored or '[]'))
    except (TypeError, ValueError):
        return []


def _turn_rows(store, target, mark, group):
    """What the cut turn itself wrote. A compaction after the claim writes the messages it keeps again above *mark*,
    under new row ids but their own uid: they are earlier turns', not this question or its answer. The summary and the
    notes it adds are nobody's, unless they absorbed this question. A message id alone does not name the question: a
    Telegram edit runs under the id of the message it edits, so the row must also hold a uid from after *mark*."""
    from persistence.conversation.messages import TranscriptRead, TranscriptView
    from session_rules.origin import origin_of
    rows = [row.as_wire_row() for row in store.messages.read_transcript(
        target, TranscriptRead(after_id=mark, preserve_unparseable_tool_calls=True))]
    if not any(m.get('_compressed_summary') for m in rows):
        return rows
    asked = {member['payload']['native_text_v1']['event'].get('message_id') for member in group} - {None}
    earlier = {uid for sid in store.lineage.lineage(target)
               for row in store.messages.read_transcript(sid, TranscriptRead(view=TranscriptView.ALL)) if row.id <= mark
               for uid in (row.message_uid, *_absorbed(row.absorbed_message_uids))} - {None}
    return [m for m in rows if (m['platform_message_id'] in asked and not earlier.issuperset(
        _absorbed(m['absorbed_message_uids']) or [m['message_uid']])) or not (
        m.get('_compressed_summary') or m['message_uid'] in earlier
        or m['role'] == 'user' and origin_of(m) in ('summary', 'context_note', 'continuation'))]


def _stored_reply(runner, route, source, history):
    """``_crash_left_reply`` for this turn's rows. The claim's watermark bounds them, not a wall clock, and chatter
    observed after the final must not hide it. Boot already cleared the turn's marker, so the silence decision
    is bound by the final row's own timestamp, which that verdict compares."""
    decision = runner.session_store.get_session_metadata(route, 'room_silence_decision', {}) or {}
    return runner._crash_left_reply([m for m in history if m.get('role') != 'user' or _asked(m)], 0, source,
                                    silence_decision=decision, active_token=decision.get('token'))


def _recovery_payload(row, group, history):
    """The cut input under the recovery's name. It is no transport redelivery, so it carries no update id for
    that guard to match; its message id stays, as the address the reply quotes."""
    from gateway.session_queue_batch import compile_claim
    payload = compile_claim(row, group)['payload'] if len(group) > 1 else row['payload']
    native = payload['native_text_v1']
    payload = {**payload, 'native_text_v1': {**native, 'event': {**native['event'], 'platform_update_id': None}}}
    if (messages := sum(map(_messages_in, group))) > 1:
        payload[_MESSAGES] = messages
    if any(map(_asked, history)):
        payload[_STORED_QUESTION] = True  # a later attempt copies it from this row
    return payload


def _handoff(authority, store, ref, row, group):
    """Commit the successor before resolving the barrier. Both writes replay by turn id."""
    from gateway.auto_resume import assess_interrupted_turn, turn_resume_limit
    from gateway.delivery_ledger import compute_obligation_id, ledger_enabled, record_crash_left_reply
    from gateway.fork_ext.restart_policy import _auto_resume_max_attempts
    from gateway.session_envelope import restore_native_source
    from gateway.session_results import came_through_holder
    from persistence.authority.admissions import AdmissionFacts
    from persistence.core.errors import AuthorityRefusal

    found = _execution(store, row, authority.epoch)
    if not found:
        return 'legacy'
    turn, mark = found
    if turn.stop_cause in ('user_stop', 'user_reset'):
        return 'stopped'
    ids = {member['admission_id'] for member in group}
    if any(h['admission_id'] in ids for h in store.worker_executions.detached_holds(epoch=authority.epoch)):
        raise AuthorityRefusal('unknown_execution')
    if any(member['payload']['native_text_v1'].get('reply_private') for member in group):
        return 'legacy'  # what it wrote, or would write now, was for its sender alone
    if store.admissions.find(principal_id=_RECOVERY, session_id=ref.session_id, request_id=turn.turn_id):
        return 'queued'
    if mark is None:
        raise AuthorityRefusal('unknown_execution')
    target = store.lineage.tip(authority.physical_target(ref))
    history = _turn_rows(store, target, mark, group)
    if turn.reply_row is not None:
        history = [m for m in history if m['id'] <= turn.reply_row]
        if not history or history[-1]['id'] != turn.reply_row:
            raise AuthorityRefusal('unknown_execution')
    runner = authority.runner
    source = restore_native_source(row['payload'], runner)
    key = authority.sessions[ref.session_id].route
    text = _stored_reply(runner, key, source, history)
    if text is not None:
        if text:
            if not ledger_enabled():
                return 'legacy'
            adapter = runner._adapter_for_source(source)
            record_crash_left_reply(obligation_id=compute_obligation_id(key, turn.turn_id, text), session_key=key,
                                    platform=source.platform.value, chat_id=source.chat_id, thread_id=source.thread_id,
                                    content=text, since=turn.started_at, adapter_profile=runner._adapter_profile_for_source(source),
                                    routing_metadata=adapter and adapter._final_delivery_metadata(source, {}))
        # As live settlement judges it: an answer the model did not finish is sent, but it completed nothing.
        last = next((m for m in reversed(history) if m['role'] == 'assistant'), {})
        return 'reply' if last.get('finish_reason') == 'stop' else 'partial reply'
    # The cap stops a turn that is replayed at every boot and gets nowhere. One killed before it stored its question
    # asked no model and did nothing, and a holder has no other copy of it: it is tried longer, not for ever.
    # A newer message that interrupted it finds its question in the transcript, but only once it is stored.
    only_copy = came_through_holder(row) and not any(map(_asked, history))
    times = _UNASKED_TIMES if only_copy else 1
    cap = _auto_resume_max_attempts() * times
    # A continued turn opens with an empty user row, which the assessment reads as a resume of rows before it.
    work = [m for m in history if m['role'] != 'user' or m['content'] != '']
    if (turn.reply_row is not None or turn.stop_cause not in (None, 'crash', 'restart', *(('superseded',) if only_copy else ()))
            or (cap and turn.attempt > cap)
            or turn.attempt > turn_resume_limit('always') * times
            or not assess_interrupted_turn(work, before_first_call=True).auto_eligible):
        return 'legacy'
    # Redirect is the store's priority, non-batching lane. The old unknown still fences claims. The digest key
    # keeps it out of the wake limit: a full queue behind the barrier must not refuse what lifts the barrier.
    store.admissions.admit(epoch=authority.epoch, principal_id=_RECOVERY, session_id=ref.session_id,
                           request_id=turn.turn_id, payload=_recovery_payload(row, group, history), intent='redirect', gate=authority.gate_refusal(),
                           facts=AdmissionFacts('resume', coalesce_key=f'{DIGEST_KEY_PREFIX}resume:{turn.turn_id}'))
    return 'queued'


async def settle_unattended_unknown(authority, ref) -> bool:
    """An ``unknown`` head (a turn lost across a restart, or fenced in this owner, e.g. a lost managed
    worker): settle the self-settling ones through the owner's resolution. True when any settled (here
    or by a concurrent caller), so the drain re-reads its FIFO instead of pausing; a Desktop/TUI/API
    turn's ``unknown`` row still pauses it.

    Legacy notices are sent only by the caller that wins the fenced transition."""
    import asyncio

    from gateway.session_persistence import authority_persistence
    from gateway.session_runtime_workers import tracked_write
    from persistence.authority.admissions import claim_order
    from persistence.core.errors import AuthorityRefusal
    store = authority_persistence(authority)
    rows = await asyncio.to_thread(store.admissions.list, session_id=ref.session_id)
    settled = False
    for members in _self_settling_unknown(rows):
        members.sort(key=lambda r: claim_order(intent=r['intent'], author_kind=r['author_kind'], rank=r['rank'], seq=r['seq']))
        row, notice = members[0], _notice(members)
        chat = not is_unattended(row)
        try:
            action = await tracked_write(authority, partial(_handoff, authority, store, ref, row, members))
            if action != 'legacy':
                await authority.resolve_unknown_as_owner(ref, row['admission_id'], row['generation'], owner_settle=True)
                if action in ('reply', 'partial reply'):
                    # Native recovery runs after the normal startup ledger sweep.
                    await authority.runner._redeliver_pending_obligations()
                if action == 'reply':
                    # It was answered before the cut: a hold it was to release ends here, as no turn continues it. Boot's
                    # own sweep may be sending that reply still: then the call above found nothing to claim.
                    from gateway.session_settlement_recovery import release_once_sent
                    await release_once_sent(authority, authority.sessions[ref.session_id], ref, row['admission_id'])
                settled = True
                continue
            # The single notice is scheduled from the shielded commit callback, with the committed
            # record, so cancelling this caller can never leave a settled turn with no notice.
            await authority.resolve_unknown_as_owner(
                ref, row['admission_id'], row['generation'], notice=notice, owner_settle=chat,
                on_commit=partial(_notify_committed, authority, ref, row, _chat_text(members, notice)) if chat else None)
        except AuthorityRefusal as exc:
            if exc.reason == 'stale_generation':
                settled = True  # another caller won this exact transition and owns its notice
                continue
            logger.warning('Lost admission %s left unknown: %s', row['admission_id'], exc.reason)
            continue
        settled = True
    return settled
