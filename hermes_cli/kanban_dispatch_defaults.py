"""Dispatcher defaults also needed by the CLI parser (no runtime imports)."""
DEFAULT_FAILURE_LIMIT = 2
ADMISSION_EVENT = "admission_override"
ADMIT_ANY = "any"  # `kanban admit --host any`: the allocator picks among the card's eligible pool hosts


def admission_record(event: dict, placed_host) -> dict:
    """The ``admission_override`` payload, naming the host the card really got (``--host any``)."""
    return event if placed_host is None else {**event, "host": placed_host.name}
