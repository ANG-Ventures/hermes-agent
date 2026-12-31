"""What a status line is, said by the code that writes it.

The kind lives on the string object, so the text stays the same for every renderer. Joining, formatting or
``str()`` gives a plain string: stamp last. A line whose kind was lost reads as ``OTHER``.
"""

from enum import StrEnum

from agent.context_engine.contract import CompactionProgressText


class NoticeKind(StrEnum):
    OTHER = "other"
    ROUTE_CHANGE = "route_change"  # the model, provider or effort a reply runs on
    COMPACTION = "compaction"  # the announce that closes a compaction pass
    COMPACTION_PROGRESS = "compaction_progress"
    RETRY = "retry"
    AUXILIARY_FAILURE = "auxiliary_failure"  # a helper model is missing, unfit or failed
    # The kinds of the classes in gateway/warning_notifications.py.
    DIAGNOSTIC = "diagnostic"
    WAIT = "wait"
    TERMINAL_FAILURE = "terminal_failure"


class NoticeText(str):
    """A status line with its kind."""

    kind: NoticeKind

    # The default lets copy and pickle rebuild the string first and restore ``kind`` after it.
    def __new__(cls, text: str, kind: NoticeKind = NoticeKind.OTHER) -> "NoticeText":
        self = super().__new__(cls, text)
        self.kind = kind
        return self


def notice_kind(message: object) -> NoticeKind:
    """The kind *message* carries; ``OTHER`` for a plain string or anything else. Never raises."""
    if isinstance(message, CompactionProgressText):
        return NoticeKind.COMPACTION_PROGRESS
    # DiagnosticText and its subclasses carry ``kind`` too; read it there, so agent/ need not import gateway/.
    kind = getattr(message, "kind", None) if isinstance(message, str) else None
    return kind if isinstance(kind, NoticeKind) else NoticeKind.OTHER


def route_status_kind(event_type: str, message: object) -> str:
    """The kind a client is sent for *message*: ``route_change`` for a route line, else *event_type*. A client
    gets a plain string, so without it a route line and a retry line look the same. Pass the producer's object."""
    kind = notice_kind(message)
    return kind.value if kind is NoticeKind.ROUTE_CHANGE else str(event_type)
