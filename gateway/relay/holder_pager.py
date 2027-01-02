"""One page to a person about a Discord holder or its link, through the install's episode pager. Both ends use it."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sys

from agent.deadline import kill_process_tree

#: How long one run of the pager may take. One that takes longer is ended.
PAGER_TIMEOUT_S = 60.0
#: How long the next try waits after one the pager did not take.
PAGE_AGAIN_S = 60.0
#: The pager scripts this process has said are missing.
_NO_PAGER_SAID: set[str] = set()


async def page(key: str, text: str, *, log: logging.Logger, timeout_s: float = PAGER_TIMEOUT_S) -> bool:
    """One page for *key* through the install's episode pager, which sends a key once. False when the pager did
    not take it. No pager here (a holder's computer may have none): the ERROR line of the caller is all there is.
    The pager and what it started are gone when this returns or is cancelled: the next try runs alone."""
    from hermes_constants import get_default_hermes_root

    script = get_default_hermes_root() / "scripts" / "lib" / "episode_pager.py"
    if not script.is_file():
        # Not taken: the line stays unpaged, and is paged for once a pager is here. Said once, not at every try.
        if str(script) not in _NO_PAGER_SAID:
            _NO_PAGER_SAID.add(str(script))
            log.error("holder: not paged, no %s on this computer: the ERROR line above is all anyone is told "
                      "until there is one", script)
        return False
    pager = None
    try:
        pager = await asyncio.create_subprocess_exec(
            sys.executable, str(script), "page", "--producer", "discord-holder", "--key", key, "--via", "fleet-alert",
            "--subsystem", "discord-holder", "--remind-h", "inf", "--text", text,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True)  # detached-spawn: ok — awaited; a timeout or a cancel ends its group below
        code = await asyncio.wait_for(pager.wait(), timeout_s)
    except (OSError, asyncio.TimeoutError) as failed:
        log.error("holder: not paged for %s: %r", key, failed)
        return False
    finally:
        if pager is not None and pager.returncode is None:
            kill_process_tree(pager.pid)
            with contextlib.suppress(asyncio.TimeoutError):  # killed: what is left is the kernel's to end
                await asyncio.wait_for(pager.wait(), 10)
    if code:
        log.error("holder: not paged for %s: the pager exited %d", key, code)
    return not code


async def page_until_taken(key: str, text: str, *, log: logging.Logger) -> None:
    while not await page(key, text, log=log):
        await asyncio.sleep(PAGE_AGAIN_S)
