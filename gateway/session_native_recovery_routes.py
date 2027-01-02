"""Rebuild queued native routes from currently verified connector provenance."""
import asyncio
import logging
from typing import Any

from gateway.session_envelope import restore_native_source
from gateway.session_persistence import authority_persistence
from gateway.session_unattended_unknown import is_chat_message
from persistence.core.errors import AuthorityRefusal

logger = logging.getLogger(__name__)

# Background retries of a late connection's durable recovery (seconds before each attempt).
_RECOVERY_RETRY_DELAYS = (5, 30, 120, 300)


def _latest_native(authority: Any, owner: str) -> Any:
    """The session's newest native admission payload, or None (one newest-first read, not its history)."""
    row = authority_persistence(authority).admissions.latest_admission(session_id=owner,
                                                                       payload_marker='native_text_v1')
    return row.payload if row is not None else None


def recovered_native_source(runner: Any, authority: Any, entry: Any, owner: str) -> Any:
    """Old routing entries may lack a receiving bot; a verified admission names it.

    Never infer a primary transport from an unverified stored profile. The regular
    recovery preflight still checks every queued sender before scheduling any work.
    """
    payload = _latest_native(authority, owner)
    if payload is not None:
        try:
            return restore_native_source(payload, runner)
        except AuthorityRefusal:
            pass  # the authority reports the precise refusal without consuming the queue
    return runner._restored_source(entry)


def verified_restored_relay_source(runner: Any, entry: Any) -> Any:
    """Verify a settled Relay lane too, without trusting an old primary-bot guess."""
    from gateway.session_authorities import serving_authorities

    for authority in serving_authorities(runner):
        payload = _latest_native(authority, authority.logical_owner(entry.session_id))
        if payload is None:
            continue
        envelope = payload['native_text_v1']
        if envelope.get('route') != entry.session_key or 'relay' not in envelope.get('provenance', {}):
            continue
        try:
            return restore_native_source(payload, runner)
        except AuthorityRefusal:
            continue  # no current verified connector: keep the ordinary fail-closed selector
    return None


NOT_RUN_LINE = ("⚠️ {count} earlier message(s) here will not be answered: the gateway's Discord connection was changed "
                "before it was done with them. One may have partly run: check before you send it again.")


def close_holder_messages(authority: Any, ref: Any, rows: list[dict], adapter: Any) -> None:
    """Messages a Discord holder handed over are bound to its connection: after a switch back to ``connection: local``
    they stayed stored, never ran and held up the chat's later ones, and nobody was told. Tell the chat, then close
    them; a chat that cannot be told keeps them for the next start. With any relay configured they wait for it."""
    from gateway.config import Platform
    from gateway.relay import relay_url
    from gateway.relay.holder_switch import process_has_holder

    left = [row for row in rows if row['status'] in ('queued', 'unknown') and is_chat_message(row)
            and 'relay' in (row['payload']['native_text_v1'].get('provenance') or {})
            and row['payload']['native_text_v1']['source'].get('platform') == Platform.DISCORD.value]
    if not left or getattr(adapter, 'platform', None) is not Platform.DISCORD or process_has_holder() or relay_url():
        return
    authority.runner._retain_background_task(asyncio.create_task(_tell_and_close(authority, ref, left, adapter)))


async def _tell_and_close(authority: Any, ref: Any, rows: list[dict], adapter: Any) -> None:
    from agent.turn_failure_copy import LOST_CHAT_TURN_NOTICE
    from gateway.session_ingress_media import release_admission_media
    source = rows[-1]['payload']['native_text_v1']['source']
    thread = {'thread_id': source['thread_id']} if source.get('thread_id') else None
    told = await adapter.send(source['chat_id'], NOT_RUN_LINE.format(count=len(rows)), metadata=thread)
    if not told.success:
        logger.warning("%d message(s) of session %s came through a Discord holder and cannot run without it; the chat "
                       "could not be told: %s", len(rows), ref.session_id, told.error)
        return
    store = authority_persistence(authority)
    for row in rows:
        try:
            which = {'epoch': authority.epoch, 'admission_id': row['admission_id']}
            if row['status'] == 'queued':
                await asyncio.to_thread(store.admissions.cancel, **which)
            else:
                await asyncio.to_thread(store.admissions.resolve_unknown, generation=row['generation'],
                                        notice=LOST_CHAT_TURN_NOTICE, **which)
            await asyncio.to_thread(release_admission_media, store, row['admission_id'])
        except AuthorityRefusal as exc:
            logger.warning("Holder message %s stays stored: %s", row['admission_id'], exc.reason)


async def recover_after_late_connection(runner: Any) -> None:
    """A late Relay connection retries every served profile's durable FIFO. A failure here is a
    recovery failure, not a connection failure: it is logged and retried in the background, never
    raised into the reconnect watcher, which would dispose the adapter it has just published."""
    from gateway.session_authorities import serving_authorities

    for authority in serving_authorities(runner):
        if not await _try_recover(runner, authority):
            runner._retain_background_task(asyncio.create_task(_retry_recovery(runner, authority)))


async def _try_recover(runner: Any, authority: Any) -> bool:
    from gateway.run_runtime import recover_profile_native_sessions

    try:
        await recover_profile_native_sessions(runner, authority)
        return True
    except Exception:
        logger.warning("Native recovery after a late Relay connection failed (%s)",
                       getattr(authority, 'profile_id', '?'), exc_info=True)
        return False


async def _retry_recovery(runner: Any, authority: Any) -> None:
    for delay in _RECOVERY_RETRY_DELAYS:
        await asyncio.sleep(delay)
        if not getattr(runner, '_running', True) or await _try_recover(runner, authority):
            return
    logger.error("Native recovery for %s gave up; queued input runs at the next restart or reconnect",
                 getattr(authority, 'profile_id', '?'))
