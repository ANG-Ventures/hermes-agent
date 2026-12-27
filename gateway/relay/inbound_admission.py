"""Native admission of a connector-delivered relay message (``RelayAdapter._on_inbound``)."""
import asyncio
import logging

from gateway.relay.transport import RedeliveryNeeded
from persistence.core.errors import AuthorityRefusal

logger = logging.getLogger("gateway.relay.adapter")
_REGISTERED_POLL_S = 0.05
#: How many of the gateway's connect timeouts a delivery waits for its adapter to be registered: 600 s as shipped.
#: Boot registers the adapters once every platform has connected, each within one connect timeout, so a boot that
#: still makes progress is far inside it, whatever ``gateway.platform_connect_timeout`` says; with 0 there (no
#: limit on a connect) there is none here either. Past it the delivery fails with ``RedeliveryNeeded``, and so does
#: every delivery from the same link that is not admitted yet: their frames stay unacknowledged, the transport
#: drops the link, and the connector gives them again, in order, on the next. A frame with no ``bufferId`` cannot
#: come again: it names no link, is lost when it is given up on, and neither drops the link nor holds back what
#: came after it.
REGISTERED_WAIT_CONNECTS = 20
#: How many times in a row a delivery's admission may fail before it is set aside. A failure is an error that is
#: not a refusal: a refusal for good is acknowledged, and one for now (``runtime_draining``, ``queue_full``) leaves
#: the frame unacknowledged at once, as ever. A delivery set aside is logged at ERROR with its chat and message
#: id and counted (``AdmissionLanes.set_aside``); its frame stays unacknowledged, so a connector gives it
#: again on its next link, and the chat's later deliveries go on. A failed admission never drops the link, which
#: every chat shares.
ADMISSION_TRIES = 3
_RETRY_S = 1.0


class AdmissionLanes(dict):
    """``(platform, chat id)`` -> the chat's latest admission task: what admission keeps on its adapter."""

    set_aside = 0  #: deliveries whose admission failed ``ADMISSION_TRIES`` times in a row
    gave_up_link = None  #: the link a delivery was last given up on: its unadmitted frames come again


async def admit_relay_delivery(adapter, runner, event):
    """Admit *event*; the transport ACKs the frame once this returns, or once the returned task does.

    Admission runs in a task off the socket reader, after any earlier admission of the same chat, so
    one chat's deliveries still commit in arrival order. It may await ``adapter.send()``, whose
    ``outbound_result`` only that reader delivers: plugin code (``pre_gateway_dispatch``,
    ``post_gateway_admission``) and answering the chat's running turn (``session_ingress_live_turn``:
    a busy ack, a resolved prompt's card), which can become possible while admission waits."""
    if not hasattr(event, '_relay_arrival'):  # transports without the WS reader callback
        from gateway.session_authority import route_order
        event._relay_arrival = next(route_order)
    lanes = adapter._admission_lanes
    lane = (event.source.platform.value, event.source.chat_id)
    wait_s = REGISTERED_WAIT_CONNECTS * runner._platform_connect_timeout_secs() or float('inf')
    registered_by = asyncio.get_running_loop().time() + wait_s  # from arrival, not from its turn in the lane
    task = asyncio.create_task(_admit_after(lanes.get(lane), adapter, runner, event, registered_by))
    lanes[lane] = task
    task.add_done_callback(lambda done: lanes.pop(lane) if lanes.get(lane) is done else None)
    adapter._background_tasks.add(task)  # cancelled with the adapter's work on shutdown
    task.add_done_callback(adapter._background_tasks.discard)
    return task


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
        if asyncio.get_running_loop().time() >= registered_by:
            if link is not None:
                adapter._admission_lanes.gave_up_link = link
            raise RedeliveryNeeded(f"the {adapter.platform.value} adapter was not registered "
                                   f"{REGISTERED_WAIT_CONNECTS} connect timeouts after a delivery came", link)
        await asyncio.sleep(_REGISTERED_POLL_S)
    # Asked last, and of the link, not of the delivery before this one in the chat: that one may have named no
    # link (no bufferId) and been admitted, with the given-up one before it.
    _comes_again(adapter, link)
    for tries_left in reversed(range(ADMISSION_TRIES)):
        try:
            return await _admit(adapter, runner, event)
        except AuthorityRefusal:
            raise
        except Exception:
            if tries_left:
                await asyncio.sleep(_RETRY_S)
                continue
            adapter._admission_lanes.set_aside += 1
            logger.error("relay inbound set aside: admission failed %d times in a row for %s chat=%s message=%s "
                         "(%d set aside since this adapter started); its frame stays unacknowledged",
                         ADMISSION_TRIES, event.source.platform.value, event.source.chat_id, event.message_id,
                         adapter._admission_lanes.set_aside)
            raise


def _comes_again(adapter, link):
    """Raise for a delivery from a link a delivery was given up on: the connector gives every unacknowledged frame
    of that link again on the next, the given-up one first, and admitted now this one would run before it."""
    if link is not None and link is adapter._admission_lanes.gave_up_link:
        raise RedeliveryNeeded("an earlier delivery on this link was given up on", link)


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
        if exc.reason not in _PERMANENT_REFUSALS:
            raise
        logger.warning("relay inbound refused (%s) for %s chat=%s; acknowledged, not replayed",
                       exc.reason, event.source.platform.value, event.source.chat_id)
        return
    if receipt is None and getattr(event, '_consumer_reply', None):
        # A post_gateway_admission plugin consumed it (never committed); its reply is
        # sent off this reader, like an executed admission's.
        from gateway.session_ingress import deliver_response
        task = asyncio.create_task(deliver_response(
            adapter, event, runner._session_key_for_source(event.source), event._consumer_reply))
        adapter._background_tasks.add(task)
        task.add_done_callback(adapter._background_tasks.discard)
