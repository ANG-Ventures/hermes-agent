"""Where a config ``${VAR}`` / ``${env:VAR}`` reference takes its value.

Profile secret scopes and multiplexing live in ``agent.secret_scope``, which the installer's tail
does not ship. A process that never loaded it has no scope bound and is not multiplexed, so its
refs read ``os.environ`` without importing it.
"""

from __future__ import annotations

import functools
import logging
import os
import sys
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from typing import Any, Callable, Iterator, Mapping, Optional, TypeVar, cast
from hermes_cli.profile_env import is_global_env
from hermes_constants import display_hermes_home

_F = TypeVar("_F", bound=Callable[..., Any])
_STAGED_ENVIRON: ContextVar[Optional[Mapping[str, str]]] = ContextVar("hermes_staged_environ", default=None)


def process_env_key(name: str) -> str:
    """Use the live environment's key codec for detached snapshots (uppercase on Windows)."""
    env = os.environ
    encode, decode = getattr(env, "encodekey", None), getattr(env, "decodekey", None)
    return decode(encode(name)) if encode is not None and decode is not None else name


@contextmanager
def refs_read_from(env: Mapping[str, str]) -> Iterator[None]:
    """Resolve refs on this context that would read ``os.environ`` (unscoped ones, and process globals in a
    scope) against *env* instead: ``reload_env`` settles config.yaml's terminal settings on the env it is
    about to publish, so a ref to a ``.env`` value it just changed must read the new value, not the one still
    live; and a pool host's own globals are not this process's (``kanban_loop_stub.lane_login``)."""
    token = _STAGED_ENVIRON.set(env)
    try:
        yield
    finally:
        _STAGED_ENVIRON.reset(token)


def _env_ref_lookup(name: str) -> Optional[str]:
    """Resolve the env var behind a ``${VAR}`` / ``${env:VAR}`` ref — plain ``os.environ`` outside
    a profile secret scope (legacy behavior for the default profile).
    Inside a scope (a multiplexed gateway turn, a secondary profile's config load, a cron job) the read goes
    through ``agent.secret_scope.get_secret``: under multiplexing a miss is a miss, never another profile's
    ``os.environ`` value (#84079). Unscoped under multiplexing, a served profile's ref (home override naming
    another home: cron recovery, log routing, sqlite settings) takes that profile's own value, and a name it
    does not hold stays unexpanded like ``get_secret`` fails closed, never the launch value (#133044, #141266).
    Globals still read ``os.environ``, or what ``refs_read_from`` put in its place."""
    ss = sys.modules.get("agent.secret_scope")
    staged = _STAGED_ENVIRON.get()
    if ss is None or ss.current_secret_scope() is None:
        if ss is not None and ss.is_multiplex_active() and not is_global_env(name) and (
                ss.override_names_routed_home()):
            return ss.override_home_secret(name)
        return os.environ.get(name) if staged is None else staged.get(process_env_key(name))
    if staged is not None and is_global_env(name):
        return staged.get(process_env_key(name))
    return ss.resolve_secret(name)  # untraced: which check loads the config is chance (``trace_secret_reads``)


_REPORTED_UNSET: set[tuple[str, str]] = set()


def report_unset_ref(logger: logging.Logger, raw: str, name: str) -> None:
    """Warn that *name* has no value for the profile reading the config, once per process for each profile and name:
    a worker re-reads the root config all through its run and logged the same line up to 160 times in one session."""
    home = display_hermes_home()
    if (home, name) in _REPORTED_UNSET:
        return
    _REPORTED_UNSET.add((home, name))
    logger.warning("Config ref %r: %s is not set for the profile reading it (check %s/.env); keeping the literal "
                   "placeholder. Reported once per process.", raw, name, home)


def env_snapshot_current(snapshot: Mapping[str, Any]) -> bool:
    """Whether every ``${VAR}`` recorded in *snapshot* still resolves to the same value."""
    return all(_env_ref_lookup(k) == v for k, v in snapshot.items())


def one_override_scope_per_read(read: _F) -> _F:
    """Run a whole config read (expansion, env snapshot, cache-hit check) under one
    ``override_scope_read``: a served profile's secret scope is built once per read, not per ref."""

    @functools.wraps(read)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        ss = sys.modules.get("agent.secret_scope")
        with ss.override_scope_read() if ss is not None else nullcontext():
            return read(*args, **kwargs)

    return cast(_F, wrapper)
