"""Which root ``.env`` names a profile's ``secrets.inherit_env`` may take (``env_loader.inherited_env``).

The names a profile lists are globs, so this module says what a glob may never reach: another profile's
messaging-platform identity, process-wide settings and the config backend's own credential.
"""
from __future__ import annotations

import functools
import logging
import re
from pathlib import Path
from typing import Callable

from hermes_cli.profile_env import is_global_env
from hermes_constants import hermes_home_key

logger = logging.getLogger(__name__)

_WARNED_INHERIT: set[str] = set()  # messages about a profile's inherit_env already logged
# home key -> (manifest stamp, names, name prefixes)
_USER_PLATFORM_ENV: dict[str, tuple[tuple, frozenset[str], tuple[str, ...]]] = {}


def warn_once(message: str) -> None:
    if message not in _WARNED_INHERIT:
        _WARNED_INHERIT.add(message)
        logger.warning("%s", message)


def inherit_patterns(section: object, home: Path) -> tuple[str, ...]:
    """The ``inherit_env`` name globs in *section*, *home*'s ``secrets:``. A pattern with no letter or digit outside
    its wildcards (a bare ``*``) names nothing and is refused."""
    listed = section.get("inherit_env") if isinstance(section, dict) else None
    if not listed:
        return ()
    entries = listed if isinstance(listed, list) else [listed]
    accepted = tuple(p.strip() for p in entries if isinstance(listed, list) and isinstance(p, str)
                     and re.search(r"[A-Za-z0-9]", re.sub(r"\[[^\]]*\]", "", p)))
    if len(accepted) < len(entries):
        warn_once(f"{home / 'config.yaml'}: secrets.inherit_env takes a list of env var name patterns that "
                  f"each name something (a bare * is refused); ignored {len(entries) - len(accepted)}")
    return accepted


def _user_platform_env(home: Path) -> tuple[frozenset[str], tuple[str, ...]]:
    """``(secrets, prefixes)`` of the platform plugins installed in *home*, re-read when a manifest changes."""
    from hermes_cli.config import _platform_plugin_manifests, platform_manifest_secret_envs, platform_manifest_stamp
    from hermes_cli.profile_channels import platform_env_prefixes

    key, stamp = hermes_home_key(home), platform_manifest_stamp(home)
    cached = _USER_PLATFORM_ENV.get(key)
    if cached is None or cached[0] != stamp:
        ids = {name for name, _manifest in _platform_plugin_manifests(home, "user")}
        prefixes = tuple(sorted({prefix for pid in ids for prefix in platform_env_prefixes(pid)}))
        cached = _USER_PLATFORM_ENV[key] = (stamp, platform_manifest_secret_envs(home, "user"), prefixes)
    return cached[1:]


@functools.lru_cache(maxsize=1)
def _core_platform_env() -> tuple[frozenset[str], tuple[str, ...]]:
    """``(names, prefixes)`` of the env that belongs to a messaging platform core, a bundled plugin or a platform
    that left core declares. Registry-free: the first dotenv load runs before plugin discovery."""
    from gateway.config import Platform
    from hermes_cli.config import OPTIONAL_ENV_VARS
    from hermes_cli.left_core_migration import LEFT_CORE
    from hermes_cli.profile_channels import _GATEWAY_POLICY_KEYS, config_env_table_keys, platform_env_prefixes

    left = [feature for feature in LEFT_CORE if feature.platform]
    names = {name for name, meta in OPTIONAL_ENV_VARS.items() if meta.get("category") == "messaging"}
    names.update(_GATEWAY_POLICY_KEYS, config_env_table_keys(),
                 *((*feature.enable_env, *feature.secret_env) for feature in left))
    ids = {member.value for member in Platform if member is not Platform.LOCAL} | {f.platform for f in left}
    ids |= Platform._bundled_plugin_platforms()[0]
    prefixes = {prefix for pid in ids for prefix in platform_env_prefixes(pid)} | {"MSGRAPH_"}
    prefixes.update(prefix for feature in left for prefix in feature.channel_env_prefixes)
    return frozenset(name.upper() for name in names), tuple(sorted(prefixes))


def never_inherited(homes: tuple[Path, ...]) -> Callable[[str], bool]:
    """The test for one read of the root file: whether a name stays each profile's own whatever its list says:
    process-global and launch-only settings, the config backend's selector and credential (D32), a credential a
    parent mints per process, and every messaging-platform name (two profiles holding one bot token fight over the
    bot). In any letter case.

    The plugin directories of *homes* are read once per test made, not once per name: this runs on every build of a
    profile's secret scope, and a walk per name held the gateway's event loop for minutes (t_2df41ecd)."""
    from hermes_cli.config_backend import BACKEND_ENV, get_config_backend
    from hermes_cli.env_loader import _SPAWN_CREDENTIAL_KEYS

    @functools.cache
    def platform_env() -> tuple[frozenset[str], tuple[str, ...]]:
        """``(names, prefixes)`` of the core's platforms, the config backend and the plugins in *homes*."""
        found = [_core_platform_env(), *map(_user_platform_env, homes)]
        protected = {name.upper() for name in get_config_backend().protected_env_names()}
        return (frozenset(protected).union(*(names for names, _prefixes in found)),
                tuple({prefix for _names, prefixes in found for prefix in prefixes}))

    def test(name: str) -> bool:
        folded = name.upper()  # Windows env names are case-insensitive: ``Path`` in the root file is PATH there
        if is_global_env(folded) or folded == BACKEND_ENV or folded in _SPAWN_CREDENTIAL_KEYS:
            return True
        names, prefixes = platform_env()
        return folded in names or folded.startswith(prefixes)

    return test
