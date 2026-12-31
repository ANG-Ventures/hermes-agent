"""Exact execution results commit with settlement, before delivery/publication.

Also what the gateway records about a turn (``records.turn_facts``): who caused it, the id its agent runs
under and the rows of its question and reply."""
import json
import logging
import re
import sqlite3
from contextvars import ContextVar

from gateway import wake_kind as wakes
from persistence.authority.admissions import AdmissionFacts, SteerTransfers, TurnRows
from persistence.authority.vocabulary import CRON_PRINCIPAL_ID
from persistence.core.errors import PersistenceError

logger = logging.getLogger(__name__)

execution_result: ContextVar[dict | None] = ContextVar("execution_result", default=None)


#: ``[turn id]`` of the executing admission until its agent takes it (``run_claimed_turn``).
claimed_turn: ContextVar[list | None] = ContextVar("claimed_turn", default=None)

# An automation identity's first part -> wake kind, where the producer stamped none on the event.
_IDENTITY_WAKES = {**wakes.ROUTE_PRODUCER_KINDS, 'async_delegation': wakes.DELEGATION, 'completion': wakes.PROCESS,
                   'watch_match': wakes.PROCESS, 'watch_disabled': wakes.PROCESS, 'heartbeat': wakes.HEARTBEAT,
                   'plugin-card': wakes.PLUGIN}
# The wakes that have an author kind of their own.
_WAKE_AUTHORS = {wakes.GOAL: 'goal', wakes.CRON: 'cron', wakes.PLUGIN: 'plugin', wakes.RESTART: 'resume'}


def _identity_wake(identity):
    if str(identity).startswith('bot:'):
        return wakes.BOT
    try:
        parts = json.loads(identity)
    except (TypeError, ValueError):
        return None
    return _IDENTITY_WAKES.get(parts[0]) if isinstance(parts, list) and parts and isinstance(parts[0], str) else None


def input_facts(payload, *, principal_id, request_id, wake_kind=None) -> AdmissionFacts:
    """Who wrote an input, from what its admission commits. *wake_kind* is the producer's own word
    (``MessageEvent.wake_kind``). No coalesce key: which wakes replace each other is the queue verbs' slice."""
    native = payload.get('native_text_v1') or {}
    if 'kanban_card_v1' in payload:
        wake_kind = wakes.KANBAN
    elif 'webhook_delivery' in native or principal_id.startswith('msgraph:'):
        wake_kind = wakes.WEBHOOK
    elif 'automation' in native or 'local_automation_v1' in payload:
        wake_kind = wake_kind or _identity_wake(request_id)
    elif principal_id == CRON_PRINCIPAL_ID:
        return AdmissionFacts('cron')
    else:
        # A hosted room's task and an API client's request come from a program.
        return AdmissionFacts('api' if 'api_turn_v1' in payload or request_id.startswith('hosted:') else 'person')
    author = _WAKE_AUTHORS.get(wake_kind, 'wake')
    return AdmissionFacts(author, wake_kind if author == 'wake' else None)


def turn_facts_mode(store):
    """``records.turn_facts`` of the profile whose store this is: ``shadow`` records turns and leaves the queue's order
    alone, ``on`` also stores who wrote each input. Reads a file: call it off the owner loop."""
    from hermes_cli.record_switch import profile_mode
    return profile_mode('turn_facts', store.scope.profile_dir)


def admission_facts(store, payload, **who) -> AdmissionFacts | None:
    """``admit``'s ``facts``: only ``on`` stores them, since they decide the queue's order."""
    return input_facts(payload, **who) if turn_facts_mode(store) == 'on' else None


def turn_cause(store, rows) -> str | None:
    """``claim``'s ``turn_cause`` for the execution of *rows* (its head first), None while the switch is off. One
    that took a person's message in is a person's."""
    if not rows or turn_facts_mode(store) == 'off':
        return None
    authors = [row.get('author_kind') or input_facts(
        row['payload'], principal_id=row['principal_id'], request_id=row['request_id']).author_kind for row in rows]
    return 'person' if 'person' in authors else authors[0]


def event_origin(event):
    """Only a direct, single input has a known writer. Admission flattens batches and
    only forwards the goal reply projection, not the authors of the original parts."""
    if event is None:
        return None
    if (getattr(event, 'inbound_merged', False) or getattr(event, '_absorbed_person_input', False)
            or getattr(event, '_goal_reply', None) is not None or getattr(event, '_goal_prompt', None)):
        return None
    if getattr(event, '_rewritten_from', None) is not None:
        return event_origin(event._rewritten_from)
    if getattr(event, 'internal', False) or getattr(event, '_heartbeat_session_id', None):
        author = _WAKE_AUTHORS.get(getattr(event, 'wake_kind', None), 'wake')
        return {'goal': 'continuation', 'resume': 'continuation', 'cron': 'cron'}.get(author, 'wake')
    if getattr(event, '_leftover_steer', False):
        return 'steer'
    source = getattr(event, 'source', None)
    if getattr(source, 'is_bot', False):
        return 'wake'
    return 'human'


def run_as_claimed(agent, message, kwargs):
    from agent.turn_context import input_origin
    from gateway.session_context import _SESSION_TURN_EVENT
    with input_origin(agent, event_origin(_SESSION_TURN_EVENT.get())):
        return run_claimed_turn(agent, message, kwargs)


def run_claimed_turn(agent, message, kwargs):
    """The turn's ``run_conversation``, under the id its claim recorded. An id serves one run: a second run of the
    same admission gets its own, as today. An agent that could not reserve the id has not started, so the turn runs
    without it."""
    from agent.interrupt_compat import _accepts_keyword
    from agent.turn_facade import DuplicateTurnIdError
    held = claimed_turn.get()
    if not held or not _accepts_keyword(agent.run_conversation, 'turn_id'):
        return agent.run_conversation(message, **kwargs)
    turn_id = held.pop()
    try:
        return agent.run_conversation(message, turn_id=turn_id, **kwargs)
    except (DuplicateTurnIdError, OSError, sqlite3.Error, PersistenceError):
        if turn_id in (getattr(agent, '_relay_pending_turn_id', None), getattr(agent, '_current_turn_id', None)):
            raise
        logger.warning('Turn %s could not reserve its id; it runs under another one', turn_id, exc_info=True)
        return agent.run_conversation(message, **kwargs)


def turn_rows(result) -> TurnRows | None:
    """The question and reply rows the agent's own flush named (``persisted_turn``), if it did."""
    persisted = ((result or {}).get('result') or {}).get('persisted_turn')
    return TurnRows(persisted.get('user_row_id'), persisted.get('final_assistant_row_id')) if isinstance(persisted, dict) else None


def record_unexecuted_failure(reply, reason=None, error=None):
    """The admitted turn never ran because it failed (agent initialization raised, history
    unreadable): commit a failed result for the executing admission, so no surface settles it
    ``completed`` with the apology as the turn's output. A *reason* is stamped as the turn's
    non-retryable failure code, so clients render that code's card. *error* replaces the reply
    as the result's ``error`` (the raw cause a local client shows as its details line).
    Returns ``reply`` unchanged."""
    captured = execution_result.get()
    if captured is not None and 'result' not in captured:
        captured['result'] = {'final_response': '', 'messages': [], 'failed': True, 'completed': False,
                              'error': str(error or reply or 'The admitted turn failed.')}
        if reason:
            from agent.turn_failure_copy import stamp_failure
            stamp_failure(captured['result'], reason, False)
    return reply


def record_terminal_failure(result):
    """Retain an owner-side failure even if an abandoned executor returns while delivery unwinds."""
    captured = execution_result.get()
    if captured is not None:
        captured['terminal_result'] = result
    return result


# Inline media (a tool result's image): masking a token-shaped run inside the base64 corrupts
# the payload the next turn replays to the provider (#160176). Anything else after ``data:``
# is still scrubbed.
_INLINE_MEDIA = re.compile(r"data:[\w.+-]+/[\w.+-]+;base64,[A-Za-z0-9+/=\s]*")


def _redacted(value):
    """The stored result is a state.db copy of the model's answer and history: redacted at this
    storage boundary like every transcript row (``security.redact_secrets``), except base64
    inline media. The live viewer prints the completion event, never this copy."""
    if isinstance(value, str):
        if _INLINE_MEDIA.fullmatch(value):
            return value
        from agent.redact import redact_sensitive_text
        return redact_sensitive_text(value)
    if isinstance(value, dict):
        return {k: _redacted(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_redacted(v) for v in value]
    return value


def retain_result(store, *, epoch, row, result):
    from gateway.session_authority import admission_row
    return admission_row(store.admissions.settle(epoch=epoch, admission_id=row['admission_id'],
                                                 generation=row['generation'], outcome='completed',
                                                 result=_redacted(result)))


def prepare_result(row, response, outcome, result=None):
    """``(outcome, stored_result)``: the outcome the result's own flags imply and the compact,
    redacted copy settlement stores. Pure CPU work, safe off-loop and outside the stream lock."""
    if result is None:
        result = {'result': {'final_response': response or '', 'messages': []}, 'usage': {}}
    value = result['result']
    if value.get('interrupted'):
        outcome = 'interrupted'
    elif value.get('failed') or value.get('error'):
        outcome = 'failed'
    if outcome in ('failed', 'interrupted'):
        value['failed' if outcome == 'failed' else 'interrupted'] = True
        value['completed'] = False
    if value.get('silenced') is True and outcome == 'completed':
        # Preserve the structured receipt and model-facing rows, but never replay the
        # suppressed marker or the prose that a transform replaced.
        value = {**value, 'final_response': '', 'pre_transform_response': None}
        result = {**result, 'result': value}
    # Compact before redacting, so the walk covers this turn's output, not every earlier turn.
    from session_rules.results import compact_result
    return outcome, _redacted(compact_result(result, user_message=row['payload'].get('text')))


def finish_result(store, *, epoch, row, response, outcome, result=None, prepared=None, transfers: SteerTransfers | None = None):
    """Delivery failure cannot rewrite an already committed execution outcome.

    `store` is the profile's storage interface handle.
    `result` is the exact structured result captured in-process; the managed
    worker path commits its own before this runs and is read back here.
    `prepared` is ``prepare_result``'s output computed before the caller took a lock.
    `transfers` are the queued steers handed to this claim; they settle in the same write.
    """
    from gateway.session_authority import admission_row
    from persistence.authority.admissions import TurnBoundary
    current = store.admissions.settled_result(admission_id=row['admission_id'], epoch=epoch,
                                              generation=row['generation'])
    if current.result is not None:
        return admission_row(current.record), current.result['result'].get('final_response') or ''
    outcome, stored = prepared or prepare_result(row, response, outcome, result)
    # A turn the owner's restart/stop interrupted: its reason commits as a Hermes transcript notice
    # in this same write, so a viewer that reconnects after the restart reads why (#134889 GW-21);
    # the live ``message.complete.warning`` carries the same copy. A retry that finds the row
    # terminal returns above, so the notice is written once.
    # A gateway-owned refusal (a message typed into a cron session) commits its explanation and
    # error card as the transcript's failed-turn boundary in this same write too: the admission
    # result is not history, so a reopened chat would otherwise show nothing about the refusal.
    from gateway.session_settlement_recovery import gateway_refusal_boundary, owner_stop_notice
    notice, display_metadata = owner_stop_notice(result, outcome, row), None
    if notice is None and (refusal := gateway_refusal_boundary(result, outcome)) is not None:
        notice, display_metadata = refusal
    boundary = None if notice is None else TurnBoundary(
        notice=notice, replace_after=row.get('transcript_mark'), display_metadata=display_metadata)
    settled = store.admissions.settle(epoch=epoch, admission_id=row['admission_id'], generation=row['generation'],
                                      outcome=outcome, result=stored, transfers=transfers, boundary=boundary,
                                      **({'turn_rows': known} if (known := turn_rows(result)) else {}))
    from gateway.reply_delivery import reconcile_local_replies
    if 'local_automation_v1' in row['payload']:
        reconcile_local_replies(store, stored['result'].get('session_id') or row['target_session_id'])
    return admission_row(settled), response


def admission_result(store, admission_id, *, persistence=None):
    """The stored result of a terminal admission, else None. *store* is the profile's storage interface
    handle (*persistence*, when given, is used instead); a caller that passes only its ``state.db`` has
    no handle to read through: ``StoreUnavailable``."""
    store = persistence if persistence is not None else store
    if not hasattr(store, 'admissions'):
        from persistence.core.errors import StoreUnavailable
        raise StoreUnavailable('no storage interface handle for the admission result')
    saved = store.admissions.settled_result(admission_id=admission_id)
    return None if saved is None else saved.result
