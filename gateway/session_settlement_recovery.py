"""Fence an unsettled claim in a live owner without inventing a terminal result."""
import asyncio
import logging
import math
import time
from functools import partial

from gateway.session_ingress_context import TurnNotStarted
from gateway.session_persistence import authority_persistence
from gateway.session_producer_lifecycle import drop_producer_turn
from persistence.authority.admissions import SteerTransfers
from persistence.core.errors import STORE_FAILURES, AuthorityRefusal
from storage_errors import is_disk_full_error

logger = logging.getLogger(__name__)


def _mark_unknown(authority, row):
    # A steer it carried is never replayed: interrupted if delivered, else queued again.
    transfers = _transfers(authority, authority.sessions.get(row['target_session_id']), row)
    return authority_persistence(authority).admissions.mark_unknown(
        epoch=authority.epoch, admission_id=row['admission_id'], generation=row['generation'], transfers=transfers)


def _transfers(authority, live, row) -> SteerTransfers | None:
    """The steers handed to this claim (``prompt.steer_queued``), read once its execution returned."""
    if live is None:
        return None
    from gateway.session_queued_controls import steer_transfers
    with live.event_stream.lock:
        return steer_transfers(authority, row['target_session_id'], row['generation'])


async def recover_failed_settlement(authority, row):
    # A full disk or held SQLite writer may also block the recovery stamp. Retain this owner
    # and its captured result until the storage fence can commit; never manufacture a reply.
    # A full disk does not clear on its own: double the wait per attempt up to the cap and say so
    # once, so hours of outage cost neither a spinning retry loop nor a warning per attempt.
    wait, warned = _FULL_DISK_RETRY_S, False
    while True:
        try:
            from gateway.session_runtime_workers import track_mutation
            writer = track_mutation(authority, asyncio.to_thread(_mark_unknown, authority, row))
            return await asyncio.shield(writer)
        except (OSError, *STORE_FAILURES) as exc:
            if not is_disk_full_error(exc):
                await asyncio.sleep(1)
                continue
            if not warned:
                warned = True
                logger.warning('Admission %s: the disk is full; the recovery stamp retries with backoff '
                               'up to %.0fs until space is freed', row['admission_id'], _FULL_DISK_RETRY_MAX_S)
            else:
                logger.debug('Admission %s: the disk is still full; the recovery stamp retries in %.0fs',
                             row['admission_id'], wait)
            await asyncio.sleep(wait)
            wait = _next_disk_full_wait(wait)


def _local_viewer_streamed_final(response, captured_result):
    """Final reply text for a streamed local-viewer turn whose handler returned ``None`` to
    suppress messaging-adapter resend, matching tui_gateway's ``message.complete`` contract."""
    if (response is not None or captured_result.get('_notification_reply_muted')
            or captured_result.get('silenced') is True):
        return None
    final = captured_result.get('final_response')
    if not isinstance(final, str) or not final:
        return None
    from gateway.response_filters import is_intentional_silence_agent_result
    return None if is_intentional_silence_agent_result(captured_result, final) else final


def completion_payload(row, settled, response, captured):
    # ``status`` is the message.complete contract's TurnStatus: the Desktop
    # extends a Stopped bubble to the persisted partial only on 'interrupted'.
    complete = {
        'text': response, 'content': response, 'admission_id': row['admission_id'],
        'outcome': 'cancelled' if settled['outcome'] == 'interrupted' else settled['outcome'],
        'status': {'completed': 'complete', 'interrupted': 'interrupted'}.get(
            settled['outcome'], 'error')}
    # Only the agent's reuse site sets this (never inferred from equal text): the
    # final repeats a reply the viewer already painted, so it settles in place.
    captured_result = (captured or {}).get('result') or {}
    if captured_result.get('silenced') is True:
        complete['text'] = complete['content'] = ''
    # A gateway-owned refusal brings its own descriptor (``session_cron.execute``); every other failed
    # turn gets the one the TUI path builds from the same result, so the viewer shows the right card.
    surface = captured_result.get('error_surface')
    if not isinstance(surface, dict) and complete['status'] == 'error':
        from agent.error_surface import build_error_surface_from_result
        surface = build_error_surface_from_result(
            captured_result, provider=str(captured_result.get('provider') or ''),
            model=str(captured_result.get('model') or ''))
    if isinstance(surface, dict):
        complete['error_surface'] = surface
    if captured_result.get('local_viewer'):
        if (final := _local_viewer_streamed_final(response, captured_result)) is not None:
            complete['text'] = complete['content'] = final
        if captured_result.get('response_previewed'):
            complete['response_previewed'] = True
        if captured_result.get('response_transformed'):
            complete['response_transformed'] = True
        if isinstance(captured_result.get('warning'), str) and captured_result['warning']:
            complete['warning'] = captured_result['warning']
        if isinstance(captured_result.get('unsaved'), str):
            complete['unsaved'] = captured_result['unsaved']
        if isinstance(captured_result.get('billing_block'), dict):
            complete['billing'] = captured_result['billing_block']
        if isinstance(captured_result.get('failure_reason'), str) and captured_result['failure_reason']:
            complete['failure_reason'] = captured_result['failure_reason']
        if isinstance(captured_result.get('last_reasoning'), str) and captured_result['last_reasoning'].strip():
            complete['reasoning'] = captured_result['last_reasoning'].strip()
    if complete.get('text') and captured_result.get('response_reused'):
        complete['response_reused'] = True
    # The committed row addresses of the turn: a viewer binds the streamed reply to
    # its stored row, so a transcript read racing this frame never paints it twice.
    # ``submission_id`` names whose turn it is: the sending viewer binds its optimistic
    # prompt (``user-<submission_id>``), which the queued admission ack could not name.
    # A local viewer's turn end recorded the session-cumulative stats (``session_usage.publish_usage``):
    # main's TUI read ``message.complete.usage`` for its status bar and ``/usage`` totals.
    if isinstance((captured or {}).get('session_usage'), dict):
        from gateway.session_usage import tui_usage
        complete['usage'] = tui_usage(captured['session_usage'])
    if isinstance(captured_result.get('persisted_turn'), dict):
        complete['persisted_turn'] = {**captured_result['persisted_turn'],
                                      'submission_id': (row.get('submission_ids') or [row['request_id']])[0]}
    return complete


def _publish_completion(authority, live, ref, row, settled, response, captured, unsaved=None):
    """Thread-safe half of terminal publication; the caller holds the stream lock. No SQLite write
    happens here: loop-side readers wait on this lock, so it never spans storage I/O. ``unsaved`` is
    the notice of a reply the full disk would not let settlement store (``_settle_when_space_returns``)."""
    try:
        live.controls.snapshot(ref.session_id, None)
    except Exception:
        logger.exception('Terminal control cleanup failed for admission %s', row['admission_id'])
    complete = completion_payload(row, settled, response, captured)
    if unsaved:
        complete.update(warning=unsaved, failure_reason='disk_full')
    notice = owner_stop_notice(captured, settled['outcome'], row)
    if notice and not complete.get('warning'):
        # ``warning`` is the slot every surface already renders on message.complete (Ink activity
        # line, Desktop toast), so a turn the owner's stop cut short says why (#134889 F1).
        complete['warning'] = notice
    live.event_stream.publish(ref.session_id, complete)


RESTART_INTERRUPT_NOTICE = ('Gateway restarting: this turn was interrupted and will not be run again. '
                            'Send your message again once Hermes reconnects.')
SHUTDOWN_INTERRUPT_NOTICE = ('Gateway shutting down: this turn was interrupted and will not be run again. '
                             'Send your message again once Hermes is back.')


def owner_stop_notice(captured, outcome, row=None):
    """The named notice for a turn the owner's restart/stop interrupted, or None. With the default
    ``agent.restart_drain_timeout: 0`` a restart interrupts in-flight turns at once; the admission
    settles ``interrupted`` and is never replayed, so the viewer is told the restart did it.
    An unattended ``row`` (cron, automation, webhook) has nobody to resend it, so it gets the
    neutral automation copy instead of resend advice (#134889 GW-20, GW-10's rule)."""
    # The cause is the one the turn recorded when it was interrupted (stop() interrupts with these
    # reasons), never the runner's flags at publication: a user Stop whose settlement was delayed
    # until after shutdown began is still the user's Stop.
    from gateway.run import _INTERRUPT_REASON_GATEWAY_RESTART, _INTERRUPT_REASON_GATEWAY_SHUTDOWN
    cause = ((captured or {}).get('result') or {}).get('interrupt_message') if outcome == 'interrupted' else None
    notice = {_INTERRUPT_REASON_GATEWAY_RESTART: RESTART_INTERRUPT_NOTICE,
              _INTERRUPT_REASON_GATEWAY_SHUTDOWN: SHUTDOWN_INTERRUPT_NOTICE}.get(cause)
    if notice is not None and row is not None:
        from gateway.session_unattended_unknown import is_unattended
        if is_unattended(row):
            from agent.turn_failure_copy import AUTOMATION_INTERRUPTED_NOTICE
            return AUTOMATION_INTERRUPTED_NOTICE
    return notice


def gateway_refusal_boundary(captured, outcome):
    """``(notice, display_metadata)`` for a failed turn the gateway itself refused with a renderable
    descriptor (``result.error_surface``: ``session_cron.execute``, ``session_policy.refused_turn_result``), else None."""
    value = (captured or {}).get('result') or {}
    surface, error = value.get('error_surface'), value.get('error')
    if outcome != 'failed' or not isinstance(surface, dict) or not isinstance(error, str) or not error:
        return None
    return error, {'error': error, 'error_surface': dict(surface)}


def _release_media(authority, admission_id):
    """Terminal media cleanup: its own write txn after publication, never under the stream lock."""
    try:
        from gateway.session_ingress_media import release_admission_media
        release_admission_media(authority_persistence(authority), admission_id)
    except Exception:
        logger.exception('Terminal media cleanup failed for admission %s', admission_id)


def commit_and_publish(authority, live, ref, row, response, outcome, captured, settlement):
    """Worker-thread settlement: redaction, encoding and the SQLite write never stall the owner loop.

    The write runs OUTSIDE ``event_stream.lock``: attach, replay, receipts and pending publication
    take that lock on the loop, and a writer held by another process (up to ``_WRITE_PATIENCE_S``)
    would stall every session behind it. Ordering is kept by ``live.settling``: from before the
    write until the completion frame is published, lock holders read this claim as still started,
    so none sees the terminal row without its completion. ``settlement`` receives the committed
    ``(settled, response)`` before publication, so a publish failure is not a lost commit.
    The caller publishes idle ``session.info`` on the loop afterwards (bot receipt wakeups are tasks).
    """
    from gateway.run_runtime import await_stop_write
    from gateway.session_results import finish_result, prepare_result
    from gateway.session_viewer_close import record_client_gone
    record_client_gone(authority, row, captured)
    await_stop_write(live)
    # Compaction, redaction and outcome flags are CPU-only; a retried write reuses them.
    prepared = settlement.get('prepared') or prepare_result(row, response, outcome, captured)
    settlement['prepared'] = prepared
    admission_id = row['admission_id']
    # ``live`` is the drain's own entry: a delete committing on the loop after this write may
    # already have dropped it from ``authority.sessions``.
    with live.event_stream.lock:
        live.settling.update((r['admission_id'], r) for r in (row, *row.get('batch_rows', ())))
    transfers = _transfers(authority, live, row)
    try:
        settlement['settled'], settlement['response'] = finish_result(
            authority_persistence(authority), epoch=authority.epoch, row=row, response=response, outcome=outcome,
            result=captured, prepared=prepared, transfers=transfers)
        with live.event_stream.lock:
            for member in (admission_id, *row.get('batch_ids', ())):
                live.settling.pop(member, None)
                live.shown.pop(member, None)  # the committed rows answer readers from here on
            if not settlement.get('shown'):  # a full disk already ended the turn for its viewers
                _publish_completion(authority, live, ref, row, settlement['settled'], settlement['response'], captured)
    finally:
        with live.event_stream.lock:
            for member in (admission_id, *row.get('batch_ids', ())):
                live.settling.pop(member, None)


# Pauses between settlement attempts after a transient storage error (held writer past its
# patience, full disk). Bounded: the attempts after the last one fall back to the unknown fence,
# except on a full disk (``_settle_when_space_returns``).
_SETTLE_RETRY_DELAYS_S = (0.5, 2.0)
# The wait before the first retry while the disk stays full, and the cap it doubles up to: how soon
# a freed disk lets the FIFO move on, without spinning a core or flooding the log for hours.
_FULL_DISK_RETRY_S = 2.0
_FULL_DISK_RETRY_MAX_S = 30.0


def _next_disk_full_wait(wait: float) -> float:
    """The wait after another disk-full failure: double, never below the first wait, capped at 30 s."""
    return min(max(wait * 2, _FULL_DISK_RETRY_S), _FULL_DISK_RETRY_MAX_S)


def _attempt(authority, live, ref, row, response, outcome, captured, settlement):
    from gateway.session_runtime_workers import track_mutation
    return asyncio.shield(track_mutation(authority, asyncio.to_thread(
        commit_and_publish, authority, live, ref, row, response, outcome, captured, settlement)))


async def settle_with_retry(authority, live, ref, row, response, outcome, captured, settlement):
    """Commit the captured result, retrying a transient storage failure a bounded number of times.

    One locked or full write must not turn a finished answer into an ``unknown`` turn whose result
    lives only in memory. Retrying is exact: a write that committed before reporting failure is
    read back by ``finish_result``, and a failure after the commit (``settled`` set) never retries.
    A fence refusal (``AuthorityRefusal``) is not transient and is raised at once."""
    for delay in (*_SETTLE_RETRY_DELAYS_S, None):
        try:
            return await _attempt(authority, live, ref, row, response, outcome, captured, settlement)
        except (OSError, *STORE_FAILURES) as exc:
            if 'settled' in settlement or (delay is None and not is_disk_full_error(exc)):
                raise
            if delay is None:
                break
            logger.warning('Settlement of admission %s deferred by storage (%r); retrying in %.1fs',
                           row['admission_id'], exc, delay)
            await asyncio.sleep(delay)
    await _settle_when_space_returns(authority, live, ref, row, response, outcome, captured, settlement)


def _reply_row_committed(captured) -> bool:
    """The agent's own flush committed the reply's transcript row (``persisted_turn`` names it
    only once that row committed)."""
    persisted = ((captured or {}).get('result') or {}).get('persisted_turn')
    return isinstance(persisted, dict) and persisted.get('final_assistant_row_id') is not None


def full_disk_notice(authority, captured):
    """What the full disk cost this reply. Only the settlement write is known to have failed: the
    agent's own flush may already have committed the reply's transcript row."""
    from hermes_constants import display_hermes_home
    home = display_hermes_home(authority_persistence(authority).scope.profile_dir)
    if _reply_row_committed(captured):
        return (f'The disk holding {home} is full, so Hermes could not record how this turn ended. '
                'The reply is in the session history; Hermes will record the rest once some disk space is free.')
    return (f'The disk holding {home} is full, so this reply was not saved to the session history. '
            'Free some disk space before you send another message.')


async def _settle_when_space_returns(authority, live, ref, row, response, outcome, captured, settlement):
    """The disk is full: every write, the unknown fence's stamp included, fails until space is freed.

    Waiting on a write here kept the viewer's turn running with no end (its ``message.complete``
    follows the commit). The viewers get the reply's terminal frame now, saying it is not saved,
    while this owner keeps the claim started and retries the exact settlement: once space is freed
    it commits ``completed`` and the FIFO moves on, so the next message runs with no ``/discard``.
    External delivery and the waiter still follow the commit (``settle_and_deliver``).

    A viewer that missed that frame (a replay gap, a resume while the disk is still full) recovers
    the turn from its receipt: ``live.shown`` answers receipt and pending readers with the outcome and
    the stored-to-be result until the commit lands, so it never waits on a frame that is not coming
    and its exit code still reads the result (``completed: False`` of a ``--max-turns`` stop)."""
    logger.warning('Admission %s: the disk is full; its reply is shown unsaved and settlement retries '
                   'with backoff up to %.0fs until space is freed', row['admission_id'], _FULL_DISK_RETRY_MAX_S)
    shown_outcome, stored = settlement['prepared']
    notice = full_disk_notice(authority, captured)
    # The receipt's result carries it too: a viewer that recovers the turn from its receipt prints
    # what its peers read on the frame. The stored result keeps it only for a reply that is lost
    # for good; "will record the rest" is stale once the settlement lands.
    shown = {**stored, 'result': {**stored['result'], 'storage_warning': notice}}
    if not _reply_row_committed(captured):
        stored['result']['storage_warning'] = notice
    with live.event_stream.lock:
        _publish_completion(authority, live, ref, row, {'outcome': shown_outcome}, response,
                            captured, unsaved=notice)
        settlement['shown'] = True
        for member in (row, *row.get('batch_rows', ())):
            live.shown[member['admission_id']] = ({**member, 'status': 'terminal', 'outcome': shown_outcome}, shown)
    if authority.sessions.get(ref.session_id) is live:
        authority._publish_pending(ref)  # attached viewers stop listing it as running
    # Its viewers were shown this end: any storage error now (a held writer, the disk still full)
    # waits for the exact settlement, never the unknown fence, which would revoke that end.
    wait = _FULL_DISK_RETRY_S
    while True:
        await asyncio.sleep(wait)
        try:
            return await _attempt(authority, live, ref, row, response, outcome, captured, settlement)
        except (OSError, *STORE_FAILURES) as exc:
            if 'settled' in settlement:
                raise
            wait = _next_disk_full_wait(wait)
            logger.debug('Settlement of admission %s still deferred by storage (%r); retrying in %.0fs',
                         row['admission_id'], exc, wait)


def publish_terminal(authority, ref, row, settled, response, captured, *, shown=False):
    """Cleanup cannot withhold a committed outcome; publication is attempted once (``shown``: the
    full-disk frame already ended the turn for its viewers)."""
    live = authority.sessions[ref.session_id]
    with live.event_stream.lock:
        if not shown:
            _publish_completion(authority, live, ref, row, settled, response, captured)
    # Idle follows the completion so a viewer cannot mistake a settled turn for a lost frame.
    authority._publish_pending(ref)


def _releases(result):
    """D5: an incomplete answer leaves the old messages parked."""
    return result.get('completed') is True and not (
        result.get('partial') or result.get('failed') or result.get('interrupted'))


async def earned_release(authority, ref):
    """The turn whose complete answer earned the release of this chat's hold, or None. It is stored before anything else
    of the chat is claimed, so neither a later turn that fails nor a restart while a reply is still owed undoes it."""
    from gateway.session_results import admission_result
    from gateway.session_runtime_workers import tracked_write
    store, session_id = authority_persistence(authority), ref.session_id

    def read():
        if (stored := store.admissions.queue_release(session_id=session_id).earned) is not None:
            return stored, True
        turn = store.admissions.hold_releaser(session_id=session_id)
        row = turn and store.admissions.get(admission_id=turn)
        complete = (row and (row.status, row.outcome) == ('terminal', 'completed')
                    and _releases((admission_result(store, turn) or {}).get('result') or {}))
        return (turn if complete else None), False
    turn, stored = await store.aio.call(read)
    if turn is None or stored:
        return turn
    earned = await tracked_write(authority, lambda: store.admissions.earn_queue_release(
        epoch=authority.epoch, session_id=session_id, turn=turn), ordered=True)
    return turn if earned else None


# How often a chat that waits for an owed reply reads the ledger again when nothing woke it.
_OWED_REREAD_S = 60.0
# How long its messages wait before the chat is told why: as long as the longest wait a flood refusal is given.
_LATE_AFTER_S = 15 * 60.0
# A notice that could not be delivered either is tried again after this long.
_TELL_AGAIN_S = 10 * 60.0
# A notice's row in the ledger: the kind, then the replies it is about (or when the message that waits was sent).
_LOST, _LATE, _UNKNOWN = 'lost-reply:', 'late-reply:', 'unknown-reply:'


def _ledger(key):
    """What the ledger knows of *key*: ``(the chat's replies, the gateway's own notices)``, a notice under the id it was
    given."""
    from gateway.delivery_ledger import NOTICE_ID, ledger_enabled, replies_of
    rows = replies_of(key) if ledger_enabled() else {}  # an unused ledger never sends what it holds
    return ({row: fate for row, fate in rows.items() if not row.startswith(NOTICE_ID)},
            {row.removeprefix(NOTICE_ID): fate for row, fate in rows.items() if row.startswith(NOTICE_ID)})


def _notices(route):
    """The ledger key of what the queue tells the chat: beside its replies, never one of them."""
    return route + '#queue'


def _sent_at(authority, live, row):
    """When a queued *row* was sent: stored with ``records.turn_facts: on``, which the saved queue is switched on with
    (docs/ontology/g1-queue-switch-drill.md). Without it a held row, or an earlier gateway's, is older than any reply."""
    from gateway.session_queue_hold import is_held
    if (at := row.get('admitted_at')) is not None:
        return at
    return 0.0 if is_held(live, row['request_id']) or row['owner_epoch'] != authority.epoch else math.inf


async def replies_before(authority, ref, live, row):
    """The one rule for when a saved message may run, asked at every claim of one, held by a /stop or plainly queued:
    the replies it still waits for, oldest first, as ``(obligation id, 'owed' or 'lost', when saved)``. Empty: it may
    run. It waits for each reply that was saved after it was sent, until the ledger says that this reply is delivered or
    that the chat was told that this one is lost. A ledger that was lost since the message was sent, or that
    cannot be read, may owe one: that is a wait too, the first, ``(None, 'unknown' or 'unreadable', when the message was
    sent)``. A person's ``/queue run`` ends the wait for the replies saved before it, and for such an unknown one."""
    from gateway.delivery_ledger import ledger_enabled, whole_since
    from gateway.obligation_resend import chat_resends
    store, since = authority_persistence(authority), _sent_at(authority, live, row)
    resends = chat_resends(authority.runner)
    dated = row.get('admitted_at') is not None  # else it cannot be told from a ledger that began with the install

    def read():
        unknown = None
        try:
            if dated and ledger_enabled() and whole_since() > since:
                unknown = 'unknown'
            waits = [(reply, fate, saved) for reply, (fate, saved) in _ledger(live.route)[0].items()
                     if fate != 'delivered' and saved >= since]
            told = _told_lost({notice: seen for notice, seen in _ledger(_notices(live.route))[1].items()
                               if seen[0] == 'delivered'}) if waits else ()
        except Exception:  # health: allow BLE001 -- not swallowed: logged, and the message waits for a read that works
            logger.warning('The delivery ledger cannot be read; chat %s waits', ref.session_id, exc_info=True)
            unknown, waits, told = 'unreadable', [], ()
        else:
            resends.told_unreadable.discard(ref.session_id)
        if unknown and since < math.inf:
            waits.insert(0, (None, unknown, since))
        if not waits:
            return waits
        asked = store.admissions.queue_release(session_id=ref.session_id).asked_at or -math.inf
        return [wait for wait in waits if wait[2] > asked and wait[0] not in told]
    waits, left_over = await store.aio.call(read), resends.left_over
    return [(reply, 'lost' if reply in left_over else fate, saved) for reply, fate, saved in waits]


def _told_lost(notices):
    """The replies that *notices* say are lost: each such notice names all of its own."""
    return {reply for notice in notices if notice.startswith(_LOST) for reply in notice.removeprefix(_LOST).split(',')}


def _owe_notice(runner, live, waits, late):
    """Put in the ledger what the chat must be told about *waits*: once nothing but lost replies is left, that they are
    lost, or (*late*) that a reply is overdue or that what is owed is not known, once. The ledger sends it as it sends a
    reply, across restarts. True when a notice was added."""
    from agent.turn_failure_copy import LATE_REPLY_NOTICE, LOST_REPLY_NOTICE, UNKNOWN_REPLY_NOTICE
    from gateway.delivery_ledger import record_boot_notice
    notices, now = _ledger(_notices(live.route))[1], time.time()
    notices = {notice: seen for notice, seen in notices.items() if seen[0] != 'lost' or now - seen[1] < _TELL_AGAIN_S}
    oldest, fate, since = waits[0]
    if all(fate == 'lost' for _reply, fate, _saved in waits):
        named = _told_lost(notices)
        kind, about, text = _LOST, ','.join(reply for reply, *_ in waits if reply not in named), LOST_REPLY_NOTICE
        told = not about
    elif late and (fate == 'unknown' or now - since > _LATE_AFTER_S):
        kind, about, text = ((_UNKNOWN, str(since), UNKNOWN_REPLY_NOTICE) if fate == 'unknown'
                             else (_LATE, oldest, LATE_REPLY_NOTICE))
        told = any(notice.startswith(kind) and saved >= since for notice, (_fate, saved) in notices.items())
    else:
        return False
    if told:
        return False
    source, adapter = live.source, runner._adapter_for_source(live.source)
    record_boot_notice(
        obligation_id=kind + about, session_key=_notices(live.route), platform=source.platform.value,
        chat_id=source.chat_id, thread_id=source.thread_id, content=f'⚠️ {text}',
        adapter_profile=runner._adapter_profile_for_source(source),
        routing_metadata=adapter and adapter._final_delivery_metadata(source, {}))
    return True


async def _tell_unreadable(resends, ref, live, adapter):
    """Tell the chat, once, that what it is owed cannot be read. The ledger cannot carry this notice: it is sent as is."""
    from agent.turn_failure_copy import UNKNOWN_REPLY_NOTICE
    if ref.session_id in resends.told_unreadable:
        return
    async with asyncio.timeout(_OWED_REREAD_S):
        sent = await adapter.send(live.source.chat_id, f'⚠️ {UNKNOWN_REPLY_NOTICE}', metadata=adapter._final_delivery_metadata(
            live.source, {'thread_id': live.source.thread_id} if live.source.thread_id else {}))
    if sent.success:
        resends.told_unreadable.add(ref.session_id)


def tell_reply_late(authority, route):
    """Tell the saved chat, once, that its queued messages wait behind a reply whose send has not returned for so long."""
    from gateway.session_queue_hold import saved_chat
    runner = authority.runner
    for session_id, live in list(authority.sessions.items()):
        if live.route == route and saved_chat(authority, live) and not runner._draining:
            runner._track_task_in(runner._background_tasks, asyncio.create_task(
                _tell_reply_late(authority, session_id, live), name='late-reply'))


async def _tell_reply_late(authority, session_id, live):
    runner, admissions = authority.runner, authority_persistence(authority).admissions

    def owe():
        waits = [(reply, fate, saved) for reply, (fate, saved) in _ledger(live.route)[0].items() if fate == 'owed']
        queued = any(row.status == 'queued' for row in admissions.list(session_id=session_id))
        return bool(waits) and queued and _owe_notice(runner, live, waits, True)
    try:
        if runner._adapter_for_source(live.source) is not None and await asyncio.to_thread(owe):
            await runner._redeliver_pending_obligations()
    except Exception:  # health: allow BLE001 -- not swallowed: logged, and the send's timer asks again
        logger.warning('Chat %s not told that its reply is late', session_id, exc_info=True)


def wait_for_replies(authority, ref, live, row):
    """Claim the queue again once ``replies_before`` lets *row* run. This wait decides nothing: after a restart the next
    gateway's first claim asks the same question and waits the same way."""
    from gateway.obligation_resend import chat_resends
    runner = authority.runner
    resends = chat_resends(runner)
    # By the session's own view: a /new gives the chat's route to another session while this one still waits.
    waiting = resends.waiting_rows.get(ref.session_id, (None,))[0] is live
    resends.waiting_rows[ref.session_id] = live, row, live.hold_stops
    if not waiting:
        runner._track_task_in(runner._background_tasks, asyncio.create_task(
            _see_replies_out(authority, ref, live, resends), name='owed-to-waiting-chat'))


async def _see_replies_out(authority, ref, live, resends):
    runner, began, resend = authority.runner, time.monotonic(), False
    admissions = authority_persistence(authority).aio.admissions
    try:
        # A stopping gateway ends its sends too: the next one sends the reply, and its first claim waits for it.
        while authority.sessions.get(ref.session_id) is live and not runner._draining:
            moved = resends.moved()  # before the read: what settles after it wakes this
            adapter, (_live, row, stops) = runner._adapter_for_source(live.source), resends.waiting_rows[ref.session_id]
            try:
                if resend and adapter is not None and getattr(adapter, 'send_path_degraded', False) is not True:
                    # A reply that only a reconnect would send again, on an adapter that reconnects by itself.
                    await runner._redeliver_failed_obligations_for_platform(
                        live.source.platform, profile=getattr(adapter, '_owner_profile', None))
                resend, current = False, await admissions.get(admission_id=row['admission_id'])
                waits = await replies_before(authority, ref, live, row)
                # A later Stop or ``/queue clear`` took the row: the next claim sees what waits now, if anything.
                if not waits or live.hold_stops != stops or current is None or current.status != 'queued':
                    authority._schedule(ref)
                    return
                late = time.monotonic() - began > _OWED_REREAD_S  # a reply just claimed at boot gets its chance first
                if adapter is None:
                    pass
                elif waits[0][1] == 'unreadable':
                    if late:
                        await _tell_unreadable(resends, ref, live, adapter)
                elif await asyncio.to_thread(_owe_notice, runner, live, waits, late):
                    await runner._redeliver_pending_obligations()
            except Exception:  # health: allow BLE001 -- not swallowed: logged, and asked again after the wait
                logger.warning('Replies owed to waiting chat %s not read', ref.session_id, exc_info=True)
            try:
                await asyncio.wait_for(moved.wait(), _OWED_REREAD_S)
            except TimeoutError:
                resend = True
    finally:
        if resends.waiting_rows.get(ref.session_id, (None,))[0] is live:
            del resends.waiting_rows[ref.session_id]
        if runner._draining and authority.sessions.get(ref.session_id) is live:
            authority.paused_by_drain[ref.session_id] = ref  # a restart that is called off resumes it


async def release_hold_of(authority, live, ref, turn):
    """Release the hold whose release *turn* earned, unless a later Stop (the view's, or the store's) kept it."""
    from gateway import session_queue_hold
    from gateway.session_runtime_workers import tracked_write
    await tracked_write(
        authority, partial(authority_persistence(authority).admissions.release_queue_hold,
                           epoch=authority.epoch, session_id=ref.session_id, turn=turn),
        lambda _released: session_queue_hold.release(authority, ref, stops=live.passed_stops, stored=True), ordered=True)


async def settle_and_deliver(authority, live, ref, row, response, outcome):
    """Own settlement through delivery even if the drain's waiter is cancelled.

    Terminal media collection can scan a multi-GB transcript. Start it only after
    delivery (or a failed attempt), tracked separately so it cannot delay the FIFO.
    """
    admission_id = row['admission_id']
    settled, discarded = None, False
    try:
        settlement = {}
        try:
            # Redaction, encoding and the SQLite write run off-loop: one turn's settlement must
            # not stall every other session. Publication takes the stream lock only after
            # the write commits; this owner also outlives a cancelled drain.
            captured = authority.pending_results.get(admission_id)
            try:
                await settle_with_retry(authority, live, ref, row, response, outcome, captured, settlement)
            finally:
                if 'settled' in settlement:
                    settled, response = settlement['settled'], settlement['response']
                    authority.pending_results.pop(admission_id, None)
            # Idle follows the completion; its bot receipt wakeups are loop tasks. A delete
            # that committed while the write yielded already retired this live entry.
            if authority.sessions.get(ref.session_id) is live:
                authority._publish_pending(ref)
        except Exception:
            logger.exception(
                'Settlement or publication of admission %s failed', admission_id)
            with live.event_stream.lock:
                for member in (admission_id, *row.get('batch_ids', ())):
                    live.shown.pop(member, None)  # recovery decides what readers see now
            if settled is None:
                kept = authority.pending_results.setdefault(admission_id, {
                    'result': {'final_response': response, 'failed': outcome == 'failed'}, 'usage': {}})
                if settlement.get('shown'):
                    kept['shown'] = True  # a later /discard commits it without a second frame
                try:
                    status = await recover_failed_settlement(authority, row)
                except AuthorityRefusal:
                    # Ownership moved; this owner may only release its process-local observers.
                    authority._pause(ref, 'unknown_execution')
                    return False
                # Discard can race the off-loop recovery stamp; its terminal decision wins.
                from gateway.session_authority import admission_row
                current = admission_row(authority_persistence(authority).admissions.get(admission_id=admission_id))
                status = current['status']
                if status == 'unknown':
                    from gateway.session_ingress import retain_unsettled_delivery
                    retain_unsettled_delivery(authority, admission_id)
                    authority._publish_pending(ref)
                    authority._pause(ref, 'unknown_execution')
                    return False
                # A write can commit before reporting failure. Re-read its exact result,
                # then publish the terminal outcome rather than inventing uncertainty.
                from gateway.session_results import admission_result
                # Read before the lock (no storage I/O under it: persistence.core.io_guard). A discard
                # commits outside that lock too, so holding it across the read ordered nothing.
                captured = admission_result(authority_persistence(authority), admission_id)
                with live.event_stream.lock:
                    authority.pending_results.pop(admission_id, None)
                    settled = current
                    if captured is None:
                        # An operator discarded uncertainty while recovery yielded. There is
                        # no committed answer to replay; its queued successor may now run.
                        authority.pending_deliveries.pop(admission_id, None)
                        waiter = authority.waiters.pop(admission_id, None)
                        if waiter is not None and not waiter.done():
                            waiter.set_exception(AuthorityRefusal('unknown_execution'))
                        discarded = True
                        return True
                    response = captured['result'].get('final_response') or ''
                publish_terminal(authority, ref, row, settled, response, captured,
                                 shown=bool(settlement.get('shown')))
        finally:
            # The stamp names a claimed, unsettled execution. Left in place, idle
            # mutations (session.updated) would carry a terminal generation and
            # a versioned viewer fence would discard them as late frames.
            with live.event_stream.lock:
                live.event_stream.execution = {}
                live.event_stream.settled_turn = live.event_stream.turn_segments if settled is not None and not discarded else None
                live.event_stream.turn_segments = None
            authority.pending_stops.pop(ref.session_id, None)
            authority.pending_stop_causes.pop(ref.session_id, None)
            authority.pending_steers.pop(ref.session_id, None)
            authority.adopted.pop(ref.session_id, None)
            from gateway.session_queued_controls import publish_transfers
            publish_transfers(authority, ref, row['generation'])
            if settled is None or discarded:
                # Uncommitted (unknown or discarded): the user is not told an answer the FIFO lost.
                authority.pending_deliveries.pop(admission_id, None)
                drop_producer_turn(authority, admission_id)
                from gateway.session_ingress import fire_post_delivery
                await fire_post_delivery(authority, admission_id)
            from gateway.session_ingress import waiter_replies
            waiter_replies(authority).pop(admission_id, None)
            # Taken on every exit, so a turn that never settled leaves no reset for a later one.
            reset = authority.deferred_resets.pop(live.route, None)
        await authority._run_deferred_reset(live.route, reset)
        from gateway.session_ingress import deliver_settled, fire_post_delivery
        await deliver_settled(authority, admission_id)
        await fire_post_delivery(authority, admission_id)
        for sibling in row.get('batch_ids', ()):
            # Only the head sends the answer. Release every other adapter waiting for this turn.
            authority.native_waiters.discard(sibling)
            authority.take_admission_raw(sibling)
            drop_producer_turn(authority, sibling)
            await authority._resolve_settled_waiter(sibling, None)
        await authority._resolve_settled_waiter(admission_id, response)
        return True
    finally:
        # A resolution that raced this drain handed its collection here (``_resolved_unknown``):
        # honour it on every exit, settled or not.
        owed = admission_id in getattr(authority, '_drain_owned_collection', ())
        if owed:
            authority._drain_owned_collection.discard(admission_id)
        if settled is not None or owed:
            release_media_after_delivery(authority, row)


def hand_collection_to_drain(authority, admission_id):
    """The drain still owns this admission's claim: its exit queues the media collection."""
    owed = getattr(authority, '_drain_owned_collection', None)
    if owed is None:
        owed = authority._drain_owned_collection = set()
    owed.add(admission_id)


def release_media_after_delivery(authority, row):
    """Queue terminal media collection on the authority's one off-loop collector.

    Each collection can scan the whole transcript; running them one at a time bounds the worker
    threads and pooled read connections they hold however many media turns settle meanwhile.
    The collector is tracked, so shutdown and profile retirement join it. Only the admission id
    waits: the row can carry inline images and a client's whole conversation history."""
    queue = getattr(authority, '_media_release_queue', None)
    if queue is None:
        queue = authority._media_release_queue = []
    queue.append(row['admission_id'])
    queue.extend(row.get('batch_ids', ()))
    task = getattr(authority, '_media_release_task', None)
    if task is None or task.done():
        from gateway.session_runtime_workers import track_mutation
        authority._media_release_task = track_mutation(authority, _collect_queued_media(authority, queue))


async def _collect_queued_media(authority, queue):
    while queue:
        await asyncio.to_thread(_release_media, authority, queue.pop(0))


async def run_claimed_admission(authority, ref, live, row, *, resume=None):
    """Execute and settle one claimed admission; False when the drain must stop after it."""
    from gateway.run_plugin_injection import admission_turn_scope
    from gateway.session_managed_worker import ManagedExecutionUnknown, ManagedWorkerHandedOff
    from gateway.session_runtime_workers import track_mutation
    admission_id = row['admission_id']
    try:
        with admission_turn_scope(authority, ref, live, row):
            response, outcome = await authority._execute_claimed(ref, live, row, resume=resume)
        if outcome == 'settled_unknown':
            authority.deferred_resets.pop(live.route, None)  # no settlement follows, as below
            return True
    except BaseException as exc:
        # No settlement follows (a lost managed worker, a cancelled drain): the turn is never
        # replayed, so its deferred reset is dropped (the next turn re-detects the overflow),
        # never left to fire after a later settled turn with a stale entry.
        authority.deferred_resets.pop(live.route, None)
        if isinstance(exc, ManagedWorkerHandedOff):
            raise  # The next owner will settle and deliver it.
        if isinstance(exc, TurnNotStarted):
            return await authority._unstart(ref, live, row, exc.down)
        from gateway.session_ingress import fire_post_delivery
        await fire_post_delivery(authority, admission_id)  # cancelled mid-turn: as an adapter task's finally
        if isinstance(exc, ManagedExecutionUnknown):
            return False
        raise
    finally:
        authority.take_admission_raw(admission_id)  # also a claim that failed before execute_admission
        authority.claimed.pop(admission_id, None)
    delivery = track_mutation(authority, settle_and_deliver(authority, live, ref, row, response, outcome))
    try:
        advance = await asyncio.shield(delivery)
    except asyncio.CancelledError:
        # Keep this FIFO's drain live until the committed reply has been handed off.
        # Cleanup itself is separately tracked and must not delay the next turn.
        try:
            await asyncio.shield(delivery)
        except Exception:  # health: allow BLE001 -- preserve the caller's cancellation
            logger.exception('Delivery of admission %s failed after its drain was cancelled', row['admission_id'])
        raise
    return advance
