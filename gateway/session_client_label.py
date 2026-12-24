"""Fork: the control shapes of a client-label session (``gateway.session_policy.client_label``).

The voice hub (pipecat-house-voice ``server/tier3_warm_client.py``) speaks the wire of the pre-authority
``tui_gateway``: one title for every session of its pool, no submission id, no execution generation, a
``session.close`` and parsed tool results. Each rule here keeps one of those working for a session created
under a client's own label; every other session keeps the canonical contract.
"""
import json
import logging
import uuid
from dataclasses import asdict
from functools import partial

from persistence.core.errors import AuthorityRefusal

logger = logging.getLogger(__name__)


class _UnknownMethod(AuthorityRefusal):
    """JSON-RPC's own verdict for a verb this session does not serve."""
    wire_code = -32601

    def __init__(self, method):
        from tui_gateway.contracts.registry import unknown_method_message
        super().__init__('unknown_method')
        self.wire_message = unknown_method_message(method)


def client_session(authority, session_id):
    """Whether *session_id* was created under a client's own label. Never raises: every turn's ``tool.complete``
    is published through here, and an authority it cannot read has no such session."""
    try:
        return _client_session(authority, session_id)
    except Exception:
        logger.debug('client label lookup failed for %s', session_id, exc_info=True)
        return False


def _client_session(authority, session_id):
    from gateway.config import Platform
    from gateway.session_local_recovery import local_adapter_map
    from gateway.session_policy import client_label
    live = authority.sessions.get(session_id)
    if live is not None and getattr(live.source, 'platform', None) != Platform.LOCAL:
        return False  # a closed, retired session is absent here and still has its frozen policy below
    policies = getattr(local_adapter_map(authority).get(Platform.LOCAL), 'policies', None) or {}
    policy = policies.get(session_id)
    return policy is not None and client_label(policy.source)


async def create_titled(connection, params, title):
    """A new session every time: the title names the pool, it does not select a conversation. The first row
    keeps it and a later one stays untitled (old main dropped a duplicate title the same way)."""
    from gateway.session_contract import SessionRef
    from gateway.session_local_title import title_new_session
    from gateway.session_runtime_workers import tracked_write
    snapshot = await connection._create(params, None)
    ref = SessionRef(connection.authority.profile_id, snapshot['session_id'])
    try:
        await tracked_write(connection.authority, partial(title_new_session, connection.authority, ref, title))
    except AuthorityRefusal as exc:
        if exc.reason != 'admission_conflict':
            raise
    else:
        snapshot['info']['title'] = title
    return snapshot


def submit_params(connection, ref, params):
    """*params* without ``room`` (accepted, never read) and, in a client-label session, with a minted
    submission id when the client sent none."""
    params = {key: value for key, value in params.items() if key != 'room'}
    if (not params.get('submission_id') and not params.get('input_id')
            and client_session(connection.authority, ref.session_id)):
        params['submission_id'] = f'client-{uuid.uuid4()}'
    return params


async def stop(connection, ref):
    """``session.interrupt`` without a generation: cancel what is queued, stop what runs."""
    authority = connection.authority
    authority.authorize(connection.actor, ref, 'session:control')
    for row in authority._pending_rows(ref):
        if row['status'] in ('queued', 'started'):
            await connection.cancel(ref, {'admission_id': row['admission_id']})
    return asdict(authority._handle(ref))


async def close(connection, ref, params):
    """``session.close``: this viewer leaves and the idle row ends. Unknown for every other session, whose
    clients send ``session.detach`` and key their fallback on ``-32601``."""
    if not client_session(connection.authority, ref.session_id):
        raise _UnknownMethod('session.close')
    subscription = connection.subscriptions.get(ref.session_id)
    if subscription is None:
        return {'closed': False}
    left = await connection.detach(ref, {'session_id': ref.session_id, 'subscription_id': subscription,
                                         'end_reason': 'tui_close'})
    return {'closed': left['detached']}


def wire_result(owner, result):
    """A ``tool.complete`` result as the client reads it: parsed JSON in a client-label session (it looks for
    ``error`` / ``status`` on an object), the text everywhere else. *owner*: the turn's ``_approval_owner``."""
    if owner is None or not client_session(owner[0], owner[1]):
        return result
    try:
        return json.loads(result)
    except (TypeError, ValueError):
        return result
