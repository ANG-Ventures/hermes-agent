"""The fabric's merged parts run together on up to three computers (card t_14ebdae0). ``python -m tests.fabric.rig``.

- ``__main__``: the driver: the order of the steps, what must hold after each, and the PASS or FAIL line.
- ``side``: a process per computer that does what the driver says, and the link to it.
- ``central``: the receiver, a fallback copy, the coordinator, and the TLS front that can cut a push.
- ``host``: a session host: its homes, the sync loop, the lease client, the pull and the search tools.
"""
