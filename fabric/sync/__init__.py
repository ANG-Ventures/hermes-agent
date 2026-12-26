"""The sync loop: a copy of every conversation of this computer, sent to the central store (fabric spec v2.1, section
4.4; card t_5a2fe582).

- ``loop``: which session is pushed when, what a push carries, and what each answer of the receiver leads to.
- ``state``: what the receiver has acknowledged, in a small file of the loop's own.
- ``tree``: a session's LCM summary tree, cut into the parts of batches.
- ``pull``: the other way: a session imported from the central copy, and the note of where it was read.
- ``__main__``: ``python -m fabric.sync prepare | run | seed``.

It is its own process, not part of the gateway. Nothing runs it: ``run`` exits at once unless its config file says
``"enabled": true``, and a store it was not prepared for is refused. Card FAB-L1 passes ``SyncLoop`` its
``before_push`` hook. The coordinator's grants reach it through the lease client's file (``granted``).
"""
from .loop import Source, SyncLoop, granted, sender, single_writer
from .pull import UnpushedRows, acked, arrive, home_lock, pull_session, pulled, pulling
from .state import StateLocked, SyncState

__all__ = ["Source", "StateLocked", "SyncLoop", "SyncState", "UnpushedRows", "acked", "arrive", "granted", "home_lock",
           "pull_session", "pulled", "pulling", "sender", "single_writer"]
