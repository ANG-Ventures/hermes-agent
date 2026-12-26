"""Search and pulls over the central copy, at the receiver or a fallback copy (fabric spec v2.1, sections 4.4 and
4.5; card t_8c07c089).

- ``index``: the full-text tables inside the central store, kept by triggers in the push's own transaction.
- ``door``: the receiver's listener with the read calls added, and the same door over a read-only fallback copy.
- ``client``: what a session host asks: the receiver, else the first reachable copy, merged with its own store.
- ``__main__``: ``python -m fabric.search serve | copy | check``.

Off unless ``serve`` or ``copy`` is started and a profile's ``placement.sessions`` reads ``fabric``. The
callers are ``session_search`` and ``lcm_grep``, through ``tools/central_search.py``.
"""
from .client import Answer, CentralReads, Found, Unreachable, central_reads
from .door import FallbackCopy, SearchableStore, listen

__all__ = ["Answer", "CentralReads", "FallbackCopy", "Found", "SearchableStore", "Unreachable", "central_reads",
           "listen"]
