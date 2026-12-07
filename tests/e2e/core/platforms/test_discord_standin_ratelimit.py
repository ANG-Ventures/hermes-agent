"""The Discord stand-in answers with rate-limit headers, so discord.py's buckets behave as on Discord.

Without ``X-RateLimit-*`` headers discord.py keeps every route bucket at limit=1 and refreshes it on
each request's exit. A request task cancelled inside that refresh (the gateway's turn cleanup
cancels its background tasks, e.g. a tool-progress POST) skips the bucket's reset, and the next send
on that channel waits discord.py's 30 s fallback: test_contract[approval_click] timed out exactly so
on main (runs 46432289349, 46980667214, 47761156607). Discord itself always sends the headers.

discord.py runs in a child interpreter, as it does for the contract suite: tests/e2e/conftest.py
replaces ``discord`` with a mock in this process.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from tests.fakes.platforms.discord_standin import DiscordStandin

CHANNEL = "1300000000000000001"

_CHILD = r'''
import asyncio, json, sys, time
try:
    from discord import http as dh
except ImportError as exc:
    print(json.dumps({"skip": f"discord.py not importable: {exc}"})); sys.exit(0)
api, token, channel = sys.argv[1:4]
dh.Route.BASE = api

async def main():
    http = dh.HTTPClient(asyncio.get_running_loop())
    await http.static_login(token)
    try:
        route = lambda: dh.Route("POST", "/channels/{channel_id}/messages", channel_id=channel)
        await http.request(route(), json={"content": "first"})  # the bucket learns the stand-in's headers
        bucket = next(b for k, b in http._buckets.items() if k.startswith(route().key))
        gate = asyncio.Event()

        async def progress_post():  # in flight while the final reply queues behind it
            async with bucket:
                await gate.wait()

        async def final_post():
            t0 = time.monotonic()
            async with bucket:
                pass
            return time.monotonic() - t0

        progress = asyncio.create_task(progress_post())
        await asyncio.sleep(0.01)
        final = asyncio.create_task(final_post())
        await asyncio.sleep(0.01)
        gate.set()
        await asyncio.sleep(0)  # progress_post's __aexit__ is now inside its bucket refresh, if it needs one
        progress.cancel()
        try:
            await progress
        except asyncio.CancelledError:
            pass
        try:
            waited = await asyncio.wait_for(final, timeout=20)
        except asyncio.TimeoutError:
            waited = None
        return {"waited": waited, "bucket": repr(bucket)}
    finally:
        await http.close()

print(json.dumps(asyncio.run(main())))
'''


def test_cancel_during_bucket_exit_does_not_stall_the_next_send() -> None:
    standin = DiscordStandin()
    standin.add_text_channel(CHANNEL, "general")
    standin.start()
    try:
        out = subprocess.run([sys.executable, "-c", _CHILD, standin.api_base, standin.token, CHANNEL],
                             capture_output=True, text=True, timeout=60,
                             env={k: v for k, v in os.environ.items() if k != "PYTHONSTARTUP"})
    finally:
        standin.stop()
    assert out.returncode == 0, out.stderr[-2000:]
    got = json.loads(out.stdout.strip().splitlines()[-1])
    if "skip" in got:
        pytest.skip(got["skip"])
    # 10 s is far under the 30 s fallback; a loaded runner can deschedule the child (Prism 551741bddb9e).
    assert got["waited"] is not None and got["waited"] < 10.0, (
        f"the next send on the channel waited >=10 s (or timed out at 20 s) for discord.py's bucket: {got['bucket']}")
