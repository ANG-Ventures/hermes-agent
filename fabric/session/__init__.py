"""A chat turn that runs on the session's pinned pool host (fabric spec v2.1, 4.3 and 4.13; cards FAST-1, FAST-1b).

- ``stub``: the gateway's side. It asks the lease, starts the session process over the worker-loop transport, moves a
  session when its pin changes, and checks every frame that comes back as the chat's holder.
- ``host``: the process on the pool host. It holds the lease, pulls the conversation and runs the turns.

Off unless a profile's ``placement.sessions`` reads ``fabric`` and the conversation has a host pin.
"""
