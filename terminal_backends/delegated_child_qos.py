"""Darwin background QoS for every shell a delegate_task child spawns (t_ba9c58b0).

A delegated child's terminal commands start under ``/usr/sbin/taskpolicy -b``: darwin
background policy (priority 4, efficiency cores only, throttled I/O). The policy is
inherited by every descendant, so ``nohup``, ``sandbox-exec``, ``env -i``, an absolute
interpreter path or a script that runs the load itself all stay under it. Only the
process itself lifts it, with ``setpriority(PRIO_DARWIN_PROCESS=4, 0, 0)``:
``taskpolicy -B -p <pid>`` answers rc 0 and leaves an inherited ``-b`` in place (measured
on macOS 27.3; hermes-home ``scripts/lib/prepush-lift.sh`` is the working example).
On a Mac Studio (24 P + 8 E cores)
that caps a child's whole tree at the 8 E-cores, under load-fence's kill line
(more than ncpu/2 descendants each over 60% CPU).

Applied once per command at the two local spawn points: ``LocalEnvironment._run_bash``
(foreground commands and the snapshot bootstrap) and ``ProcessRegistry._scope_argv``
(``terminal(background=True)``, pipe and PTY). taskpolicy execs in place, so the pid,
process group and tree-kill paths are unchanged.

Scope: only a delegated child (``is_delegated_child_process_context``). The operator's own
session and a dispatched Kanban worker's own commands are untouched. No-op off macOS and
when ``/usr/sbin/taskpolicy`` is missing.

Off switch: ``<default HERMES root>/state/spawn-guard/delegated-background.disabled``,
read on every command (create it to stop, remove it to re-arm).

Card-event helpers (t_a915cd39): with ``delegation.boomerang.wake_child.normal_priority: true``, read on every
command, the child the gateway starts for one kanban card event runs its commands at normal priority. Not the
subagents that helper starts itself. A config that cannot be read now, or any other value, keeps the background tier.
"""
from __future__ import annotations

import os
import sys
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Iterator, Optional, Sequence

from utils import is_truthy_value
from hermes_cli.config import load_config_readonly
from hermes_cli.config_read_errors import FailedConfigRead

TASKPOLICY = "/usr/sbin/taskpolicy"
OFF_SWITCH_NAME = "delegated-background.disabled"
_IS_DARWIN = sys.platform == "darwin"

#: Set by the gateway's wake path (``kanban_wake_queue.unless_stopped``) around the child it starts for a card event.
CARD_EVENT_HELPER: ContextVar[bool] = ContextVar("card_event_helper", default=False)
_spawn_tiers: ContextVar[Optional[list[str]]] = ContextVar("helper_spawn_tiers", default=None)


@contextmanager
def recording_spawn_tiers(tiers: list[str]) -> Iterator[None]:
    """Append to ``tiers`` the tier of each local shell a card-event helper starts in the block."""
    token = _spawn_tiers.set(tiers)
    try:
        yield
    finally:
        _spawn_tiers.reset(token)


def off_switch_path() -> Path:
    """The kill-switch file, next to spawn_guard's ``delegated-tests.disabled``."""
    from hermes_constants import get_default_hermes_root

    return get_default_hermes_root() / "state" / "spawn-guard" / OFF_SWITCH_NAME


def _in_card_event_helper() -> bool:
    """In the helper itself: a subagent it starts inherits the mark, but is a delegated child inside another."""
    if not CARD_EVENT_HELPER.get():
        return False
    from agent import execution

    return sum(e.kind == "delegate_child" for e in execution.lineage()) == 1


def _helper_at_normal_priority() -> bool:
    if not _in_card_event_helper():
        return False
    from gateway.kanban_wake_child_route import wake_child_cfg

    config = load_config_readonly()
    if isinstance(config, FailedConfigRead):  # the last good copy, not the file as it is now
        return False
    # Through str(): a mapping, a list or a number other than 1 is no recognised "on".
    return is_truthy_value(str(wake_child_cfg(config.get("delegation") or {}).get("normal_priority")))


def tier_note(tool_name: str, tiers: Sequence[str]) -> str:
    """What the log line of a card-event helper's finished terminal call adds: the tier its command started in,
    the last of ``tiers`` (a shell snapshot or sudo probe starts before it). Empty when no local shell started."""
    return f" tier={tiers[-1]}" if tool_name == "terminal" and tiers else ""


def spawn_prefix() -> list[str]:
    """:func:`background_prefix` for a shell that starts now, recorded for that command's log line."""
    prefix, tiers = background_prefix(), _spawn_tiers.get()
    if tiers is not None and _IS_DARWIN and _in_card_event_helper():
        tiers.append("background" if prefix else "normal")
    return prefix


def background_prefix() -> list[str]:
    """argv prefix that starts a delegated child's shell under darwin background QoS, or ``[]``."""
    if not _IS_DARWIN:
        return []
    try:
        from agent.delegation_context import is_delegated_child_process_context

        if not is_delegated_child_process_context():
            return []
    except Exception:
        return []
    try:
        if off_switch_path().exists():
            return []
    except Exception:
        pass  # an unresolvable root cannot hold the switch; keep the limit on
    try:
        if _helper_at_normal_priority():
            return []
    except Exception:
        pass  # an unreadable setting is an unset one; keep the limit on
    if not os.access(TASKPOLICY, os.X_OK):
        return []
    return [TASKPOLICY, "-b"]
