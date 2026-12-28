"""Apply ``agent.process_env_files`` to an agent PROCESS's own environment.

``terminal.shell_init_files`` only reaches the terminal tool's shells. Everything
else an agent process spawns -- a gateway's in-process ``gh``/``git`` calls, the
kanban dispatcher's workers, execute_code sandboxes -- inherits the process env
as it was at exec time. ``agent.process_env_files`` lists POSIX-sh files that are
sourced ONCE at process start (``hermes`` main) and whose resulting exports are
merged into ``os.environ``, so every child inherits them.

Contract:
  * Files are sourced by ``/bin/sh`` in order, with the process's current env
    (profile home and agent marker already set). Missing files are skipped.
  * Only the DIFF is applied: keys the files add, change or unset. Shell
    bookkeeping (PWD, SHLVL, ``_`` ...) is ignored. So are the launch-only names
    (``hermes_constants.LAUNCH_ONLY_ENV_KEYS``: which card, which home), as in a
    ``.env``: each is logged once and never enters the overlay.
  * Fail-open: a timeout, non-zero exit or unreadable output leaves the env
    untouched and logs a warning. Process start never fails because of it.
  * The applied diff is remembered so a spawn site that must NOT carry it
    (cron script children are plain scripts, not agent processes) can undo it
    with :func:`strip_overlay`. The pre-apply values ride to child agent
    processes in ``HERMES_PROCESS_ENV_OVERLAY`` so a child can undo them too.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from typing import Dict, List, MutableMapping, Optional, Tuple

from hermes_cli.env_loader import _warn_launch_only_key
from hermes_constants import is_launch_only_env_key

logger = logging.getLogger(__name__)

# Keys the sourcing shell / dump interpreter set on their own; never a file's intent.
_SHELL_NOISE = frozenset({"PWD", "OLDPWD", "SHLVL", "_", "__CF_USER_TEXT_ENCODING"})
_TIMEOUT_SECONDS = 20.0

# key -> (value before apply or None if unset, value after apply or None if unset)
_OVERLAY: Dict[str, Tuple[Optional[str], Optional[str]]] = {}

# Carries the overlay's pre-apply values ({key: old}) to child agent processes.
# A child inherits the ALREADY-overlaid env, so its own diff is empty for every
# key the parent set and strip_overlay could never undo them (FleetReview #1254
# :121). Only pre-overlay values ride here; the overlaid ones are in the env.
_INHERITED_ENV = "HERMES_PROCESS_ENV_OVERLAY"


def _inherited_overlay(env: MutableMapping[str, str]) -> Dict[str, Tuple[Optional[str], Optional[str]]]:
    try:
        raw = json.loads(env.get(_INHERITED_ENV) or "{}")
    except (TypeError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {str(k): (None if v is None else str(v), env.get(str(k)))
            for k, v in raw.items()
            if (v is None or isinstance(v, str)) and not is_launch_only_env_key(str(k))}


def configured_files(cfg: Optional[dict]) -> List[str]:
    """Expanded, existing paths from ``agent.process_env_files`` (order kept)."""
    agent_cfg = (cfg or {}).get("agent") or {}
    raw = agent_cfg.get("process_env_files") if isinstance(agent_cfg, dict) else None
    if not isinstance(raw, list):
        return []
    out: List[str] = []
    for item in raw:
        if not item:
            continue
        try:
            path = os.path.expandvars(os.path.expanduser(str(item)))
        except Exception:
            continue
        if os.path.isfile(path):
            # POSIX `.` searches PATH for a name without a slash, so a relative
            # path accepted here would not be the file sourced (FleetReview #1254 :52).
            out.append(os.path.abspath(path))
    return out


def compute_overlay(
    files: List[str], env: Optional[MutableMapping[str, str]] = None
) -> Dict[str, Tuple[Optional[str], Optional[str]]]:
    """Source ``files`` in a child ``sh`` and return the env diff they produce."""
    base = dict(os.environ if env is None else env)
    if not files:
        return {}
    dump = "import json,os,sys;sys.stdout.write(json.dumps(dict(os.environ)))"
    # Each file's own status counts: a file that exports and then fails must not
    # have its partial exports applied (contract: non-zero exit = env untouched;
    # FleetReview #1254 :68).
    script = ('for __pef in "$@"; do . "$__pef" >/dev/null 2>&1 || exit 97; done; '
              'unset __pef; exec "$PEF_PY" -c "$PEF_DUMP"')
    child_env = dict(base)
    child_env["PEF_PY"] = sys.executable
    child_env["PEF_DUMP"] = dump
    try:
        proc = subprocess.run(
            ["/bin/sh", "-c", script, "process-env-files", *files],
            env=child_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_TIMEOUT_SECONDS,
            stdin=subprocess.DEVNULL,
        )
    except Exception as exc:
        logger.warning("agent.process_env_files: sourcing failed (%s); env unchanged", exc)
        return {}
    if proc.returncode != 0:
        logger.warning(
            "agent.process_env_files: sourcing exited %s; env unchanged", proc.returncode
        )
        return {}
    try:
        after = json.loads(proc.stdout)
        if not isinstance(after, dict):
            raise ValueError("not a mapping")
    except Exception as exc:
        logger.warning("agent.process_env_files: unreadable env dump (%s); env unchanged", exc)
        return {}
    after.pop("PEF_PY", None)
    after.pop("PEF_DUMP", None)
    diff: Dict[str, Tuple[Optional[str], Optional[str]]] = {}
    for key in set(base) | set(after):
        if key in _SHELL_NOISE:
            continue
        old, new = base.get(key), after.get(key)
        if old != new:
            diff[key] = (old, None if new is None else str(new))
    return diff


def apply_process_env_files(
    cfg: Optional[dict], env: Optional[MutableMapping[str, str]] = None
) -> Dict[str, Tuple[Optional[str], Optional[str]]]:
    """Source the configured files and merge their exports into ``env``
    (default ``os.environ``). Returns the applied diff; ``{}`` when nothing is
    configured or sourcing failed."""
    target = os.environ if env is None else env
    inherited = _inherited_overlay(target)
    diff = compute_overlay(configured_files(cfg), target)
    for key in sorted(filter(is_launch_only_env_key, diff)):
        _warn_launch_only_key("agent.process_env_files", key)
        del diff[key]
    for key, (_old, new) in diff.items():
        if new is None:
            target.pop(key, None)
        else:
            target[key] = new
    if env is None and (diff or inherited):
        # An inherited key keeps the ORIGINAL pre-overlay value, even if this
        # process's files changed it again.
        merged = {**diff, **{k: (old, diff[k][1] if k in diff else cur)
                             for k, (old, cur) in inherited.items()}}
        _OVERLAY.clear()
        _OVERLAY.update(merged)
        target[_INHERITED_ENV] = json.dumps({k: old for k, (old, _new) in merged.items()})
        if diff:
            logger.info("agent.process_env_files applied: %s", ",".join(sorted(diff)))
    return diff


def strip_overlay(env: MutableMapping[str, str]) -> MutableMapping[str, str]:
    """Undo this process's applied overlay in a child env (in place).

    A key is restored only while it still holds the value the overlay set, so a
    later deliberate change to that key is never reverted."""
    env.pop(_INHERITED_ENV, None)
    for key, (old, new) in _OVERLAY.items():
        if key == "PATH" and new is not None and env.get("PATH"):
            # PATH is routinely re-edited after start (venv/tool dirs), so match
            # components rather than the whole value: drop only what we added.
            before = set((old or "").split(os.pathsep))
            after = set(new.split(os.pathsep))
            added = {p for p in new.split(os.pathsep) if p and p not in before}
            kept = [p for p in env["PATH"].split(os.pathsep) if p not in added]
            # ...and put back what the overlay REMOVED (a file that replaced
            # PATH rather than prepending to it), in original order (C7 k114),
            # at its original position relative to the retained components:
            # appending would change which executable wins a lookup.
            orig = [p for p in (old or "").split(os.pathsep) if p]
            for i, p in enumerate(orig):
                if p in after or p in kept:
                    continue
                prev = next((q for q in reversed(orig[:i]) if q in kept), None)
                if prev is not None:
                    kept.insert(kept.index(prev) + 1, p)
                    continue
                nxt = next((q for q in orig[i + 1:] if q in kept), None)
                kept.insert(kept.index(nxt) if nxt is not None else len(kept), p)
            env["PATH"] = os.pathsep.join(kept)
            continue
        if env.get(key) != new:
            continue
        if old is None:
            env.pop(key, None)
        else:
            env[key] = old
    return env
