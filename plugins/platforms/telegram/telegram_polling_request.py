"""The dedicated getUpdates request: progress tracking, and a first poll that does not wait."""

from __future__ import annotations

import time
from contextvars import ContextVar
from dataclasses import replace
from typing import Any, Optional


def _return_at_once(request_data: Any) -> None:
    """Ask Telegram for a short poll (``timeout=0``): it answers with what is queued, or with nothing.

    ``Updater.start_polling(timeout=...)`` applies to every poll, so one poll is changed here, in PTB's
    request data (private, like the other PTB internals this adapter reads; the real-PTB test covers it)."""
    request_data._parameters = [
        replace(param, value=0) if param.name == "timeout" else param for param in request_data._parameters]


def instrument_polling_request(adapter: Any, request: Any, generation_context: ContextVar[Optional[int]]) -> Any:
    """Track getUpdates progress on *request*; the first poll of a cold start returns at once.

    PTB request classes use ``__slots__`` (no ``__dict__`` on 3.13), so assigning ``request.do_request`` raises
    ``AttributeError: ... attribute 'do_request' is read-only`` and the whole Telegram connect fails (#64482).
    The instance is re-tagged to a thin ``__slots__ = ()`` subclass instead: identical layout makes the
    ``__class__`` swap legal, and it works for test doubles too."""

    class _InstrumentedPollingRequest(type(request)):
        __slots__ = ()

        async def do_request(self, *args, **kwargs):
            generation, asked = generation_context.get(), time.monotonic()
            if generation is not None and adapter._first_poll_returns_at_once:
                adapter._first_poll_returns_at_once = False
                _return_at_once(kwargs["request_data"])
            result = await super().do_request(*args, **kwargs)
            await adapter._keep_fetched(adapter._observe_polling_request_result(self, generation, result, asked))
            return result

    request.__class__ = _InstrumentedPollingRequest
    return request
