"""The connector: the relay contract's side that holds the platform connection (spec v2.1, 4.6).

- ``core``: the link session hosts dial, for any platform.
- ``discord``: our Discord adapter behind that link.

Nothing in the gateway imports this package. Only the holder process runs it.
"""
