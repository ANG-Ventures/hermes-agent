"""Native admission of a connector-delivered relay message (``RelayAdapter._on_inbound``)."""
import asyncio
import contextlib
import contextvars
import logging
import time

from gateway.relay.begun_commands import begun_here, has_begun
from gateway.relay.holder_pager import page_until_taken
from gateway.relay.holder_switch import process_has_holder
from gateway.relay.media import to_holder
from gateway.relay.transport import RedeliveryNeeded
from gateway.session_ingress_live_turn import already_in_transcript, command_arrived, forget_command
from persistence.core.errors import AuthorityRefusal
from hermes_cli.commands import resolve_command
from hermes_cli.goal_command import is_goal_control

logger = logging.getLogger("gateway.relay.adapter")
_REGISTERED_POLL_S = 0.05
#: How many of the gateway's connect timeouts a delivery waits for its adapter to be registered: 600 s as shipped.
#: Boot registers the adapters once every platform has connected, each within one connect timeout, so a boot that
#: still makes progress is far inside it, whatever ``gateway.platform_connect_timeout`` says; with 0 there (no
#: limit on a connect) there is none here either. Past it the delivery fails with ``RedeliveryNeeded``, and so does
#: every delivery from the same link that is not admitted yet: their frames stay unacknowledged, the transport
#: drops the link, and the connector gives them again, in order, on the next. A frame with no ``bufferId`` cannot
#: come again and names no link: it is not given up on, and waits for the registration as long as it takes.
REGISTERED_WAIT_CONNECTS = 20
#: Behind a Discord holder: how long one admission may take. One that never ended (a plugin hook that hangs) held
#: every later message of its chat for good, and nobody was told. Past it the message is given up: its admission is
#: ended, the chat gets ``GIVEN_UP_LINE``, and the chat's next message has its turn. Until then the next one waits,
#: however slow this one is. Longer than a send waits for a link that is away (``holder_link.SEND_AGAIN_S``).
ADMIT_WAIT_S = 300.0
REFUSED_LINE = "⚠️ A message here was refused by this bot's gateway and was not read. Its operator has been told."
GIVEN_UP_LINE = ("⚠️ A message here could not be taken in within 5 minutes and was not read. "
                 "Please send it again.")
COMMAND_CUT_LINE = ("⚠️ This bot's gateway stopped while it began /{command}, so the command may not have run. It is not "
                    "run again by itself. If it did nothing, please send it again.")
#: Commands that give the chat another conversation, or end what runs in it. One that an idle chat's session task
#: runs is waited for to its end, never to the end of a model turn: none of these starts one.
_WAITED_TO_THE_END = frozenset({"new", "resume", "branch", "stop"})
#: Built-in commands that act by starting a model turn. Those that only hand in a prompt (a skill, /queue <text>)
#: are told by ``_hm_command_acts``.
_STARTS_A_TURN = frozenset({"blueprint", "goal", "init", "learn", "moa", "plan", "retry", "steer"})


class AdmissionLanes(dict):
    """``(platform, chat id)`` -> the chat's latest admission task: what admission keeps on its adapter."""

    refusals_paged = False  #: behind a holder: a person was paged that messages are refused for good
    gave_up_link = None  #: the link a delivery was last given up on: its unadmitted frames come again

    def __init__(self):
        super().__init__()
        self.commands = {}  #: dedupe key -> the task of a slash command that waits or runs: its repeats end with it


async def on_inbound(adapter, event):
    """The transport's inbound handler: ``adapter._on_inbound``. Behind a Discord holder a frame that raised there
    stays unacknowledged, is reported as a failed offer and comes again: the replay must be handled, not dropped
    as seen and then acknowledged, or the holder would forget a message nobody read. Any other connector's replay
    is dropped as ever."""
    try:
        return await adapter._on_inbound(event)
    except Exception:
        if process_has_holder():
            adapter._seen_inbound.pop(adapter._inbound_dedupe_key(event) or "", None)
        raise


async def admit_relay_delivery(adapter, runner, event):
    """Admit *event*; the transport ACKs the frame once this returns, or once the returned task does.

    Admission runs in a task off the socket reader, after any earlier admission of the same chat, so
    one chat's deliveries still commit in arrival order. It may await ``adapter.send()``, whose
    ``outbound_result`` only that reader delivers: plugin code (``pre_gateway_dispatch``,
    ``post_gateway_admission``) and answering the chat's running turn (``session_ingress_live_turn``:
    a busy ack, a resolved prompt's card), which can become possible while admission waits."""
    _numbered(event)
    lanes = adapter._admission_lanes
    lane = _lane(event)
    wait_s = REGISTERED_WAIT_CONNECTS * runner._platform_connect_timeout_secs() or float('inf')
    registered_by = asyncio.get_running_loop().time() + wait_s  # from arrival, not from its turn in the lane
    task = asyncio.create_task(_admit_after(lanes.get(lane), adapter, runner, event, registered_by))
    _last_in_lane(adapter, lane, task)
    return task


def has_session_authority(adapter):
    """Whether *adapter*'s chats are admitted in lanes off the read loop."""
    return getattr(getattr(adapter._message_handler, '__self__', None), 'session_authority', None) is not None


def _numbered(event):
    if not hasattr(event, '_relay_arrival'):  # transports without the WS reader callback
        from gateway.session_authority import route_order
        event._relay_arrival = next(route_order)


def _last_in_lane(adapter, lane, task):
    lanes = adapter._admission_lanes
    lanes[lane] = task
    task.add_done_callback(lambda done: lanes.pop(lane) if lanes.get(lane) is done else None)
    _with_the_adapter(adapter, task)


def _with_the_adapter(adapter, task):
    adapter._background_tasks.add(task)  # cancelled with the adapter's work on shutdown
    task.add_done_callback(adapter._background_tasks.discard)


def start_relay_command(adapter, event, dedupe_key):
    """Handle the slash command *event* in a task, which the transport ACKs on its end.

    Off the socket reader, as an admission is: while an earlier command of its chat still runs, the command's
    answer is sent from ``handle_message`` itself, and waits for an ``outbound_result`` that only the reader
    delivers. On the reader that stopped the whole link until the send was given up (behind a Discord holder
    after ``holder_link.SEND_AGAIN_S``).

    It has its turn in the chat's lane, after what came before it. ``/stop`` does not: it runs at once, and a
    message it overtook is refused when its own turn comes (``stale_generation``). So is a command it overtook that
    would start a model turn (a skill); any other (/new, /model) still runs.
    What comes after any command, ``/stop`` too, waits for it, but for no longer than an admission may take: one
    that hangs must not hold the chat for good. In an idle chat ``handle_message`` only starts the command; the work
    of one in ``_WAITED_TO_THE_END`` is part of this task there too. Otherwise the message behind it would go to the
    conversation it leaves, and the connector would forget a /new that a gateway stop then cut."""
    _numbered(event)
    runner = getattr(adapter._message_handler, '__self__', None)
    command = resolve_command(event.get_command() or '')
    overtakes = command is not None and command.name == 'stop'
    waited = not overtakes and _lane(event) in adapter._admission_lanes

    async def handle():
        if waited and await _ended_by_a_stop(adapter, event, command):
            return
        if runner is not None and await asyncio.to_thread(already_in_transcript, runner, event):
            return  # a skill whose turn a killed gateway had begun: that turn is recovered from its row
        if to_holder(adapter._transport) and await asyncio.to_thread(has_begun, event):
            if not begun_here(event):
                await _say_dropped(adapter, event, COMMAND_CUT_LINE.format(command=event.get_command()),
                                   "begun by the gateway before this one")
            return
        if not overtakes:  # a /stop waits for no file
            await adapter.fetch_files(event)
        command_arrived(adapter, runner, event)
        await adapter.handle_message(event)
        # Accepted, such a command was started in the session's task (busy, it has run by now, inline).
        if getattr(event, '_gateway_accepted', False) and command is not None and command.name in _WAITED_TO_THE_END:
            run = adapter._session_tasks.get(adapter._event_session_key(event))
            if run is not None:
                await asyncio.wait([run])  # a /stop may end it: it is over then too
    return _start_in_lane(adapter, event, dedupe_key, handle, overtakes=overtakes)


def start_relay_confirm(adapter, event, dedupe_key, answer, unanswered):
    """Run *answer*, which carries out the slash command that the button press *event* confirms, in the chat's lane
    as ``start_relay_command`` runs a typed one. *unanswered* is called when it never began: the press comes again."""
    return _start_in_lane(adapter, event, dedupe_key, answer, unanswered=unanswered)


def _lane(event):
    return event.source.platform.value, event.source.chat_id


def _start_in_lane(adapter, event, dedupe_key, work, *, overtakes=False, unanswered=None):
    """The task of *work*, which begins after what came before *event* in its chat, unless it *overtakes* that."""
    previous, began = adapter._admission_lanes.get(_lane(event)), []

    async def handle():
        if previous is not None and not overtakes:
            await asyncio.wait([previous])
            _comes_again(adapter, getattr(event, '_relay_link', None))
        began.append(True)
        await work()

    async def ended():
        if previous is not None:
            await asyncio.wait([previous])
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(ADMIT_WAIT_S):
                await asyncio.wait([task])

    def settled(done):
        adapter._admission_lanes.commands.pop(dedupe_key, None)
        seen = adapter._seen_inbound
        seen.pop(dedupe_key, None)
        if done.cancelled() or done.exception() is not None:
            forget_command(event)
        # Its frame comes again, and must be handled then, not dropped as seen (see ``on_inbound``).
        if not began or (not done.cancelled() and done.exception() is not None and process_has_holder()):
            if not began and unanswered is not None:
                unanswered()
        elif dedupe_key is not None:  # the newest of them: its key may be gone, and the ACK may still be lost with the link
            seen[dedupe_key] = None
            adapter._evict_oldest(seen, adapter._SEEN_INBOUND_MAX)

    task = asyncio.create_task(handle())
    if dedupe_key is not None:
        adapter._admission_lanes.commands[dedupe_key] = task
    _with_the_adapter(adapter, task)
    task.add_done_callback(settled)
    _last_in_lane(adapter, _lane(event), asyncio.create_task(ended()))
    return task


async def _ended_by_a_stop(adapter, event, command):
    """Whether *event*, a slash command that waited for its turn, would start a model turn after a /stop that was
    sent after it. The durable queue refuses such a turn itself; the in-process one (``chat_queue_in_process``, as
    shipped) does not know when the command came."""
    from gateway.platforms.webhook_ingress import producer_scope
    if command is not None and command.name == 'goal' and is_goal_control(event.get_command_args()):
        return False
    try:
        async with producer_scope(adapter, event) as authority:  # the routed profile's: its plugins, its stops
            runner = authority.runner
            if (command is None or command.name not in _STARTS_A_TURN) and runner._hm_command_acts(
                    event, event.get_command()):
                return False
            authority.check_relay_arrival(runner._session_key_for_source(event.source), event._relay_arrival)
    except AuthorityRefusal as exc:
        return exc.reason == 'stale_generation'  # any other is for ``handle_message`` to find and to tell
    return False


async def _admit_after(previous, adapter, runner, event, registered_by):
    link = getattr(event, '_relay_link', None)  # None: the frame cannot be given again (no bufferId, no WS reader)
    if previous is not None:
        await asyncio.wait([previous])  # its outcome is its own frame's ACK, not this one's
    # A connector writes what it held as soon as the link is up, and at boot the gateway registers its adapters
    # only once every platform has connected. Until then admission knows no owner for this adapter and would refuse
    # the message for good. An adapter that is never registered is disconnected, which cancels this task: no ACK.
    # One that stays connected and unregistered (a boot that hangs) must not leave a polling task per message.
    while not runner._owning_profile(adapter, adapter.platform)[0]:
        _comes_again(adapter, link)
        if link is not None and asyncio.get_running_loop().time() >= registered_by:
            adapter._admission_lanes.gave_up_link = link
            raise RedeliveryNeeded(f"the {adapter.platform.value} adapter was not registered "
                                   f"{REGISTERED_WAIT_CONNECTS} connect timeouts after a delivery came", link)
        await asyncio.sleep(_REGISTERED_POLL_S)
    # Asked last, and of the link, not of the delivery before this one in the chat: that one may have named no
    # link (no bufferId) and been admitted, with the given-up one before it.
    _comes_again(adapter, link)
    await adapter.fetch_files(event)
    _comes_again(adapter, link)
    # One try, and no wait in the chat's lane. An error (not a refusal) leaves the frame unacknowledged with the
    # link up, and the chat's later deliveries go on: the connector gives the frame again on its next link, where
    # admission runs in a new task. A holder is told of the failure by the transport (``inbound_failed``) and
    # stops offering a message that fails every time (``fabric.connector.ownership``).
    await (_admit_in_time(adapter, runner, event) if process_has_holder() else _admit(adapter, runner, event))


async def _admit_in_time(adapter, runner, event):
    """``_admit``, given up after ``ADMIT_WAIT_S``: the frame is then acknowledged and a repeat of it is dropped. Not
    given up while its row is being written: that write goes on when its caller is cancelled, and the message runs."""
    from gateway.session_authority import native_write_started
    from gateway.session_ingress_live_turn import remember_stopped
    context = contextvars.copy_context()  # the admission's own: it says from outside whether the write has begun
    admission = asyncio.create_task(_admit(adapter, runner, event), context=context)
    try:
        await asyncio.wait([admission], timeout=ADMIT_WAIT_S)
    except asyncio.CancelledError:  # the adapter is disconnected
        admission.cancel()
        await asyncio.wait([admission])
        raise
    if admission.done() or context.get(native_write_started):
        return await admission
    admission.cancel()
    await asyncio.wait([admission])
    if not admission.cancelled():  # it ended just now, one way or the other
        return admission.result()
    platform, chat_id = event.source.platform.value, str(event.source.chat_id)
    logger.error("relay inbound: message %s in %s chat %s was not admitted in %.0f s: given up, and the chat is told",
                 event.message_id, platform, chat_id, ADMIT_WAIT_S)
    await _say_dropped(adapter, event, GIVEN_UP_LINE, f"not admitted in {ADMIT_WAIT_S:.0f} s")
    remember_stopped(event)


async def _say_dropped(adapter, event, line, why):
    """Tell the chat of *event* that it is dropped. Not said: raises, and unacknowledged it stays the holder's."""
    said = await adapter._send_with_retry(str(event.source.chat_id), line, metadata=adapter._prompt_reply_metadata(event))
    if not said.success:
        raise TimeoutError(f"{why}, and the chat could not be told: {said.error}")


def _page_refusals(adapter, event, refusal):
    """One page when messages begin to be refused for good: a mistake in the settings does it to every one."""
    lanes = adapter._admission_lanes
    if lanes.refusals_paged:
        return
    lanes.refusals_paged = True
    text = (f"Discord gateway: a message in chat {event.source.chat_id} was refused for good ({refusal.reason}) and "
            f"dropped; the chat is told. If the profile or identity settings are wrong, every message goes this way. "
            f"See the gateway's log. Not said again until a message is taken.")
    logger.error("relay: %s", text)  # health: allow HX017 -- the page's own words: a chat id and a reason
    _with_the_adapter(adapter, asyncio.create_task(page_until_taken(f"refused-{int(time.time())}", text, log=logger)))


def _comes_again(adapter, link):
    """Raise for a delivery from a link a delivery was given up on: the connector gives every unacknowledged frame
    of that link again on the next, the given-up one first, and admitted now this one would run before it."""
    if link is not None and link is adapter._admission_lanes.gave_up_link:
        raise RedeliveryNeeded("an earlier delivery on this link was given up on", link)


def _link_went(adapter, event):
    """Whether the link *event*'s buffered frame came on is no longer the transport's. Admission asks the link who
    the connector is and refuses (``permission_denied``) when there is none to ask, or none that is ready, so a
    refusal then says nothing of the message: its frame stays unacknowledged. An ACK now would go out on the next
    link, for a message nobody read. On its own link a refusal is for good, as ever."""
    link = getattr(event, '_relay_link', None)  # None: no bufferId, or a transport without the WS reader
    return link is not None and adapter._transport._ws is not link


async def _admit(adapter, runner, event):
    # A permanent refusal returns, so the transport ACKs it (a replay would be refused again: main's
    # runner dropped it too); any other failure withholds the ACK so the connector redelivers. A
    # parked target is refused to the sender and ACKed: it stays parked until a rescan or a restart,
    # and a withheld frame would stall the connector's ordered, ack-gated buffer drain for every
    # profile on this instance (a live frame is never redelivered anyway).
    from gateway.parked_route_refusal import ParkedProfileRefusal, refuse_parked_route
    from gateway.platforms.webhook_ingress import admit_producer
    from gateway.relay.adapter import _PERMANENT_REFUSALS
    try:
        receipt = await admit_producer(adapter, event)
    except ParkedProfileRefusal as exc:
        refuse_parked_route(adapter, event.source, exc.profile, reply_to=event.message_id)
        return
    except AuthorityRefusal as exc:
        if exc.reason == 'stale_generation' and exc.field == 'route':
            # A lost ACK must not give this delivery a fresh place after the stop.
            from gateway.session_ingress_live_turn import remember_stopped
            remember_stopped(event)
            return
        if exc.reason not in _PERMANENT_REFUSALS or _link_went(adapter, event):
            raise
        logger.warning("relay inbound refused (%s) for %s chat=%s; acknowledged, not replayed",
                       exc.reason, event.source.platform.value, event.source.chat_id)
        if to_holder(adapter._transport):
            _page_refusals(adapter, event, exc)
            await _say_dropped(adapter, event, REFUSED_LINE, f"refused for good ({exc.reason})")
        return
    adapter._admission_lanes.refusals_paged = False  # one is taken again: refusals after this are another episode
    if receipt is None and getattr(event, '_consumer_reply', None):
        # A post_gateway_admission plugin consumed it (never committed); its reply is
        # sent off this reader, like an executed admission's.
        from gateway.session_ingress import deliver_response
        task = asyncio.create_task(deliver_response(
            adapter, event, runner._session_key_for_source(event.source), event._consumer_reply))
        adapter._background_tasks.add(task)
        task.add_done_callback(adapter._background_tasks.discard)
