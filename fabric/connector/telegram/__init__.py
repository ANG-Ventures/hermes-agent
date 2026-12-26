"""Our Telegram adapter behind the relay contract.

- ``offsets``: which updates Telegram may forget, and the getUpdates request that tells it so.
- ``inbound``: the adapter's events, handed to the chat's session host.
- ``outbound``: what a session host asks of Telegram.
"""
