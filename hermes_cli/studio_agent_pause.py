"""Studio agent pause (t_e48a3549): while the switch is on, no new agent starts on this host.

The switch is ONE file, ``<fleet root>/state/studio-agent-pause.json``::

    {"reason": str, "by": str, "at": epoch, "until": epoch | ISO-8601 | null, "mode": "manual" | "auto"}

hermes-home ``fleet-pause kind pause|resume <the Studio> --work agents`` and its load watchdog write it; this module only
reads it. The file exists on the host it pauses and nowhere else, so no reader compares host names.

Fail OPEN, unlike the kanban holds: a missing file is no pause, and a file that cannot be read or parsed is no pause
plus one WARNING per version of the file. A broken pause file must not stop the fleet. A past ``until`` is no pause.

Every place that starts an agent asks :func:`wait_reason` (or :func:`state`) first; the table of those places is
``scripts/check_studio_agent_pause_sites.py``, which fails CI on a new one. A start that waits is listed under
``state/studio-agent-waiting/`` (:func:`waiting`, :func:`sync_waiting`), which ``fleet-pause`` counts.

Kanban dispatch also asks :func:`load_hold` (t_5cacdb6f): the agent start line, which holds new starts by itself while
this host's run queue is long. Recurring agent cron jobs ask it only with config ``studio_agent_pause.hold_cron_jobs: true``
(:func:`cron_wait`, t_78822fe4), because the line can be set to hold for good. A delegated child, a wake child or a review
fork has no queue that survives a gateway restart, so the line never holds one. The rule, its numbers and its kill switch
are ``fleet_placement/admission.py``
``admit_start`` and hermes-home ``fleet/allocation-policy.json`` ``agent_start_line``. Two differences from the pause:
a pool host is no way around it, because the agent loop runs here wherever its commands run; and it ends by itself.

``mode: "recording"`` (t_f906ef9e, hermes-home ``scripts/recording-mode.py``) is the pause for the hours the owner films on
this host. Three things differ. A pool host is no way around it, for kanban runs and for delegated children alike, because
their agent loop runs here (a card whose loop runs on its pool host still starts). And the recurring cron jobs named in the
file's ``cron_hold`` list (ids of script jobs) skip their slots: :func:`held_cron_jobs`.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import stat
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Iterable, Iterator, Optional, Tuple

logger = logging.getLogger(__name__)

#: Code of the wait reason (``studio_agent_pause (<detail>)``, the kanban placement-wait grammar).
CODE = "studio_agent_pause"
RECORDING = "recording"
MARKER_NAME = "studio-agent-pause.json"
WAITING_DIR_NAME = "studio-agent-waiting"
_READ_CAP = 64 * 1024

_warned_lock = threading.Lock()
_warned: Optional[tuple] = None
_warned_exempt: Optional[str] = None


def _state_dir() -> Path:
    from hermes_constants import get_default_hermes_root
    return get_default_hermes_root() / "state"


def marker_path() -> Path:
    return _state_dir() / MARKER_NAME


def _until_epoch(value) -> Optional[float]:
    """Epoch seconds of ``until``; None = no end. Raises ValueError on anything else."""
    if value is None:
        return None
    if isinstance(value, str):
        return datetime.fromisoformat(value.strip().replace("Z", "+00:00")).timestamp()
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"until is {value!r}")
    return float(value)


def _read(path: Path) -> dict:
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))  # a FIFO of that name never blocks a start
    with os.fdopen(fd, "rb") as fh:
        if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
            raise ValueError("not a regular file")
        doc = json.loads(fh.read(_READ_CAP).decode("utf-8-sig"))
    if not isinstance(doc, dict):
        raise ValueError("not a JSON object")
    return {**doc, "until": _until_epoch(doc.get("until"))}


def _warn_once(path: Path, exc: Exception) -> None:
    global _warned
    try:
        st = os.lstat(path)
        key = (str(path), st.st_mtime_ns, st.st_size)
    except OSError:
        key = (str(path), type(exc).__name__)
    with _warned_lock:
        if _warned == key:
            return
        _warned = key
    logger.warning("STUDIO AGENT PAUSE IGNORED: %s is unreadable (%s: %s); agents start as if not paused. Rewrite it "
                   "with fleet-pause, or remove it.", path, type(exc).__name__, exc)


def state(now: Optional[float] = None) -> Optional[dict]:
    """The live pause record, or None (absent, expired or unreadable). Never raises."""
    try:
        path = marker_path()
        try:
            doc = _read(path)
        except FileNotFoundError:
            return None
        except Exception as exc:
            _warn_once(path, exc)
            return None
        if doc["until"] is not None and (time.time() if now is None else now) >= doc["until"]:
            return None
        return doc
    except Exception:
        logger.warning("studio agent pause: check failed; agents start as if not paused", exc_info=True)
        return None


def wait_reason() -> Optional[str]:
    """``studio_agent_pause (<why>)`` while paused, else None."""
    doc = state()
    if doc is None:
        return None
    text = " ".join(f"by {doc.get('by') or '?'}: {doc.get('reason') or 'no reason given'}".split())
    return f"{CODE} ({text[:200].replace('(', '[').replace(')', ']')})"


def recording() -> Optional[dict]:
    """The live pause record when it is a recording, else None. Never raises."""
    doc = state()
    return doc if doc is not None and doc.get("mode") == RECORDING else None


def held_cron_jobs() -> frozenset:
    """Ids of the recurring cron jobs that skip their slots while the owner records. Never raises.
    The list is script jobs only: recurring agent jobs are held by the pause itself and fire once when it ends."""
    ids = (recording() or {}).get("cron_hold")
    return frozenset(i for i in ids if isinstance(i, str)) if isinstance(ids, list) else frozenset()


def load_hold(*, book: bool = False) -> Optional[str]:
    """``studio_load (<why>)`` while new starts wait for this host's run queue to shorten, else None. Never raises.
    During a recording it is :func:`wait_reason`: no start whose loop runs here, whatever the load.

    ``book=True`` counts one start when the answer is None: ask it right before the start, once per start."""
    if recording() is not None:
        why = wait_reason()
        if why is not None:             # None: it ended between the two reads
            return why
    from hermes_cli.fleet_placement import admission
    return admission.admit_start(_state_dir().parent, book=book)


def cron_wait() -> Optional[str]:
    """Why a recurring agent cron job may not start on this host now, or None. Never raises.

    The pause file always holds it. The start line does so only with config ``studio_agent_pause.hold_cron_jobs`` on."""
    return wait_reason() or (load_hold() if _start_line_holds_cron() else None)


def _start_line_holds_cron() -> bool:
    try:
        from hermes_cli.config import load_config_readonly
        from utils.env import is_truthy_value
        section = load_config_readonly().get("studio_agent_pause")
        return isinstance(section, dict) and is_truthy_value(section.get("hold_cron_jobs"))
    except Exception:
        logger.warning("studio_agent_pause.hold_cron_jobs not read, taken as false", exc_info=True)
        return False


def is_load_wait(reason) -> bool:
    """Is ``reason`` a wait the start line caused: a string :func:`load_hold` made, or ``no_loop_host`` for a card whose
    loop belongs on a pool host while the line holds here?"""
    return str(reason or "").startswith(tuple(f"{code} " for code in load_wait_codes()))


def load_wait_codes() -> Tuple[str, ...]:
    """The code of every wait reason :func:`is_load_wait` accepts."""
    from hermes_cli.fleet_placement import admission
    from hermes_cli.kanban_loop_host import NO_LOOP_HOST
    return admission.START_CODE, NO_LOOP_HOST


def exempt_cron_jobs() -> Tuple[str, ...]:
    """Config ``studio_agent_pause.exempt_cron_jobs``: ids or exact names of recurring agent cron jobs that run anyway.

    A value that is not a list of non-empty strings exempts nothing, with one WARNING per bad value. Never raises.
    """
    global _warned_exempt
    try:
        from hermes_cli.config import load_config_readonly
        section = load_config_readonly().get("studio_agent_pause")
        value = section.get("exempt_cron_jobs") if isinstance(section, dict) else section
        if value is None:
            return ()
        if isinstance(section, dict) and isinstance(value, list) and all(
                isinstance(v, str) and v.strip() for v in value):
            return tuple(value)
        problem = f"{value!r} is not a list of job ids or names (quote an id that YAML reads as a number)"
    except Exception as exc:
        problem = f"config not read ({type(exc).__name__}: {exc})"
    with _warned_lock:
        if _warned_exempt == problem:
            return ()
        _warned_exempt = problem
    logger.warning("studio_agent_pause.exempt_cron_jobs IGNORED: %s; the pause holds every recurring agent cron job",
                   problem)
    return ()


def is_wait(reason) -> bool:
    """Is ``reason`` a string :func:`wait_reason` made?"""
    return str(reason or "").startswith(CODE)


# ── starts that wait ────────────────────────────────────────────────────────

def _waiting_file(name: str) -> Path:
    return _state_dir() / WAITING_DIR_NAME / (re.sub(r"[^A-Za-z0-9_.-]", "_", name)[:120] + ".json")


def sync_waiting(kind: str, ids: Iterable[str], *, key: str = "") -> None:
    """Replace this process's list of ``kind`` starts that wait; empty = none. Best effort, never raises."""
    ids = [str(i) for i in ids]
    try:
        path = _waiting_file(f"{kind}-{key}-{os.getpid()}")
        if not ids:
            path.unlink(missing_ok=True)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(f".{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps({"kind": kind, "ids": ids, "pid": os.getpid(), "at": time.time()}), encoding="utf-8")
        os.replace(tmp, path)
    except Exception as exc:
        logger.debug("studio agent pause: waiting list not written: %s", exc)


def waiting_counts() -> dict:
    """{kind: starts that wait} over every live process on this host."""
    import psutil
    out: dict = {}
    for path in (_state_dir() / WAITING_DIR_NAME).glob("*.json"):
        try:
            doc = json.loads(path.read_text(encoding="utf-8-sig"))
            if psutil.pid_exists(int(doc["pid"])):
                out[str(doc["kind"])] = out.get(str(doc["kind"]), 0) + len(doc["ids"])
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return out


@contextmanager
def waiting(kind: str, ident: str) -> Iterator[None]:
    """List one waiting start for as long as the block runs."""
    sync_waiting(kind, [ident], key=ident)
    try:
        yield
    finally:
        sync_waiting(kind, [], key=ident)
