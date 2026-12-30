"""Profile-scoped credential resolution for multi-profile gateway multiplexing.

The multiplexing gateway serves many profiles from one process; each profile's
``.env`` keys **cannot** be unioned into ``os.environ`` (profile A's keys would
leak into profile B's turns and subprocesses). This module is a fail-closed,
context-local secret scope: ``set_secret_scope(mapping)`` installs the active
profile's secrets for the current task (a contextvar, so it propagates into the
agent's worker thread via ``copy_context()``); ``get_secret(name)`` reads from
it and, when multiplexing is active with no scope set, RAISES rather than
falling back to ``os.environ``. Design: ``apps/docs/content/en/developer-guide/multiplexing-gateway.md``.
"""
from __future__ import annotations

import os
from contextlib import contextmanager
from contextvars import ContextVar, Token
from pathlib import Path
from typing import Callable, Container, Dict, Iterator, Mapping, Optional, Tuple

from hermes_cli import profile_env
# Kept importable from here: old updaters load load_env_file and _is_global_env after the checkout swap
# (tests/compat/old_updater_surface.json), and catalog plugins import all three
# (scripts/ci/catalog_core_imports/).
from hermes_cli.profile_env import invalidate_env_file_cache, load_env_file
from hermes_cli.profile_env import is_global_env as _is_global_env


# Process-global (describes the deployment mode, not a per-task value): set once
# at gateway startup when gateway.multiplex_profiles is true.
_MULTIPLEX_ACTIVE: bool = False
# Launch home pinned by set_multiplex_active(True) itself (None: no auto-pin outstanding).
_AUTO_PINNED_HOME = None

# Context-local counterpart: a task serving a profile OTHER than the process's own, inside a
# process that is not a multiplexer as a whole — the desktop backend's cron ticker firing a
# sibling profile's job. Every isolation keyed on ``is_multiplex_active()`` (the routed-dotenv
# guard, ``get_secret``'s fail-closed miss, subprocess scrubbing, passthrough) applies inside
# it while the process's own turns keep single-profile semantics. A contextvar, so it reaches
# the pool worker together with the home override via ``copy_context()``.
_MULTIPLEX_CONTEXT: ContextVar[bool] = ContextVar("_MULTIPLEX_CONTEXT", default=False)


def set_multiplex_active(active: bool) -> None:
    """Mark whether the process is a profile multiplexer (get_secret fails closed).

    Activation also pins the launch home for routed-profile decisions
    (``hermes_constants.pin_process_hermes_home``) unless an embedding host already pinned one:
    from here on "is this task routed" compares the override against the home the process was
    launched with, not against whatever a host later mirrors into ``os.environ["HERMES_HOME"]``.
    Deactivation releases only the pin activation itself created — a transient toggle
    (``gateway_migrate._multiplex_read_mode``, a cron worker restoring the caller's mode) must not
    drop the host's explicit pin (#119242)."""
    global _MULTIPLEX_ACTIVE, _AUTO_PINNED_HOME
    from hermes_constants import (
        get_routing_process_hermes_home,
        pin_process_hermes_home,
        process_hermes_home_is_pinned,
    )
    _MULTIPLEX_ACTIVE = bool(active)
    if _MULTIPLEX_ACTIVE:
        if not process_hermes_home_is_pinned():
            _AUTO_PINNED_HOME = get_routing_process_hermes_home()
            pin_process_hermes_home(_AUTO_PINNED_HOME)
    elif _AUTO_PINNED_HOME is not None:
        if get_routing_process_hermes_home() == _AUTO_PINNED_HOME:
            pin_process_hermes_home(None)
        _AUTO_PINNED_HOME = None


def set_multiplex_context(active: bool) -> Token:
    """Run the current task under multiplex semantics regardless of the process flag.
    Returns a reset token; pair with :func:`reset_multiplex_context` in a ``finally``."""
    return _MULTIPLEX_CONTEXT.set(bool(active))


def reset_multiplex_context(token: Token) -> None:
    _MULTIPLEX_CONTEXT.reset(token)


def is_multiplex_active() -> bool:
    """True in a multiplexing process, or for a task running under multiplex semantics."""
    return _MULTIPLEX_ACTIVE or _MULTIPLEX_CONTEXT.get()


def serves_routed_profile() -> bool:
    """True when the current task runs for a profile other than the process's own: always under
    multiplexing, else when a HERMES_HOME override names another home (dashboard/desktop backend,
    per-profile cron ticker) or a secret scope stamped with a foreign home is bound. The MCP
    registry scope and the check_fn cache key both follow this predicate so a served profile's
    view never aliases the launch profile's (#111151). A host that mirrors the turn's profile into
    ``HERMES_HOME`` pins its own home with ``hermes_constants.pin_process_hermes_home`` so the
    mirror cannot flip this predicate."""
    if is_multiplex_active():
        return True
    from hermes_constants import get_routing_process_hermes_home, hermes_home_key
    bound = _bound_secrets()
    if bound is not None and bound.profile_home and (
            hermes_home_key(bound.profile_home) != hermes_home_key(get_routing_process_hermes_home())):
        return True
    return override_names_routed_home()


def override_names_routed_home() -> bool:
    """True when a HERMES_HOME override names a home other than the process's launch home."""
    from hermes_constants import get_hermes_home_override, get_routing_process_hermes_home, hermes_home_key
    override = get_hermes_home_override()
    return override is not None and hermes_home_key(override) != hermes_home_key(get_routing_process_hermes_home())


def override_home_secret(name: str) -> Optional[str]:
    """*name* as the HERMES_HOME override's own scope would hold it (its ``.env``, secret sources,
    managed ``.env`` last), for a read that runs under that override with no scope bound; None when
    that profile does not hold it, never the launch profile's ``os.environ`` value."""
    from hermes_constants import get_hermes_home_override
    override = get_hermes_home_override()
    if not override:
        return None
    return unbound_home_scope(Path(override)).get(name)


def unbound_home_scope(home: Path) -> dict[str, str]:
    """*home*'s secret mapping for a read with no scope bound: built now, or once within an
    ``override_scope_read`` block."""
    from hermes_constants import hermes_home_key
    memo = _OVERRIDE_SCOPE_MEMO.get()
    if memo is None:
        return build_profile_secret_scope(home)
    key = hermes_home_key(home)
    if key not in memo:
        memo[key] = build_profile_secret_scope(home)
    return memo[key]


# One config read (expansion, its env snapshot, a cache-hit check) resolves many refs; building the
# override home's scope per ref re-read its .env and secret sources once per reference.
_OVERRIDE_SCOPE_MEMO: ContextVar[Optional[dict[str, dict[str, str]]]] = ContextVar(
    "_OVERRIDE_SCOPE_MEMO", default=None)


@contextmanager
def override_scope_read(*, fresh: bool = False):
    """Within this block (also usable as a decorator) ``unbound_home_scope`` builds each
    home's scope at most once; nested blocks share the outermost memo. *fresh* starts an empty
    one instead, for a block that must not see what was read before it."""
    token = _OVERRIDE_SCOPE_MEMO.set({}) if fresh or _OVERRIDE_SCOPE_MEMO.get() is None else None
    try:
        yield
    finally:
        if token is not None:
            _OVERRIDE_SCOPE_MEMO.reset(token)


def _bound_secrets():
    """The installed secret scope: the ``secrets`` field of the runtime scope state."""
    from hermes_scope import current_state
    return current_state().secrets


# A launch-profile body that entered before this process started multiplexing (no scope bound,
# single-profile semantics): the launch profile's own mapping to read once fail-closed is armed
# mid-body. Set only by ``tui_gateway.launch_profile_policy.launch_body``; never ``os.environ``.
_LAUNCH_BODY_SCOPE: ContextVar[Optional[Callable[[], Mapping[str, str]]]] = ContextVar(
    "_LAUNCH_BODY_SCOPE", default=None)


def set_launch_body_scope(resolver: Callable[[], Mapping[str, str]]) -> Token:
    return _LAUNCH_BODY_SCOPE.set(resolver)


def reset_launch_body_scope(token: Token) -> None:
    _LAUNCH_BODY_SCOPE.reset(token)


class UnscopedSecretError(RuntimeError):
    """A secret was read in multiplex mode with no scope installed.

    The fix is to wrap the call path in ``set_secret_scope(...)`` (the per-turn
    / per-adapter profile scope), not to widen the global allowlist.

    ``str(exc)`` is the ONE sentence an end user can act on; the developer diagnosis
    (which secret, which doc) rides ``__notes__`` so tracebacks and logs keep it.
    """

    def __init__(self, secret_name: str = "", developer_detail: str = ""):
        # Older callers passed the whole developer sentence positionally
        # (``UnscopedSecretError("get_secret('X') called with no scope ...")``); a secret
        # name never contains whitespace, so treat such a string as the detail.
        if secret_name and not developer_detail and any(ch.isspace() for ch in secret_name):
            secret_name, developer_detail = "", secret_name
        what = f"this profile's {secret_name}" if secret_name else "this profile's API key"
        super().__init__(
            f"Hermes could not read {what} (an internal profile-scoping bug on the multiplexed "
            "gateway, not your configuration). Run `hermes gateway restart`; if it keeps happening, "
            "report it with `hermes debug share`."
        )
        self.secret_name = secret_name
        self.developer_detail = developer_detail
        if developer_detail:
            self.add_note(developer_detail)


def set_secret_scope(secrets: Optional[Mapping[str, str]], *, profile_home: Optional[str] = None):
    """Install the active profile's secret mapping; ``None`` clears. Returns a token for
    :func:`reset_secret_scope`.

    ``profile_home`` stamps the home the mapping was built for so
    ``serves_routed_profile`` detects a foreign-home scope even when the binder
    deliberately skips the HERMES_HOME override.

    Legacy setter: new code binds a scope (``agent.runtime_scope.bind_profile_scope``). With a
    scope bound, a mapping for another profile (``profile_home``; unstamped means the process
    home) moves the whole scope to that profile with *secrets* as its secret scope (local) or
    raises ``ScopeSwitchRefused`` (hosted); clearing raises ``ScopeSwitchRefused`` too, since the
    scope's home and terminal policy would stay behind."""
    from hermes_scope import BoundSecrets, ScopeSwitchRefused, current_scope, push_state
    scope = current_scope()
    if scope is not None:
        if secrets is None:
            raise ScopeSwitchRefused(
                "set_secret_scope(None) inside a bound scope would leave its home and terminal "
                "policy without their secrets; bind a scope at the activity's entry point")
        from agent.runtime_scope import legacy_switch
        from hermes_constants import get_routing_process_hermes_home
        # Unstamped marks the launch profile, by the same identity serves_routed_profile uses.
        switched = legacy_switch(profile_home or get_routing_process_hermes_home(), secrets=secrets)
        if switched is not None:
            return switched
    bound = None if secrets is None else BoundSecrets(secrets, str(profile_home) if profile_home else None)
    return push_state(secrets=bound)


def reset_secret_scope(token) -> None:
    token.reset()


def current_secret_scope() -> Optional[Mapping[str, str]]:
    """The active secret mapping, or None when no scope is installed."""
    bound = _bound_secrets()
    return bound.mapping if bound is not None else None


def current_secret_scope_home() -> Optional[str]:
    """The home the active scope was stamped with, or None when unstamped/unbound."""
    bound = _bound_secrets()
    return bound.profile_home if bound is not None else None


def _environ_or(name: str, default: Optional[str]) -> Optional[str]:
    val = os.environ.get(name)
    return val if val is not None else default


# Which secrets the work in this context asked for: name -> ``_read_mark`` of what it got.
_SECRET_READS: ContextVar[Optional[dict[str, object]]] = ContextVar("_SECRET_READS", default=None)


@contextmanager
def trace_secret_reads(reads: Optional[dict[str, object]] = None) -> Iterator[dict[str, object]]:
    """Yield a dict (*reads* if given) that fills with every profile secret ``get_secret`` is asked for inside the
    block, so an answer derived there can be kept for any context where ``secret_reads_hold``. Values are kept as
    hashes. Not seen: a raw read of the scope mapping or ``os.environ`` without ``note_secret_read``, and a
    ``${VAR}`` in config.yaml, which only the probe that happens to load the config would show."""
    reads = {} if reads is None else reads
    token = _SECRET_READS.set(reads)
    try:
        yield reads
    finally:
        _SECRET_READS.reset(token)
        note_secret_reads(reads)


def note_secret_reads(reads: Mapping[str, object]) -> None:
    """Add what an answer was derived from to the enclosing trace, if there is one."""
    outer = _SECRET_READS.get()
    if outer is not None:
        for name, mark in dict(reads).items():
            outer.setdefault(name, mark)


def note_secret_read(name: str) -> None:
    """Trace a read of *name* that does not go through ``get_secret``. Process-global names are the same for all."""
    reads = _SECRET_READS.get()
    if reads is not None and name not in reads and not profile_env.is_global_env(name):
        reads[name] = _read_mark(name)


def _read_mark(name: str) -> object:
    try:
        value = resolve_secret(name)
    except UnscopedSecretError:
        return "unscoped"
    return None if value is None else hash(value)


def secret_reads_hold(reads: Mapping[str, object], *, unknown: Container[str] = ()) -> bool:
    """Whether this context's secrets give the same answer to every read in *reads*. A name in *unknown* that this
    context holds no value for says nothing either way."""
    for name, mark in dict(reads).items():
        own = _read_mark(name)
        if own != mark and not (own is None and name in unknown):
            return False
    return True


def get_secret(name: str, default: Optional[str] = None) -> Optional[str]:
    """``resolve_secret``, seen by ``trace_secret_reads``."""
    note_secret_read(name)
    return resolve_secret(name, default)


def resolve_secret(name: str, default: Optional[str] = None) -> Optional[str]:
    """Resolve a credential by env-var name, honoring the active profile scope.

    Global vars always read ``os.environ``. With a scope installed, a miss returns
    ``default`` under multiplexing (never another profile's ``os.environ`` value)
    but falls through to ``os.environ`` otherwise — single-profile deployments
    inject credentials via the process env (systemd, ``op run``), so the scope
    must stay a ``.env`` overlay, not a blindfold (otherwise cron 401s). With no
    scope: multiplex INACTIVE reads ``os.environ``; ACTIVE raises (fail closed).
    """
    if profile_env.is_global_env(name):
        return _environ_or(name, default)
    bound = _bound_secrets()
    if bound is not None:
        val = bound.mapping.get(name)
        if val is not None:
            return val
        return default if serves_routed_profile() else _environ_or(name, default)
    if is_multiplex_active():
        launch_scope = _LAUNCH_BODY_SCOPE.get()
        if launch_scope is not None:
            return launch_scope().get(name, default)
        raise UnscopedSecretError(
            name,
            f"get_secret({name!r}) called with no profile secret scope active "
            f"while multiplexing is on. This credential read must run inside a "
            f"set_secret_scope(...) block (the per-turn / per-adapter profile "
            f"scope). Reading os.environ here would risk leaking another "
            f"profile's value. See apps/docs/content/en/developer-guide/multiplexing-gateway.md "
            f"(Workstream A).",
        )
    return _environ_or(name, default)


def secret_source_label(name: str) -> str:
    """``" (from Bitwarden)"``-style suffix naming the external secret source (a secret-source plugin)
    that supplied env var *name*; ``""`` for ``.env`` / shell values. Public for plugins' status lines."""
    from hermes_cli.env_loader import format_secret_source_suffix

    return format_secret_source_suffix(name)


def get_secret_str(name: str, default: str = "") -> str:
    """``get_secret`` for callers that want a ``str``: ``default`` only when the secret is genuinely
    unset. Still raises ``UnscopedSecretError`` — swallowing it hides a spawn-site bug."""
    val = get_secret(name, default)
    return default if val is None else val


def _parse_env_value(raw_value: str) -> str:
    """Parse the small .env value subset Hermes writes itself (bare, 'single', or "double" with
    ``\\"`` / ``\\\\`` escapes)."""
    value = raw_value.strip()
    if len(value) >= 2 and value[0] == value[-1] == '"':
        quoted = value[1:-1]
        parsed: list[str] = []
        i = 0
        while i < len(quoted):
            escaped = quoted[i] == "\\" and quoted[i + 1:i + 2] in ('"', "\\")
            parsed.append(quoted[i + 1] if escaped else quoted[i])
            i += 2 if escaped else 1
        return "".join(parsed)
    if len(value) >= 2 and value[0] == value[-1] == "'":
        return value[1:-1]
    return value


def build_profile_secret_scope(hermes_home: Path, *, process_home: Optional[bool] = None,
                               template_env: Optional[dict[str, str]] = None) -> dict[str, str]:
    """A profile's secret mapping: its ``.env``, external secret sources and the managed ``.env``, in
    ``hermes_cli.secret_snapshot.PROFILE_SECRET_PRECEDENCE``. Process-global names enter only through the
    profile's own ``.env`` (sources and the managed layer add none; ``get_secret`` reads them from
    ``os.environ``). Every multiplex-authoritative scope (routed turn, routed cron fire, external worker,
    the launch body's ``launch_secret_scope``) is built by ``build_profile_secret_snapshot``, so managed
    authority is composed once, not restored by each consumer (#111187 review).

    *process_home* and *template_env* are ``build_profile_secret_snapshot``'s."""
    from hermes_cli.secret_snapshot import build_profile_secret_snapshot
    return build_profile_secret_snapshot(Path(hermes_home), process_home=process_home,
                                         template_env=template_env).as_env()


def refresh_installed_secret_scope(hermes_home: Path) -> bool:
    """Fold a fresh build of *hermes_home*'s secrets into the INSTALLED scope, in place.

    A scope is frozen when installed, but a fire can learn of new values afterwards: a routed cron
    fire's first agent build discovers plugin secret sources, and under multiplex semantics the
    reload that follows is hydrate-only (never ``os.environ``), so nothing else would carry those
    values into the scope this fire already holds. True when a scope was updated; False when none
    is installed, or when the installed scope belongs to another home than *hermes_home* (its stamp;
    unstamped means the process home): another home's secrets never replace it."""
    bound = _bound_secrets()
    scope = bound.mapping if bound is not None else None
    if not isinstance(scope, dict):
        return False
    from hermes_constants import get_routing_process_hermes_home, hermes_home_key
    owner = bound.profile_home or get_routing_process_hermes_home()
    if hermes_home_key(owner) != hermes_home_key(hermes_home):
        return False
    # REPLACE, don't merge: the rebuild is the profile's current truth, so a name a source has
    # stopped supplying (rotated, revoked, source removed) must disappear from the fire's scope
    # rather than survive as the stale value dict.update() would keep. Rebuilt through
    # ``owner_secret_scope``: the process home's scope also carries the env frozen at activation
    # (systemd / ``op run`` / docker ``-e`` keys, YAML-bridged allowlists) that no file can rebuild.
    from tui_gateway.launch_profile_policy import owner_secret_scope
    rebuilt = owner_secret_scope(hermes_home)
    # Update first, then drop what is gone: a concurrent reader never sees an emptied scope.
    scope.update(rebuilt)
    for name in [n for n in scope if n not in rebuilt]:
        scope.pop(name, None)
    return True
