"""A green detached job's wake is not a turn when its session already read the result (t_cf95bcf6).

A ``--wake-on-exit`` job wakes the session that queued it. The wake often waits behind the turn in which that
session reads the job's log itself, and then starts a second turn that says "already handled". The check runs when
the wake is released, against the session's own transcript. Any doubt delivers the wake."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
import time
from contextlib import closing
from typing import Any, Optional

from gateway.kanban_wake_freshness import _log_release

logger = logging.getLogger(__name__)

#: MessageEvent.metadata key of a ``--wake-on-exit`` job wake (hermes-home scripts/detached-run.py ``job_result``).
#: 12-16..12-23: 114 of 907 green job wakes ran a turn for output the session had itself read after the job
#: ended (157 M tokens, "already read, nothing to do"): the wake had waited behind the turn that read it.
JOB_META_KEY = "wake_job_result"
#: Off switch, read per release: while this file exists under the fleet root the drop is log-only.
JOB_DROPS_OFF = ("state", "job-wake-read-drops-off")
READ_BY_SESSION, PR_MERGED_BY_SESSION = "already-read", "pr-already-merged"
#: A shorter last line ("done", "rc=0") matches unrelated output, so it proves no read.
JOB_LAST_MIN = 8
_LAND_CALL = re.compile(r"operator[-_]approve")
_PR_REF = re.compile(r"[\w.-]+/[\w.-]+#\d+")


def job_result_meta(params: dict, text: str) -> dict:
    """Metadata for a control wake that reports a finished job, ``{}`` for every other wake.

    Only ``rc`` 0 is taken: a FAILED job's wake is never a candidate for the drop."""
    job = params.get("job_result")
    if not isinstance(job, dict) or str(job.get("rc")) != "0" or not str(job.get("name") or "").strip():
        return {}
    try:
        ended, queued = float(job["ended_at"]), float(job.get("queued_at") or job["ended_at"])
    except (KeyError, TypeError, ValueError):
        return {}
    pr = str(job.get("pr_wait") or "")
    return {JOB_META_KEY: {"name": str(job["name"]).strip(), "ended_at": ended, "queued_at": queued,
                           "last": str(job.get("last") or ""), "text": text,
                           "pr_wait": pr if _PR_REF.fullmatch(pr) else ""}}


def _shows(content: Any, last: str) -> bool:
    """A line of the tool result ends with the job's whole last line: ``passed: 100`` or ``passed: 10, 3 failed`` is
    not ``passed: 10`` (Prism 9ff50b754b4a). A prefix (a line number, ``last:``) is fine."""
    try:
        todo = [json.loads(content)]
    except (TypeError, ValueError):
        todo = [content]
    while todo:
        v = todo.pop()
        if isinstance(v, (dict, list)):
            todo.extend(v.values() if isinstance(v, dict) else v)
        elif isinstance(v, str) and any(f" {' '.join(ln.split())}".endswith(f" {last}") for ln in v.splitlines()):
            return True
    return False


def _job_handled(job: dict, session_id: str) -> Optional[str]:
    """Why the session needs no turn for this green job, read from its own transcript; None = deliver.

    ``already-read``: after the job ended the session called a tool naming the job, and THAT call's result shows the
    job's last log line. ``pr-already-merged``: the job only waited for one PR's checks, and since it was queued the
    result of the session's own ``operator-approve`` call has the line ``MERGED <repo>#<n> <sha>``."""
    from persistence_assembly import profile_scope, store_location
    from sqlite_support import read_only_db_uri

    last = " ".join(job["last"].split())
    last = last if len(last) >= JOB_LAST_MIN else ""
    merged = re.compile(r"(?:^|\n|\\n|\")MERGED %s [0-9a-f]{7,40}\b" % re.escape(job["pr_wait"])) if job["pr_wait"] else None
    if not last and merged is None:
        return None
    since = min(job["ended_at"], job["queued_at"]) if merged is not None else job["ended_at"]
    named = re.compile(r"(?<![\w.-])%s(?![\w-])" % re.escape(job["name"]))
    calls: set = set()
    lands: set = set()
    with closing(sqlite3.connect(read_only_db_uri(store_location(profile_scope())), uri=True, timeout=5)) as conn:
        rows = conn.execute(
            "SELECT role, content, tool_calls, tool_call_id, timestamp FROM messages WHERE session_id = ? "
            "AND timestamp >= ? AND role IN ('assistant', 'tool') ORDER BY id", (session_id, since))
        for role, content, tool_calls, call_id, ts in rows:
            if role == "assistant":
                for c in json.loads(tool_calls or "[]"):
                    asked, cid = json.dumps(c.get("function") or c), c.get("id") or c.get("call_id")
                    if ts >= job["ended_at"] and named.search(asked):
                        calls.add(cid)
                    if merged is not None and _LAND_CALL.search(asked):
                        lands.add(cid)
            elif last and call_id and call_id in calls and _shows(content, last):
                return READ_BY_SESSION
            elif merged is not None and call_id in lands and merged.search(str(content or "")):
                return PR_MERGED_BY_SESSION
    return None


def filter_job(event: Any, session_id: Optional[str], *, now: Optional[float] = None) -> bool:
    """True to DROP a green job wake its session already handled. Any doubt (no session, unreadable transcript, a
    human message merged into the text) delivers it. Every match is one release-log row; a dropped one
    keeps its full text there."""
    job = (getattr(event, "metadata", None) or {}).get(JOB_META_KEY)
    if not isinstance(job, dict) or not session_id or getattr(event, "text", None) != job.get("text"):
        return False
    try:
        why = _job_handled(job, str(session_id))
    except Exception as exc:
        logger.debug("job wake freshness: transcript read for %s failed (%s); keeping it", job.get("name"), exc)
        return False
    if why is None:
        return False
    from hermes_constants import get_default_hermes_root

    off = get_default_hermes_root().joinpath(*JOB_DROPS_OFF).exists()
    # The row holds the only copy of a dropped wake's text: no row, no drop (Prism 05e0072849f0).
    written = _log_release({"card": None, "kinds": ["job_result"], "job": job["name"], "session_id": str(session_id),
                  "enqueued_at": job["ended_at"], "released_at": time.time() if now is None else now,
                  "class": why, "action": "delivered" if off else "dropped", "stage": "dequeue",
                  **({"drops_off": True} if off else {"dropped_text": job["text"]})})
    return written and not off


async def drop_handled_job(event: Any, session_id: Optional[str]) -> bool:
    """Async wrapper for :func:`filter_job`; ``session_id`` is the session the event is released to."""
    if not (getattr(event, "metadata", None) or {}).get(JOB_META_KEY):
        return False
    return await asyncio.to_thread(filter_job, event, session_id)
