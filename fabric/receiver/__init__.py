"""The receiver: the one process that writes the central store (fabric spec v2.1, sections 4.3 and 4.4; card
t_8269172e).

- ``store``: the central store file, the lock that makes a second writer fail at start, and every rule for a push:
  the grant, the epoch, the hash chain, the tails, and the one transaction a batch is applied in.
- ``service``: the HTTP listener in front of the store, and the client that calls it.
- ``__main__``: ``python -m fabric.receiver serve`` and the ``tails list | keep | purge`` commands.

Nothing here runs unless ``serve`` is started: the session hosts' sync loop (card FAB-C2) is the caller.
"""
from .service import CALLS, call, listen
from .store import CentralStore, StoreLocked

__all__ = ["CALLS", "CentralStore", "StoreLocked", "call", "listen"]
