"""On a pool host, what a worker's loop starts dies of memory before the loop does (t_541afab7).

The loop of a kanban worker (``hermes_cli.kanban_loop_remote``) and its commands share one connection. When the host ran
out of memory the killer took the loop: the kernel because the loop was the largest single process beside many smaller
ones at the same ``oom_score_adj``, systemd-oomd because it kills a whole cgroup and both sat in one. That loses the run;
a killed command is an exit code the model can act on.

Kernel: :func:`protect_loop` lowers this process by :data:`STEP` and :func:`command_prefix` puts each command back at
the value the login gave, so fleet work as a whole ranks where it did. A host that refuses the lower value (a floor set
from outside) keeps the loop and raises the commands instead. ``STEP`` is 10 % of the host's memory in the kernel's score,
far more than a loop holds.

systemd-oomd: it ignores that value. Where the login shell split the connection's scope into ``loop`` (this process,
marked ``avoid``) and ``cmds`` (hermes-home ``scripts/fleet-worker-shell.sh``), the prefix also moves the command to ``cmds``.

No limit is set anywhere. Nothing here runs in a process that is not such a loop, or off Linux.
"""
from __future__ import annotations

import os
import shlex
from pathlib import Path
from typing import Optional

STEP = 100
_PROC = Path("/proc/self")
_CGROUPS = Path("/sys/fs/cgroup")
_prefix: list[str] = []


def _commands_cgroup() -> Optional[Path]:
    """``<scope>/cmds/cgroup.procs`` when this process sits in ``<scope>/loop`` and may move its children there."""
    own = (_PROC / "cgroup").read_text(encoding="utf-8-sig").strip().removeprefix("0::")
    if not own.endswith(".scope/loop"):
        return None
    procs = _CGROUPS / own.lstrip("/") / ".." / "cmds" / "cgroup.procs"
    return Path(os.path.normpath(procs)) if os.access(procs, os.W_OK) else None


def protect_loop() -> None:
    """Rank this process behind the commands it will start. Called once, before the first of them."""
    global _prefix
    adj = _PROC / "oom_score_adj"
    try:
        given = int(adj.read_text(encoding="utf-8-sig"))
        cmds = _commands_cgroup()
    except (OSError, ValueError):
        return      # not Linux, or no readable /proc: every process keeps what it has
    try:
        adj.write_text(str(given - STEP), encoding="utf-8")
    except OSError:
        given = min(given + STEP, 1000)
    # Builtins only, then exec in place: pid, process group and descriptors stay the command's. A failed write leaves
    # the command where it was; it never stops it. bash -p, not sh: dash drops what is no shell name from the
    # environment (exported functions, `a.b`), and -p keeps an exported `exec` or `echo` from replacing the builtin.
    steps = [f"echo {given} >/proc/self/oom_score_adj"]
    if cmds is not None:
        steps.append(f"echo 0 >{shlex.quote(str(cmds))}")
    _prefix = ["/bin/bash", "-p", "-c", f'{{ {"; ".join(steps)}; }} 2>/dev/null; exec "$@"', "sh"]


def command_prefix() -> list[str]:
    """argv prefix of every command this loop starts; ``[]`` in any other process."""
    return list(_prefix)
