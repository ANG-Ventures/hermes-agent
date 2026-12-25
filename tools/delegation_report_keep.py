"""Keep a finished pool child's report on its delegation's card (t_f993fc63).

The child's workspace is deleted some days after it ends (``delegate_pool_placement.hand_back``), on a host the next
reader may not be on. ``REPORT.md`` and the workspace files the child's final message names are copied to this host
first, through :data:`file_keeper`; the kanban delegation-unit runner sets it to attach them to the unit's own card.
Without a keeper (a child that has no card) nothing is copied.
"""
from __future__ import annotations

import base64
import logging
import os
import re
import shlex
import socket
from typing import Callable, List, Optional

logger = logging.getLogger(__name__)

REPORT_NAME = "REPORT.md"
#: Per child, all files together. limit-reason: reports and repro scripts are KBs; keeps a named film off the board
MAX_BYTES = 5_000_000
MAX_FILES = 20
_FETCH_TIMEOUT_S = 30  # limit-reason: ssh connect 4 s + 5 MB as base64, with room for a loaded host

#: ``(file name, bytes) -> absolute path of the kept copy``.
file_keeper: Optional[Callable[[str, bytes], str]] = None

#: Runs on the pool host: argv = workspace, byte cap, file cap, then candidate names, most wanted first. Only regular
#: files that resolve inside the workspace are read: the final message is the child's text, not a permission. Readers
#: also work one or two folders down (``w/REPORT.md``) and name files from there; a git checkout's own report is not it.
_FETCH_SCRIPT = '''
import base64, json, os, sys
ws, room, most = os.path.realpath(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3])
files, skipped, seen = [], [], set()
base, level = ws, [ws]
for _depth in range(3):
    found = [d for d in level if os.path.isfile(os.path.join(d, "%s"))]
    if found:
        base = found[0]
        break
    level = [e.path for d in level if os.access(d, os.R_OK | os.X_OK) and not os.path.exists(os.path.join(d, ".git"))
             for e in sorted(os.scandir(d), key=lambda e: e.name) if e.is_dir(follow_symlinks=False)]
for name in sys.argv[4:]:
    paths = [os.path.realpath(os.path.join(d, name)) for d in (base, ws)]
    path = next((p for p in paths if p.startswith(ws + os.sep) and os.path.isfile(p)), None)
    if path is None or path in seen:
        continue
    seen.add(path)
    rel = os.path.relpath(path, ws)
    try:
        if len(files) >= most or os.path.getsize(path) > room:
            skipped.append(rel)
            continue
        with open(path, "rb") as fh:
            data = fh.read(room + 1)
    except OSError:
        skipped.append(rel)
        continue
    if len(data) > room:
        skipped.append(rel)
        continue
    room -= len(data)
    files.append([rel, base64.b64encode(data).decode()])
print(json.dumps({"files": files, "skipped": skipped}))
''' % REPORT_NAME


def _candidates(final_message: object) -> List[str]:
    """``REPORT.md``, then every word of the message that can be a file name; the host drops those that are none."""
    text = final_message if isinstance(final_message, str) else ""
    words = (w.rstrip(".!?") for w in re.findall(r"[^\s`'\"()<>\[\]{},;:*|=]+", text))
    names = [w for w in words if ("." in w or "/" in w) and len(w) < 500]
    return list(dict.fromkeys([REPORT_NAME, *names]))[:300]


def keep_report(lease, final_message: object) -> Optional[str]:
    """Copy the report off the pool host; the line the parent reads, or None when there was nothing to copy or no
    keeper. Bounded, never raises."""
    keeper = file_keeper
    if keeper is None:
        return None
    from tools.delegate_pool_placement import run_on_host  # health: allow PLC0415 -- that module imports this one
    kept: List[str] = []
    try:
        got = run_on_host(lease, _FETCH_SCRIPT, lease.workspace, str(MAX_BYTES), str(MAX_FILES),
                          *_candidates(final_message), timeout=_FETCH_TIMEOUT_S)
        for rel, data in got["files"]:
            kept.append(keeper(rel, base64.b64decode(data)))
        skipped = [str(rel) for rel in got["skipped"]]
    except Exception as exc:  # a lost copy must not lose the child's result; the line says so
        logger.warning("delegation report of %s on %s not kept", lease.workspace, lease.host, exc_info=True)
        lost = f"REPORT NOT COPIED from {lease.host} ({type(exc).__name__}); it is only in the folder below."
        return f"{_kept_line(kept)} {lost}" if kept else lost
    if not kept and not skipped:
        return None
    parts = [_kept_line(kept)] if kept else []
    if skipped:
        parts.append(f"Not copied (over {MAX_BYTES // 1_000_000} MB or {MAX_FILES} files): {', '.join(skipped)}.")
    return " ".join(parts)


def _kept_line(kept: List[str]) -> str:
    host = socket.gethostname()
    host = "studio" if host.lower().startswith("mac-studio") else host
    folder, names = os.path.dirname(kept[0]), ", ".join(os.path.basename(p) for p in kept)
    return (f"REPORT KEPT on {host}, it outlives the child's folder: {names} in {folder}/ "
            f"(from another host: ssh -n {host} {shlex.quote('cat ' + shlex.quote(kept[0]))}).")
