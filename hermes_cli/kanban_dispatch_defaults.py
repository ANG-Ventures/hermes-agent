"""Dispatcher defaults also needed by the CLI parser (no runtime imports)."""
DEFAULT_FAILURE_LIMIT = 2
ADMISSION_EVENT = "admission_override"
ADMIT_ANY = "any"  # `kanban admit --host any`: the allocator picks among the card's eligible pool hosts


ROOM_OF = "room_of"  # an admission event's reader ``(host name, reservation id) -> memory room fields``; called here, never stored


def admission_record(event: dict, placed_host, reservation=None) -> dict:
    """The ``admission_override`` payload, naming the host the card really got (``--host any``) and that host's
    memory room when the event carries a reader for it (t_81402f5c). ``reservation``: the id of the booking this
    start holds there, which is how the reader tells it from another booking of the card."""
    room_of = event.get(ROOM_OF)
    event = {k: v for k, v in event.items() if k != ROOM_OF}
    if placed_host is None:
        return event
    return {**event, "host": placed_host.name, **(room_of(placed_host.name, reservation) if room_of else {})}
