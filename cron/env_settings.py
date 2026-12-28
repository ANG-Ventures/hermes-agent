"""Profile-scoped reads of the ``HERMES_*`` tuning settings cron honours from ``.env``.

A standalone ``hermes -p X gateway run`` loads X's ``.env`` into ``os.environ``, so a bare
``os.getenv("HERMES_CRON_TIMEOUT")`` is X's value. Under ``gateway.multiplex_profiles`` the same
tick runs inside the default profile's process, where ``os.environ`` holds the DEFAULT profile's
``.env``. With a secret scope installed (job run + delivery) the scope is authoritative; the tick
loop itself (due-job scan, pool sizing) runs under the profile's home override only, so the
setting is read from that home's ``.env``. Outside multiplex the read is the plain environ.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Iterable, Optional

from agent.secret_scope import (
    build_profile_secret_scope,
    current_secret_scope,
    current_secret_scope_home,
    is_multiplex_active,
)
from hermes_constants import get_hermes_home


def cron_env_setting(name: str, default: str = "") -> str:
    if not is_multiplex_active():
        return os.getenv(name) or default
    scope = current_secret_scope()
    if scope is None:
        scope = build_profile_secret_scope(get_hermes_home())
    value = scope.get(name)
    return default if value is None else str(value)


def launch_only_settings(store_home: Path, names: Iterable[str]) -> list[str]:
    """Those of *names* this process has for its OWN store at *store_home* that its ``.env`` does not carry with the
    same literal value. Another process cannot see them there and takes the store as if they were off."""
    if foreign_store_env(store_home) is not None:
        return []
    from hermes_cli.profile_env import load_env_file

    env = load_env_file(Path(store_home) / ".env")
    ours = {name: cron_env_setting(name).strip().lower() for name in names}
    return [name for name, value in ours.items() if value and (env.get(name) or "").strip().lower() != value]


def foreign_store_env(store_home: Path) -> Optional[dict[str, str]]:
    """The ``.env`` of the profile that owns the cron store at *store_home*, or ``None`` when that is
    the profile ``cron_env_setting`` answers for. A backup, the dashboard and a host gateway's ticker
    work on other profiles' stores; a setting that says what a STORE holds is that profile's."""
    from hermes_constants import get_routing_process_hermes_home, hermes_home_key

    if not is_multiplex_active():
        ours = get_routing_process_hermes_home()
    elif current_secret_scope() is None:
        ours = get_hermes_home()
    else:
        ours = current_secret_scope_home() or get_routing_process_hermes_home()
    if hermes_home_key(ours) == hermes_home_key(store_home):
        return None
    from hermes_cli.profile_env import load_env_file

    return load_env_file(Path(store_home) / ".env")
