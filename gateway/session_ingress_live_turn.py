"""A producer delivery (Hermes Cloud relay) that answers or redirects the chat's running turn.

A messaging adapter's inbound passes ``GatewayInboundMixin._handle_message`` before the durable FIFO:
a typed reply to a pending clarify / slash-confirm / ``/update`` prompt resolves it there, a bare
"yes" answers a blocking command approval, and ``busy_input_mode`` steers or interrupts the running
turn. A relay delivery is committed straight to the FIFO by ``admit_producer``, so it skipped all
of that: the reply queued behind the very turn waiting for it, which sat out the whole clarify
timeout before the reply ran as a new turn. ``admit_producer`` offers it here once the delivery is
prepared (authorized, routed), its replay check passed and ``pre_gateway_dispatch`` ran.
"""
import asyncio
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Callable

# Deliveries consumed here are never committed, so the FIFO's replay check cannot recognize a
# relay re-send of one (an ACK lost in flight): (profile, platform, chat, provider message id) of
# each; the profile keeps one channel message delivered to two served profiles apart.
_consumed: OrderedDict = OrderedDict()
_CONSUMED_MAX = 512


@dataclass
class _Kept:
    """Behind a Discord holder: a delivery whose text is only in this process, so the holder's copy is the one a kill
    leaves, and its frame is not acknowledged: a message a running turn took in (steer, redirect), a command that has
    not begun."""

    runner: Any
    event: Any
    key: str  # the chat's session key
    at_work: Callable[[], bool]  # the turn that took it, or the task that handles the command, still runs
    waited: bool = False  # seen in a queue: it then ends with its transcript row, not when it leaves the queue


_kept: dict[tuple, _Kept] = {}  # by the same key as ``_consumed``


def may_answer_live_turn(runner, event) -> bool:
    """Whether the chat's in-flight work could consume *event* right now: a running turn (its
    clarify or approval prompt, busy steer/interrupt), a pending clarify (an idle plugin command's
    ``ask_choice`` registers one before any turn slot is claimed) or an idle-time prompt
    (slash-confirm, ``/update``). A read only: nothing is routed before the delivery is prepared,
    and a miss is checked again after native preparation."""
    from approval import clarify_gateway, slash_confirm
    key = runner._session_key_for_source(event.source)
    if runner._is_session_running(key) or clarify_gateway.has_pending(key) or slash_confirm.get_pending(key):
        return True
    state = runner._peek_session_state(key)
    return bool(state is not None and state.persistent.update_prompt_pending)


async def answers_live_turn(runner, event) -> bool:
    """True when *event* was consumed by the chat's in-flight work (never admitted); a reply to send
    rides ``event._consumer_reply``. False: admit it as usual (an interrupt-mode follow-up too: the
    interrupted turn ends and the FIFO runs it next). A bot peer's message is always admitted, so
    the bot loop guard charges it at execution as before. Runs inside ``producer_scope``."""
    if event.get_command() or getattr(event, 'internal', False) or getattr(event.source, 'is_bot', False):
        return False
    replay = _replay_key(event)
    consumed = await _route(runner, event)
    if consumed and replay is not None:
        _remember(replay)
    return consumed


def only_in_memory(event) -> bool:
    """This process has taken *event* and a kill would lose it: its frame is not acknowledged yet."""
    return _replay_key(event) in _kept


def given_again(event):
    """The holder gave *event* again on a new link while this process still has it: that frame is the one to ACK."""
    if (kept := _kept.get(_replay_key(event))) is not None and kept.event is not event:
        kept.event._relay_ack = event._relay_ack


async def kept_elsewhere(event) -> bool:
    """Whether *event*'s frame may be acknowledged: the transcript holds it, or nothing here will run it any more. A
    /stop keeps an unread steer in the held queue, for as long as the person likes."""
    replay = _replay_key(event)
    if (kept := _kept.get(replay)) is None:
        return True
    if kept.at_work():
        return False
    if _queued(kept):
        kept.waited = True
        return False
    if (kept.waited and kept.runner._is_session_running(kept.key)
            and not await asyncio.to_thread(already_in_transcript, kept.runner, kept.event)):
        return False  # it just left the queue, and its turn has not stored it yet
    if _kept.get(replay) is kept:
        del _kept[replay]
    return True


def _ids(event) -> set:
    """The ids of the messages *event* stands for; an unread steer names them only in its text."""
    from session_rules.fork_markers import steer_origin_ids
    return {str(one) for one in (event.message_id, *(getattr(event, '_constituent_message_ids', None) or ()),
                                 *getattr(event, 'merged_message_ids', ()), *steer_origin_ids(event.text)) if one}


def _queued(kept) -> bool:
    runner, state = kept.runner, kept.runner._peek_session_state(kept.key)
    waiting = list(getattr(runner, '_startup_restore_queue', None) or ())
    if state is not None:
        chat = state.conversation
        waiting += [*chat.queued_events, *chat.held_queue, *chat.deferred_settings, chat.inflight_followup]
    adapter = runner._delivery_adapter_for(kept.event.source)
    waiting.append((getattr(adapter, '_pending_messages', None) or {}).get(kept.key))
    return any(str(kept.event.message_id) in _ids(event) for event in waiting if event is not None)


def command_arrived(adapter, runner, event):
    """A slash command behind a holder: unacknowledged until it begins (``let_go``), becomes a stored turn or is
    answered some other way."""
    from gateway.relay.holder_switch import process_has_holder
    replay = _replay_key(event)
    if replay is None or getattr(event, '_relay_ack', None) is None or not process_has_holder():
        return
    chat = adapter._event_session_key(event)

    def at_work():
        task = adapter._session_tasks.get(chat)
        return task is not None and not task.done()
    _kept[replay] = _Kept(runner, event, runner._session_key_for_source(event.source), at_work)


def forget_command(event):
    """Its handling failed: the holder gives it again."""
    _kept.pop(_replay_key(event), None)


async def let_go(event):
    """*event* begins as a command, was dropped on purpose or is stored for the next process: the holder forgets it
    now. Before a command acts, so a kill from here on does not run it twice."""
    source = event.source
    for message_id in _ids(event):
        kept = _kept.pop((getattr(source, 'profile', None), source.platform.value, source.chat_id, message_id), None)
        if kept is not None and (acknowledge := getattr(kept.event, '_relay_ack', None)) is not None:
            await acknowledge()


def already_in_transcript(runner, event) -> bool:
    """Behind a Discord holder: a delivery given again whose text a turn had already stored before the gateway was
    killed (a steer has no admission row to recognize it by). Reads the store: call it off the owner loop."""
    from gateway.relay.holder_switch import process_has_holder
    if not event.message_id or event.edit_revision or not process_has_holder():
        return False
    session_id = runner.session_store.peek_session_id(runner._session_key_for_source(event.source))
    return bool(session_id) and runner.session_store.has_platform_message_id_answerable(
        session_id, str(event.message_id)) == (True, True)


def _remember(replay):
    _consumed[replay] = None
    while len(_consumed) > _CONSUMED_MAX:
        _consumed.popitem(last=False)


def _stopped_key(event, replay):
    # Match the native principal and revision: stopping an input doesn't stop a later edit.
    return (*replay, event.source.thread_id, event.source.user_id, event.edit_revision)


def remember_stopped(event):
    if (replay := _replay_key(event)) is not None:
        _remember(_stopped_key(event, replay))


def _replay_key(event):
    source = event.source
    if not event.message_id:
        return None
    return (getattr(source, 'profile', None), source.platform.value, source.chat_id, event.message_id)


def was_consumed(event) -> bool:
    """A re-send of a delivery this module already consumed: nothing left to do, whether or not
    the work that consumed it is still running."""
    replay = _replay_key(event)
    return replay is not None and (replay in _consumed or _stopped_key(event, replay) in _consumed)


async def _route(runner, event) -> bool:
    source = event.source
    key = runner._session_key_for_source(source)
    reply = await runner._hm_pending_reply_intercepts(event, source, key)
    if reply is not None:
        event._consumer_reply = reply or None
        return True
    running = runner._is_session_running(key)
    if running and await runner._route_plaintext_approval_while_busy(event, key):
        return True
    if runner._mute_drops(event):  # /mute: dropped like a direct adapter's, after prompt answers
        return True
    if not running:
        return False
    from gateway.relay.holder_switch import process_has_holder
    state, replay = runner._peek_session_state(key), _replay_key(event)
    agent = state.turn.agent if state is not None else None
    taken = bool(await runner._hm_busy_preempt(event, source, key))
    if taken and replay is not None and getattr(event, '_relay_link', None) is not None and process_has_holder():
        _kept[replay] = _Kept(runner, event, key, lambda: runner._busy_steer_turn_still_live(key, agent))
    return taken
