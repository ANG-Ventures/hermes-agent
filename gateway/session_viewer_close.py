"""The last viewer closing a session ends it on the owner, lifecycle included (#134889 LC-1/LC-2/LC-6).

Main's classic CLI and TUI ran the end of a conversation in their own process: ``end_session``,
the memory providers' ``on_session_end`` extraction and plugin ``on_session_finalize`` (which also
closes the Relay conversation scope). Under the gateway those clients are viewers: the agent, its
memory manager and the Relay scope live in the owner, so ``session.detach {end_reason}`` from the
last viewer is where the owner runs them. A close that lands while a turn is still queued or running
is remembered and completed when the FIFO goes idle, so exiting mid-turn still ends the row.
The pending close is also kept in the store (one record per session): a gateway stop or
restart before the FIFO goes idle would otherwise drop it, and nothing else ends a local row. Boot
recovery re-arms it (``rearm_persisted_closes``), so the restarted owner's first idle point ends it.
Each stored close carries its own operation id, and every delete is compare-and-delete on that exact
record under the owner-epoch fence: a cancelled older close, a reattach or a stale owner can only
remove the record it saw, never a newer close stored since.
"""
import asyncio
import contextlib
import json
import logging
import time
import uuid
from functools import partial

from gateway.config import Platform
from gateway.session_history_mount import is_history_mount
from gateway.session_persistence import authority_persistence
from persistence.core.errors import AuthorityRefusal

logger = logging.getLogger(__name__)


def _physical_target(authority, session_id):
    store = authority_persistence(authority)
    try:
        return store.bindings.receipt(session_id).current_target
    except (AuthorityRefusal, KeyError, TypeError):
        return store.lineage.tip(session_id)


def _busy(authority, session_id, target):
    return authority_persistence(authority).admissions.ledger_busy(session_id, target)


# The viewer's /new: the classic CLI's ``new_session``. Ink stamps ``tui_close`` on /new, a resume
# switch and the switcher's close alike, so only a close carrying its validated replacement
# (``reset_to``, sent by Ink's /new alone) is a reset; a bare ``tui_close`` only ends the row.
_RESET_REASONS = frozenset({'new_session'})
# Ends nobody asked for (#143547 LC-35/LC-37): the last viewer vanished without closing (a killed
# terminal, a dropped socket), or the previous gateway stopped under it. Both stay resumable.
ORPHAN_REASONS = frozenset({'ws_orphan_reap', 'startup_orphan_reap'})
# The legacy startup sweep's session TTL (tui_gateway ``_SESSION_TTL_S``): see arm_startup_orphan_closes.
STARTUP_IDLE_S = 6 * 3600.0


class _PendingClose:
    """One viewer close; identity, not the reason, tells a settler its close is still the pending one.
    ``record`` is its ``state_meta`` value: a unique operation id plus the reason."""
    __slots__ = ('reason', 'record', 'reset_to')

    def __init__(self, reason, record=None, reset_to=None):
        self.reason, self.reset_to = reason, reset_to
        fields = {'op': uuid.uuid4().hex, 'reason': reason, **({'reset_to': reset_to} if reset_to else {})}
        self.record = record or json.dumps(fields, sort_keys=True)

    @classmethod
    def from_record(cls, record):
        try:
            fields = json.loads(record)
            reason, reset_to = fields['reason'], fields.get('reset_to')
        except (ValueError, TypeError, KeyError, AttributeError):
            reason, reset_to = record, None  # a bare-reason record from before operation ids
        return cls(reason, record, reset_to)


async def close_viewer_session(authority, session_id, reason, *, reset_to=None):
    """``session.detach {end_reason}`` left *session_id* without viewers: close it now, or once idle."""
    live = authority.sessions[session_id]
    if live.subscribers:
        return  # a viewer attached while the detach was off the loop: nothing closes or ends
    if is_history_mount(live):
        return  # stored history: no route, agent or delegation of its own
    from agent.subagents.background import interrupt_for_session, refuse_for_session
    route = live.route
    parents = tuple(dict.fromkeys((session_id, _physical_target(authority, session_id))))
    refuse_for_session((authority.profile_id, session_id), session_key=route, parent_session_ids=parents)
    for parent in parents:
        interrupt_for_session(session_key=route, parent_session_id=parent, reason=f'viewer_close:{reason}')
    authority.pending_closes[session_id] = close = _PendingClose(reason, reset_to=reset_to)
    await _store_and_settle(authority, session_id, live, close)


async def _store_and_settle(authority, session_id, live, close):
    """Persist *close* (already pending in memory), then complete it at once if the FIFO is idle."""
    await asyncio.to_thread(_persist_close, authority, session_id, close.record)
    if not _still_pending(authority, session_id, live, close):
        # A viewer attached during the write: its own clear may have run before this commit. Only
        # this close's record goes; a newer close stored since keeps its own.
        await asyncio.to_thread(forget_persisted_close, authority, session_id, close.record)
        return
    await settle_viewer_close(authority, session_id)


def _persist_close(authority, session_id, record):
    authority_persistence(authority).runtime.store_viewer_close(authority.epoch, session_id=session_id, record=record)


def forget_persisted_close(authority, session_id, record):
    """Blocking: drop *session_id*'s stored close only if it is still exactly *record* (that close
    completed or was cancelled), and only while this authority owns the store. Returns whether a
    row went."""
    try:
        return authority_persistence(authority).runtime.forget_viewer_close(
            authority.epoch, session_id=session_id, record=record)
    except AuthorityRefusal as exc:
        logger.info('Stored close for %s left in place: %s', session_id, exc)
        return False


def cancel_persisted_close(authority, session_id):
    """Blocking, for a viewer attach: drop the stored close unless it is the one now pending in
    memory (a detach that ran after the attach stored it; it is that close's own to settle)."""
    record = authority_persistence(authority).runtime.viewer_close(session_id)
    if record is None:
        return
    pending = authority.pending_closes.get(session_id)
    if pending is not None and pending.record == record:
        return
    forget_persisted_close(authority, session_id, record)


def persisted_closes(authority):
    """Blocking snapshot only; installation and deletion belong to the owner loop."""
    return dict(authority_persistence(authority).runtime.viewer_closes())


def rearm_persisted_closes(authority):
    """Boot/serve recovery, after the local sessions are restored: every stored close whose session
    is mounted with no viewer goes back to ``pending_closes``. The caller settles each one through
    ``resume_stored_close``: the close worker when nothing is queued, otherwise the drain's idle point
    (after any queued turn; never past an ``unknown`` one). Returns the ids."""
    stored = persisted_closes(authority)
    armed = []
    for session_id, record in stored.items():
        live = authority.sessions.get(session_id)
        if live is None or is_history_mount(live):
            continue  # not restored (paused, retired): left stored for a later recovery
        if live.subscribers:
            forget_persisted_close(authority, session_id, record)
            continue
        authority.pending_closes.setdefault(session_id, _PendingClose.from_record(record))
        armed.append(session_id)
    return armed


def forget_finished_closes(authority):
    """Blocking, at boot before the receipts are read: drop in one write every stored close with
    nothing left to finish (its row already ended, no input or worker pending). Settling one only
    forgets it (``_requeue_if_busy``), yet boot restores every session that has a stored close
    before anything settles: tens of thousands of skipped cron fires never booted. Returns how
    many went."""
    try:
        forgotten = authority_persistence(authority).runtime.forget_finished_viewer_closes(authority.epoch)
    except AuthorityRefusal as exc:
        logger.info('Finished stored closes left in place: %s', exc)
        return 0
    if forgotten:
        logger.info('Dropped %d stored close(s) whose session had already ended', forgotten)
    return forgotten


def _seconds(raw, default):
    with contextlib.suppress(ValueError, TypeError):
        return max(0.0, float(raw))
    return default


def _section(config, key):
    value = config.get(key)
    return value if isinstance(value, dict) else {}


def _owner_config(authority):
    """Blocking: ``config.yaml`` of the profile that owns *authority*'s store."""
    from hermes_cli.config_effective import load_user_config_effective
    from gateway.session_local import profile_env_scope
    home = authority_persistence(authority).scope.profile_dir
    # A dropped socket detaches outside the RPC's owner scope: expand ``${VAR}`` against this profile.
    with profile_env_scope(home):
        return load_user_config_effective(home / 'config.yaml')


def orphan_close_grace(authority, *, startup=False):
    """Blocking: ``sessions.orphan_end_grace_s`` of the profile that owns *authority*'s store (0 = never).
    Unset, the legacy backend's switches for the same reaping still opt out: ``dashboard.
    ws_orphan_reap_grace_s: 0`` (park forever) and, for *startup* arms, ``startup_orphan_sweep: false``."""
    from hermes_cli.config_defaults import DEFAULT_CONFIG
    from utils import is_truthy_value
    default = DEFAULT_CONFIG['sessions']['orphan_end_grace_s']
    config = _owner_config(authority)
    sessions, dashboard = _section(config, 'sessions'), _section(config, 'dashboard')
    if 'orphan_end_grace_s' in sessions:
        return _seconds(sessions['orphan_end_grace_s'], default)
    legacy_off = _seconds(dashboard.get('ws_orphan_reap_grace_s'), default) == 0 or (
        startup and not is_truthy_value(dashboard.get('startup_orphan_sweep'), default=True))
    return 0.0 if legacy_off else default


def orphan_candidate(authority, session_id):
    """Blocking: *session_id* is a local session with an open row. ACP ends on its own at detach."""
    store = authority_persistence(authority)
    try:
        receipt = store.bindings.receipt(session_id)
        row = store.sessions.get(receipt.current_target)
    except (AuthorityRefusal, KeyError, TypeError):
        return False  # not a local session
    return receipt.policy.get('source') != 'acp' and row is not None and row.ended_at is None


def _call_later(loop, delay, callback):
    # The loop's monotonic clock: time the host spends asleep does not count toward the grace.
    return loop.call_later(delay, callback)


def _retired(authority):
    return authority.retiring or authority.retired


_DRAIN_POLL_S = 0.5


def arm_orphan_close(authority, session_id, reason, grace):
    """*session_id* has no viewer and nobody closed it: unless one attaches within *grace* seconds,
    close it as a viewer would, without stopping its turn or its async delegations (#106742). A
    retiring owner arms nothing; the next boot does (``recover_local_sessions``). A draining one
    still arms, so a stop that is called off closes it."""
    live = authority.sessions.get(session_id)
    if not grace or live is None or live.subscribers or is_history_mount(live) or _retired(authority):
        return
    cancel_orphan_close(authority, session_id)
    authority.orphan_closes[session_id] = _call_later(
        asyncio.get_running_loop(), grace, partial(_fire_orphan_close, authority, session_id, reason))


async def arm_detached_orphan_close(authority, session_id):
    """``session.detach`` with no ``end_reason`` (a killed terminal, a dropped socket) left no viewer."""
    def grace():
        return orphan_close_grace(authority) if orphan_candidate(authority, session_id) else 0
    arm_orphan_close(authority, session_id, 'ws_orphan_reap', await asyncio.to_thread(grace))


def _idle_s(authority, session_id):
    last = authority_persistence(authority).sessions.last_active(_physical_target(authority, session_id))
    return time.time() - last if last else 0.0


def arm_startup_orphan_closes(authority, session_ids):
    """Boot, after the stored closes are re-armed: the previous owner stopped under these sessions
    (idle, or with input it left queued), so no viewer is left to close them (#143547 LC-37). One
    that reattaches keeps it open; a fired close still waits for the queued input to settle.
    An idle classic CLI only redials on its next call, so a session idle less than the legacy
    sweep's TTL waits out the rest of it, as that sweep did, before its grace starts to count."""
    for session_id, delay in startup_orphan_delays(authority, session_ids).items():
        if session_id not in authority.pending_closes:
            arm_orphan_close(authority, session_id, 'startup_orphan_reap', delay)


def startup_orphan_delays(authority, session_ids):
    """Blocking config/candidate/idle reads, without touching any live timer or session."""
    grace = orphan_close_grace(authority, startup=True)
    return {sid: max(grace, STARTUP_IDLE_S - _idle_s(authority, sid))
            for sid in session_ids if grace and orphan_candidate(authority, sid)}


def cancel_orphan_close(authority, session_id):
    handle = authority.orphan_closes.pop(session_id, None)
    if handle is not None:
        handle.cancel()


def _fire_orphan_close(authority, session_id, reason):
    authority.orphan_closes.pop(session_id, None)
    live = authority.sessions.get(session_id)
    if live is None or live.subscribers or session_id in authority.pending_closes or _retired(authority):
        return
    # The persisted pending close a viewer's own close uses: it completes once the turn settles, and
    # survives a restart. Never ``close_viewer_session``: that would interrupt the delegations.
    authority.pending_closes[session_id] = close = _PendingClose(reason)
    settle = partial(_store_and_settle, authority, session_id, live, close)
    if reason == 'startup_orphan_reap':
        queue_close(authority, session_id, close, settle)
    else:
        # A dropped socket's close: one per viewer, and nothing re-arms it if a retiring owner
        # dropped it from the queue, so it is stored and settled at once.
        from gateway.session_runtime_workers import track_mutation
        track_mutation(authority, settle())


def client_gone_limits(authority, session_id):
    """Blocking: ``(grace, stale)`` seconds for a session an interactive client created: how often its turn is
    checked once its last client is gone (``dashboard.ws_orphan_reap_grace_s``, 0 = never), and how long it must
    then have been idle to be stopped (``dashboard.ws_orphan_activity_stale_s``, 0 = stop at the grace)."""
    from hermes_cli.config_defaults import DEFAULT_CONFIG
    from gateway.session_policy import STORED_AS_LOCAL, client_label
    try:
        source = authority_persistence(authority).bindings.receipt(session_id).policy.get('source')
    except (AuthorityRefusal, KeyError, TypeError):
        return 0.0, 0.0  # not a local session
    if source not in STORED_AS_LOCAL and not client_label(source):
        return 0.0, 0.0  # kanban, cron, a2a, bot_room, tool; a one-shot run stops at once (``_stop_orphaned_oneshot``)
    defaults, own = DEFAULT_CONFIG['dashboard'], _section(_owner_config(authority), 'dashboard')
    return tuple(_seconds(own.get(key, defaults[key]), defaults[key])
                 for key in ('ws_orphan_reap_grace_s', 'ws_orphan_activity_stale_s'))


# A check that raised is tried again after 2, 4, 8... graces; this many in a row that fail end the watch
# (85 minutes at the default 20 s grace).
CLIENT_GONE_TRIES = 8


class _ClientGoneWatch:
    """One detachment's limits and clocks, kept across its checks."""
    __slots__ = ('awake_idle', 'failed', 'generation', 'grace', 'seen_at', 'stale')

    def __init__(self, grace, stale):
        from agent.session_activity import AwakeIdleMeter
        self.grace, self.stale = grace, stale
        self.failed = 0  # checks in a row that raised
        self.generation = self.seen_at = None  # the turn last checked, and when a check first saw it
        self.awake_idle = AwakeIdleMeter()  # host sleep is not idleness


def _owner_ending(authority):
    """A stop or retirement that has begun is never called off: the owner hands its turns on, and a Stop now
    would end them for good."""
    return _retired(authority) or authority._stopping or getattr(authority.runner, '_stop_task', None) is not None


def _owner_draining(authority):
    """A drain, or a restart waiting for idle, may still be called off: nothing is stopped meanwhile, but the
    checks go on, so the turns it leaves behind are not unwatched."""
    runner = authority.runner
    return getattr(runner, '_draining', False) or getattr(runner, '_restart_requested', False)


async def arm_client_gone_stop(connection, session_id):
    """Fork: *connection* was the last client of *session_id* and dropped without closing it. A person's turn
    that is still working runs on (a closed laptop, a dashboard restart); one that went idle is stopped."""
    authority = connection.authority

    def unwatched():
        live = authority.sessions.get(session_id)
        return (live is not None and not live.subscribers
                and getattr(getattr(live, 'source', None), 'platform', None) == Platform.LOCAL
                and not _owner_ending(authority))
    if not unwatched():
        return
    try:
        grace, stale = await asyncio.to_thread(client_gone_limits, authority, session_id)
    except Exception:  # an unreadable config must not keep this socket's other sessions attached
        logger.warning('client_gone limits unread session=%s', session_id, exc_info=True)
        return
    if grace and unwatched():
        _check_client_gone_later(connection, session_id, _ClientGoneWatch(grace, stale))


def _check_client_gone_later(connection, session_id, watch):
    cancel_client_gone_stop(connection.authority, session_id)
    connection.authority.client_gone_stops[session_id] = asyncio.get_running_loop().call_later(
        watch.grace * 2 ** watch.failed, _fire_client_gone_stop, connection, session_id, watch)


def cancel_client_gone_stop(authority, session_id):
    handle = authority.client_gone_stops.pop(session_id, None)
    if handle is not None:
        handle.cancel()


def _fire_client_gone_stop(connection, session_id, watch):
    from gateway.session_runtime_workers import track_mutation
    connection.authority.client_gone_stops.pop(session_id, None)
    if _owner_ending(connection.authority):
        return
    if _owner_draining(connection.authority):
        _check_client_gone_later(connection, session_id, watch)
    else:
        track_mutation(connection.authority, _stop_client_gone(connection, session_id, watch))


def _person_turn(row):
    """A client's own prompt, not a wake, completion, cron, Kanban, hosted or unattended run in its session."""
    from gateway.session_operator import is_viewer_input
    from gateway.session_unattended_unknown import is_unattended
    return (is_viewer_input(row) and not is_unattended(row)
            and not row['payload'].get('unattended') and not row['payload'].get('hermes_launched'))


def _turn_idle_s(authority, ref, generation, watch):
    """Seconds since the running turn last did something, on the clock the turn-liveness watchdog reads: the
    turn's own agent's ``get_activity_summary`` (API waits, stream tokens, tool heartbeats), or for a managed
    worker, whose agent is in another process, the last frame it sent (``ACTIVITY_FRAME`` mirrors that clock).
    A turn with no clock yet counts from the first check that saw it."""
    from agent.inactivity_watch import get_activity_summary
    from gateway.session_stall import resolve_session_idle_seconds_from_activity
    if watch.generation != generation:
        watch.generation, watch.seen_at = generation, time.monotonic()
    adopted_generation, agent = authority.adopted.get(ref.session_id, (None, None))
    if adopted_generation != generation:
        agent = authority.agent(ref) if authority._runs_own_agent(ref) else None
    if (last_frame_at := getattr(agent, 'last_frame_at', None)) is not None:
        return time.monotonic() - last_frame_at
    idle = resolve_session_idle_seconds_from_activity(get_activity_summary(agent))
    return time.monotonic() - watch.seen_at if idle is None else watch.awake_idle.measure(idle)


def _delegating(live, session_id, parents):
    """The session still owns live async delegations (unreadable: assume so)."""
    try:
        from agent.subagents.background import has_live_for_session
        return any(has_live_for_session(session_key=live.route, origin_ui_session_id=session_id,
                                        parent_session_id=parent) for parent in parents)
    except Exception:
        logger.debug('client_gone delegations unread session=%s', session_id, exc_info=True)
        return True


# ``interrupt_message`` of a turn stopped here: the turn record tells it from a person's Stop, which has none.
CLIENT_GONE = 'client_gone'


def _already_stopped(authority, session_id, generation):
    worker = getattr(authority, '_managed_workers', {}).get(session_id)
    return (generation in (authority.pending_stops.get(session_id), authority.delivered_stops.get(session_id))
            or (worker is not None and worker.stop.is_set()))


def record_client_gone(authority, row, captured):
    """Settlement (worker thread): name the cause on the result of a turn ``_stop_client_gone`` interrupted.
    An owner that adopted the turn after the one that stopped it exited reads the cause from the ledger."""
    turns = getattr(authority, 'client_gone_turns', None)
    settled = {row['admission_id'], *row.get('batch_ids', ())} & turns if turns else set()
    if settled:
        turns.difference_update(settled)
    result = (captured or {}).get('result') or {}
    if result.get('interrupted') and not result.get('interrupt_message'):
        if cause := CLIENT_GONE if settled else _stored_stop_cause(authority, row['admission_id']):
            result['interrupt_message'] = cause


def _stored_stop_cause(authority, admission_id):
    try:
        return authority_persistence(authority).admissions.stop_cause(admission_id=admission_id)
    except Exception:  # a label only: the settlement goes on without it
        logger.debug('client_gone cause unread admission=%s', admission_id, exc_info=True)
        return None


async def _store_client_gone(authority, session_id, admission_id, generation):
    """Keep the cause with the claim, for a gateway that exits before the turn settles."""
    try:
        await asyncio.to_thread(partial(
            authority_persistence(authority).admissions.record_stop_cause, epoch=authority.epoch,
            admission_id=admission_id, generation=generation, cause=CLIENT_GONE))
    except AuthorityRefusal as exc:  # already settled, with the cause from ``client_gone_turns``
        logger.debug('client_gone cause not stored session=%s: %s', session_id, exc.reason)
    except Exception:
        logger.warning('client_gone cause not stored session=%s', session_id, exc_info=True)


async def _stop_client_gone(connection, session_id, watch):
    """The Stop a person's client sends, queued messages held (never run unread, never dropped: a returning
    client's new message or Resume releases them) and background work left alone. The session then ends as
    any orphan does, without waiting out the rest of ``orphan_end_grace_s``. A turn active within
    ``watch.stale``, or one with live async delegations, is left running and checked again a grace later.
    A check that raises is tried again too, ``CLIENT_GONE_TRIES`` times in a row at most."""
    from gateway.session_authority import admission_row
    from gateway.session_contract import SessionRef
    authority, live = connection.authority, connection.authority.sessions.get(session_id)
    if live is None:
        return
    ref, viewers, stopping = SessionRef(authority.profile_id, session_id), live.viewer_revision, set()
    generation = None

    def unwatched():  # False once a client came: if it left again, its own detach armed a check
        return (not live.subscribers and live.viewer_revision == viewers
                and authority.sessions.get(session_id) is live and not _owner_ending(authority))

    def read():
        return (authority_persistence(authority).admissions.list(session_id=session_id),
                {session_id, _physical_target(authority, session_id)})
    try:
        rows, parents = await asyncio.to_thread(read)
        started = [admission_row(row) for row in rows if row.status == 'started']
        if not unwatched():
            return
        if _owner_draining(authority):
            _check_client_gone_later(connection, session_id, watch)
            return
        if not started or not all(map(_person_turn, started)):
            if live.task is not None and not live.task.done():  # a person's message may be queued behind it
                watch.failed = 0
                _check_client_gone_later(connection, session_id, watch)
            return
        generation = started[0]['generation']
        if (_delegating(live, session_id, parents)
                or _turn_idle_s(authority, ref, generation, watch) < watch.stale):
            logger.debug('client_gone session=%s action=defer', session_id)
            watch.failed = 0
            _check_client_gone_later(connection, session_id, watch)
            return
        ids = {row['admission_id'] for row in started}
        if not _already_stopped(authority, session_id, generation) or ids & authority.client_gone_turns:
            stopping = ids
            authority.client_gone_turns.update(stopping)
        # No await between the check above and the Stop: a client cannot attach in between.
        await connection.interrupt(ref, {'execution_generation': generation, 'hold_queue': True})
    except Exception:
        if stopping and not _already_stopped(authority, session_id, generation):
            authority.client_gone_turns.difference_update(stopping)
        watch.failed += 1
        again = watch.failed < CLIENT_GONE_TRIES
        logger.warning('client_gone stop failed session=%s failures=%d%s', session_id, watch.failed,
                       '' if again else ', giving up', exc_info=True)
        if again and unwatched():
            _check_client_gone_later(connection, session_id, watch)
        return
    logger.info('client_gone session=%s action=interrupt', session_id)
    if session_id in authority.orphan_closes:  # unarmed: ``orphan_end_grace_s: 0`` never ends it
        cancel_orphan_close(authority, session_id)
        _fire_orphan_close(authority, session_id, 'ws_orphan_reap')
    if stopping:
        await _store_client_gone(authority, session_id, started[0]['admission_id'], generation)


def queue_close(authority, session_id, close, settle):
    """Hand *close* to the authority's one close worker, which runs ``settle()`` after the closes
    queued before it, unless the close was cancelled or replaced meanwhile or the owner retires. A boot can fire or restore tens of thousands of closes at once; with one task
    each, their writes filled the worker threads and every admission, API request and platform turn
    waited behind the whole backlog (#160731)."""
    authority.queued_closes.append((session_id, close, settle))
    if authority.close_worker is None or authority.close_worker.done():
        authority.close_worker = asyncio.create_task(_work_queued_closes(authority))


def resume_stored_close(authority, session_id, rows):
    """Boot: settle a stored close the previous owner left (re-armed as pending, #134889 LC-6b).
    With input left queued (*rows*), the drain's idle point settles it after that input, and an
    ``unknown`` turn the drain would pause on gets its settle at once; with none, the close worker
    settles it in turn."""
    if not rows:
        queue_close(authority, session_id, authority.pending_closes[session_id],
                    partial(settle_viewer_close, authority, session_id))
        return
    from gateway.session_contract import SessionRef
    from gateway.session_runtime_workers import track_mutation
    authority._schedule(SessionRef(authority.profile_id, session_id))
    if any(row.status == 'unknown' for row in rows):
        track_mutation(authority, settle_viewer_close(authority, session_id))


async def _work_queued_closes(authority):
    """The close worker. The close it runs is tracked owner work, so of this backlog a stop waits
    for that one only; while the owner drains, or a restart waits for it to go idle, it takes no new close and
    the waiting ones are not counted, and a stop that is called off picks them up again. A retiring
    owner leaves them to the next boot: each queued close is a stored close or a startup orphan
    close, and the next boot restores or re-arms both."""
    from gateway.session_runtime_workers import track_mutation
    queued = authority.queued_closes
    runner = authority.runner
    while queued and not _retired(authority):
        if getattr(runner, '_draining', False) or getattr(runner, '_restart_requested', False):
            await asyncio.sleep(_DRAIN_POLL_S)
            continue
        session_id, close, settle = queued.popleft()
        if authority.pending_closes.get(session_id) is not close:
            continue  # cancelled by a returning viewer, settled by a drain, or replaced
        try:
            await asyncio.shield(track_mutation(authority, settle()))
        except Exception:
            logger.exception('Viewer close of %s failed', session_id)


async def settle_viewer_close(authority, session_id):
    """Complete a pending viewer close once *session_id* has no viewer and an idle FIFO: stamp the
    row with the viewer's reason, commit the cached agent's memory and fire ``on_session_finalize``.
    The drain calls this at every idle point; a viewer attaching meanwhile cancels the close."""
    close = authority.pending_closes.get(session_id)
    live = authority.sessions.get(session_id)
    if close is None or live is None or live.subscribers:
        authority.pending_closes.pop(session_id, None)
        return
    if not await _resolve_abandoned_unknown(authority, session_id, live, close):
        return  # left paused (a viewer came back, or the resolution was refused)
    target = _physical_target(authority, session_id)
    # Every await below can let a viewer reattach (attach drops the pending close) or another
    # settler run, so the close is re-checked after each one.
    if await asyncio.to_thread(_busy, authority, session_id, target):
        return  # the drain's next idle point completes it
    idle_stamp = live.event_stream.execution  # each claim stamps a new one (``_stamp_claim``)
    row = await asyncio.to_thread(authority_persistence(authority).sessions.get, target)
    if not _still_pending(authority, session_id, live, close):
        return
    # Claimed with no await since the check: exactly one settler stamps the row and runs the
    # lifecycle, and a close cancelled before its claim never wrote ``ended_at``.
    del authority.pending_closes[session_id]
    from gateway.session_acp_lifecycle import end_idle_viewer_session, reopen_if_reattached
    from gateway.session_runtime_workers import tracked_write
    ended = await tracked_write(authority, partial(end_idle_viewer_session, authority, session_id, close.reason),
                                then=partial(reopen_if_reattached, authority, session_id))
    if not ended:
        await _requeue_if_busy(authority, session_id, live, target, close)
        return
    await asyncio.to_thread(forget_persisted_close, authority, session_id, close.record)
    if live.subscribers:
        return  # a viewer reattached during the stamp; reopen_if_reattached reopened the row
    platform = (row.source if row is not None else None) or (live.source.platform.value if live.source else '')
    from gateway.session_vault_prompt import release_unlocks
    release_unlocks(session_id)
    await _run_close_lifecycle(authority, live, target, platform, close.reason, close.reset_to)
    if not live.subscribers:  # ended: no viewer is left to replay to; a resume refetches history
        live.event_stream.release()
    from gateway.session_retirement import retire_closed
    retire_closed(authority, session_id, live, target, idle_stamp)


async def _resolve_abandoned_unknown(authority, session_id, live, close):
    """A turn the previous owner lost (hard kill) recovers ``unknown`` and pauses the FIFO until
    someone Discards it, but the last viewer closed the session: nobody is left to. The viewer's
    close is that decision, so the owner resolves it as Discard does (interrupted, never replayed,
    transcript boundary written) and the drain moves on; a queued successor still runs before the
    close. A viewer back first cancels the close and keeps the decision. Returns whether the
    close may go on to its idle check (no ``unknown`` turn is left)."""
    rows = await asyncio.to_thread(authority_persistence(authority).admissions.list, session_id=session_id)
    unknown = [row for row in rows if row.status == 'unknown']
    if not unknown:
        return True
    if close.reason in ORPHAN_REASONS:
        return False  # nobody closed it: the turn waits for its user's own Discard
    from gateway.session_contract import SessionRef
    ref = SessionRef(authority.profile_id, session_id)
    for row in unknown:
        if not _still_pending(authority, session_id, live, close):
            return False
        try:
            await authority.resolve_unknown_as_owner(ref, row.admission_id, row.generation)
        except AuthorityRefusal as exc:
            logger.warning('Unknown turn %s on closed session %s left paused: %s',
                           row.admission_id, session_id, exc.reason)
            return False
        logger.info('Unknown turn %s resolved interrupted: its session %s was closed by its last viewer',
                    row.admission_id, session_id)
    # The resolution also rescheduled the drain; the idle check below and its next idle point
    # are both safe (the close is claimed exactly once).
    return _still_pending(authority, session_id, live, close)


def _still_pending(authority, session_id, live, close):
    return not live.subscribers and authority.pending_closes.get(session_id) is close


async def _requeue_if_busy(authority, session_id, live, target, close):
    """The stamp was refused. If input was admitted after the idle check, the close goes back to the
    drain's next idle point; any other refusal (row already ended) leaves nothing to finish."""
    if not await asyncio.to_thread(_busy, authority, session_id, target):
        if session_id not in authority.pending_closes:
            await asyncio.to_thread(forget_persisted_close, authority, session_id, close.record)  # already ended
        return
    if live.subscribers or session_id in authority.pending_closes:
        return  # a reattach cancelled it, or a newer close replaced it
    authority.pending_closes[session_id] = close
    # The drain may have passed its idle point while the close was out of the map.
    await settle_viewer_close(authority, session_id)


async def _run_close_lifecycle(authority, live, target, platform, reason, reset_to=None):
    """What main's client ran at exit and ``/new``, in the process that owns the session: the
    memory providers' end-of-session commit (the cached agent is evicted at a boundary, as a
    gateway ``/new`` does) and the finalize hooks under the owning profile's scope."""
    runner = authority.runner
    evict = getattr(runner, '_evict_cached_agent_at_boundary', None)
    if evict is not None:
        evict(live.route)
    # Cache eviction is soft because a message session can resume. A viewer's explicit close is
    # different: its finished, unobserved session must release the cua-driver immediately, not
    # keep a process pair alive for the default 30-minute idle window (#146772). It runs under
    # the profile that owns the session, as the turns that cached the driver did.
    release_in_scope = getattr(runner, '_run_release_in_profile_scope', None)
    if release_in_scope is not None:
        from tools.computer_use.tool import release_computer_use_session  # health: allow PLC0415 -- gateway import stays free of the computer_use chain

        try:
            await asyncio.to_thread(release_in_scope, release_computer_use_session, (target,), live.route)
        except Exception:
            logger.warning('Failed to release computer_use for closed session %s', target, exc_info=True)
    finalize = getattr(runner, '_finalize_session_off_loop', None)
    if finalize is None:
        return
    messages = await finalize(session_id=target, platform=platform, reason=reason, session_key=live.route)
    if messages:
        # No viewer is left to show them (session.detach carries no messages yet).
        logger.info('Session-end plugin message(s) for %s dropped: no viewer', target)
    reset = getattr(runner, '_reset_session_off_loop', None)
    if reset is None or not (reason in _RESET_REASONS or reset_to):
        return
    # The gateway's own /new arguments. The classic CLI opens its next session only after this
    # detach (new id unknown); Ink's /new opened its replacement first and named it.
    new_id = _physical_target(authority, reset_to) if reset_to in authority.sessions else reset_to
    await reset(session_key=live.route, session_id=new_id, reason='new_session', platform=platform,
                old_session_id=target, new_session_id=new_id)
