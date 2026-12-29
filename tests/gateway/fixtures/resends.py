"""The runtime resend pass returns once its rows are queued; a test of what the sends did waits for them."""

from gateway.obligation_resend import chat_resends


async def redeliver_failed(runner, platform, **kwargs) -> int:
    """Run one runtime pass and wait for its rows. Returns how many were delivered."""
    resends, queued = chat_resends(runner), []
    add = resends.add

    def spy(rows, **kw):
        queued.extend(added := add(rows, **kw))
        return added
    resends.add = spy
    try:
        await runner._redeliver_failed_obligations_for_platform(platform, **kwargs)
        return sum([await owed.settled for owed in queued])
    finally:
        del resends.add
